"""Routing configuration schema and loader (Pydantic-based)."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, cast

import yaml
from pydantic import BaseModel, Field, ValidationError, field_validator

from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from pathlib import Path

_logger = get_logger(__name__)

_ENV_PATTERN = re.compile(r"\$\{([A-Z0-9_]+)(?::-(.*?))?\}")

VarResolver = Callable[[str], str | None]


def _no_default(_key: str) -> str | None:
    """Return ``None`` when no external fallback default resolver is supplied."""
    return None


def _expand_env_value(
    val: Any,
    *,
    resolve_var: VarResolver,
    resolve_default: VarResolver,
) -> Any:
    """Recursively expand ``${VAR}`` references in configuration values.

    Supports ${VAR} and ${VAR:-default} syntax. Applies to strings, lists, and
    dicts. A variable resolves through ``resolve_var``, then the inline
    ``:-default``, then ``resolve_default``, and else to ``""``.

    Args:
        val: Configuration value to process (str, list, dict, or other).
        resolve_var: Lookup function for a referenced variable name.
        resolve_default: Optional fallback default lookup when unset and no
            inline default is present.

    Returns:
        The value with environment variables expanded.
    """
    if isinstance(val, str):

        def repl(match: re.Match[str]) -> str:
            key = match.group(1)
            inline_default = match.group(2)
            value = resolve_var(key)
            if value is None:
                value = inline_default if inline_default is not None else resolve_default(key)
            return value or ""

        return _ENV_PATTERN.sub(repl, val)
    if isinstance(val, list):
        return [
            _expand_env_value(v, resolve_var=resolve_var, resolve_default=resolve_default)
            for v in val
        ]
    if isinstance(val, dict):
        return {
            k: _expand_env_value(v, resolve_var=resolve_var, resolve_default=resolve_default)
            for k, v in val.items()
        }
    return val


class Deployment(BaseModel):  # type: ignore[no-any-unimported]
    """Configuration for a single deployment endpoint.

    Attributes:
        endpoint: HTTP(S) URL of the deployment.
        models: List of model IDs available at this endpoint.
    """

    endpoint: str
    models: list[str] = Field(default_factory=list)

    @field_validator("endpoint")
    @classmethod
    def _validate_endpoint(cls, v: str) -> str:
        if not (v.startswith("http://") or v.startswith("https://")):
            raise ValueError("endpoint must start with http:// or https://")
        return v.rstrip("/")

    @field_validator("models")
    @classmethod
    def _validate_models(cls, v: list[str]) -> list[str]:
        if not v:
            raise ValueError("models list must not be empty")
        return v


class RoutingParameter(BaseModel):  # type: ignore[no-any-unimported]
    """Parameters for routing strategies.

    Attributes:
        local_fraction: Fraction of traffic routed to local deployments (0.0-1.0).
    """

    local_fraction: float = 0.5

    @field_validator("local_fraction")
    @classmethod
    def _validate_fraction(cls, v: float) -> float:
        if not (0.0 <= v <= 1.0):
            raise ValueError("local_fraction must be between 0 and 1")
        return v


class RoutingConfig(BaseModel):  # type: ignore[no-any-unimported]
    """Complete routing configuration schema.

    Attributes:
        default_router: Strategy name used when a catalog model
            omits its own ``router:`` field.  Defaults to ``"fixed"``.
        timeout: HTTP timeout in seconds for health checks.
        health_check: Health check interval in seconds (0 to disable).
        logging: Logging configuration dictionary.
        local_deployment: List of local deployment configurations.
        remote_deployment: List of remote deployment configurations.

        routing_parameter: Deployment-wide parameters of the weight
            strategy ``RoutingManager`` applies when ``default_router`` is
            ``"fixed"``; ``None`` keeps each one at its default. This is the
            only place ``local_fraction`` takes effect: a model's
            ``router_params`` select and configure that model's own router,
            and ``FixedRouter`` does not read a ``local_fraction`` there.
    """

    default_router: str = Field(default="fixed")
    timeout: int = 2
    health_check: int = 0  # seconds; 0 disables health checking

    local_deployment: list[Deployment] = Field(default_factory=list)
    remote_deployment: list[Deployment] = Field(default_factory=list)

    # None when the policy omits the block; RoutingManager then applies
    # RoutingParameter's defaults.
    routing_parameter: RoutingParameter | None = Field(default=None)

    @field_validator("timeout", "health_check")
    @classmethod
    def _validate_pos(cls, v: int) -> int:
        if v < 0:
            raise ValueError("value must be non-negative")
        return v

    @field_validator("default_router")
    @classmethod
    def _validate_default_router(cls, v: str) -> str:
        """Refuse a name no router can be built under.

        Startup builds a router with it for every model that omits ``router``
        and stops on the first that fails, so an unknown name was saved without
        complaint and then kept the gateway, its Admin console included, from
        starting. Refused here, a save says why and a stored policy that names
        one is reported instead of applied.
        """
        # Imported here: the strategy modules import the routers, which import
        # this module.
        from routing.strategies import strategy_name_problem

        problem = strategy_name_problem(v)
        if problem is not None:
            raise ValueError(problem)
        return v


#: Orphaned deployment entries already warned about, by section and models. The
#: routing policy is parsed again on every read of it, an Admin configuration
#: read included (the live view polls every few seconds), so each entry is
#: warned about the first time and logged at DEBUG after; an edit that orphans
#: another entry warns again.
_WARNED_ORPHANS: set[tuple[str, str]] = set()
#: Bound on :data:`_WARNED_ORPHANS`. Past it the set starts over.
_MAX_WARNED_ORPHANS = 256


def _first_sighting(section: str, models: Any) -> bool:
    """True the first time an orphaned entry of *section* with *models* is seen."""
    key = (section, repr(models))
    if key in _WARNED_ORPHANS:
        return False
    if len(_WARNED_ORPHANS) >= _MAX_WARNED_ORPHANS:
        _WARNED_ORPHANS.clear()
    _WARNED_ORPHANS.add(key)
    return True


def _drop_unset_deployments(expanded: dict[str, Any]) -> dict[str, Any]:
    """Drop deployment entries whose endpoint expanded to an empty string.

    A ``${VAR}`` referencing an unset env var with no ``:-default`` expands to
    ``""`` (see ``_expand_env_value``). Such an entry would fail the
    ``Deployment.endpoint`` validator and invalidate the *entire*
    ``RoutingConfig``, degrading routing for every other (healthy) endpoint.
    Instead, prune those entries with a warning so the remaining deployments
    keep loading. The warning comes once per entry (:func:`_first_sighting`);
    later reads log it at DEBUG.

    Args:
        expanded: Raw config dict after environment-variable expansion.

    Returns:
        The dict with unset deployment entries removed from
        ``local_deployment`` and ``remote_deployment``.
    """
    for section in ("local_deployment", "remote_deployment"):
        entries = expanded.get(section)
        if not isinstance(entries, list):
            continue
        kept: list[Any] = []
        for entry in entries:
            endpoint = entry.get("endpoint") if isinstance(entry, dict) else None
            if isinstance(endpoint, str) and endpoint.strip():
                kept.append(entry)
                continue
            models = entry.get("models") if isinstance(entry, dict) else None
            log = _logger.warning if _first_sighting(section, models) else _logger.debug
            log(
                "The routing policy's %s entry has unset/blank endpoint; dropping it. "
                "Check the env var for this endpoint. Orphaned models: %s",
                section,
                models or "(none)",
            )
        expanded[section] = kept
    return expanded


def routing_config_from_data(
    raw: Any,
    *,
    resolve_var: VarResolver | None = None,
    resolve_default: VarResolver | None = None,
) -> RoutingConfig:
    """Validate a parsed routing document and expand its ``${VAR}`` references.

    Args:
        raw: The parsed document. A mapping is required.
        resolve_var: Optional variable resolver; defaults to ``os.environ.get``.
        resolve_default: Optional fallback default resolver when a variable is
            unset and has no inline ``:-default``; defaults to returning ``None``.

    Returns:
        Validated RoutingConfig object with references expanded.

    Raises:
        ValueError: If the document is not a mapping or fails validation.
    """
    if not isinstance(raw, dict):
        raise ValueError("Invalid routing config: document must be a mapping")
    var_resolver = os.environ.get if resolve_var is None else resolve_var
    default_resolver = _no_default if resolve_default is None else resolve_default
    expanded = _expand_env_value(
        raw,
        resolve_var=var_resolver,
        resolve_default=default_resolver,
    )
    expanded = _drop_unset_deployments(expanded)
    try:
        return cast("RoutingConfig", RoutingConfig.model_validate(expanded))
    except ValidationError as e:
        raise ValueError(f"Invalid routing config: {e}") from e


def load_routing_config(
    path: Path,
    *,
    resolve_var: VarResolver | None = None,
    resolve_default: VarResolver | None = None,
) -> RoutingConfig:
    """Load and validate routing configuration from YAML file.

    Args:
        path: Path to the YAML configuration file.
        resolve_var: Optional variable resolver; defaults to ``os.environ.get``.
        resolve_default: Optional fallback default resolver; defaults to ``None``.

    Returns:
        Validated RoutingConfig object with environment variables expanded.

    Raises:
        ValueError: If configuration is invalid or file cannot be read.
    """
    return routing_config_from_data(
        yaml.safe_load(path.read_text()) or {},
        resolve_var=resolve_var,
        resolve_default=resolve_default,
    )
