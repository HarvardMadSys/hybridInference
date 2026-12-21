"""Shared environment and PostgreSQL connection helpers for ``ops/db`` scripts."""

from __future__ import annotations

import os
from pathlib import Path
from urllib.parse import quote

import dotenv

_REPO_ROOT = Path(__file__).resolve().parents[2]


def load_env(env_path: str | None = None) -> None:
    """Load the first available ``.env`` file without overriding existing vars."""
    candidates = [
        env_path,
        os.environ.get("ENV_FILE"),
        "/srv/hybridInference/.env",
        str(_REPO_ROOT / ".env"),
    ]
    for path in candidates:
        if path and Path(path).is_file():
            dotenv.load_dotenv(path, override=False)
            return


def build_dsn() -> str:
    """Build a PostgreSQL DSN from ``DB_*`` environment variables."""
    user = os.environ.get("DB_USER")
    if not user:
        raise SystemExit(
            "ERROR: DB_USER is not set. Load the .env file or set the environment variable."
        )
    password = os.environ.get("DB_PASSWORD", "")
    host = os.environ.get("DB_HOST", "localhost")
    port = os.environ.get("DB_PORT", "5432")
    name = os.environ.get("DB_NAME", "hybridinference")
    return f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}/{name}"
