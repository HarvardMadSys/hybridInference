"""Operational actions keep migrations, acceptance and recovery boundaries explicit."""

from __future__ import annotations

import argparse
import http.client
import json
import subprocess
import sys
from unittest.mock import Mock

import pytest

from ops.admin import gateway_ops as ops


def arguments(tmp_path, **overrides):
    values = {
        "compose": ["docker", "compose", "-f", "base.yml"],
        "backend_image": "registry/backend@sha256:" + "a" * 64,
        "frontend_image": "registry/frontend@sha256:" + "b" * 64,
        "base_url": "http://localhost:3001",
        "model": "one",
        "timeout": 0,
        "state": tmp_path / "release",
        "backup": tmp_path / "backup.dump",
    }
    values.update(overrides)
    return argparse.Namespace(**values)


OLD = {"backend": "sha256:" + "c" * 64, "frontend": "sha256:" + "d" * 64}

#: The real check, kept before the fixture below replaces it.
_refuse_unstartable = ops._refuse_unstartable


@pytest.fixture(autouse=True)
def images_that_start(monkeypatch):
    """Every backend image here would start on the database, unless a test says otherwise."""
    monkeypatch.setattr(ops, "_refuse_unstartable", lambda compose, target, reader: None)


def _switches(calls):
    return [(i, kw) for i, (argv, kw) in enumerate(calls) if "--no-build" in argv]


def test_an_accepted_deploy_is_pinned_and_recorded_only_after_acceptance(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    accepted = {"backend": "sha256:" + "e" * 64, "frontend": "sha256:" + "f" * 64}
    monkeypatch.setattr(ops, "_running_images", Mock(side_effect=[OLD, accepted]))
    monkeypatch.setattr(ops, "command", Mock())
    seen = []
    monkeypatch.setattr(
        ops, "_wait", lambda _: seen.append(sorted(p.name for p in tmp_path.rglob("*")))
    )
    ops.deploy(args)
    assert seen == [[]], "nothing may be recorded before acceptance"
    new = {"backend": args.backend_image, "frontend": args.frontend_image}
    assert json.loads((args.state / "previous.json").read_text()) == OLD
    assert json.loads((args.state / "current.json").read_text()) == new
    pin = args.state / "images.env"
    assert pin.read_text() == (
        f"BACKEND_IMAGE={args.backend_image}\nFRONTEND_IMAGE={args.frontend_image}\n"
    )
    assert pin.stat().st_mode & 0o777 == 0o600


def test_deploying_the_running_release_again_keeps_the_rollback_target(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    new = {"backend": "sha256:" + "e" * 64, "frontend": "sha256:" + "f" * 64}
    running = OLD

    def run(argv, **kwargs):
        nonlocal running
        if "--no-build" in argv:
            running = new

    monkeypatch.setattr(ops, "command", run)
    monkeypatch.setattr(ops, "_running_images", lambda _: running)
    monkeypatch.setattr(ops, "_wait", Mock())
    ops.deploy(args)
    ops.deploy(args)
    assert json.loads((args.state / "previous.json").read_text()) == OLD

    # An attempt that died between switching and accepting left the accepted
    # release in current.json: a retry must return to that one.
    accepted = {name: f"example/{name}@sha256:" + "9" * 64 for name in new}
    ops._write_json(args.state / "current.json", accepted)
    ops.deploy(args)
    assert json.loads((args.state / "previous.json").read_text()) == accepted


@pytest.mark.parametrize("recovery", ["forward", "partial", "back", "back-to-image-ids"])
def test_deploy_after_an_interrupted_switch_never_records_the_unaccepted_images(
    tmp_path, monkeypatch, recovery
):
    args = arguments(tmp_path)
    # A -> B passed acceptance. An interrupted deploy left C (or only its
    # backend) running. Docker reports image IDs, not the requested digests.
    accepted = {name: f"registry/{name}@sha256:" + "9" * 64 for name in OLD}
    interrupted = {"backend": "sha256:" + "1" * 64, "frontend": "sha256:" + "2" * 64}
    after = {"backend": "sha256:" + "3" * 64, "frontend": "sha256:" + "4" * 64}
    if recovery == "partial":
        interrupted["frontend"] = CURRENT["frontend"]
        after["backend"] = interrupted["backend"]
    elif recovery == "back":
        args.backend_image, args.frontend_image = accepted["backend"], accepted["frontend"]
        after = CURRENT
    elif recovery == "back-to-image-ids":
        # A rollback may have recorded B as local image IDs.
        accepted = after = CURRENT
    ops._write_json(args.state / "previous.json", OLD)
    ops._write_json(args.state / "current.json", accepted)
    ops._pin(args.state, accepted)
    monkeypatch.setattr(ops, "_running_images", Mock(side_effect=[interrupted, after]))
    monkeypatch.setattr(ops, "command", Mock())
    monkeypatch.setattr(ops, "_wait", Mock())

    ops.deploy(args)

    expected = OLD if recovery.startswith("back") else accepted
    assert json.loads((args.state / "previous.json").read_text()) == expected
    assert json.loads((args.state / "current.json").read_text()) == {
        "backend": args.backend_image,
        "frontend": args.frontend_image,
    }


def test_a_failed_retry_restores_the_accepted_pair_not_the_partial_switch(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    ops._write_json(args.state / "previous.json", OLD)
    ops._write_json(args.state / "current.json", CURRENT)
    ops._pin(args.state, CURRENT)
    partial = {**CURRENT, "backend": "sha256:" + "7" * 64}
    monkeypatch.setattr(ops, "_running_images", lambda _: partial)
    monkeypatch.setattr(ops, "command", Mock())
    switch = Mock()
    monkeypatch.setattr(ops, "_switch", switch)
    monkeypatch.setattr(ops, "_wait", Mock(side_effect=[ValueError("not ready"), None]))

    with pytest.raises(ValueError, match="not ready"):
        ops.deploy(args)

    assert switch.call_args.args == (args.compose, CURRENT)
    assert json.loads((args.state / "current.json").read_text()) == CURRENT
    assert json.loads((args.state / "previous.json").read_text()) == OLD


def test_invalid_accepted_record_stops_before_migration(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    ops._pin(args.state, CURRENT)
    ops._write_json(args.state / "current.json", {"backend": "latest"})
    monkeypatch.setattr(ops, "_running_images", lambda _: OLD)
    run = Mock()
    monkeypatch.setattr(ops, "command", run)
    monkeypatch.setattr(ops, "_wait", Mock())

    with pytest.raises(ValueError, match="Recorded current artifacts are invalid"):
        ops.deploy(args)

    run.assert_not_called()


@pytest.mark.parametrize("fails", [False, True], ids=["accepted", "restore"])
def test_deploy_after_returning_to_source_uses_the_running_build(tmp_path, monkeypatch, fails):
    args = arguments(tmp_path)
    # Removing images.env opts back into source builds without clearing current.json.
    ops._write_json(args.state / "current.json", OLD)
    new = dict.fromkeys(CURRENT, "sha256:" + "7" * 64)
    monkeypatch.setattr(ops, "_running_images", Mock(side_effect=[CURRENT, new]))
    monkeypatch.setattr(ops, "command", Mock())
    switch = Mock()
    monkeypatch.setattr(ops, "_switch", switch)
    if fails:
        monkeypatch.setattr(ops, "_wait", Mock(side_effect=[ValueError("not ready"), None]))
        with pytest.raises(ValueError, match="not ready"):
            ops.deploy(args)
        assert switch.call_args.args == (args.compose, CURRENT)
    else:
        monkeypatch.setattr(ops, "_wait", Mock())
        ops.deploy(args)
        assert json.loads((args.state / "previous.json").read_text()) == CURRENT


@pytest.mark.parametrize(
    "failure",
    [
        http.client.IncompleteRead(b"partial", 10),
        KeyboardInterrupt(),
        subprocess.CalledProcessError(1, ["docker", "compose", "up"]),
    ],
    ids=["short-read", "ctrl-c", "compose"],
)
def test_any_failure_after_the_switch_restores_the_previous_images(tmp_path, monkeypatch, failure):
    """Not only the errors a probe usually raises: a short read or Ctrl-C too."""
    args = arguments(tmp_path)
    monkeypatch.setattr(ops, "_running_images", lambda _: OLD)
    calls = []
    first = True

    def run(argv, **kwargs):
        nonlocal first
        calls.append((argv, kwargs))
        if "--no-build" in argv and first:
            first = False
            raise failure

    monkeypatch.setattr(ops, "command", run)
    monkeypatch.setattr(ops, "_wait", Mock())
    with pytest.raises(ValueError) as raised:
        ops.deploy(args)
    assert [kw["env"]["BACKEND_IMAGE"] for _, kw in _switches(calls)] == [
        args.backend_image,
        OLD["backend"],
    ]
    assert ops.describe(failure) in str(raised.value)
    assert not args.state.exists()


def test_a_failed_restore_reports_both_failures(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    monkeypatch.setattr(ops, "_running_images", lambda _: OLD)
    monkeypatch.setattr(ops, "command", Mock())
    monkeypatch.setattr(
        ops, "_wait", Mock(side_effect=[ValueError("new is down"), ValueError("old is down")])
    )
    with pytest.raises(ValueError) as raised:
        ops.deploy(args)
    assert "new is down" in str(raised.value)
    assert "Restoring the previous images failed too: old is down" in str(raised.value)


def test_acceptance_timeout_names_the_last_underlying_failure(tmp_path, monkeypatch):
    """ "Timed out" alone sends the operator to the logs for what one line can say."""
    args = arguments(tmp_path, timeout=0)
    monkeypatch.setattr(ops, "smoke", Mock(side_effect=http.client.IncompleteRead(b"partial", 10)))
    with pytest.raises(ValueError, match=r"within 0s; last check: IncompleteRead"):
        ops._wait(args)


def test_rollback_pins_what_it_started_and_records_it_once_accepted(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    ops._write_json(args.state / "previous.json", OLD)
    monkeypatch.setattr(ops, "command", Mock())
    monkeypatch.setattr(ops, "_wait", Mock(side_effect=ValueError("still starting")))
    with pytest.raises(ValueError, match="still starting"):
        ops.rollback(args)
    # Running and pinned, so a later `make up` keeps the release rolled back to,
    # but not recorded as accepted.
    assert f"BACKEND_IMAGE={OLD['backend']}" in (args.state / "images.env").read_text()
    assert not (args.state / "current.json").exists()

    monkeypatch.setattr(ops, "_wait", Mock())
    ops.rollback(args)
    assert json.loads((args.state / "current.json").read_text()) == OLD


def test_rollback_without_a_recorded_release_says_so(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr(ops, "command", run)
    with pytest.raises(ValueError, match="No release to return to is recorded"):
        ops.rollback(arguments(tmp_path))
    run.assert_not_called()


#: The images running when a rollback starts: the release that ran the migrations.
CURRENT = {"backend": "sha256:" + "e" * 64, "frontend": "sha256:" + "f" * 64}
FLOOR = "0018_projects_owned_by_accounts"
LABEL_FORMAT = '{{ index .Config.Labels "org.hybridinference.schema.migrations" }}'


#: What ``python -m migrations status`` prints in an image the database no longer supports.
TOO_NEW = (
    "newer, no longer compatible: The database is at revision 0030_legacy_orgs_unused, "
    "newer than this code's 0017_revoke_scoped_keys, and no longer supports code older "
    f"than {FLOOR}: run a newer image."
)


class FakeStack:
    """``command`` for deploy and rollback: answers the image label and the migration status.

    The image to start, ``OLD["backend"]``, carries the label when *labelled*;
    *present* False means Docker does not have it. ``python -m migrations
    status`` in it exits *own_status*. In any other image, the one that reads
    the floor, it reports *floor* (None: unset) and exits *status*; *readable*
    False prints no floor at all, as when the database cannot be reached.
    """

    def __init__(
        self, *, labelled, floor=FLOOR, status=0, readable=True, own_status=0, present=True
    ):
        self.labelled, self.floor, self.status, self.readable = labelled, floor, status, readable
        self.own_status, self.present = own_status, present
        self.calls = []

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if argv[:3] == ["docker", "image", "inspect"]:
            if not self.present:
                raise subprocess.CalledProcessError(1, argv)
            return argparse.Namespace(stdout="alembic\n" if self.labelled else "\n")
        if argv[-4:] == ["python", "-m", "migrations", "status"]:
            own = kwargs["env"]["BACKEND_IMAGE"] == OLD["backend"]
            status = self.own_status if own else self.status
            output = "Traceback (most recent call last):\n"
            if own:
                output = f"compatibility floor: {FLOOR}\n{TOO_NEW if status else 'current'}\n"
            elif self.readable:
                output = (
                    "database revision: 0030_legacy_orgs_unused\n"
                    f"compatibility floor: {self.floor or '(none)'}\n"
                    "this code's head: 0030_legacy_orgs_unused\n"
                    "current: The database is at this code's revision 0030_legacy_orgs_unused.\n"
                )
            if status:
                raise subprocess.CalledProcessError(status, argv, output=output)
            return argparse.Namespace(stdout=output)
        return argparse.Namespace(stdout="")

    def status_runs(self, image=None):
        """The ``migrations status`` runs, in *image* when given."""
        return [
            (argv, kw)
            for argv, kw in self.calls
            if argv[-1:] == ["status"] and image in (None, kw["env"]["BACKEND_IMAGE"])
        ]

    def floor_reads(self):
        """The status runs that read the floor: in an image other than the one to start."""
        return [
            (a, kw) for a, kw in self.status_runs() if kw["env"]["BACKEND_IMAGE"] != OLD["backend"]
        ]


def _rollback_stack(tmp_path, monkeypatch, stack, running=CURRENT):
    args = arguments(tmp_path)
    ops._write_json(args.state / "previous.json", OLD)
    monkeypatch.setattr(ops, "_refuse_unstartable", _refuse_unstartable)
    monkeypatch.setattr(ops, "_running_images", lambda _: dict(running))
    monkeypatch.setattr(ops, "command", stack)
    monkeypatch.setattr(ops, "_wait", Mock())
    return args


@pytest.mark.parametrize("status", [0, 1], ids=["current", "status-exits-1"])
def test_rollback_refuses_an_image_without_migrations_once_the_floor_is_set(
    tmp_path, monkeypatch, status
):
    """Such an image ignores the floor and creates its own tables at start."""
    stack = FakeStack(labelled=False, status=status)
    args = _rollback_stack(tmp_path, monkeypatch, stack)

    with pytest.raises(ValueError) as refused:
        ops.rollback(args)

    message = str(refused.value)
    assert f"refusing to start backend image {OLD['backend']}" in message
    assert "org.hybridinference.schema.migrations=alembic" in message
    assert f"no code older than {FLOOR}" in message
    assert not _switches(stack.calls)
    assert not (args.state / "images.env").exists()
    assert not (args.state / "current.json").exists()
    # The label of the image to start, and the floor through the image that ran the migrations.
    assert stack.calls[0][0] == [
        "docker",
        "image",
        "inspect",
        "--format",
        LABEL_FORMAT,
        OLD["backend"],
    ]
    ((argv, kwargs),) = stack.floor_reads()
    assert argv == [
        *args.compose,
        "-f",
        "deploy/docker/docker-compose.artifacts.yml",
        "run",
        "--rm",
        "--no-deps",
        "-T",
        "backend",
        "python",
        "-m",
        "migrations",
        "status",
    ]
    assert kwargs["env"]["BACKEND_IMAGE"] == CURRENT["backend"]
    assert kwargs["stdin"] is subprocess.DEVNULL


@pytest.mark.parametrize(
    ("labelled", "floor"),
    [(False, None), (True, FLOOR)],
    ids=["no-label-no-floor", "label"],
)
def test_rollback_goes_ahead_without_a_floor_or_with_the_label(
    tmp_path, monkeypatch, labelled, floor
):
    stack = FakeStack(labelled=labelled, floor=floor)
    args = _rollback_stack(tmp_path, monkeypatch, stack)

    ops.rollback(args)

    assert [kw["env"]["BACKEND_IMAGE"] for _, kw in _switches(stack.calls)] == [OLD["backend"]]
    assert json.loads((args.state / "current.json").read_text()) == OLD
    # An image with migrations answers for itself; the floor is read for one without.
    assert bool(stack.status_runs(OLD["backend"])) is labelled
    assert bool(stack.floor_reads()) is not labelled


def test_rollback_to_an_image_docker_does_not_have_says_so(tmp_path, monkeypatch):
    stack = FakeStack(labelled=True, present=False)
    args = _rollback_stack(tmp_path, monkeypatch, stack)

    with pytest.raises(ValueError) as refused:
        ops.rollback(args)

    message = str(refused.value)
    assert f"backend image {OLD['backend']} could not be inspected" in message
    assert message.endswith("it is not on this host, and an image id cannot be pulled")
    assert "predates" not in message
    assert not _switches(stack.calls)
    assert not stack.status_runs()


@pytest.mark.parametrize(
    ("stack", "running", "reason"),
    [
        (FakeStack(labelled=False, status=1, readable=False), CURRENT, "could not be read"),
        (FakeStack(labelled=False), {}, "no running backend image"),
    ],
    ids=["status-fails", "nothing-running"],
)
def test_rollback_refuses_an_image_without_migrations_when_the_floor_cannot_be_read(
    tmp_path, monkeypatch, stack, running, reason
):
    args = _rollback_stack(tmp_path, monkeypatch, stack, running=running)

    with pytest.raises(ValueError, match=reason):
        ops.rollback(args)

    assert not _switches(stack.calls)


def _failed_deploy(tmp_path, monkeypatch, stack):
    args = arguments(tmp_path)
    monkeypatch.setattr(ops, "_refuse_unstartable", _refuse_unstartable)
    monkeypatch.setattr(ops, "_running_images", lambda _: OLD)
    monkeypatch.setattr(ops, "command", stack)
    monkeypatch.setattr(ops, "_wait", Mock(side_effect=[ValueError("not ready"), None]))
    return args


def test_a_failed_deploy_never_restores_an_image_without_migrations_once_the_floor_is_set(
    tmp_path, monkeypatch
):
    stack = FakeStack(labelled=False)
    args = _failed_deploy(tmp_path, monkeypatch, stack)

    with pytest.raises(ValueError) as refused:
        ops.deploy(args)

    message = str(refused.value)
    assert "not ready. Restoring the previous images failed too: refusing to start" in message
    assert f"no code older than {FLOOR}" in message
    # Only the new images were started; the floor was read with them.
    assert [kw["env"]["BACKEND_IMAGE"] for _, kw in _switches(stack.calls)] == [args.backend_image]
    ((_, kwargs),) = stack.floor_reads()
    assert kwargs["env"]["BACKEND_IMAGE"] == args.backend_image
    assert not args.state.exists()


def test_a_failed_deploy_never_restores_an_image_with_migrations_that_would_not_start(
    tmp_path, monkeypatch
):
    stack = FakeStack(labelled=True, own_status=1)
    args = _failed_deploy(tmp_path, monkeypatch, stack)

    with pytest.raises(ValueError) as refused:
        ops.deploy(args)

    assert "Restoring the previous images failed too: refusing to start backend image " in str(
        refused.value
    )
    assert TOO_NEW in str(refused.value)
    assert [kw["env"]["BACKEND_IMAGE"] for _, kw in _switches(stack.calls)] == [args.backend_image]


def test_a_failed_command_is_reported_with_its_command_line(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gateway_ops", "backup", "--backup", str(tmp_path / "x")])
    monkeypatch.setattr(
        ops,
        "command",
        Mock(side_effect=subprocess.CalledProcessError(2, ["docker", "compose", "exec"])),
    )
    assert ops.main() == 1
    assert "`docker compose exec` exited with status 2" in capsys.readouterr().err


def test_an_interrupted_operation_exits_without_a_traceback(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["gateway_ops", "smoke", "--base-url", "http://x"])
    monkeypatch.setattr(ops, "smoke", Mock(side_effect=KeyboardInterrupt))
    assert ops.main() == 130
    assert capsys.readouterr().err == "smoke interrupted\n"


def test_migration_failure_never_switches_running_services(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    monkeypatch.setattr(ops, "_running_images", lambda _: {"backend": "old", "frontend": "old"})

    def run(argv, **kwargs):
        if "upgrade" in argv:
            raise ValueError("migration failed")

    monkeypatch.setattr(ops, "command", run)
    switch = Mock()
    monkeypatch.setattr(ops, "_switch", switch)
    with pytest.raises(ValueError, match="migration failed"):
        ops.deploy(args)
    switch.assert_not_called()


def test_deploy_refuses_mutable_image_tags_before_any_command(tmp_path, monkeypatch):
    run = Mock()
    monkeypatch.setattr(ops, "command", run)
    with pytest.raises(ValueError, match="sha256"):
        ops.deploy(arguments(tmp_path, backend_image="registry/backend:latest"))
    run.assert_not_called()


class FakeDocker:
    """Answer the restore drill's commands; record each with its environment."""

    def __init__(self, *, free_gib=100, database_bytes=10 << 20, fail_on=None, left=()):
        self.calls = []
        self.free_kib = free_gib << 20
        self.database_bytes = database_bytes
        self.fail_on = fail_on
        self.left = set(left)

    def __call__(self, argv, **kwargs):
        self.calls.append((argv, kwargs))
        if self.fail_on and any(self.fail_on in str(token) for token in argv):
            raise subprocess.CalledProcessError(1, argv)
        if argv[-3:] == ["config", "--format", "json"]:
            return argparse.Namespace(
                stdout=json.dumps({"services": {"postgres": {"image": "pg:x"}}})
            )
        if "pg_database_size" in argv[-1]:
            return argparse.Namespace(stdout=f"{self.database_bytes}\n")
        if "df" in argv:
            return argparse.Namespace(
                stdout="Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                f"/dev/sda1 999999999 1 {self.free_kib} 1% /var/lib/postgresql/data\n"
            )
        if argv[0] == "docker" and argv[2:3] == ["inspect"] and argv[1] not in self.left:
            raise subprocess.CalledProcessError(1, argv)  # removed: inspect finds nothing
        return argparse.Namespace(stdout="")

    def lines(self):
        return [" ".join(argv) for argv, _ in self.calls]


def test_restore_check_never_restores_into_the_deployment_database_server(tmp_path, monkeypatch):
    """A restore there costs the serving database its disk, WAL and buffers."""
    args = arguments(tmp_path)
    args.backup.write_bytes(b"private dump")
    docker = FakeDocker()
    monkeypatch.setattr(ops, "command", docker)
    ops.restore_check(args)

    lines = docker.lines()
    against_deployment = [line for line in lines if " exec -T postgres " in line]
    assert len(against_deployment) == 1 and "pg_database_size" in against_deployment[0]
    assert not any(word in line for line in lines for word in ("createdb", "dropdb"))

    (started,) = [(argv, kw) for argv, kw in docker.calls if "up" in argv]
    name = started[1]["env"]["RESTORE_CHECK_NAME"]
    assert name.startswith("gateway-restore-")
    assert started[1]["env"]["RESTORE_CHECK_IMAGE"] == "pg:x"
    assert started[0][-5:] == ["up", "-d", "--no-deps", "--wait", "restore-check"]
    assert ops._RESTORE_OVERLAY in started[0]

    (restored,) = [(argv, kw) for argv, kw in docker.calls if "pg_restore" in argv[-1]]
    assert restored[0][restored[0].index("exec") : restored[0].index("exec") + 3] == [
        "exec",
        "-T",
        "restore-check",
    ]
    assert restored[1]["stdin"].name == str(args.backup)


@pytest.mark.parametrize("password", ["", "operator-supplied"])
def test_restore_check_uses_the_login_volume_only_for_a_managed_password(
    tmp_path, monkeypatch, password
):
    args = arguments(tmp_path)
    args.backup.write_bytes(b"private dump")
    docker = FakeDocker()
    monkeypatch.setattr(ops, "command", docker)
    postgres = {"image": "pg:x", "environment": {"POSTGRES_PASSWORD": password}}
    config = {"services": {"postgres": postgres}, "volumes": {"postgres_login": {}}}
    monkeypatch.setattr(ops, "_compose_config", lambda _: config)

    ops.restore_check(args)

    (start,) = [argv for argv, _ in docker.calls if "up" in argv]
    assert ("deploy/docker/docker-compose.restore-standalone.yml" in start) == (not password)


@pytest.mark.parametrize("failing", ["pg_restore", "upgrade", "df"])
def test_restore_check_removes_its_server_volume_and_network_even_on_failure(
    tmp_path, monkeypatch, failing
):
    args = arguments(tmp_path)
    args.backup.write_bytes(b"private dump")
    docker = FakeDocker(fail_on=failing)
    monkeypatch.setattr(ops, "command", docker)
    with pytest.raises(subprocess.CalledProcessError):
        ops.restore_check(args)
    name = next(kw["env"]["RESTORE_CHECK_NAME"] for argv, kw in docker.calls if "up" in argv)
    removed = [argv[1] for argv, _ in docker.calls if argv[:1] == ["docker"] and "rm" in argv]
    assert removed == ["container", "volume", "network"]
    assert all(
        argv[-1] == name for argv, _ in docker.calls if argv[:1] == ["docker"] and "rm" in argv
    )


def test_restore_check_names_what_it_could_not_remove(tmp_path, monkeypatch, capsys):
    args = arguments(tmp_path)
    args.backup.write_bytes(b"private dump")
    monkeypatch.setattr(ops, "command", FakeDocker(left={"volume"}))
    ops.restore_check(args)
    err = capsys.readouterr().err
    assert "could not remove its volume gateway-restore-" in err
    assert "copy of the backup" in err


def test_restore_check_refuses_before_restoring_when_the_disk_is_short(tmp_path, monkeypatch):
    """Twice the database plus 1 GiB must be free where the scratch volume lives."""
    args = arguments(tmp_path)
    args.backup.write_bytes(b"private dump")
    docker = FakeDocker(free_gib=5, database_bytes=3 << 30)
    monkeypatch.setattr(ops, "command", docker)
    with pytest.raises(ValueError, match=r"needs about 7\.0 GiB free .* 5\.0 GiB is free"):
        ops.restore_check(args)
    assert not any("pg_restore" in line for line in docker.lines())
    assert any(line.startswith("docker volume rm") for line in docker.lines())


def test_restore_check_measures_the_dump_when_the_database_is_not_running(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    args.backup.write_bytes(b"x" * (3 << 20))
    docker = FakeDocker(free_gib=1, fail_on="pg_database_size")
    monkeypatch.setattr(ops, "command", docker)
    with pytest.raises(ValueError, match=r"needs about 1\.0 GiB free"):
        ops.restore_check(args)


def test_backup_is_private_and_uses_no_tty(tmp_path, monkeypatch):
    args = arguments(tmp_path)
    calls = []

    def run(argv, **kwargs):
        calls.append(argv)
        kwargs["stdout"].write(b"dump")

    monkeypatch.setattr(ops, "command", run)
    ops.backup(args)
    assert args.backup.stat().st_mode & 0o777 == 0o600
    assert "-T" in calls[0] and "-t" not in calls[0]
    with pytest.raises(FileExistsError):
        ops.backup(args)


def test_smoke_refuses_incomplete_configuration_before_inference(monkeypatch):
    run = Mock(side_effect=[{"status": "healthy"}, {"configuration": {"incomplete": True}}])
    monkeypatch.setattr(ops, "request", run)
    with pytest.raises(ValueError, match="Ask admin to configure"):
        ops.smoke("http://localhost:3001", "one")
    assert run.call_count == 2


@pytest.mark.parametrize("status", ["healthy", "degraded"])
def test_smoke_checks_the_public_health_path_and_refuses_degraded_stores(monkeypatch, status):
    responses = {"/health": {"status": status}, "/site-config": {}, "/v1/models": {"data": []}}
    request = Mock(side_effect=lambda base_url, path: responses[path])
    monkeypatch.setattr(ops, "request", request)
    if status == "healthy":
        assert ops.smoke("http://localhost:3001")["ready"] is True
    else:
        with pytest.raises(ValueError, match="Gateway health is not healthy"):
            ops.smoke("http://localhost:3001")
    assert request.call_args_list[0].args == ("http://localhost:3001", "/health")


@pytest.mark.parametrize("status", ["healthy", "degraded"])
def test_doctor_checks_the_public_health_path_and_reports_degraded_stores(
    tmp_path, monkeypatch, status
):
    responses = {"/health": {"status": status}, "/site-config": {}}
    request = Mock(side_effect=lambda base_url, path: responses[path])
    monkeypatch.setattr(ops, "request", request)
    monkeypatch.setattr(ops, "command", Mock(return_value=argparse.Namespace(stdout="[]")))
    monkeypatch.setattr(ops, "configuration_status", Mock(return_value={}))
    assert ops.doctor(arguments(tmp_path)) == int(status != "healthy")
    assert request.call_args_list[0].args == ("http://localhost:3001", "/health")


def test_compose_output_accepts_arrays_and_json_lines():
    assert ops._records('[{"Service":"backend"}]') == [{"Service": "backend"}]
    assert len(ops._records('{"Service":"backend"}\n{"Service":"frontend"}\n')) == 2


def test_saved_configuration_does_not_claim_running_values_are_applied(tmp_path, monkeypatch):
    monkeypatch.delenv("ADMIN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(
        ops,
        "command",
        Mock(return_value=argparse.Namespace(stdout='{"pending_restart": []}')),
    )
    status = ops.configuration_status(arguments(tmp_path))
    assert status["view"] == "saved configuration"
    assert status["pending_restart"].startswith("not checked")


def test_configuration_status_reads_applied_state_without_disclosing_values(tmp_path, monkeypatch):
    monkeypatch.setenv("ADMIN_ACCESS_TOKEN", "test-access-token")
    request = Mock(
        return_value={
            "entries": [{"key": "SECRET_SETTING", "value": "private", "invalid": True}],
            "pending_restart": ["MODEL_CATALOG"],
            "missing": [],
        }
    )
    monkeypatch.setattr(ops, "request", request)
    status = ops.configuration_status(arguments(tmp_path))
    assert status["pending_restart"] == ["MODEL_CATALOG"]
    assert status["invalid"] == ["SECRET_SETTING"]
    assert "private" not in json.dumps(status)
    request.assert_called_once_with(
        "http://localhost:3001", "/admin/config", token="test-access-token"
    )


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("127.0.0.1", "127.0.0.1"),
        ("0.0.0.0", "localhost"),
        ("::", "localhost"),
        ("::1", "[::1]"),
        ("192.0.2.10", "192.0.2.10"),
    ],
)
def test_probe_url_uses_published_port_and_safe_bound_host(monkeypatch, host, expected):
    config = {
        "services": {
            "frontend": {"ports": [{"target": 3001, "published": "23001", "host_ip": host}]}
        }
    }
    run = Mock(return_value=argparse.Namespace(stdout=json.dumps(config)))
    monkeypatch.setattr(ops, "command", run)
    compose = ["docker", "compose", "--env-file", "custom.env"]
    assert ops.published_base_url(compose, "frontend") == f"http://{expected}:23001"
    run.assert_called_once_with([*compose, "config", "--format", "json"], capture=True, text=True)


@pytest.mark.parametrize(
    "ports",
    [[], [{"target": 3001}], [{"target": 3001, "published": "23001-23002"}]],
)
def test_probe_url_requires_a_known_published_endpoint(monkeypatch, ports):
    config = {"services": {"frontend": {"ports": ports}}}
    monkeypatch.setattr(
        ops, "command", Mock(return_value=argparse.Namespace(stdout=json.dumps(config)))
    )
    with pytest.raises(ValueError, match="No published frontend endpoint; specify --base-url"):
        ops.published_base_url(["docker", "compose"], "frontend")


@pytest.mark.parametrize("action", ["doctor", "smoke", "deploy", "rollback"])
def test_main_discovers_the_effective_url_when_none_is_supplied(monkeypatch, action):
    monkeypatch.setattr(sys, "argv", ["gateway_ops", action])
    resolve = Mock(return_value="http://127.0.0.1:23001")
    monkeypatch.setattr(ops, "published_base_url", resolve)
    operation = Mock(return_value=0)
    monkeypatch.setattr(ops, action, operation)
    assert ops.main() == 0
    resolve.assert_called_once_with(
        ["docker", "compose"], "backend" if action == "smoke" else "frontend"
    )
    if action == "smoke":
        operation.assert_called_once_with("http://127.0.0.1:23001", "")
    else:
        assert operation.call_args.args[0].base_url == "http://127.0.0.1:23001"


def test_explicit_probe_url_bypasses_compose_discovery(monkeypatch):
    monkeypatch.setattr(
        sys, "argv", ["gateway_ops", "smoke", "--base-url", "https://gateway.example"]
    )
    resolve = Mock()
    monkeypatch.setattr(ops, "published_base_url", resolve)
    smoke = Mock(return_value={"ready": True})
    monkeypatch.setattr(ops, "smoke", smoke)
    assert ops.main() == 0
    resolve.assert_not_called()
    smoke.assert_called_once_with("https://gateway.example", "")


def test_a_digest_docker_does_not_have_is_to_be_pulled_first(monkeypatch):
    image = "registry/backend@sha256:" + "a" * 64
    monkeypatch.setattr(
        ops, "command", Mock(side_effect=subprocess.CalledProcessError(1, ["docker"]))
    )

    with pytest.raises(ValueError) as refused:
        ops._has_migrations(image)

    assert str(refused.value).endswith(
        f"it is not on this host; pull it first (`docker pull {image}`)"
    )
