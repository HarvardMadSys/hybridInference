"""Register a model catalog written as a YAML or JSON fixture.

The gateway reads its catalog only from the ``MODEL_CATALOG`` document.
These helpers parse a fixture file or text into that document and register it
through :func:`serving.servers.registry.register_from_models_document`, the
function boot uses.
"""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING, Any

import yaml

from serving.servers.registry import ModelRegistrationInfo, register_from_models_document

if TYPE_CHECKING:
    from routing.routers import FixedRouter


def register_models_text(
    router: FixedRouter,
    text: str,
    embedding_adapters: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[int, list[ModelRegistrationInfo]]:
    """Register the catalog in *text*, YAML or JSON; *kwargs* go to the registry."""
    return register_from_models_document(
        router, yaml.safe_load(text) or {}, embedding_adapters, **kwargs
    )


def register_models_file(
    router: FixedRouter,
    path: Path | str,
    embedding_adapters: dict[str, Any] | None = None,
    **kwargs: Any,
) -> tuple[int, list[ModelRegistrationInfo]]:
    """Register the catalog in the file at *path*, which the skip logs name."""
    kwargs.setdefault("origin", str(path))
    return register_models_text(router, Path(path).read_text(), embedding_adapters, **kwargs)
