"""The make recipes that start a database stack apply the schema migrations first.

The migrations run as a one-off container of the backend's own service, so they
use the image the backend is about to start, and never as a dependency of it:
restoring the previous image must not run that image's migrations.
"""

from __future__ import annotations

import json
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


def test_fresh_clone_bootstraps_local_env_once_and_renders_compose(tmp_path: Path):
    """A fresh clone with no .env runs `make up` out of the box without overwriting existing .env."""
    shutil.copy2(REPO / "Makefile", tmp_path / "Makefile")
    compose_dir = tmp_path / "deploy" / "docker"
    compose_dir.mkdir(parents=True)
    shutil.copy2(
        REPO / "deploy" / "docker" / "docker-compose.yml", compose_dir / "docker-compose.yml"
    )

    clean_env = {
        k: v
        for k, v in os.environ.items()
        if k not in {"DISTRIBUTION", "BACKEND_ENV_FILE", "COMPOSE_EXTRA_ENV_FILES", "MAKEFLAGS"}
    }

    # Before .env exists on disk, `make -n up` already passes `--env-file .env` to Compose.
    dry_run = subprocess.run(
        ["make", "--no-print-directory", "-n", "up"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    compose_cmds = [line for line in dry_run.stdout.splitlines() if "docker compose" in line]
    assert len(compose_cmds) == 3, compose_cmds
    assert all("--env-file .env" in line for line in compose_cmds), compose_cmds
    assert not (tmp_path / ".env").exists()

    # Executing ensure-env creates a private 0600 .env with random DB_PASSWORD.
    subprocess.run(
        ["make", "--no-print-directory", "ensure-env"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    dotenv = tmp_path / ".env"
    assert dotenv.exists()
    assert (dotenv.stat().st_mode & 0o777) == 0o600
    entries = dict(line.split("=", 1) for line in dotenv.read_text().splitlines() if "=" in line)
    assert entries["DB_HOST"] == "localhost"
    assert entries["DB_PORT"] == "5432"
    assert entries["DB_NAME"] == "hybridinference"
    assert entries["DB_USER"] == "hybridinference"
    assert len(entries["DB_PASSWORD"]) == 48
    int(entries["DB_PASSWORD"], 16)

    # Re-running ensure-env never overwrites an existing .env.
    original_content = dotenv.read_text()
    subprocess.run(
        ["make", "--no-print-directory", "ensure-env"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    assert dotenv.read_text() == original_content

    # Named overlays and the teaching example never invent a repo-root .env.
    overlay_dir = tmp_path / "distributions" / "acme" / "deploy"
    overlay_dir.mkdir(parents=True)
    (overlay_dir / "backend.env").write_text("SITE_NAME=Acme\n")
    example_dir = tmp_path / "distributions" / "example"
    (example_dir / "deploy").mkdir(parents=True)
    (example_dir / "deploy" / "backend.env").write_text("SITE_NAME=Example\n")
    (example_dir / "EXAMPLE_OVERLAY").write_text("teaching artifact\n")
    dotenv.unlink()

    for selector in ("DISTRIBUTION=acme", "DISTRIBUTION=example"):
        subprocess.run(
            ["make", "--no-print-directory", "ensure-env", selector],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert not dotenv.exists(), selector
        overlay_dry = subprocess.run(
            ["make", "--no-print-directory", "-n", "up", selector],
            cwd=tmp_path,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        assert "--env-file .env" not in overlay_dry.stdout, selector

    # Re-create .env and verify Docker Compose renders both postgres and backend cleanly when available.
    subprocess.run(
        ["make", "--no-print-directory", "ensure-env", "DISTRIBUTION=none"],
        cwd=tmp_path,
        env=clean_env,
        capture_output=True,
        text=True,
        timeout=30,
        check=True,
    )
    generated = dict(line.split("=", 1) for line in dotenv.read_text().splitlines() if "=" in line)
    docker = shutil.which("docker")
    if docker is not None:
        compose_ver = subprocess.run(
            [docker, "compose", "version"], capture_output=True, text=True, timeout=30
        )
        if compose_ver.returncode == 0:
            compose_env = {
                k: clean_env[k] for k in ("PATH", "HOME", "DOCKER_CONFIG") if k in clean_env
            }
            rendered = subprocess.run(
                [
                    docker,
                    "compose",
                    "-f",
                    "deploy/docker/docker-compose.yml",
                    "--env-file",
                    ".env",
                    "config",
                    "--format",
                    "json",
                ],
                cwd=tmp_path,
                env=compose_env,
                capture_output=True,
                text=True,
                timeout=30,
                check=True,
            )
            services = json.loads(rendered.stdout)["services"]
            assert services["postgres"]["environment"]["POSTGRES_DB"] == "hybridinference"
            assert services["postgres"]["environment"]["POSTGRES_USER"] == "hybridinference"
            assert (
                services["postgres"]["environment"]["POSTGRES_PASSWORD"] == generated["DB_PASSWORD"]
            )
            assert services["backend"]["environment"]["DB_NAME"] == "hybridinference"
            assert services["backend"]["environment"]["DB_USER"] == "hybridinference"
            assert services["backend"]["environment"]["DB_PASSWORD"] == generated["DB_PASSWORD"]
