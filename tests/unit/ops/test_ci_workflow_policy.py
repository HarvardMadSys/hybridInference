"""Regression tests for CI filtering and CD trigger safety."""

import functools
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[3]
WORKFLOWS = ROOT / ".github" / "workflows"
TUTORIAL_BAKE = "./.github/actions/tutorial-bake"

#: The one ``runs-on`` that may name a self-hosted runner, ci.yml's verbatim: a
#: ``pull_request`` from a fork or from Dependabot runs on a fresh GitHub-hosted
#: machine, any other event (a pull request from one of this repository's own
#: branches included) on the self-hosted ``chameleon`` runners (X64 ones,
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
    "publish-gateway-arm64",
    "publish-gateway-amd64",
    "publish-gateway",
    "publish-console-arm64",
    "publish-console-amd64",
    "publish-console",
)


@functools.cache
def _workflow(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def _triggers(workflow: dict) -> dict:
    # PyYAML 1.1 parses the unquoted ``on`` key as boolean True.
    return workflow.get("on") or workflow[True]


def test_manual_candidate_cannot_be_mistaken_for_lock_input() -> None:
    steps = _workflow("build-candidates.yml")["jobs"]["build"]["steps"]
    tags = next(
        step["with"]["tags"] for step in steps if step.get("name") == "Build and push gateway"
    )
    summary = next(step["run"] for step in steps if step.get("name") == "Candidate summary")

    names = next(step["run"] for step in steps if step.get("id") == "names")
    assert "gateway=ghcr.io/${owner}/hybridinference-gateway" in names
    assert "steps.names.outputs.gateway" in tags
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


@pytest.mark.parametrize("image", ["gateway", "console"])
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
    assert "for ref in gateway:sha backend:sha backend:dev" in drill
    assert "hybridinference-${ref}-${sha}" in drill


@pytest.mark.parametrize("image", ["gateway", "console"])
def test_published_images_are_tagged_by_commit_not_branch(image: str) -> None:
    """Release images carry sha-<sha>.

    The dev-<sha> name belonged to per-dev-push candidates and survives only
    on images published before releases became the sole trigger.
    """
    jobs = _workflow("ci.yml")["jobs"]
    stitch = next(step for step in jobs[f"publish-{image}"]["steps"] if step.get("id") == "stitch")

    for arch in ("arm64", "amd64"):
        steps = jobs[f"publish-{image}-{arch}"]["steps"]
        build = next(step["with"] for step in steps if step.get("id") == "push")
        assert f"name=ghcr.io/harvardmadsys/hybridinference-{image}," in build["outputs"]
    assert ':sha-${GITHUB_SHA}"' in stitch["run"]
    assert ':sha-${short}"' in stitch["run"]
    assert "dev-" not in stitch["run"]


@pytest.mark.parametrize("image", ["gateway", "console"])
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


@pytest.mark.parametrize("image", ["gateway", "console"])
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


@pytest.mark.parametrize("image", ["gateway", "console"])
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


@pytest.mark.parametrize("image", ["gateway", "console"])
def test_the_stitch_signs_the_provenance_of_the_index_it_tags(image: str) -> None:
    """A revision label is whatever its builder wrote; a signature says who built it.

    ``actions/attest-build-provenance`` binds the index digest to this
    workflow, the ref and the commit, which a consumer checks with
    ``gh attestation verify --signer-workflow
    HarvardMadSys/hybridInference/.github/workflows/ci.yml --source-ref
    refs/heads/main``. Only the two stitches may sign.
    """
    workflow = _workflow("ci.yml")
    job = workflow["jobs"][f"publish-{image}"]
    steps = job["steps"]
    signatures = [
        step for step in steps if "actions/attest-build-provenance@" in str(step.get("uses"))
    ]
    stitch = next(step for step in steps if step.get("id") == "stitch")

    (signature,) = signatures
    assert signature["with"] == {
        "subject-name": f"ghcr.io/harvardmadsys/hybridinference-{image}",
        "subject-digest": "${{ steps.stitch.outputs.digest }}",
    }
    assert steps.index(signature) > steps.index(stitch)
    assert job["permissions"]["id-token"] == "write"
    assert job["permissions"]["attestations"] == "write"
    signers = sorted(
        name
        for name, other in workflow["jobs"].items()
        if {"id-token", "attestations"} & set(other.get("permissions") or {})
    )
    assert signers == ["publish-console", "publish-gateway"]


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
    assert builds == 4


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
    for image in ("gateway", "console"):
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
    """Both Compose stacks name a project per run and leave nothing of it behind.

    A volume the project declares but no service mounts survives
    `down --volumes`, so CI stranded one per run until the disk filled. The
    teardown removes whatever still carries the run's project label and fails
    the job.
    """
    workflow = _workflow("ci.yml")

    for job, teardown_name in (
        ("docker-build", "Stop runnable router example"),
        ("tutorial-e2e", "Reset tutorial E2E"),
    ):
        by_name = {step.get("name"): step for step in workflow["jobs"][job]["steps"]}

        teardown = by_name[teardown_name]
        assert str(teardown["if"]).startswith("always()")
        assert "label=com.docker.compose.project=${COMPOSE_PROJECT_NAME}" in teardown["run"]
        assert "xargs -r docker volume rm" in teardown["run"]
        assert "left volumes behind" in teardown["run"]
        assert "exit 1" in teardown["run"]


def test_the_test_database_leaves_no_volume_on_a_self_hosted_runner() -> None:
    """The runner removes service containers without `-v`.

    The image declares its data directory a volume, so each dev push
    stranded anonymous volumes on the self-hosted runner. Mounting
    tmpfs at that path means Docker never creates one.
    """
    service = _workflow("ci.yml")["jobs"]["test"]["services"]["postgres"]

    assert "--tmpfs /var/lib/postgresql/data:" in service["options"]


def test_a_superseded_run_stops_its_jobs() -> None:
    """``always()`` on a job outlives cancellation, and the newer run waits for it.

    CI Gate alone keeps it: a cancelled run must not read as a passed gate.
    """
    jobs = _workflow("ci.yml")["jobs"]
    assert [name for name, job in jobs.items() if "always()" in str(job.get("if", ""))] == [
        "ci-gate"
    ]


def test_only_the_database_shard_has_a_database_and_every_shard_requires_it() -> None:
    """The unit shards start no PostgreSQL, and a test there that wants one fails, not skips."""
    job = _workflow("ci.yml")["jobs"]["test"]
    assert job["strategy"]["matrix"]["shard"] == [1, 2, 3, 4, "db-1", "db-2"]
    postgres = job["services"]["postgres"]
    # The database tests run on the PostgreSQL release the Compose stack ships.
    compose = yaml.safe_load((ROOT / "deploy/docker/docker-compose.yml").read_text())
    shipped = compose["services"]["postgres"]["image"]
    assert postgres["image"] == f"${{{{ startsWith(matrix.shard, 'db-') && '{shipped}' || '' }}}}"
    helper = (ROOT / "ops/dev/test-db-local.sh").read_text()
    assert f'IMAGE="${{TEST_DB_LOCAL_IMAGE:-{shipped}}}"' in helper
    assert f'"{shipped}"' in (ROOT / "benchmark/common/database.py").read_text()
    # Reachable from the runner alone, and only with the password.
    assert postgres["ports"] == ["127.0.0.1::5432/tcp"]
    assert "POSTGRES_HOST_AUTH_METHOD" not in postgres["env"]

    prepare_db = next(
        step for step in job["steps"] if step.get("name") == "Prepare PostgreSQL test databases"
    )
    assert prepare_db["if"] == "startsWith(matrix.shard, 'db-')"
    for setting in (
        "ALTER SYSTEM SET fsync = off",
        "ALTER SYSTEM SET synchronous_commit = off",
        "ALTER SYSTEM SET full_page_writes = off",
        "ALTER SYSTEM SET checkpoint_timeout = '30min'",
        "ALTER SYSTEM SET max_wal_size = '2GB'",
        "ALTER SYSTEM SET autovacuum = off",
        "SELECT pg_reload_conf()",
    ):
        assert setting in prepare_db["run"]

    runs = {step["if"]: step for step in job["steps"] if "uv run pytest" in step.get("run", "")}
    assert len(runs) == 2
    database = runs[
        "startsWith(matrix.shard, 'db-') && steps.pytest-shard.outputs.has_tests == 'true'"
    ]
    units = runs[
        "${{ !startsWith(matrix.shard, 'db-') && steps.pytest-shard.outputs.has_tests == 'true' }}"
    ]
    # Between them the two selections leave out only the external tier.
    assert '-m "not external and dbtest"' in database["run"]
    assert '-m "not external and not dbtest"' in units["run"]
    for step in (database, units):
        assert step["env"]["TEST_DB_REQUIRED"] == "1"
        # CI Observability and the shard balance read these from both tiers.
        assert "-p ops.ci.pytest_file_durations" in step["run"]
        assert "PYTEST_FILE_DURATIONS_OUTPUT" in step["env"]
    assert units["env"]["TEST_DB_PORT"] == "1"


def test_tutorial_bakes_both_local_images_with_separate_caches() -> None:
    """The default solve loads both run-scoped images; only tutorial scopes are written."""
    job = _workflow("ci.yml")["jobs"]["tutorial-e2e"]
    assert job["runs-on"] == "ubuntu-24.04-arm"
    assert job["permissions"] == {"contents": "read", "packages": "read"}
    assert (
        job["env"]["COMPOSE_PROJECT_NAME"]
        == "hi-tutorial-${{ github.run_id }}-${{ github.run_attempt }}"
    )

    build = next(step for step in job["steps"] if step.get("id") == "tutorial-build")
    assert build["uses"] == TUTORIAL_BAKE
    action = yaml.safe_load((ROOT / TUTORIAL_BAKE / "action.yml").read_text())
    assert action["runs"] == {"using": "node24", "main": "index.cjs"}
    assert action["inputs"]["mode"]["default"] == "parallel"
    bake = json.loads((ROOT / "ops/ci/tutorial-bake.json").read_text(encoding="utf-8"))
    assert bake["variable"] == {"COMPOSE_PROJECT_NAME": {"default": None}}
    assert bake["group"]["default"]["targets"] == ["backend", "frontend"]
    for image in ("backend", "frontend"):
        target: dict = {
            "context": ".",
            "dockerfile": f"deploy/docker/Dockerfile.{image}",
            "tags": [f"${{COMPOSE_PROJECT_NAME}}-{image}"],
            "cache-from": [f"type=gha,scope={image}", f"type=gha,scope=tutorial-e2e-{image}"],
            "cache-to": [f"type=gha,mode=min,scope=tutorial-e2e-{image}"],
        }
        if image == "frontend":
            target["args"] = {
                "NEXT_PUBLIC_API_BASE": "",
                "BACKEND_INTERNAL_URL": "http://backend:8080",
            }
        assert bake["target"][image] == target


def _run_tutorial_bake(tmp_path: Path, **env: str) -> subprocess.CompletedProcess[str]:
    node = shutil.which("node")
    if not node:
        pytest.skip("requires Node for the local action")
    return subprocess.run(
        [node, str(ROOT / TUTORIAL_BAKE / "index.cjs")],
        env={"PATH": str(tmp_path), **env},  # Never fall back to the host's Docker.
        cwd=ROOT,
        text=True,
        capture_output=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("mode", "first_status", "frontend_status", "exit_code", "calls"),
    [
        ("parallel", "0", "0", 0, [[]]),
        ("parallel", "17", "0", 17, [[]]),
        ("parallel", "TERM", "0", 1, [[]]),
        ("serial", "0", "0", 0, [["backend"], ["frontend"]]),
        ("serial", "17", "0", 17, [["backend"]]),
        ("serial", "TERM", "0", 1, [["backend"]]),
        ("serial", "0", "23", 23, [["backend"], ["frontend"]]),
        ("serial", "0", "TERM", 1, [["backend"], ["frontend"]]),
        ("--push", "0", "0", 1, []),
    ],
)
def test_tutorial_bake_runs_exact_commands_and_stops_on_failure(
    tmp_path: Path,
    mode: str,
    first_status: str,
    frontend_status: str,
    exit_code: int,
    calls: list[list[str]],
) -> None:
    """Each call records its argv. No target means Bake's parallel default group."""
    docker = tmp_path / "docker"
    docker.write_text(
        r"""#!/bin/sh
printf '%s\n' docker "$@"
status=$FIRST_STATUS
if [ "$6" = frontend ]; then status=$FRONTEND_STATUS; fi
if [ "$status" = TERM ]; then kill -TERM $$; fi
exit "$status"
"""
    )
    docker.chmod(0o755)
    result = _run_tutorial_bake(
        tmp_path, INPUT_MODE=mode, FIRST_STATUS=first_status, FRONTEND_STATUS=frontend_status
    )
    command = ["docker", "buildx", "bake", "-f", "ops/ci/tutorial-bake.json", "--load"]
    assert result.stdout.splitlines() == [arg for targets in calls for arg in command + targets]
    assert result.returncode == exit_code, result.stderr


def test_tutorial_bake_fails_if_docker_cannot_start(tmp_path: Path) -> None:
    result = _run_tutorial_bake(tmp_path, INPUT_MODE="serial")
    assert result.returncode != 0
    assert "ENOENT" in result.stderr


def test_tutorial_retries_the_pair_once_on_failure_before_compose() -> None:
    """Only the first failure is tolerated. Cancellation and a failed retry stop the run."""
    job = _workflow("ci.yml")["jobs"]["tutorial-e2e"]
    assert job["if"].startswith("!cancelled() &&")
    steps = job["steps"]
    setup, fresh = [s for s in steps if "docker/setup-buildx-action@" in s.get("uses", "")]
    build, retry = [s for s in steps if s.get("uses") == TUTORIAL_BAKE]
    check = next(s for s in steps if s.get("name") == "Require both loaded tutorial images")
    start = next(s for s in steps if s.get("id") == "tutorial-up")
    order = [steps.index(s) for s in (setup, build, fresh, retry, check, start)]
    assert order == sorted(order)
    assert any("BUILDX_CONFIG=${RUNNER_TEMP}/buildx" in s.get("run", "") for s in steps[: order[0]])
    assert setup["uses"] == fresh["uses"]
    assert "with" not in setup and "with" not in fresh  # Each gets a new default builder.
    assert build["continue-on-error"] is True
    # Neither guard admits a cancelled outcome or overrides GitHub's implicit success().
    assert fresh["if"] == retry["if"] == f"steps.{build['id']}.outcome == 'failure'"
    assert "with" not in build
    assert retry["with"] == {"mode": "serial"}
    for step in (setup, build, check, start):
        assert "if" not in step  # GitHub's implicit success() gate.
    for step in (setup, fresh, retry, check, start):
        assert not step.get("continue-on-error")


@pytest.mark.parametrize("missing", ["", "backend", "frontend"])
def test_tutorial_rejects_a_partial_load_before_compose(missing: str) -> None:
    """Compose would silently build a missing tag, invalidating the later ID comparisons."""
    steps = _workflow("ci.yml")["jobs"]["tutorial-e2e"]["steps"]
    check = next(s for s in steps if s.get("name") == "Require both loaded tutorial images")
    recorder = r"""
docker() {
  [[ "$1 $2" == "image inspect" ]] || return 2
  shift 2
  for tag; do
    if [[ "$tag" == "hi-tutorial-42-2-${MISSING}" ]]; then return 1; fi
  done
}
"""
    result = subprocess.run(
        ["bash", "-ec", recorder + check["run"]],
        env={"COMPOSE_PROJECT_NAME": "hi-tutorial-42-2", "MISSING": missing},
        check=False,
    )
    assert result.returncode == (1 if missing else 0)


def test_tutorial_e2e_is_isolated_cleans_up_and_reaches_the_gate() -> None:
    """The run names its own containers and ports, and its teardown leaves nothing behind.

    The commands themselves are not repeated here: the job runs them.
    """
    workflow = _workflow("ci.yml")
    changes = workflow["jobs"]["changes"]
    job = workflow["jobs"]["tutorial-e2e"]
    steps = job["steps"]
    by_name = {step.get("name"): step for step in steps}

    assert changes["outputs"]["tutorial_e2e"] == "${{ steps.validate.outputs.tutorial_e2e }}"
    assert "needs.changes.outputs.tutorial_e2e == 'true'" in job["if"]
    assert "github.event_name != 'pull_request'" not in job["if"]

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

    # Read anonymously, /routing must not name the upstream.
    stage3 = by_name["Route Stage 3 through a host-side local provider"]["run"]
    assert 'if grep -qF "host.docker.internal" <<< "${routing}"; then' in stage3

    assert by_name["Reset tutorial E2E"]["if"] == "always()"
    reset = by_name["Reset tutorial E2E"]["run"]
    assert reset.index('rm -f "${EXAMPLE_RESET_STATE_FILE}"') < reset.index(
        "make demo-reset DISTRIBUTION=example"
    )
    assert "make demo-reset DISTRIBUTION=example || true" not in reset
    assert "tutorial cleanup left ${leaked} behind" in reset
    assert "git status --porcelain --untracked-files=all" in reset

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
    workflow = _workflow(path.name)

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
        workflow = _workflow(path.name)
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


def test_publish_jobs_do_not_recreate_the_retired_backend_package() -> None:
    """The restore drill can still read historical images under the old name."""
    for workflow, name, job, defaults in _jobs():
        if (workflow, name) == ("retire-backend.yml", "retire"):
            continue
        permissions = job.get("permissions", defaults.get("permissions"))
        if isinstance(permissions, dict) and permissions.get("packages") == "write":
            assert "hybridinference-backend" not in str(job), (workflow, name)


def test_retirement_is_manual_on_dev_with_no_checkout() -> None:
    workflow = _workflow("retire-backend.yml")
    triggers = _triggers(workflow)
    assert set(triggers) == {"workflow_dispatch"}
    assert triggers["workflow_dispatch"]["inputs"]["confirm"]["required"] is True
    assert workflow["permissions"] == {"packages": "write"}
    (job,) = workflow["jobs"].values()
    assert job["if"] == (
        "github.repository == 'HarvardMadSys/hybridInference' && "
        "github.ref == 'refs/heads/dev' && github.run_attempt == 1"
    )
    assert job["runs-on"] == "ubuntu-latest"
    assert "permissions" not in job
    (step,) = job["steps"]
    assert step["shell"] == "python"
    assert step["env"] == {"GH_TOKEN": "${{ github.token }}", "CONFIRM": "${{ inputs.confirm }}"}
    assert "${{" not in step["run"]


@pytest.mark.parametrize(
    "case",
    ["success", "wrong-confirmation", "new-package", "missing-gateway", "denied", "still-present"],
)
def test_retirement_only_deletes_the_original_alias(
    monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    """Exercise the exact dispatch script against a fake GitHub Packages API."""
    step = _workflow("retire-backend.yml")["jobs"]["retire"]["steps"][0]
    prefix = "/orgs/HarvardMadSys/packages/container/hybridinference-"
    legacy, gateway, console = (prefix + name for name in ("backend", "gateway", "console"))
    digest = "sha256:495a031c5c85eb19896f9a0dc9a5285d91ec8f560bd4bf94e5e8eb253a5de181"
    monkeypatch.setenv(
        "CONFIRM", "other" if case == "wrong-confirmation" else "hybridinference-backend"
    )
    monkeypatch.setenv("GH_TOKEN", "test-only")
    api = Mock()
    monkeypatch.setattr(http.client, "HTTPSConnection", api)
    calls = []

    def respond(method: str, path: str, **kwargs) -> None:
        calls.append((method, path))
        status, body = {
            ("GET", legacy + "/versions/1849264523"): (
                404 if case == "new-package" else 200,
                {"name": digest},
            ),
            ("GET", gateway + "/versions?per_page=100&page=1"): (200, [{"name": "other"}] * 100),
            ("GET", gateway + "/versions?per_page=100&page=2"): (
                200,
                [] if case == "missing-gateway" else [{"name": digest}],
            ),
            ("GET", gateway): (200, {"id": 11}),
            ("GET", console): (200, {"id": 12}),
            ("DELETE", legacy): (403 if case == "denied" else 204, None),
            ("GET", legacy): (200 if case == "still-present" else 404, None),
        }[method, path]
        response = api.return_value.getresponse.return_value
        response.status = status
        response.read.return_value = json.dumps(body).encode()

    api.return_value.request.side_effect = respond
    if case == "success":
        exec(step["run"], {})
        assert calls[-4:] == [
            ("DELETE", legacy),
            ("GET", legacy),
            ("GET", gateway),
            ("GET", console),
        ]
    else:
        with pytest.raises(SystemExit):
            exec(step["run"], {})
    deletes = [path for method, path in calls if method == "DELETE"]
    assert deletes == ([legacy] if case in {"success", "denied", "still-present"} else [])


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
            uses = str(step.get("uses", ""))
            if (
                re.search(r"\bdocker buildx\b", run)
                or "docker/build-push-action@" in uses
                or uses == TUTORIAL_BAKE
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
