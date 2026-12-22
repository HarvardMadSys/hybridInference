"""Regression tests for CI filtering and CD trigger safety."""

import hashlib
import os
import re
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"

#: The one ``runs-on`` that may name a self-hosted runner, ci.yml's verbatim: a
#: ``pull_request`` from a fork or from Dependabot runs on a fresh GitHub-hosted
#: machine, any other event (a pull request from one of this repository's own
#: branches included) on the self-hosted ``hybridInference`` runners (X64 ones,
#: so the amd64 builds stay native).
SELF_HOSTED_X64 = (
    "${{ (github.event_name == 'pull_request' && "
    "(github.event.pull_request.head.repo.full_name != github.repository || "
    "github.event.pull_request.user.login == 'dependabot[bot]')) && 'ubuntu-latest' || "
    'fromJSON(\'["self-hosted", "Linux", "X64", "chameleon"]\') }}'
)
#: The triggers a workflow with a self-hosted job may have. Of these a fork can
#: start only ``pull_request``, which ``SELF_HOSTED_X64`` keeps on a hosted
#: runner; a push, a schedule, a dispatch or a pull request from one of the
#: repository's own branches needs write access to it.
SELF_HOSTED_TRIGGERS = frozenset({"pull_request", "push", "schedule", "workflow_dispatch"})
#: ci.yml's release pipeline: per image, two native halves and the stitch.
PUBLISH_JOBS = (
    "publish-backend-arm64",
    "publish-backend-amd64",
    "publish-backend",
    "publish-console-arm64",
    "publish-console-amd64",
    "publish-console",
    "publish-nimbus-manager-arm64",
    "publish-nimbus-manager-amd64",
    "publish-nimbus-manager",
)


def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML 1.1 parses the unquoted ``on`` key as boolean True.
    return workflow.get("on") or workflow[True]


def test_manual_candidate_cannot_be_mistaken_for_lock_input() -> None:
    steps = _workflow("build-candidates.yml")["jobs"]["build"]["steps"]
    tags = next(
        step["with"]["tags"] for step in steps if step.get("name") == "Build and push backend"
    )
    summary = next(step["run"] for step in steps if step.get("name") == "Candidate summary")

    assert "manual-${{ github.sha }}" in tags
    assert "dev-" not in tags
    assert "sha-" not in tags
    assert "Diagnostic only: upstream.lock never consumes manual-* tags" in summary
    assert "multi-arch image CI publishes for a release" in summary
    assert "Deploy Staging by Digest" not in summary


def test_no_trigger_is_path_filtered_so_every_sha_gets_a_run() -> None:
    """A path filter here withholds the run itself, not just the jobs.

    Pushes carried a docs-only `paths-ignore` until #1283. A filtered push
    creates no workflow run at all, so nothing downstream can rescue it: a
    docs-only release would publish no images, and the distribution's bump
    script, which requires a green run for the commit it pins, would refuse
    it. Cheapness is the per-job change classification's job, which is
    asserted separately.
    """
    triggers = _triggers(_workflow("ci.yml"))

    for event in ("push", "pull_request"):
        assert "paths-ignore" not in (triggers[event] or {}), event
        assert "paths" not in (triggers[event] or {}), event

    assert triggers["schedule"]


@pytest.mark.parametrize("job_name", PUBLISH_JOBS)
def test_publish_gate_survives_skipped_ancestors(job_name: str) -> None:
    """Publishing must depend on ci-gate's verdict, not on ancestor luck.

    A job `if` without a status function gets an implicit success() that
    evaluates the whole transitive needs chain; docker-build — an ancestor
    through ci-gate — is legitimately skipped on many pushes, and that
    implicit check silently skipped publishing (observed on dev@04b4f305:
    gate green, publish skipped). !cancelled() suppresses the implicit
    check so the explicit conditions are the only gate — on every job of
    the publish pipeline, arch halves and stitch alike.
    """
    job = _workflow("ci.yml")["jobs"][job_name]

    assert "ci-gate" in job["needs"]
    assert "!cancelled()" in job["if"]
    assert "needs.ci-gate.result == 'success'" in job["if"]


@pytest.mark.parametrize("job_name", PUBLISH_JOBS)
def test_images_are_published_only_for_releases(job_name: str) -> None:
    """Only main's run publishes: a release is a move of main.

    Dev pushes, pull requests and other branches build images to test them
    and push nothing. A dispatch on main re-publishes main's commit when its
    release run did not finish; a dispatch on any other ref publishes nothing.
    """
    condition = _workflow("ci.yml")["jobs"][job_name]["if"]

    assert "github.ref == 'refs/heads/main'" in condition
    assert "refs/heads/dev" not in condition
    assert "(github.event_name == 'push' || github.event_name == 'workflow_dispatch')" in condition
    assert "pull_request" not in condition


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_publish_stitch_requires_both_native_halves(image: str) -> None:
    """The sha-<sha> tag is the completeness signal; only the stitch mints it.

    The stitch must gate on BOTH arch results explicitly — with !cancelled()
    suppressing the implicit success(), nothing else stops it from tagging a
    half-published candidate whose other half failed.
    """
    job = _workflow("ci.yml")["jobs"][f"publish-{image}"]

    assert set(job["needs"]) == {"ci-gate", f"publish-{image}-arm64", f"publish-{image}-amd64"}
    assert f"needs.publish-{image}-arm64.result == 'success'" in job["if"]
    assert f"needs.publish-{image}-amd64.result == 'success'" in job["if"]


def test_manager_release_tracks_its_inputs_separately(tmp_path: Path) -> None:
    jobs = _workflow("ci.yml")["jobs"]
    step = next(step for step in jobs["ci-gate"]["steps"] if step.get("id") == "manager")
    for arch in ("arm64", "amd64"):
        job = jobs[f"publish-nimbus-manager-{arch}"]
        assert "needs.ci-gate.outputs.manager == 'true'" in job["if"]
        push = next(s for s in job["steps"] if s.get("id") == "push")
        assert push["with"]["file"] == "deploy/docker/Dockerfile.nimbus-manager"
        assert "hybridinference-nimbus-manager," in push["with"]["outputs"]

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=tmp_path, text=True).strip()

    git("init", "-q")
    before = ""
    for path, publish in [
        ("README.md", True),
        ("apps/backend/serving/servers/app.py", False),
        ("apps/backend/serving/nimbus_manager/daemon.py", True),
        ("uv.lock", True),
        ("deploy/docker/Dockerfile.nimbus-manager", True),
    ]:
        target = tmp_path / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.touch()
        git("add", path)
        git(
            "-c",
            "user.name=CI",
            "-c",
            "user.email=ci@example.org",
            "-c",
            "commit.gpgsign=false",
            "commit",
            "-qm",
            "fixture",
        )
        head = git("rev-parse", "HEAD")
        output = tmp_path / "output"
        output.write_text("")
        subprocess.run(
            ["bash", "-c", step["run"]],
            cwd=tmp_path,
            check=True,
            env=dict(os.environ, BEFORE=before, GITHUB_SHA=head, GITHUB_OUTPUT=str(output)),
        )
        assert (output.read_text().strip() == "publish=true") == publish
        before = head


def test_a_later_release_queues_behind_an_earlier_release_publish() -> None:
    """A main run publishes a release's images, so nothing may cancel it.

    A dispatch on main publishes only main's current tip, so a release whose
    run a later main move cancelled could never get images. Other refs keep
    cancelling superseded runs.
    """
    concurrency = _workflow("ci.yml")["concurrency"]

    assert concurrency["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"


def test_restore_drill_orders_releases_by_tag_name() -> None:
    """Release tags are lightweight; their creatordate is the commit's date.

    The YYYYMMDD[.N] name is the release order, and a version sort puts .10
    after .9.
    """
    steps = _workflow("ci.yml")["jobs"]["tutorial-e2e"]["steps"]
    drill = next(step for step in steps if step.get("id") == "demo-previous-smoke")["run"]

    assert "--sort=-v:refname" in drill
    assert "creatordate" not in drill
    assert "for prefix in sha dev" in drill


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_published_images_are_tagged_by_commit_not_branch(image: str) -> None:
    """Release images carry sha-<sha>.

    The dev-<sha> name belonged to per-dev-push candidates and survives only
    on images published before releases became the sole trigger.
    """
    jobs = _workflow("ci.yml")["jobs"]
    stitch = next(step for step in jobs[f"publish-{image}"]["steps"] if step.get("id") == "stitch")

    assert ':sha-${GITHUB_SHA}"' in stitch["run"]
    assert ':sha-${short}"' in stitch["run"]
    assert "dev-" not in stitch["run"]


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_a_release_run_never_adopts_an_image_already_under_its_tag(image: str) -> None:
    """Every release run builds both halves from source and tags its own build.

    A precheck used to look the ``sha-<sha>`` tag up and, when it existed,
    skip both builds and report that image as the candidate. Anyone who could
    push to the package could put an image there first, with the revision
    label a consumer checks, and the release run then vouched for it. Now no
    publish job reads the Packages API or skips a step, and the stitch
    replaces a tag it finds (``test_the_stitch_replaces_a_tag_it_finds``).
    """
    jobs = _workflow("ci.yml")["jobs"]

    assert f"publish-{image}-precheck" not in jobs
    for name in (f"publish-{image}-arm64", f"publish-{image}-amd64", f"publish-{image}"):
        job = jobs[name]
        assert set(job["needs"]) <= {"ci-gate", f"publish-{image}-arm64", f"publish-{image}-amd64"}
        for step in job["steps"]:
            # Only the step that removes the registry login has a condition.
            assert step.get("if") in (None, "always()"), (name, step.get("name"))
            assert "/packages/container/" not in str(step.get("run", "")), name
    stitch = next(step for step in jobs[f"publish-{image}"]["steps"] if step.get("id") == "stitch")
    assert "exit 0" not in stitch["run"]


def _run_stitch(tmp_path: Path, image: str, *, tagged: str | None) -> tuple[str, list[str], str]:
    """Run *image*'s stitch with a recorder in place of docker.

    The registry holds *tagged* under the commit's tag before the stitch, or
    nothing. Once the stitch has pushed, the tag holds an image someone else
    pushed straight after it, so a stitch that read the tag back would sign
    that. Returns what the step printed, the docker commands it ran and what it
    wrote to ``GITHUB_OUTPUT``.
    """
    jobs = _workflow("ci.yml")["jobs"]
    stitch = next(step for step in jobs[f"publish-{image}"]["steps"] if step.get("id") == "stitch")
    calls = tmp_path / "calls"
    output = tmp_path / "output"
    # Functions, not executables on PATH, as in the gitleaks test below.
    recorder = r"""
index_json() { printf '{"manifests": ["%s", "%s"]}' "${ARM_DIGEST}" "${AMD_DIGEST}"; }
docker() {
  printf '%s\n' "docker $*" >> "${CALLS}"
  case "$*" in
    "buildx imagetools create --dry-run "*) index_json; echo ;;
    "buildx imagetools create "*)
      echo "sha256:$(index_json | sha256sum | cut -d' ' -f1)" > "${CALLS}.pushed" ;;
    "buildx imagetools inspect --raw "*)
      ref="${*: -1}"
      [ -e "${CALLS}.pushed" ] && [ "${ref##*@}" = "$(cat "${CALLS}.pushed")" ] ;;
    "buildx imagetools inspect "*)
      if [ -e "${CALLS}.pushed" ]; then echo '"sha256:raced"'
      elif [ -n "${TAGGED}" ]; then echo "\"${TAGGED}\""
      else echo "ERROR: not found" >&2; return 1
      fi ;;
    *) return 1 ;;
  esac
}
"""
    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    env.update(
        IMAGE=stitch["env"].get("IMAGE", ""),
        CALLS=str(calls),
        GITHUB_OUTPUT=str(output),
        GITHUB_SHA=STITCHED_SHA,
        ARM_DIGEST="sha256:arm",
        AMD_DIGEST="sha256:amd",
        TAGGED=tagged or "",
    )
    run = subprocess.run(
        ["bash", "-c", recorder + stitch["run"]],
        cwd=tmp_path,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return run.stdout, calls.read_text().splitlines(), output.read_text()


STITCHED_SHA = "0123456789abcdef" * 2 + "01234567"
#: The digest of the index the recorder's imagetools pushes.
STITCHED_INDEX = (
    "sha256:" + hashlib.sha256(b'{"manifests": ["sha256:arm", "sha256:amd"]}').hexdigest()
)


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_the_stitch_replaces_a_tag_it_finds(tmp_path: Path, image: str) -> None:
    """A tag already there is moved to this run's build, with a warning.

    A re-run of a release finds its own earlier build; anything else was
    pushed by someone else, and the warning names what the tag held.
    """
    img = f"ghcr.io/harvardmadsys/hybridinference-{image}"

    printed, calls, output = _run_stitch(tmp_path, image, tagged="sha256:planted")

    (create,) = [call for call in calls if "imagetools create -t" in call]
    assert create == (
        f"docker buildx imagetools create -t {img}:sha-{STITCHED_SHA} "
        f"-t {img}:sha-{STITCHED_SHA[:8]} {img}@sha256:arm {img}@sha256:amd"
    )
    assert "tag replaced::" in printed
    assert "sha256:planted" in printed
    assert output == f"digest={STITCHED_INDEX}\n"


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_the_stitch_signs_the_index_it_pushed_not_the_tag_read_back(
    tmp_path: Path, image: str
) -> None:
    """Someone who moves the tag straight after the push gets nothing signed.

    The digest handed to the signing step is the index's own, from the bytes
    imagetools pushed, and the stitch reads it back by digest.
    """
    printed, calls, output = _run_stitch(tmp_path, image, tagged=None)

    assert "::warning" not in printed
    assert output == f"digest={STITCHED_INDEX}\n"
    assert calls[-1].endswith(
        f"inspect --raw ghcr.io/harvardmadsys/hybridinference-{image}@{STITCHED_INDEX}"
    )


@pytest.mark.parametrize("image", ["backend", "console", "nimbus-manager"])
def test_the_stitch_signs_the_provenance_of_the_index_it_tags(image: str) -> None:
    """A revision label is whatever its builder wrote; a signature says who built it.

    ``actions/attest-build-provenance`` binds the index digest to this
    workflow, the ref and the commit, which a consumer checks with
    ``gh attestation verify --signer-workflow
    HarvardMadSys/hybridInference/.github/workflows/ci.yml --source-ref
    refs/heads/main``. Only the three stitches may sign.
    """
    workflow = _workflow("ci.yml")
    job = workflow["jobs"][f"publish-{image}"]
    steps = job["steps"]
    (sign,) = [
        step for step in steps if "actions/attest-build-provenance@" in str(step.get("uses"))
    ]
    stitch = next(step for step in steps if step.get("id") == "stitch")

    assert sign["with"] == {
        "subject-name": f"ghcr.io/harvardmadsys/hybridinference-{image}",
        "subject-digest": "${{ steps.stitch.outputs.digest }}",
    }
    assert steps.index(sign) > steps.index(stitch)
    assert job["permissions"]["id-token"] == "write"
    assert job["permissions"]["attestations"] == "write"
    signers = sorted(
        name
        for name, other in workflow["jobs"].items()
        if {"id-token", "attestations"} & set(other.get("permissions") or {})
    )
    assert signers == ["publish-backend", "publish-console", "publish-nimbus-manager"]


def test_release_images_are_built_and_signed_on_hosted_runners() -> None:
    """No part of a release image is built or signed on a machine other jobs share.

    A self-hosted runner keeps its state between jobs, those of pull requests
    from the repository's own branches included, so code one job left there
    could change what a later publish built, under a signature naming this
    workflow and main. A hosted runner is discarded with its job.
    """
    jobs = _workflow("ci.yml")["jobs"]

    for name in PUBLISH_JOBS:
        assert jobs[name]["runs-on"] in ("ubuntu-latest", "ubuntu-24.04-arm"), name


#: The only actions a publish job may use, each with the only inputs it may
#: pass: what the jobs use today. Any other action or input fails the test
#: below until someone adds it here, so a new way for bytes the job did not
#: build to reach a release image (an action that restores a cache or
#: downloads an artifact, a cache input, another builder) is reviewed, not
#: let through for want of a rule against it.
PUBLISH_ACTIONS = {
    "actions/checkout": {"fetch-depth", "persist-credentials"},
    "docker/setup-buildx-action": {"driver", "cache-binary"},
    "docker/login-action": {"registry", "username", "password"},
    "docker/build-push-action": {
        "context",
        "file",
        "platforms",
        "outputs",
        "labels",
        "build-args",
        "no-cache",
    },
    "actions/attest-build-provenance": {"subject-name", "subject-digest"},
}
#: Inputs a publish job must always pass, with their values: no build reads or
#: writes a cache, and buildx is never restored from one.
PUBLISH_ACTION_SETTINGS = {
    "docker/build-push-action": {"no-cache": True},
    "docker/setup-buildx-action": {"cache-binary": False},
}


def _input_variables(env: dict | None) -> list[str]:
    """Return the ``INPUT_*`` variables *env* sets: an action reads them as inputs."""
    return [key for key in env or {} if str(key).upper().startswith("INPUT_")]


def test_release_images_are_built_without_any_cache() -> None:
    """No part of a release image comes out of the GitHub Actions cache.

    A run restores cache entries from its own ref and from the default branch,
    dev, and whatever runs in a job of a run on dev can write dev's entries
    under any scope name. BuildKit trusts an imported layer: it skips a step
    whose cache key matches and keeps the stored layer. The release builds
    imported the cache, so a layer planted from dev could go into the image
    signed as main's build. Main's own entries are no safer: the other jobs of
    a release run can write them, some of them on the self-hosted runners. So
    the halves build with ``no-cache`` and import and export no cache, and
    buildx is never restored from the cache.

    The publish jobs may use only the actions and inputs ``PUBLISH_ACTIONS``
    lists, so the test fails closed: an action or input nobody listed fails it,
    whether or not it touches a cache. Inputs reach an action only through
    ``with``: an action reads an ``INPUT_*`` variable as an input, so no
    environment a publish step sees sets one and no script writes one to
    ``GITHUB_ENV``. No script passes buildx a cache either.
    """
    workflow = _workflow("ci.yml")
    jobs = workflow["jobs"]

    assert not _input_variables(workflow.get("env"))
    builds = 0
    for name in PUBLISH_JOBS:
        assert not _input_variables(jobs[name].get("env")), name
        for step in jobs[name]["steps"]:
            where = (name, step.get("name") or step.get("uses"))
            assert not _input_variables(step.get("env")), where
            if "uses" not in step:
                assert not re.search(r"--cache-(?:from|to)\b|type=gha\b|INPUT_", step["run"]), where
                continue
            action = str(step["uses"]).split("@")[0]
            options = step.get("with") or {}
            assert action in PUBLISH_ACTIONS, where
            assert set(options) <= PUBLISH_ACTIONS[action], where
            for key, value in PUBLISH_ACTION_SETTINGS.get(action, {}).items():
                assert options.get(key) is value, where
            if action == "docker/build-push-action":
                builds += 1
    # One build per native half of each image.
    assert builds == 6


def test_console_candidate_build_has_no_distribution_identity_inputs() -> None:
    """The canonical console is the white-label artifact W7 promises."""
    jobs = _workflow("ci.yml")["jobs"]

    for arch in ("arm64", "amd64"):
        job = jobs[f"publish-console-{arch}"]
        step = next(item for item in job["steps"] if item.get("id") == "push")
        build = step["with"]
        args = str(build["build-args"])

        assert build["file"] == "deploy/docker/Dockerfile.frontend"
        assert "hybridinference-console" in build["outputs"]
        assert "NEXT_PUBLIC_API_BASE=" in args
        assert "NEXT_PUBLIC_BUILD_SHA=${{ github.sha }}" in args
        assert "NEXT_PUBLIC_BUILD_TIMESTAMP=${{ github.event.head_commit.timestamp }}" in args
        assert "NEXT_PUBLIC_APP_NAME" not in args
        assert "NEXT_PUBLIC_TEAM_JSON" not in args
        assert "NEXT_PUBLIC_SPONSORS_JSON" not in args
        assert "AGENT_WEB_INTERNAL_URL" not in args
        assert "AGENT_CONTROL_PLANE_INTERNAL_URL" not in args


def test_both_console_platforms_scan_the_published_payload_for_identity() -> None:
    """Build arguments are policy; inspect the actual bytes before stitching."""
    jobs = _workflow("ci.yml")["jobs"]

    for arch in ("arm64", "amd64"):
        job = jobs[f"publish-console-{arch}"]
        scan = next(
            step
            for step in job["steps"]
            if step.get("name", "").startswith("Refuse distribution identity")
        )
        command = scan["run"]

        assert scan["env"]["DIGEST"] == "${{ steps.push.outputs.digest }}"
        assert "docker pull" in command
        assert "docker run --rm" in command
        assert "freeinference" in command
        assert "http://web:3000" in command
        assert "http://control-plane:8000" in command


def test_publish_builds_are_native_never_emulated() -> None:
    """Candidate builds run natively per arch and are stitched afterwards.

    qemu-user cannot run uv's static binary: the emulated amd64 half of a
    combined multi-platform build segfaulted `uv sync` instantly (observed
    on dev@2e4edfa4, exit code 139). The dispatch-only Build Candidate Images
    tool picks the hosted runner native to its platform input. The amd64 half
    runs on a hosted X64 runner.
    """
    for workflow, name, job, _ in _jobs():
        for step in job.get("steps") or []:
            assert "setup-qemu-action" not in str(step.get("uses", "")), (workflow, name)
            platforms = str((step.get("with") or {}).get("platforms", ""))
            assert "," not in platforms, f"{workflow}:{name}: emulated multi-platform build"
    jobs = _workflow("ci.yml")["jobs"]
    for image in ("backend", "console", "nimbus-manager"):
        assert jobs[f"publish-{image}-arm64"]["runs-on"] == "ubuntu-24.04-arm"
        assert jobs[f"publish-{image}-amd64"]["runs-on"] == "ubuntu-latest"
    diagnostic = _workflow("build-candidates.yml")["jobs"]["build"]["runs-on"]
    assert diagnostic == (
        "${{ inputs.platform == 'linux/arm64' && 'ubuntu-24.04-arm' || 'ubuntu-latest' }}"
    )


def test_python_tests_signal_controls_only_the_pytest_job() -> None:
    jobs = _workflow("ci.yml")["jobs"]

    assert "needs.changes.outputs.python_tests == 'true'" in jobs["test"]["if"]
    assert "needs.changes.outputs.backend == 'true'" in jobs["backend-quality"]["if"]


def test_site_ui_signal_reaches_the_container_job_and_the_gate() -> None:
    workflow = _workflow("ci.yml")
    jobs = workflow["jobs"]
    changes = jobs["changes"]
    validate = next(step for step in changes["steps"] if step.get("id") == "validate")
    gate = next(
        step
        for step in jobs["ci-gate"]["steps"]
        if step.get("name") == "Verify exact required CI job results"
    )

    assert changes["outputs"]["site_ui"] == "${{ steps.validate.outputs.site_ui }}"
    assert '"site_ui":' in validate["env"]["CLASSIFICATION_JSON"]
    assert '"site_ui":' in gate["env"]["CLASSIFICATION_JSON"]
    assert "needs.changes.outputs.site_ui == 'true'" in jobs["site-ui-containers"]["if"]


def test_site_ui_container_job_cannot_strand_containers() -> None:
    """Per-run names and ports, and a teardown that runs whatever failed.

    On a self-hosted runner a fixed container name left by a failed run made
    every later run fail at `docker run --name`, and the removal ran only when
    every step before it had passed.
    """
    job = _workflow("ci.yml")["jobs"]["site-ui-containers"]
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps}
    runs = "\n".join(str(step.get("run", "")) for step in steps)

    assert job["env"]["SITE_UI_RUN"] == "site-ui-${{ github.run_id }}-${{ github.run_attempt }}"
    assert '--name "${SITE_UI_RUN}-example"' in runs
    assert "13001" not in runs
    assert '"127.0.0.1:${SITE_UI_PORT}:3001"' in runs

    teardown = by_name["Remove this run's Site UI containers and images"]
    assert teardown["if"] == "always()"
    assert 'docker rm -f "${SITE_UI_RUN}-example"' in teardown["run"]
    assert '"${SITE_UI_RUN}-neutral:ci" "${SITE_UI_RUN}-example:ci"' in teardown["run"]
    assert steps[-1] is teardown


def test_backend_matrix_keeps_the_fast_stage_one_smoke() -> None:
    """The full transition supplements rather than replaces the quick smoke."""
    steps = _workflow("ci.yml")["jobs"]["docker-build"]["steps"]
    by_name = {step.get("name"): step for step in steps}

    assert by_name["Start runnable router example"]["run"] == ("make up DISTRIBUTION=example")
    assert "make smoke DISTRIBUTION=example" in by_name["Smoke runnable router example"]["run"]
    assert by_name["Start runnable router example"]["if"] == "matrix.image == 'backend'"
    assert by_name["Smoke runnable router example"]["if"] == "matrix.image == 'backend'"


def test_compose_jobs_cannot_strand_docker_volumes() -> None:
    """Both Compose stacks name a project per run, on runners that never forget.

    A volume the project declares but no service mounts survives
    `down --volumes`, so CI stranded one per run until the disk filled. The
    teardown removes whatever still carries the run's project label and fails
    the job, and each run reaps what a hard-cancelled predecessor left behind.
    """
    workflow = _workflow("ci.yml")

    for job, teardown_name in (
        ("docker-build", "Stop runnable router example"),
        ("tutorial-e2e", "Reset tutorial E2E"),
    ):
        by_name = {step.get("name"): step for step in workflow["jobs"][job]["steps"]}

        reaper = by_name["Reap Compose volumes stranded by older CI runs"]["run"]
        assert "'name=^hi-tutorial-'" in reaper
        assert "'name=^hi-example-'" in reaper
        # Far past this workflow's longest job timeout, so the reaper can never
        # reach a sibling job running concurrently on the same runner.
        assert "6 * 60 * 60" in reaper
        assert 'docker volume rm "${volume}"' in reaper

        teardown = by_name[teardown_name]
        assert str(teardown["if"]).startswith("always()")
        assert "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" in teardown["run"]
        assert "xargs -r docker volume rm" in teardown["run"]
        assert "left volumes behind" in teardown["run"]
        assert "exit 1" in teardown["run"]

    timeouts = [workflow["jobs"][job]["timeout-minutes"] for job in ("tutorial-e2e",)]
    assert max(timeouts) * 60 < 6 * 60 * 60


def test_the_test_database_leaves_no_volume_on_a_self_hosted_runner() -> None:
    """The runner removes service containers without `-v`.

    postgres:15 declares its data directory a volume, so each shard of a dev
    push stranded an anonymous volume on the self-hosted runner. Mounting
    tmpfs at that path means Docker never creates one.
    """
    service = _workflow("ci.yml")["jobs"]["test"]["services"]["postgres"]

    assert "--tmpfs /var/lib/postgresql/data:" in service["options"]


def test_tutorial_e2e_builds_and_runs_the_exact_linear_transition() -> None:
    workflow = _workflow("ci.yml")
    changes = workflow["jobs"]["changes"]
    job = workflow["jobs"]["tutorial-e2e"]
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps}

    assert changes["outputs"]["tutorial_e2e"] == "${{ steps.validate.outputs.tutorial_e2e }}"
    assert "needs.changes.outputs.tutorial_e2e == 'true'" in job["if"]
    assert "github.event_name != 'pull_request'" not in job["if"]
    assert job["runs-on"] == "ubuntu-24.04-arm"

    expected_names = {
        "EXAMPLE_BACKEND_CONTAINER_NAME",
        "EXAMPLE_PROVIDER_CONTAINER_NAME",
        "EXAMPLE_FRONTEND_CONTAINER_NAME",
        "EXAMPLE_POSTGRES_CONTAINER_NAME",
    }
    assert expected_names <= job["env"].keys()
    assert len({job["env"][name] for name in expected_names}) == 4
    assert "BACKEND_PORT" not in job["env"]
    assert "DB_PORT" not in job["env"]
    tutorial_ports = by_name["Select tutorial ports"]["run"]
    assert "BACKEND_PORT=${backend_port}" in tutorial_ports
    assert "FRONTEND_PORT=${frontend_port}" in tutorial_ports
    assert "DB_PORT=${db_port}" in tutorial_ports
    assert "EXAMPLE_RESET_STATE_FILE=${RUNNER_TEMP}/hi-tutorial-" in tutorial_ports

    backend_build = by_name["Build exact tutorial backend image"]["with"]
    frontend_build = by_name["Build exact same-origin tutorial frontend image"]["with"]
    for build in (backend_build, frontend_build):
        assert build["load"] is True
        assert build["push"] is False
    assert backend_build["file"] == "deploy/docker/Dockerfile.backend"
    assert backend_build["tags"] == "${{ env.COMPOSE_PROJECT_NAME }}-backend"
    assert frontend_build["file"] == "deploy/docker/Dockerfile.frontend"
    assert frontend_build["tags"] == "${{ env.COMPOSE_PROJECT_NAME }}-frontend"
    assert "NEXT_PUBLIC_API_BASE=" in frontend_build["build-args"]
    assert "BACKEND_INTERNAL_URL=http://backend:8080" in frontend_build["build-args"]

    stage1 = by_name["Smoke tutorial Stage 1 and record container state"]["run"]
    promote = by_name["Promote Stage 1 to the full local demo"]["run"]
    demo_smoke = by_name["Smoke the full local demo"]["run"]
    stage3 = by_name["Route Stage 3 through a host-side local provider"]["run"]
    resume_smoke = by_name["Preserve state across full stop and resume"]["run"]
    reset_smoke = by_name["Verify destructive reset isolation"]["run"]
    reset = by_name["Reset tutorial E2E"]["run"]
    tutorial_shell = "\n".join(str(step.get("run", "")) for step in steps)
    assert "docker inspect " not in tutorial_shell
    assert "docker container inspect" in tutorial_shell
    assert by_name["Start tutorial Stage 1"]["run"] == "make up DISTRIBUTION=example"
    assert "make smoke DISTRIBUTION=example" in stage1
    assert "provider_id=" in stage1
    assert "backend_container_id=" in stage1
    assert "backend_image_id=" in stage1
    assert "Stage 1 unexpectedly started" in stage1
    assert "Stage 1 unexpectedly created the example database volume" in stage1
    assert '"name": "Reloaded Example Chat"' in stage1
    assert "make up DISTRIBUTION=example" in stage1
    assert "make restart s=backend DISTRIBUTION=example" not in stage1
    assert 'test "${backend_image_after}" = "${backend_image_before}"' in stage1
    assert "make demo DISTRIBUTION=example" in promote
    assert 'test "${provider_id}" = "${{ steps.stage1-state.outputs.provider_id }}"' in promote
    assert (
        'test "${backend_container_id}" != '
        '"${{ steps.stage1-state.outputs.backend_container_id }}"' in promote
    )
    assert "grep -qx 'DB_ENABLED=true'" in promote
    assert "grep -qx 'USER_AUTH_ENABLED=true'" in promote
    assert 'DEMO_BASE_URL="http://localhost:${port}"' in demo_smoke
    assert 'DEMO_SMOKE_STATE_FILE="${EXAMPLE_RESET_STATE_FILE}"' in demo_smoke
    assert "make demo-smoke DISTRIBUTION=example" in demo_smoke
    assert "distributions/example/fixtures/fake-openai-provider/server.py" in stage3
    assert "--host 0.0.0.0" in stage3
    assert "--response-text STAGE3_HOST_FIXTURE_OK" in stage3
    assert "--expected-model host-fixture-model" in stage3
    assert "--expected-api-key local-placeholder" in stage3
    assert "trap stop_fixture EXIT" in stage3
    assert 'kill "${fixture_pid}"' in stage3
    assert 'wait "${fixture_pid}"' in stage3
    assert (
        'EXAMPLE_UPSTREAM_BASE_URL="http://host.docker.internal:${host_provider_port}/v1"' in stage3
    )
    assert 'EXAMPLE_UPSTREAM_API_KEY="local-placeholder"' in stage3
    assert 'EXAMPLE_UPSTREAM_MODEL="host-fixture-model"' in stage3
    assert 'EXAMPLE_EXPECTED_CONTENT="STAGE3_HOST_FIXTURE_OK"' in stage3
    # Stage 2 stored the upstream settings in the example database, where they
    # outrank the environment: Stage 3 changes the stored values, then
    # recreates the backend so the model registry reads them, then smokes.
    assert "--configure-upstream" in stage3
    assert "make demo DISTRIBUTION=example" in stage3
    assert '"http://localhost:${BACKEND_PORT}/routing"' in stage3
    # Read anonymously, /routing must not name the upstream; the smoke's
    # expected content is what proves requests reach the host fixture.
    assert 'if grep -qF "host.docker.internal" <<< "${routing}"; then' in stage3
    assert "anonymous /routing disclosed an upstream address" in stage3
    assert "EXAMPLE_DEMO_EXPECT_EXISTING=1" in stage3
    assert "make demo-smoke DISTRIBUTION=example" in stage3
    assert (
        stage3.index("--configure-upstream")
        < stage3.index("make demo DISTRIBUTION=example")
        < stage3.index("make demo-smoke DISTRIBUTION=example")
    )
    restore_drill = by_name["Restore the previous backend on the migrated database"]["run"]
    assert "make demo-previous DISTRIBUTION=example" in restore_drill
    # The drill rolls back as `make rollback` does: to the recorded image's ID.
    assert "docker container inspect --format '{{.Image}}'" in restore_drill
    assert "docker image inspect --format '{{.Id}}' \"${image}\"" in restore_drill
    assert restore_drill.index("make demo-previous DISTRIBUTION=example") < restore_drill.index(
        "make demo DISTRIBUTION=example"
    )
    assert "make demo-down DISTRIBUTION=example" in resume_smoke
    assert resume_smoke.index("tutorial-provider.log") < resume_smoke.index(
        "make demo-down DISTRIBUTION=example"
    )
    assert 'docker volume inspect "${volume}"' in resume_smoke
    assert "make demo DISTRIBUTION=example" in resume_smoke
    assert 'DEMO_SMOKE_EXPECT_STATE_FILE="${EXAMPLE_RESET_STATE_FILE}"' in resume_smoke
    assert "make demo-smoke DISTRIBUTION=example" in resume_smoke
    assert "make demo-reset DISTRIBUTION=example" in reset_smoke
    assert reset_smoke.index("tutorial-provider.log") < reset_smoke.index(
        "make demo-reset DISTRIBUTION=example"
    )
    assert '"${COMPOSE_PROJECT_NAME}_example_postgres_data"' in reset_smoke
    assert "docker volume inspect" in reset_smoke
    assert "make demo DISTRIBUTION=example" in reset_smoke
    assert '--verify-reset-state "${EXAMPLE_RESET_STATE_FILE}"' in reset_smoke
    step_names = [step.get("name") for step in steps]
    assert step_names.index("Smoke the full local demo") < step_names.index(
        "Route Stage 3 through a host-side local provider"
    )
    assert step_names.index("Preserve state across full stop and resume") < (
        step_names.index("Route Stage 3 through a host-side local provider")
    )
    assert step_names.index("Route Stage 3 through a host-side local provider") < (
        step_names.index("Verify destructive reset isolation")
    )
    assert "make demo-reset DISTRIBUTION=example" in reset
    assert reset.index('rm -f "${EXAMPLE_RESET_STATE_FILE}"') < reset.index(
        "make demo-reset DISTRIBUTION=example"
    )
    assert "make demo-reset DISTRIBUTION=example || true" not in reset
    assert "tutorial cleanup left ${leaked} behind" in reset
    assert '"${COMPOSE_PROJECT_NAME}_example_postgres_data"' in reset
    assert "for network in hybridinference pgadmin; do" in reset
    assert '"${COMPOSE_PROJECT_NAME}_${network}"' in reset
    assert 'rm -f "${EXAMPLE_RESET_STATE_FILE}"' in reset
    assert "test ! -e var" in reset
    assert "git diff --exit-code" in reset
    assert "git status --porcelain --untracked-files=all" in reset
    assert "make down" not in "\n".join(str(step.get("run", "")) for step in steps)

    logs = by_name["Show tutorial E2E logs"]["run"]
    assert all(name in logs for name in expected_names)
    assert "tutorial-host-provider.log" in logs
    for service in ("provider", "postgres", "backend", "frontend"):
        assert f"tutorial-{service}.log" in logs
    assert by_name["Reset tutorial E2E"]["if"] == "always()"

    gate = workflow["jobs"]["ci-gate"]
    assert "tutorial-e2e" in gate["needs"]
    gate_env = next(
        step["env"]
        for step in gate["steps"]
        if step.get("name") == "Verify exact required CI job results"
    )
    assert '"tutorial_e2e":' in gate_env["CLASSIFICATION_JSON"]
    assert '"tutorial-e2e":' in gate_env["JOB_RESULTS_JSON"]


def _workflow_files() -> list[Path]:
    return sorted(WORKFLOWS.glob("*.yml"))


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda path: path.name)
def test_every_workflow_states_its_token_permissions(path: Path) -> None:
    """A workflow without a ``permissions`` block gets the repository default.

    That default can be read-write on every scope.
    """
    workflow = yaml.safe_load(path.read_text(encoding="utf-8"))

    assert "permissions" in workflow, path.name


def test_ci_is_read_only_unless_a_job_asks_for_more() -> None:
    workflow = _workflow("ci.yml")

    assert workflow["permissions"] == {"contents": "read"}
    for name, job in workflow["jobs"].items():
        scripts = "\n".join(str(step.get("run", "")) for step in job.get("steps") or [])
        logs_in = any(
            "login-action" in str(step.get("uses", "")) for step in job.get("steps") or []
        )
        if "/packages/" in scripts or "ghcr.io" in scripts or logs_in:
            # The Packages API and the registry need the package scope; the
            # token has none of it by default any more.
            assert (job.get("permissions") or {}).get("packages") in ("read", "write"), name


@pytest.mark.parametrize("path", _workflow_files(), ids=lambda path: path.name)
def test_every_action_is_pinned_to_a_commit(path: Path) -> None:
    """A tag can be moved to other code; a commit cannot.

    Each pin names the release it was taken from, so an update reads as one.
    """
    pinned = re.compile(r"^\s*(?:-\s+)?uses:\s*[\w.-]+/[\w./-]+@[0-9a-f]{40} # v\d+(?:\.\d+)*\s*$")
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if re.match(r"^\s*(?:-\s+)?uses:", line) and "uses: ./" not in line:
            assert pinned.match(line), f"{path.name}:{number}: {line.strip()}"


def _jobs() -> list[tuple[str, str, dict, dict]]:
    out = []
    for path in _workflow_files():
        workflow = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name, job in workflow["jobs"].items():
            out.append((path.name, name, job, workflow))
    return out


def test_every_registry_login_stays_in_a_docker_config_of_its_own() -> None:
    """A ``packages: write`` login never lands in the runner account's ``~/.docker``.

    Hosted runners are discarded with the job, so this is defence in depth: on
    a persistent runner that file is shared by every job on the host, and the
    login could be read and reused by other code while the publishing job ran.
    """
    isolate = 'echo "DOCKER_CONFIG=${docker_config}" >> "${GITHUB_ENV}"'
    remove = 'rm -f "${RUNNER_TEMP}/docker-config/config.json"'
    logins = 0
    for workflow, name, job, _ in _jobs():
        steps = job.get("steps") or []
        for index, step in enumerate(steps):
            run = str(step.get("run", ""))
            if "docker/login-action" in str(step.get("uses", "")):
                logins += 1
                earlier = "\n".join(str(s.get("run", "")) for s in steps[:index])
                assert 'docker_config="${RUNNER_TEMP}/docker-config"' in earlier, (workflow, name)
                assert isolate in earlier, (workflow, name)
                assert steps[-1].get("if") == "always()", (workflow, name)
                assert remove in str(steps[-1].get("run", "")), (workflow, name)
            for line in run.splitlines():
                if "docker login" in line:
                    logins += 1
                    # An inline login names its own directory, removed however
                    # the step ends.
                    assert re.search(r'DOCKER_CONFIG="\$\{\w+\}" docker login', line), line
                    assert "trap 'rm -rf" in run, (workflow, name)
    # Six publish jobs, the diagnostic build and the tutorial's restore drill.
    assert logins >= 8


def test_no_checkout_leaves_a_package_token_in_the_workspace() -> None:
    """actions/checkout writes its token into .git/config unless told not to.

    Where the token has a packages scope, that is a registry credential left in
    the workspace for the length of the job; nothing in these jobs fetches
    again after the checkout.
    """
    checkouts = 0
    for workflow, name, job, defaults in _jobs():
        permissions = job.get("permissions", defaults.get("permissions"))
        if isinstance(permissions, dict) and "packages" not in permissions:
            continue
        for step in job.get("steps") or []:
            if "actions/checkout@" in str(step.get("uses", "")):
                checkouts += 1
                assert (step.get("with") or {}).get("persist-credentials") is False, (
                    workflow,
                    name,
                )
    assert checkouts >= 6


def test_every_buildx_use_sets_buildx_up_first() -> None:
    """A job that runs buildx installs it first: not every runner has the plugin.

    On a self-hosted runner without it, ``docker buildx build -f`` fails at
    once with "unknown shorthand flag: 'f'" (Site UI Containers on a ``dev``
    push); ``docker/setup-buildx-action`` installs buildx when it is missing.
    """
    uses_buildx = 0
    for workflow, name, job, _ in _jobs():
        steps = job.get("steps") or []
        for index, step in enumerate(steps):
            run = str(step.get("run", ""))
            if re.search(r"\bdocker buildx\b", run) or "docker/build-push-action@" in str(
                step.get("uses", "")
            ):
                uses_buildx += 1
                assert any(
                    "docker/setup-buildx-action@" in str(earlier.get("uses", ""))
                    for earlier in steps[:index]
                ), (workflow, name, step.get("name"))
    assert uses_buildx >= 10


def test_no_job_caches_a_venv_that_uv_venv_replaces() -> None:
    """`uv venv` replaces .venv, so a restored one was downloaded and thrown away.

    What keeps the sync fast is the uv cache, setup-uv's ``enable-cache``.
    """
    syncing = 0
    for workflow, name, job, _ in _jobs():
        steps = job.get("steps") or []
        for step in steps:
            if "actions/cache@" in str(step.get("uses", "")):
                paths = str((step.get("with") or {}).get("path", "")).splitlines()
                assert not [p for p in paths if p.strip().rstrip("/").endswith(".venv")], (
                    workflow,
                    name,
                )
        if any("uv venv" in str(step.get("run", "")) for step in steps):
            syncing += 1
            (setup,) = [s for s in steps if "astral-sh/setup-uv@" in str(s.get("uses", ""))]
            assert setup["with"].get("enable-cache") is True, (workflow, name)
    assert syncing >= 3


def test_only_trusted_events_reach_the_self_hosted_runner() -> None:
    """Only code from people with write access reaches the self-hosted runners.

    The self-hosted runners were retired after the 2026-11-22 incident. On
    2026-11-29 the owner brought one back for the events only people with
    write access can start (692104e6): a push, a schedule, a dispatch. On
    2026-11-30 the owner added pull requests from the repository's own
    branches, which only people with write access can push. A pull request
    from a fork, or from Dependabot (third-party package code on one of those
    branches), still gets a fresh GitHub-hosted machine. So a
    job names the self-hosted runner only through ``SELF_HOSTED_X64``, and only
    in a workflow whose every trigger is in ``SELF_HOSTED_TRIGGERS``: none of
    ``pull_request_target``, ``workflow_run`` or ``issue_comment``, which run
    for a fork in the repository's own context.
    """
    jobs = _jobs()
    for workflow, name, job, spec in jobs:
        runs_on = str(job.get("runs-on", ""))
        if "self-hosted" in runs_on:
            assert runs_on == SELF_HOSTED_X64, (workflow, name, runs_on)
            untrusted = set(_triggers(spec)) - SELF_HOSTED_TRIGGERS
            assert not untrusted, (workflow, name, sorted(untrusted))
        else:
            assert "ubuntu-" in runs_on, (workflow, name, runs_on)
    assert not (ROOT / ".github" / "actionlint.yaml").exists()
    # CI, the publish jobs, the diagnostic build and the release.
    assert len(jobs) >= 19


def test_gitleaks_installs_into_runner_temp_and_onto_the_path(tmp_path: Path) -> None:
    """The scanner lands in this runner's own temp, never in /usr/local/bin.

    The step runs with recorders in place of the network, the archive and sudo.
    Afterwards the binary is on GITHUB_PATH for the scans that follow, and
    nothing was written into the working tree the next step scans.
    """
    workflow = _workflow("ci.yml")
    (step,) = [
        step
        for step in workflow["jobs"]["security"]["steps"]
        if step.get("name") == "Install gitleaks"
    ]
    workspace = tmp_path / "workspace"
    runner_temp = tmp_path / "runner-temp"
    github_path = tmp_path / "github-path"
    calls = tmp_path / "calls"
    workspace.mkdir()
    runner_temp.mkdir()
    # Functions, not executables on PATH: shell startup cannot reorder them
    # behind the host's real curl, tar or sudo.
    recorders = r"""
uname() { echo x86_64; }
curl() {
  printf '%s\n' "curl $*" >> "${CALLS}"
  url="${*: -1}"
  printf '0000  %s\n' "gitleaks_${GITLEAKS_VERSION}_linux_x64.tar.gz" > "${url##*/}"
}
sha256sum() { printf '%s\n' "sha256sum $*" >> "${CALLS}"; }
tar() { printf '%s\n' "tar $*" >> "${CALLS}"; printf '#!/bin/sh\necho 0.0.0\n' > gitleaks; }
sudo() { printf '%s\n' "sudo $*" >> "${CALLS}"; return 1; }
"""
    env = {key: value for key, value in os.environ.items() if key != "BASH_ENV"}
    env.update(
        CALLS=str(calls),
        GITHUB_PATH=str(github_path),
        GITLEAKS_VERSION=str(workflow["env"]["GITLEAKS_VERSION"]),
        RUNNER_TEMP=str(runner_temp),
    )
    subprocess.run(["bash", "-c", recorders + step["run"]], cwd=workspace, env=env, check=True)

    assert github_path.read_text().splitlines() == [str(runner_temp / "bin")]
    installed = runner_temp / "bin" / "gitleaks"
    assert installed.is_file()
    assert os.access(installed, os.X_OK)
    assert list(workspace.iterdir()) == []
    recorded = calls.read_text().splitlines()
    assert [line for line in recorded if line.startswith("tar ")]
    assert not [line for line in recorded if line.startswith("sudo")]
