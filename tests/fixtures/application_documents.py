"""Prepare JSON settings for tests that retain legacy documents as input fixtures.

This is test setup, not a runtime compatibility path: the gateway receives only
the JSON settings, and the no-file-fallback tests cover that boundary directly.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import yaml

from serving.config.documents import _REFERENCE, _is_credential_key


def separate_secrets(
    value: dict[str, Any], namespace: str
) -> tuple[dict[str, Any], dict[str, str]]:
    """Replace legacy embedded credentials with stable secret-setting references.

    Names depend only on the document and field path, never on secret contents.
    """
    secrets: dict[str, str] = {}

    def visit(item: Any, path: str, credential: bool = False) -> Any:
        if isinstance(item, dict):
            return {
                key: visit(
                    val,
                    f"{path}/{key}",
                    credential or _is_credential_key(key),
                )
                for key, val in item.items()
            }
        if isinstance(item, list):
            return [visit(val, f"{path}/{index}", credential) for index, val in enumerate(item)]
        if credential and isinstance(item, str) and item and not _REFERENCE.fullmatch(item):
            suffix = hashlib.sha256(f"{namespace}:{path}".encode()).hexdigest()[:20].upper()
            name = f"CATALOG_SECRET_{suffix}"
            secrets[name] = item
            return "${" + name + "}"
        return item

    return visit(value, ""), secrets


def seed_models(monkeypatch, path):
    """Seed a catalog from a fixture file before starting a test gateway."""
    document, secrets = separate_secrets(yaml.safe_load(path.read_text()) or {}, "test")
    for key, value in secrets.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("MODEL_CATALOG", json.dumps(document))


def seed_site(monkeypatch, path):
    """Seed a public site document and its optional branding fixture."""
    if not path.exists():
        monkeypatch.setenv("SITE_CONFIGURATION", "invalid")
        return
    try:
        document = yaml.safe_load(path.read_text())
    except yaml.YAMLError:
        monkeypatch.setenv("SITE_CONFIGURATION", "invalid")
        return
    if isinstance(document, dict):
        document.pop("paths", None)
        site = document.get("site") or {}
        branding = site.pop("branding", "")
        if branding:
            monkeypatch.setenv(
                "SITE_BRANDING", json.dumps(yaml.safe_load((path.parent / branding).read_text()))
            )
    monkeypatch.setenv("SITE_CONFIGURATION", json.dumps(document))
