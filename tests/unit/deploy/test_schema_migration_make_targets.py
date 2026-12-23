"""The make recipes that start a database stack apply the schema migrations first.

The migrations run as a one-off container of the backend's own service, so they
use the image the backend is about to start, and never as a dependency of it:
restoring the previous image must not run that image's migrations.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

REPO = Path(__file__).resolve().parents[3]
MIGRATE = "run --rm --no-deps backend python -m migrations upgrade"
# What the migrations need running first: the database, started if it is not,
# never recreated.
DATABASE = "up -d --no-recreate --wait postgres"


def _compose_lines(target: str, *variables: str) -> list[str]:
    env = {k: v for k, v in os.environ.items() if k != "DISTRIBUTION"}
    proc = subprocess.run(
        ["make", "--no-print-directory", "-n", target, "DISTRIBUTION=none", *variables],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == 0, proc.stderr
    return [line for line in proc.stdout.splitlines() if "docker compose" in line]


@pytest.mark.parametrize("target", ["up", "build", "migrate"])
def test_a_database_stack_migrates_before_anything_starts(target):
    lines = _compose_lines(target)
    migrations = [i for i, line in enumerate(lines) if line.endswith(MIGRATE)]
    starts = [i for i, line in enumerate(lines) if " up -d" in line and not line.endswith(DATABASE)]
    assert len(migrations) == 1, lines
    assert all(i > migrations[0] for i in starts), lines


@pytest.mark.parametrize("target", ["up", "build", "migrate"])
def test_the_migration_neither_starts_nor_recreates_the_database(target):
    """`compose run` without --no-deps brings the backend's dependencies up itself.

    It recreated Postgres whenever its configuration had changed, under the
    backend still serving, before a migration that might then fail. The
    database is started beforehand instead, only if it is not running.
    """
    lines = _compose_lines(target)
    (migration,) = [i for i, line in enumerate(lines) if "migrations upgrade" in line]

    assert "--no-deps" in lines[migration].split(), lines[migration]
    assert [i for i, line in enumerate(lines) if line.endswith(DATABASE)] == [migration - 1]


def test_a_restart_migrates_nothing():
    assert not any("migrations" in line for line in _compose_lines("restart"))


def test_no_service_runs_or_waits_for_the_migrations():
    services = yaml.safe_load((REPO / "deploy/docker/docker-compose.yml").read_text())["services"]
    for name, service in services.items():
        assert "migrations" not in str(service.get("command", "")), name
        assert "migrat" not in str(service.get("depends_on", {})), name


STANDALONE = "deploy/docker/docker-compose.standalone.yml"


@pytest.fixture
def fresh_clone(tmp_path):
    """Exercise Make without connecting to the host's Docker daemon."""
    shutil.copy2(REPO / "Makefile", tmp_path)
    docker = tmp_path / "docker"
    docker.write_text(
        "#!/bin/sh\n"
        'echo "$*" >> commands\n'
        'if [ "$1" = compose ]; then printf "%s " "$BACKEND_ENV_FILE" "$DB_NAME" "$DB_USER" "${DB_PASSWORD-missing}" >> defaults; fi\n'
    )
    docker.chmod(0o700)

    def run(*args, stdout=subprocess.PIPE, **env):
        return subprocess.run(
            ["make", "--no-print-directory", *args],
            cwd=tmp_path,
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", **env},
            stdin=subprocess.DEVNULL,
            stdout=stdout,
            stderr=subprocess.PIPE,
            text=True,
            timeout=30,
            check=True,
        ).stdout

    return run


@pytest.mark.parametrize("target", ["up", "migrate", "build"])
def test_standalone_uses_docker_login_without_writing_env(tmp_path, fresh_clone, target):
    fresh_clone("-j2", target)
    commands = (tmp_path / "commands").read_text()
    assert "volume inspect hybridinference_postgres_login" in commands
    assert "--env-file .env" not in commands
    compose = [line for line in commands.splitlines() if line.startswith("compose ")]
    assert compose and all(STANDALONE in line for line in compose)
    assert (
        tmp_path / "defaults"
    ).read_text() == "/dev/null hybridinference hybridinference  " * len(compose)
    assert not (tmp_path / ".env").exists()


def test_source_up_starts_one_independent_manager(tmp_path, fresh_clone):
    start = "up -d --no-deps --no-recreate --wait --wait-timeout 60 nimbus-manager"
    assert fresh_clone("-n", "up").count(start) == 1
    assert "nimbus-manager" not in fresh_clone("-n", "up", "NIMBUS_MANAGER=0")
    assert "nimbus-manager" not in fresh_clone("-n", "build")
    assert "--profile '*' down" in fresh_clone("-n", "down")
    pin = tmp_path / ".ops/none/images.env"
    pin.parent.mkdir(parents=True)
    pin.touch()
    assert "nimbus-manager" not in fresh_clone("-n", "up")


def test_standalone_waits_and_uses_published_ports_without_piping_the_code(tmp_path, fresh_clone):
    output = fresh_clone("up", FRONTEND_PORT="13001", BACKEND_PORT="18080")
    assert "up -d --wait" in output
    assert "http://localhost:13001" in output
    assert "http://localhost:18080/v1" in output
    assert "exec -T backend" not in (tmp_path / "commands").read_text()


@pytest.mark.parametrize("ci", ["", "true"])
def test_setup_code_is_only_requested_on_an_interactive_terminal(tmp_path, fresh_clone, ci):
    script = tmp_path / "ops/admin/show_setup_code.py"
    script.parent.mkdir(parents=True)
    script.touch()
    master, slave = os.openpty()
    try:
        fresh_clone("up", stdout=slave, CI=ci)
    finally:
        os.close(slave)
        os.close(master)
    commands = (tmp_path / "commands").read_text()
    assert ("exec -T backend python -" in commands) == (not ci)


def test_explicit_shell_login_is_kept(tmp_path, fresh_clone):
    fresh_clone("up", DB_NAME="mydb", DB_USER="myuser", DB_PASSWORD="test-only")
    assert (tmp_path / "defaults").read_text() == "/dev/null mydb myuser test-only " * 4
    assert not (tmp_path / ".env").exists()


def test_a_dotenv_without_a_login_keeps_the_managed_one(tmp_path, fresh_clone):
    """Hardening an install through ``.env`` must not cut it off from its database."""
    dotenv = tmp_path / ".env"
    dotenv.write_text("# DB_PASSWORD=unset\nADMIN_TWO_FACTOR_REQUIRED=true\nFRONTEND_PORT=13001\n")
    output = fresh_clone("up")
    assert STANDALONE in output and "--env-file .env" in output
    assert "http://localhost:13001" in output
    assert (tmp_path / "defaults").read_text() == (
        f"{dotenv} hybridinference hybridinference  " * 4
    )
    # A login named in either place is the operator's own.
    assert STANDALONE not in fresh_clone("-n", "up", DB_PASSWORD="test-only")
    for line in ("DB_USER=me", "export DB_PASSWORD=test-only"):
        dotenv.write_text(f"{line}\n")
        assert STANDALONE not in fresh_clone("-n", "up")


def test_existing_login_and_overlays_do_not_switch_to_the_managed_volume(tmp_path, fresh_clone):
    dotenv = tmp_path / ".env"
    dotenv.write_text("DB_NAME=mydb\nDB_USER=myuser\nDB_PASSWORD=test-only\n")
    previous = dotenv.read_bytes()
    output = fresh_clone("up")
    assert "--env-file .env" in output and STANDALONE not in output
    assert dotenv.read_bytes() == previous
    dotenv.unlink()
    assert STANDALONE not in fresh_clone("-n", "up", BACKEND_ENV_FILE="custom.env")
    for name in ("acme", "example"):
        overlay = tmp_path / "distributions" / name
        (overlay / "deploy").mkdir(parents=True)
        (overlay / "deploy/backend.env").write_text("SITE_NAME=Example\n")
        if name == "example":
            (overlay / "EXAMPLE_OVERLAY").touch()
        dry = fresh_clone("-n", "up", f"DISTRIBUTION={name}")
        assert "--env-file .env" not in dry and STANDALONE not in dry
        assert "nimbus-manager" not in dry
    assert not dotenv.exists()


@pytest.mark.skipif(
    not shutil.which("openssl"), reason="requires the PostgreSQL image's password generator"
)
def test_postgres_only_mints_a_login_for_empty_data(tmp_path):
    """Run the actual entrypoint against temporary volumes with a stub server."""
    service = yaml.safe_load((REPO / STANDALONE).read_text())["services"]["postgres"]
    login = tmp_path / "login"
    data = tmp_path / "data"
    data.mkdir()
    login.mkdir()
    stub = tmp_path / "docker-entrypoint.sh"
    stub.write_text('#!/bin/sh\ntest "$1" = postgres && test -s "$POSTGRES_PASSWORD_FILE"\n')
    stub.chmod(0o700)
    entrypoint = [
        part.replace("$$", "$").replace("/run/pg-login", str(login))
        for part in service["entrypoint"]
    ]

    def run():
        return subprocess.run(
            [*entrypoint, "postgres"],
            env={"PATH": f"{tmp_path}:{os.environ['PATH']}", "PGDATA": str(data)},
            capture_output=True,
            timeout=15,
        )

    path = login / "password"
    first = run()
    assert first.returncode == 0, first.stderr
    password = path.read_bytes().strip()
    assert len(password) == 64 and password not in first.stdout + first.stderr
    assert path.stat().st_mode & 0o777 == 0o600
    (data / "PG_VERSION").write_text("16")
    assert run().returncode == 0
    assert path.read_bytes().strip() == password
    path.unlink()
    missing = run()
    assert missing.returncode != 0 and b"Restore" in missing.stderr
    assert not path.exists()
