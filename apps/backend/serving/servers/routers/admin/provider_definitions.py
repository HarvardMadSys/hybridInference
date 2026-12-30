"""Admin endpoints for upstream provider registry definitions."""

from __future__ import annotations

import contextlib
import json
import re
import time
import unicodedata
from collections import defaultdict
from typing import TYPE_CHECKING, Any

import aiohttp
from fastapi import APIRouter, Body, Depends, HTTPException, Request

from serving.adapters import dynamic_keys, provider_registry
from serving.adapters.openai_compat import extract_reasoning_text
from serving.adapters.opencode_go import (
    OPENCODE_GO_USER_AGENT,
    OPENCODE_SESSION_HEADER,
    is_opencode_url,
    opencode_session,
)
from serving.audit import AuditActor, AuditTarget
from serving.config import nimbus_routes
from serving.config.provider_labels import (
    BUILT_IN_DISPLAY_NAMES,
    built_in_display_name_overrides,
    display_name_setting_key,
    humanize_provider,
)
from serving.http import read_at_most
from serving.routing_runtime.provider_specs import (
    _PROVIDER_DEFAULT_BASE_URLS,
    PROVIDER_TARGETS,
    ConfigProviderSpec,
    base_url_with_provider_default as _base_url_with_provider_default,
    config_managed_provider_names as _config_managed_provider_names,
    config_route_provider_labels,
    configured_provider_specs as _configured_provider_specs,
    credential_owner as _credential_owner,
    is_config_managed_provider as _is_config_managed_provider,
    registry_provider_names as _registry_provider_names,
    reserved_for_built_in_adapters as _reserved_for_built_in_adapters,
    route_provider_slug as _route_provider_slug,
)
from serving.schemas_admin import (
    RUNTIME_MODEL_MAX_TOKENS,
    CreateProviderDefinitionRequest,
    DeleteProviderDefinitionRequest,
    DeleteProviderDefinitionResponse,
    DiscoveredProviderModel,
    DiscoverProviderModelsRequest,
    DiscoverProviderModelsResponse,
    ListProviderDefinitionsResponse,
    ProbeProviderDefinitionRequest,
    ProbeProviderDefinitionResponse,
    ProviderDefinitionItem,
    UpdateProviderDefinitionRequest,
)
from serving.servers.auth import log_admin_action
from serving.servers.deps import (
    get_admin_audit_actor,
    get_operational_store,
    get_services,
    verify_admin_access,
)
from serving.servers.routers.admin.provider_routes import (
    _config_model_setting_keys,
    _live_chat_routes,
    _refuse_query_or_fragment,
    _serves_without_keys,
    _validate_base_url,
)
from serving.servers.routers.admin.reauthentication import ask_then_confirm_administrator
from serving.utils.admin_upstreams import admin_upstream_socket
from serving.utils.logging import get_logger
from serving.utils.upstream_errors import (
    MAX_ERROR_BODY_BYTES,
    connection_failure,
    error_message,
    one_line,
)

if TYPE_CHECKING:
    from collections.abc import Collection

logger = get_logger(__name__)

router = APIRouter(prefix="/admin")

#: The built-in providers' default base URLs, under the name this module gave
#: them before they moved to ``serving.routing_runtime.provider_specs``. It is
#: the same dict, not a copy: a distribution's backend extension imports it from
#: here and updates it at registration (FreeInference adds its coding-plan URLs
#: for ``kimi`` and ``zai``), and the routes it builds read it there. Without the
#: name the extension fails to load and the gateway does not start.
PROVIDER_DEFAULT_BASE_URLS = _PROVIDER_DEFAULT_BASE_URLS

PROVIDER_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
SELF_SERVE_ADAPTER_KINDS = {"openai_compat"}
PROBE_TIMEOUT_SEC = 30.0
#: Most of a probe's stream read. A 64-token answer streams in kilobytes; a
#: server sending more, or one line without end, is refused well before memory
#: or the event loop notice it.
MAX_PROBE_STREAM_BYTES = 1024 * 1024
#: How long finding a server's models may take: engines answer the list from memory.
DISCOVER_TIMEOUT_SEC = 15.0
#: Largest model list read. A server listing hundreds of models answers in kilobytes.
MAX_MODEL_LIST_BYTES = 1024 * 1024
#: Most models one discovery returns.
MAX_DISCOVERED_MODELS = 200
#: Longest id kept: the most a route's ``provider_model_id`` may hold.
MAX_DISCOVERED_MODEL_ID_CHARS = 512
MAX_OWNED_BY_CHARS = 64
#: Where a model list may report a model's context window, in the order read.
DISCOVERED_CONTEXT_FIELDS = ("max_model_len", "context_length", "context_window")
#: Unicode categories a discovered id may not hold and its ``owned_by`` loses:
#: controls (Cc: line breaks, escapes) and formats (Cf: a right-to-left
#: override, a zero-width space), which can make one id look like another, and
#: lone surrogates (Cs), which no UTF-8 answer can carry, so one would fail it.
UNSAFE_CHARACTER_CATEGORIES = frozenset({"Cc", "Cf", "Cs"})


def _validate_provider_slug(provider: str) -> str:
    slug = provider.strip()
    if not PROVIDER_SLUG_RE.fullmatch(slug):
        raise HTTPException(
            status_code=422,
            detail="provider must use lowercase letters, numbers, dashes, or underscores",
        )
    return slug


def _display_name(provider: str) -> str:
    if provider in PROVIDER_TARGETS:
        return PROVIDER_TARGETS[provider].label
    return BUILT_IN_DISPLAY_NAMES.get(provider) or humanize_provider(provider)


def _built_in_display_name(provider: str, config_spec: ConfigProviderSpec | None) -> str:
    """Return the name a built-in provider has when no administrator renamed it.

    A route-level ``provider_display_name`` wins over the built-in label, so this
    tab agrees with the performance, token-usage, and availability views, which
    read the same catalog-declared name.
    """
    return (config_spec.display_name if config_spec else "") or _display_name(provider)


def _remove_provider_from_document(
    document: dict[str, Any], provider_slug: str
) -> tuple[dict[str, Any], int, int]:
    """Return the catalog without one provider's routes, and what was removed.

    Every route the provider owns is dropped; a model left with no route is
    dropped with it, as is a model with no ``route:`` whose synthesized route
    is the provider's. Any other key stays, and the input is not changed.
    """
    models = document.get("models")
    if not isinstance(models, list):
        return document, 0, 0
    kept: list[Any] = []
    removed_routes = 0
    removed_models = 0
    for model in models:
        if not isinstance(model, dict):
            kept.append(model)
            continue
        raw_model_provider = str(model.get("provider") or "").strip()
        model_provider = (
            dynamic_keys.normalize_key_provider(raw_model_provider) if raw_model_provider else None
        )
        # A falsy `route` means the loader synthesizes one from the model's
        # provider, exactly as _configured_provider_specs reads it; decide
        # that route's ownership through the same slug function. A non-list
        # truthy value is not a route list the registry would accept, so the
        # model is left alone rather than guessed at.
        declared = model.get("route")
        if declared and not isinstance(declared, list):
            kept.append(model)
            continue
        synthesized = not declared
        routes = (
            declared if isinstance(declared, list) and declared else [{"kind": raw_model_provider}]
        )
        remaining = [
            route
            for route in routes
            if not (
                isinstance(route, dict)
                and _route_provider_slug(route, raw_model_provider, model_provider) == provider_slug
            )
        ]
        removed_routes += len(routes) - len(remaining)
        if len(remaining) == len(routes):
            kept.append(model)
        elif remaining and not synthesized:
            kept.append({**model, "route": remaining})
        else:
            removed_models += 1
    if not removed_routes and not removed_models:
        return document, 0, 0
    return {**document, "models": kept}, removed_routes, removed_models


def _removed_model_ids_for_provider(document: dict[str, Any], provider_slug: str) -> list[str]:
    """Return the canonical model IDs dropped when *provider_slug* is removed from *document*."""
    before_models = document.get("models")
    if not isinstance(before_models, list):
        return []
    updated, _routes, removed_count = _remove_provider_from_document(document, provider_slug)
    if not removed_count:
        return []
    kept_ids = {
        str(m.get("id")).strip()
        for m in (updated.get("models") or ())
        if isinstance(m, dict) and str(m.get("id") or "").strip()
    }
    dropped: list[str] = []
    for m in before_models:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        if mid and mid not in kept_ids:
            dropped.append(mid)
    return dropped


async def _refuse_dropping_models_with_other_routes(
    op_store: Any, provider_slug: str, model_ids: Collection[str]
) -> None:
    """Refuse to drop models that Admin routes still serve without *provider_slug*.

    The catalog does not list those routes, nor the provider an edit moved one of
    its own to, so a model whose last catalog route goes would leave it and stop
    serving on them too.

    Raises:
        HTTPException: 409 naming the models that keep a stored route on another
            provider, or a Nimbus engine.
    """
    engines = await nimbus_routes.load(op_store)

    def is_own(provider: str) -> bool:
        return provider == provider_slug or (
            provider_slug == "openrouter" and _credential_owner(provider) == provider_slug
        )

    async def served_elsewhere(model_id: str) -> bool:
        removed = {
            row["route_id"]
            for row in await op_store.list_provider_route_states_for_model(model_id)
            if row["removed"]
        }
        edits = await op_store.list_provider_route_configs_for_model(model_id)
        return any(
            not is_own(str(row["provider"]))
            for row in (
                *await op_store.list_provider_route_candidates_for_model(model_id),
                *(row for row in edits if row["route_id"] not in removed),
            )
        )

    kept = [
        model_id
        for model_id in model_ids
        if model_id in engines or await served_elsewhere(model_id)
    ]
    if kept:
        raise HTTPException(
            status_code=409,
            detail=(
                f"Deleting this provider would remove {', '.join(sorted(kept))} from the model "
                "catalog, which other routes still serve. Delete those routes in Routing, or "
                "give the models another catalog route, first."
            ),
        )


def _catalog_without_provider(provider_slug: str) -> tuple[dict[str, Any], int, int, list[str]]:
    """The stored catalog without one provider's routes, and the model IDs that drops.

    Raises:
        HTTPException: 409 when the catalog cannot be read or would not be valid.
    """
    from serving.config import app_config
    from serving.config.documents import DocumentError, check, parse

    raw = app_config.configured_value("MODEL_CATALOG") or ""
    try:
        document = parse(raw) if raw.strip() else {}
        updated, removed_routes, removed_models = _remove_provider_from_document(
            document, provider_slug
        )
        dropped_ids = _removed_model_ids_for_provider(document, provider_slug)
        if removed_routes or removed_models:
            check("models", updated)
    except DocumentError as exc:
        raise HTTPException(
            status_code=409,
            detail=f"The model catalog cannot be updated: {exc}",
        ) from None
    return updated, removed_routes, removed_models, dropped_ids


async def _remove_provider_from_catalog_with_models(
    provider_slug: str, *, op_store: Any, updated_by: str | None
) -> tuple[int, int, list[str]]:
    """Drop one provider's routes from the stored model catalog and report removed model IDs.

    What Admin stored for a dropped model (its routes, overrides and settings)
    is deleted in the same transaction, as when the model itself is removed: a
    leftover row would refuse a new model of that id.
    """
    from serving.config import app_config, revisions
    from serving.config.documents import encode

    updated, removed_routes, removed_models, dropped_ids = _catalog_without_provider(provider_slug)
    if not removed_routes and not removed_models:
        return 0, 0, []
    if app_config.attached_store() is None:
        raise HTTPException(
            status_code=503,
            detail="Configuration storage is unavailable: the database is not connected.",
        )

    async def delete_dropped_model_state(tx: Any) -> None:
        if not dropped_ids:
            return
        async with tx.connection() as conn:
            # Holds off every route write until commit.
            await revisions.lock_version(conn, "routing")
            bound = op_store.on_connection(conn)
            await _refuse_dropping_models_with_other_routes(bound, provider_slug, dropped_ids)
            for model_id in dropped_ids:
                await bound.delete_runtime_model_state(
                    model_id, _config_model_setting_keys(model_id)
                )

    try:
        await app_config.update(
            {"MODEL_CATALOG": encode(updated)},
            updated_by=updated_by,
            expected_version=app_config.source_version(),
            before_commit=delete_dropped_model_state,
        )
    except app_config.ConfigUpdateError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from None
    return removed_routes, removed_models, dropped_ids


def _strip_chat_completions(base_url: str) -> None:
    lowered = base_url.rstrip("/").lower()
    if lowered.endswith("/chat/completions"):
        raise HTTPException(
            status_code=422,
            detail="default_base_url must exclude /chat/completions",
        )


async def _validate_server_base_url(base_url: str) -> str:
    """Check a provider's Base URL as :func:`_validate_base_url` does, refusing any ``?`` or ``#``.

    ``_validate_base_url`` refuses a query or fragment only when it holds
    something, so ``http://h/v1?`` passes it, and the path the gateway appends
    would land in the query: discovery would ask for ``/v1?/models``, a
    request for ``/v1``. After ``http://h/v1#`` the appended path would not be
    sent at all. A server's Base URL needs neither character, so either one is
    refused, with one message whether or not anything follows it, and before
    the host is looked up, as a route's is (:func:`_refuse_query_or_fragment`).

    Raises:
        HTTPException: 422 for a Base URL that is refused.
    """
    _refuse_query_or_fragment(base_url)
    return await _validate_base_url(base_url)


def _chat_completions_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/chat/completions"


def _safe_preview(value: str) -> str:
    # A stream can send a lone surrogate as a JSON escape. No UTF-8 answer can
    # carry one, so kept, it would turn the probe's whole answer into a 500.
    return one_line("".join(ch for ch in value if unicodedata.category(ch) != "Cs"))


def _route_adapters(route: Any) -> list[Any]:
    raw_adapters = getattr(route, "raw_adapters", None)
    if raw_adapters:
        return [entry[0] for entry in raw_adapters]
    return [entry[0] for entry in getattr(route, "adapters", [])]


def _canonical_model_id(model_id: str, route: Any) -> str:
    adapters = _route_adapters(route)
    if not adapters:
        return model_id
    cfg = getattr(adapters[0], "config", None)
    return str(getattr(cfg, "id", model_id) or model_id)


def _provider_candidates_for_adapter(adapter: Any) -> set[str]:
    cfg = getattr(adapter, "config", None)
    metadata = getattr(cfg, "route_metadata", None) or {}
    candidates = {
        getattr(cfg, "provider", None),
        metadata.get("route_provider"),
        metadata.get("upstream_provider"),
        metadata.get("key_provider"),
    }
    normalized: set[str] = set()
    for value in candidates:
        if isinstance(value, str) and value.strip():
            normalized.add(dynamic_keys.normalize_key_provider(value.strip()))
            normalized.add(_credential_owner(value.strip()))
    return normalized


def _runtime_provider_for_adapter(adapter: Any) -> str | None:
    """Return the one provider a live route belongs to in the registry.

    The credential owner wins: a relabelled route keeps its keys under the
    provider it talks to, and a pinned OpenRouter route is an OpenRouter
    route. Listing every candidate label instead materializes ghost rows —
    ``parasail`` with no keys and no base URL — for preferences that are not
    providers.
    """
    cfg = getattr(adapter, "config", None)
    if getattr(cfg, "openrouter_pinned_provider", None):
        return "openrouter"
    metadata = getattr(cfg, "route_metadata", None) or {}
    for key in ("key_provider", "upstream_provider"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return _credential_owner(value.strip())
    provider = getattr(cfg, "provider", None)
    if isinstance(provider, str) and provider.strip():
        return _credential_owner(provider.strip())
    return None


def _runtime_route_providers(services) -> set[str]:
    """Return the providers that currently own at least one live route."""
    providers: set[str] = set()
    for route in _live_chat_routes(services).values():
        for adapter in _route_adapters(route):
            provider = _runtime_provider_for_adapter(adapter)
            if provider:
                providers.add(provider)
    return providers


def _models_by_provider(services) -> dict[str, set[str]]:
    by_provider: dict[str, set[str]] = defaultdict(set)
    for model_id, route in _live_chat_routes(services).items():
        canonical_model_id = _canonical_model_id(str(model_id), route)
        if str(model_id) != canonical_model_id:
            continue
        for adapter in _route_adapters(route):
            for provider in _provider_candidates_for_adapter(adapter):
                by_provider[provider].add(canonical_model_id)
    return by_provider


def _merge_config_models_by_provider(
    models_by_provider: dict[str, set[str]],
    config_specs: dict[str, ConfigProviderSpec],
) -> dict[str, set[str]]:
    for provider, spec in config_specs.items():
        models_by_provider[provider].update(spec.model_ids)
    return models_by_provider


async def _active_key_count(op_store, provider: str) -> int:
    db_rows = await op_store.list_provider_keys(provider)
    db_raw_keys = set(await op_store.list_provider_keys_full(provider))
    disabled_env_hashes = set(await op_store.list_disabled_provider_env_key_hashes(provider))
    count = sum(1 for row in db_rows if row.status == "active")

    for raw in dynamic_keys.env_key_candidates(provider):
        if raw in db_raw_keys:
            continue
        if dynamic_keys.env_key_hash(raw) in disabled_env_hashes:
            continue
        count += 1
    return count


async def _build_provider_item(
    *,
    provider: str,
    custom_row,
    config_spec: ConfigProviderSpec | None,
    source: str,
    op_store,
    models_by_provider: dict[str, set[str]],
    display_name_override: str | None = None,
) -> ProviderDefinitionItem:
    """Build one registry row.

    *display_name_override* is the name an administrator gave a built-in
    provider; a custom provider's name is its definition's.
    """
    runtime_base_urls = dynamic_keys.get_registered_base_urls(provider)
    runtime_base_url = runtime_base_urls[0] if runtime_base_urls else ""

    if custom_row is not None:
        display_name = custom_row.display_name
        adapter_kind = custom_row.adapter_kind
        base_url = custom_row.default_base_url
        status = custom_row.status
        created_at = custom_row.created_at
        updated_at = custom_row.updated_at
    elif provider in PROVIDER_TARGETS:
        target = PROVIDER_TARGETS[provider]
        display_name = display_name_override or _built_in_display_name(provider, config_spec)
        adapter_kind = target.kind
        base_url = (
            runtime_base_url
            or (config_spec.default_base_url if config_spec else "")
            or target.default_base_url
        )
        status = "active"
        created_at = None
        updated_at = None
    else:
        display_name = display_name_override or _built_in_display_name(provider, config_spec)
        adapter_kind = config_spec.adapter_kind if config_spec else provider
        config_base_url = config_spec.default_base_url if config_spec else ""
        base_url = runtime_base_url or _base_url_with_provider_default(provider, config_base_url)
        status = "active"
        created_at = None
        updated_at = None

    return ProviderDefinitionItem(
        provider=provider,
        display_name=display_name,
        adapter_kind=adapter_kind,
        default_base_url=base_url,
        source=source,  # type: ignore[arg-type]
        status=status,
        keys_count=await _active_key_count(op_store, provider),
        models_count=len(models_by_provider.get(provider, set())),
        # By the rule its routes are built by; only a custom row can be marked.
        serves_without_key=bool(
            custom_row is not None
            and getattr(custom_row, "serves_without_key", None) is True
            and await _serves_without_keys(op_store, provider)
        ),
        created_at=created_at,
        updated_at=updated_at,
    )


def _upstream_headers(key: str, *, accept: str) -> dict[str, str]:
    """The headers of an admin request to an upstream: the key only when there is one.

    A server started without a key (vLLM or SGLang without ``--api-key``,
    Ollama) is asked without an ``Authorization`` header.
    """
    headers = {"Accept": accept}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def _refused_key(key: str) -> str:
    """What a 401 or 403 from the upstream says, by whether a key was sent."""
    if key:
        return "Authentication failed. Check the API key."
    return "The server asks for an API key. Enter the key it was started with."


async def _probe_openai_compat(
    *,
    default_base_url: str,
    api_key: str | None,
    probe_model_id: str,
) -> ProbeProviderDefinitionResponse:
    cleaned_base_url = await _validate_server_base_url(default_base_url)
    _strip_chat_completions(cleaned_base_url)
    key = (api_key or "").strip()
    model_id = probe_model_id.strip()
    if not model_id:
        raise HTTPException(status_code=422, detail="probe_model_id must not be blank")

    payload = {
        "model": model_id,
        "messages": [{"role": "user", "content": "hello"}],
        "stream": True,
        "temperature": 0,
        "max_tokens": 64,
    }
    headers = {
        **_upstream_headers(key, accept="text/event-stream"),
        "Content-Type": "application/json",
    }
    if is_opencode_url(cleaned_base_url):
        # What the adapter sends there. No messages: each probe is a session of its own.
        headers["User-Agent"] = OPENCODE_GO_USER_AGENT
        headers[OPENCODE_SESSION_HEADER] = opencode_session([])
    started = time.perf_counter()
    first_event_ttft_ms: float | None = None
    first_content_ttft_ms: float | None = None
    preview = ""

    timeout = aiohttp.ClientTimeout(total=PROBE_TIMEOUT_SEC)
    try:
        async with (
            aiohttp.ClientSession(
                timeout=timeout,
                # The host is resolved again here; refuse it if it now answers
                # with an address _validate_base_url would have refused (cloud
                # metadata, or private while the deployment forbids that).
                connector=aiohttp.TCPConnector(socket_factory=admin_upstream_socket),
            ) as session,
            session.post(
                _chat_completions_url(cleaned_base_url),
                headers=headers,
                json=payload,
                # A validated public host must not be able to 302 the probe to
                # an internal address, bypassing _validate_base_url's IP checks.
                allow_redirects=False,
            ) as response,
        ):
            if 300 <= response.status < 400:
                # Not followed, and where it points is not shown: it may name
                # an internal address the administrator never typed.
                raise HTTPException(
                    status_code=400,
                    detail=f"Provider answered with a redirect (HTTP {response.status}), which "
                    "the probe does not follow. Use the Base URL it redirects to.",
                )
            if response.status >= 400:
                message = error_message(
                    await response.content.read(MAX_ERROR_BODY_BYTES), secret=key
                )
                if response.status in {401, 403}:
                    detail = _refused_key(key)
                elif response.status == 404:
                    # A Base URL naming /chat/completions was refused above, so a
                    # 404 is an unknown model (vLLM and Ollama answer one with
                    # it) or a Base URL without the chat endpoint.
                    detail = (
                        "The server does not serve this model, or has no chat endpoint at "
                        "this Base URL (usually ending in /v1)."
                    )
                else:
                    detail = f"Provider probe failed with HTTP {response.status}."
                if message:
                    detail = f"{detail} Provider said: {message}"
                raise HTTPException(status_code=400, detail=detail)

            buffer = bytearray()
            received = 0
            async for chunk in response.content.iter_chunked(1024):
                received += len(chunk)
                if received > MAX_PROBE_STREAM_BYTES:
                    raise HTTPException(
                        status_code=400,
                        detail="Provider streamed more than "
                        f"{MAX_PROBE_STREAM_BYTES // 1024} KiB without finishing the probe's "
                        "answer.",
                    )
                # Only the new bytes are searched for a line's end.
                searched = len(buffer)
                buffer += chunk
                while (end := buffer.find(b"\n", searched)) >= 0:
                    line = bytes(buffer[:end]).strip()
                    del buffer[: end + 1]
                    searched = 0
                    if not line or not line.startswith(b"data:"):
                        continue
                    data = line[5:].strip()
                    if data == b"[DONE]":
                        return ProbeProviderDefinitionResponse(
                            first_event_ttft_ms=first_event_ttft_ms,
                            first_content_ttft_ms=first_content_ttft_ms,
                            preview=_safe_preview(preview) or None,
                        )
                    if first_event_ttft_ms is None:
                        first_event_ttft_ms = (time.perf_counter() - started) * 1000
                    try:
                        event = json.loads(data)
                    except (ValueError, RecursionError):
                        # Not JSON, not UTF-8, or past what the parser takes.
                        continue
                    if not isinstance(event, dict):
                        continue
                    choices = event.get("choices")
                    if not isinstance(choices, list) or not choices:
                        continue
                    delta = choices[0].get("delta") if isinstance(choices[0], dict) else None
                    if not isinstance(delta, dict):
                        continue
                    # The answer, else the reasoning, read as the adapter reads
                    # them: engines send reasoning as reasoning_content (SGLang,
                    # llama-server), reasoning (vLLM, Ollama) or thinking, and in
                    # 64 tokens a thinking model may send nothing else.
                    content = delta.get("content")
                    text = (
                        content
                        if isinstance(content, str) and content
                        else extract_reasoning_text(delta)
                    )
                    if text:
                        if first_content_ttft_ms is None:
                            first_content_ttft_ms = (time.perf_counter() - started) * 1000
                        preview += text
                        if len(preview) >= 160:
                            return ProbeProviderDefinitionResponse(
                                first_event_ttft_ms=first_event_ttft_ms,
                                first_content_ttft_ms=first_content_ttft_ms,
                                preview=_safe_preview(preview),
                            )
            if first_event_ttft_ms is None:
                raise HTTPException(
                    status_code=400,
                    detail="Provider did not return a streaming response.",
                )
            return ProbeProviderDefinitionResponse(
                first_event_ttft_ms=first_event_ttft_ms,
                first_content_ttft_ms=first_content_ttft_ms,
                preview=_safe_preview(preview) or None,
            )
    except TimeoutError as exc:
        raise HTTPException(
            status_code=400,
            detail="Probe timed out. Check provider availability or model id.",
        ) from exc
    except aiohttp.ClientError as exc:
        raise HTTPException(
            status_code=400, detail=connection_failure(exc, prefix="Provider probe failed")
        ) from exc


def _context_window(value: Any) -> int | None:
    """*value* when it is a context window a route could declare, else None."""
    # A bool is an int to Python, never a context window.
    if (
        isinstance(value, int)
        and not isinstance(value, bool)
        and 1 <= value <= RUNTIME_MODEL_MAX_TOKENS
    ):
        return value
    return None


def _discovered_context_length(entry: dict[str, Any]) -> int | None:
    """The context window a model list reports for one model, or None.

    vLLM and SGLang report ``max_model_len``; other servers ``context_length``
    or ``context_window``. llama-server reports only ``meta.n_ctx``, the
    context of each of its slots, which is what one request gets, and
    ``meta.n_ctx_train``, the model's trained context, which can be larger and
    is not read. Only a whole number a route could declare counts.
    """
    for field in DISCOVERED_CONTEXT_FIELDS:
        value = _context_window(entry.get(field))
        if value is not None:
            return value
    meta = entry.get("meta")
    return _context_window(meta.get("n_ctx")) if isinstance(meta, dict) else None


def _has_unsafe_characters(value: str) -> bool:
    """Whether *value* holds a character of :data:`UNSAFE_CHARACTER_CATEGORIES`."""
    return any(unicodedata.category(ch) in UNSAFE_CHARACTER_CATEGORIES for ch in value)


def _discovered_owner(value: Any) -> str | None:
    """A model's ``owned_by`` on one line, without unsafe characters, or None.

    A line break or other whitespace control becomes a space, as
    :func:`one_line` makes it; any other character of
    :data:`UNSAFE_CHARACTER_CATEGORIES` is removed.
    """
    if not isinstance(value, str):
        return None
    shown = "".join(
        ch
        for ch in value
        if ch.isspace() or unicodedata.category(ch) not in UNSAFE_CHARACTER_CATEGORIES
    )
    return one_line(shown, MAX_OWNED_BY_CHARS) or None


def _discovered_models(payload: Any) -> tuple[list[DiscoveredProviderModel], bool]:
    """Read an OpenAI-style model list: ``{"data": [{"id": ...}, ...]}``.

    Only each model's id, ``owned_by`` and context window are kept, never the
    rest of the server's answer. An id is the name the server serves the model
    under, the route's ``provider_model_id``: an entry without a usable one is
    skipped, as is one whose id holds a character of
    :data:`UNSAFE_CHARACTER_CATEGORIES`, and a repeated one listed once. At
    most :data:`MAX_DISCOVERED_MODELS` are returned; the flag says there were
    more.

    A LoRA adapter on vLLM or SGLang reports no context window
    (``max_model_len: null``) and names its base model as ``parent``. It runs
    in its base model's context, so it takes the one the list reports for that
    model.

    Raises:
        HTTPException: 400 when the answer is not a model list.
    """
    entries = payload.get("data") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        raise HTTPException(
            status_code=400,
            detail="The server did not answer with a model list. Check that the Base URL "
            "is its OpenAI-compatible API, usually ending in /v1.",
        )
    listed: dict[str, dict[str, Any]] = {}
    truncated = False
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        raw_id = entry.get("id")
        if not isinstance(raw_id, str):
            continue
        model_id = raw_id.strip()
        if (
            not model_id
            or len(model_id) > MAX_DISCOVERED_MODEL_ID_CHARS
            or _has_unsafe_characters(model_id)
            or model_id in listed
        ):
            continue
        if len(listed) == MAX_DISCOVERED_MODELS:
            truncated = True
            break
        listed[model_id] = entry
    context_lengths = {
        model_id: _discovered_context_length(entry) for model_id, entry in listed.items()
    }
    models: list[DiscoveredProviderModel] = []
    for model_id, entry in listed.items():
        context_length = context_lengths[model_id]
        parent = entry.get("parent")
        if context_length is None and isinstance(parent, str):
            context_length = context_lengths.get(parent.strip())
        models.append(
            DiscoveredProviderModel(
                id=model_id,
                owned_by=_discovered_owner(entry.get("owned_by")),
                context_length=context_length,
            )
        )
    return models, truncated


async def _discover_openai_compat_models(
    *,
    default_base_url: str,
    api_key: str | None,
) -> DiscoverProviderModelsResponse:
    """List the models an OpenAI-compatible server serves: ``GET <Base URL>/models``.

    Like the probe, the request goes only to a Base URL that passes
    :func:`_validate_server_base_url`, through :func:`admin_upstream_socket`,
    so a name that now resolves to a refused address is refused when it
    connects, and a redirect is reported, not followed. It carries only the
    key the administrator typed, if any, never a stored one. It gives up after
    :data:`DISCOVER_TIMEOUT_SEC` and reads at most
    :data:`MAX_MODEL_LIST_BYTES`. Only the model list's ids, owners and context
    windows are returned, and an error is told by its kind and the message of
    the API's error envelope, with the key masked
    (:mod:`serving.utils.upstream_errors`): the server's answer is otherwise
    never shown.

    Raises:
        HTTPException: 422 for a Base URL that is refused; 400 when the server
            cannot be reached, refuses the request or does not answer with a
            model list.
    """
    cleaned_base_url = await _validate_server_base_url(default_base_url)
    _strip_chat_completions(cleaned_base_url)
    key = (api_key or "").strip()
    try:
        async with (
            aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=DISCOVER_TIMEOUT_SEC),
                connector=aiohttp.TCPConnector(socket_factory=admin_upstream_socket),
            ) as session,
            session.get(
                f"{cleaned_base_url.rstrip('/')}/models",
                headers=_upstream_headers(key, accept="application/json"),
                allow_redirects=False,
            ) as response,
        ):
            if 300 <= response.status < 400:
                raise HTTPException(
                    status_code=400,
                    detail=f"The server answered with a redirect (HTTP {response.status}), "
                    "which is not followed. Use the Base URL it redirects to.",
                )
            if response.status >= 400:
                message = error_message(
                    await response.content.read(MAX_ERROR_BODY_BYTES), secret=key
                )
                if response.status in {401, 403}:
                    detail = _refused_key(key)
                elif response.status == 404:
                    detail = (
                        "The server lists no models at this Base URL. Check that it is the "
                        "server's OpenAI-compatible API, usually ending in /v1."
                    )
                else:
                    detail = f"The server answered HTTP {response.status}."
                if message:
                    detail = f"{detail} Server said: {message}"
                raise HTTPException(status_code=400, detail=detail)
            body = await read_at_most(response, MAX_MODEL_LIST_BYTES)
    except TimeoutError as exc:
        raise HTTPException(
            status_code=400,
            detail=f"The server did not answer within {DISCOVER_TIMEOUT_SEC:.0f} s.",
        ) from exc
    except aiohttp.ClientError as exc:
        raise HTTPException(
            status_code=400,
            detail=connection_failure(exc, prefix="Finding the server's models failed"),
        ) from exc
    if len(body) > MAX_MODEL_LIST_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"The server's model list is larger than {MAX_MODEL_LIST_BYTES // 1024} KiB.",
        )
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        payload = None
    models, truncated = _discovered_models(payload)
    return DiscoverProviderModelsResponse(
        base_url=cleaned_base_url, models=models, truncated=truncated
    )


async def _confirm_recording_refusal(
    request: Request,
    op_store,
    password: str | None,
    *,
    action: str,
    actor: AuditActor,
    audited_as: str,
    provider: str,
    details: dict[str, Any],
) -> None:
    """Confirm *action* (:func:`ask_then_confirm_administrator`), recording a refusal.

    Asking for the confirmation is the console's ordinary way to one and is not
    recorded. A refused one -- the admin token, a wrong password, too many
    attempts -- changed nothing, but the attempt is audited as a failed
    *audited_as* with *details*, without the password.

    *action* names no provider: the console tells the request for a
    confirmation by its error code, which a name matching another code's words
    would hide.
    """
    try:
        await ask_then_confirm_administrator(
            request, op_store, password, action=action, record_refusal=False
        )
    except HTTPException as exc:
        await log_admin_action(
            op_store,
            action=audited_as,
            actor=actor,
            target=AuditTarget.provider(provider),
            details={**details, "error": f"the confirmation was refused (HTTP {exc.status_code})"},
            success=False,
        )
        raise


@router.get("/provider-definitions", response_model=ListProviderDefinitionsResponse)
async def list_provider_definitions(
    _admin_id: str = Depends(verify_admin_access),
    op_store=Depends(get_operational_store),
    services=Depends(get_services),
) -> ListProviderDefinitionsResponse:
    """List built-in and custom upstream providers."""
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not configured")

    definition_rows = {row.provider: row for row in await op_store.list_provider_definitions()}

    config_specs = _configured_provider_specs()
    reserved_providers = _config_managed_provider_names(config_specs)

    # The definitions table only surfaces genuine custom providers. A row whose
    # slug matches a built-in name is ignored: built-ins are read-only and
    # sourced from code/config, so a stale override or disabled marker left by an
    # earlier build must never resurrect a provider or leak into routing options.
    custom_rows = {
        provider: row
        for provider, row in definition_rows.items()
        if provider not in reserved_providers
    }
    runtime_models_by_provider = _models_by_provider(services)
    # The dynamic-key registry is an ever-seen whitelist, so it can retain a
    # provider after its final runtime route is removed. Derive runtime entries
    # from the live route table instead so stale registrations stay hidden —
    # and from each route's credential owner, not from every label attached to
    # it, so a pinned OpenRouter target never surfaces as its own provider.
    active_route_providers = _runtime_route_providers(services) - set(custom_rows)
    built_in_providers = _registry_provider_names(config_specs) | active_route_providers
    for row in custom_rows.values():
        provider_registry.register_provider_definition(row)

    providers = built_in_providers | set(custom_rows)
    models_by_provider = _merge_config_models_by_provider(
        runtime_models_by_provider,
        config_specs,
    )
    # Read by the analytics views' rule, so a name shows here only where it
    # shows everywhere.
    renamed = await built_in_display_name_overrides(op_store)
    rows = [
        await _build_provider_item(
            provider=provider,
            custom_row=custom_rows.get(provider),
            config_spec=config_specs.get(provider),
            source="custom" if provider in custom_rows else "built_in",
            op_store=op_store,
            models_by_provider=models_by_provider,
            display_name_override=None if provider in custom_rows else renamed.get(provider),
        )
        for provider in sorted(providers)
    ]
    rows.sort(key=lambda row: (row.source != "custom", row.display_name.lower(), row.provider))
    return ListProviderDefinitionsResponse(providers=rows)


@router.post("/provider-definitions/verify", response_model=ProbeProviderDefinitionResponse)
async def probe_provider_definition(
    payload: ProbeProviderDefinitionRequest,
    _admin_id: str = Depends(verify_admin_access),
) -> ProbeProviderDefinitionResponse:
    """Probe a candidate OpenAI-compatible upstream provider without saving it."""
    return await _probe_openai_compat(
        default_base_url=payload.default_base_url,
        api_key=payload.api_key,
        probe_model_id=payload.probe_model_id,
    )


@router.post("/provider-definitions/discover", response_model=DiscoverProviderModelsResponse)
async def discover_provider_models(
    payload: DiscoverProviderModelsRequest,
    _admin_id: str = Depends(verify_admin_access),
) -> DiscoverProviderModelsResponse:
    """List the models an OpenAI-compatible server serves, saving nothing.

    What the console's **Connect GPU server** shows, for the administrator to
    pick the models a new server serves. Like the probe
    (``POST /provider-definitions/verify``) it sends only the key typed with
    it, never a stored one, so it asks for no confirmation
    (:func:`_discover_openai_compat_models`).
    """
    return await _discover_openai_compat_models(
        default_base_url=payload.default_base_url,
        api_key=payload.api_key,
    )


@router.post(
    "/provider-definitions",
    response_model=ProviderDefinitionItem,
    status_code=201,
)
async def create_provider_definition(
    request: Request,
    payload: CreateProviderDefinitionRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    services=Depends(get_services),
) -> ProviderDefinitionItem:
    """Create a custom OpenAI-compatible provider and its initial key.

    The new provider's Base URL becomes a destination: for the requests a route
    sends to the provider, and for the key stored with it. The signed-in
    administrator therefore confirms it (:func:`ask_then_confirm_administrator`),
    after every other check, so a request refused for another reason spends no
    sign-in attempt, and before the probe, so nothing is sent unconfirmed.
    ``ADMIN_TOKEN`` cannot confirm and is refused; a refused confirmation is
    audited as a failed ``provider_definition.create``.

    Without a key, the provider is a server that takes none (a vLLM or SGLang
    engine started without ``--api-key``, Ollama): it is probed, and its
    routes serve, without an ``Authorization`` header until a key is added on
    the Keys tab (``provider_routes._serves_without_keys``). Its definition
    records that (``serves_without_key``), and the first key row added for it
    clears it for good. The audit records ``provider_key_id`` as None.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not configured")
    if payload.adapter_kind not in SELF_SERVE_ADAPTER_KINDS:
        raise HTTPException(status_code=422, detail="adapter_kind is not supported")

    provider = _validate_provider_slug(payload.provider)
    if (
        provider in _config_managed_provider_names(_configured_provider_specs())
        or provider in dynamic_keys.get_known_providers()
    ):
        raise HTTPException(status_code=409, detail="provider is reserved or already registered")
    if _reserved_for_built_in_adapters(provider):
        raise HTTPException(
            status_code=409,
            detail=(
                f"The name {provider} is reserved for the gateway's built-in providers: "
                "a built-in adapter or the deployment's environment keys use it. "
                "Choose another name."
            ),
        )
    if await op_store.get_provider_definition(provider) is not None:
        raise HTTPException(status_code=409, detail="provider already exists")
    display_name = payload.display_name.strip()
    if not display_name:
        raise HTTPException(status_code=422, detail="display_name must not be blank")
    # Blank is no key: a server that takes none.
    api_key = (payload.api_key or "").strip()

    cleaned_base_url = await _validate_server_base_url(payload.default_base_url)
    _strip_chat_completions(cleaned_base_url)
    await _confirm_recording_refusal(
        request,
        op_store,
        payload.password,
        action="Adding a provider whose Base URL receives requests and the key stored for it",
        actor=actor,
        audited_as="provider_definition.create",
        provider=provider,
        details={
            "provider": provider,
            "display_name": display_name,
            "adapter_kind": payload.adapter_kind,
            "default_base_url": cleaned_base_url,
        },
    )
    await _probe_openai_compat(
        default_base_url=cleaned_base_url,
        api_key=api_key,
        probe_model_id=payload.probe_model_id,
    )

    # Created without a key is the one way a provider comes to serve without
    # one: recorded here, and cleared for good by the first key row added for
    # it (provider_routes._serves_without_keys).
    row = await op_store.upsert_provider_definition(
        provider=provider,
        display_name=display_name,
        adapter_kind=payload.adapter_kind,
        default_base_url=cleaned_base_url,
        created_by=admin_id,
        serves_without_key=not api_key,
    )
    key_id: str | None = None
    if api_key:
        try:
            key_id = await op_store.add_provider_key(
                provider=provider,
                api_key=api_key,
                label=payload.api_key_label or "Initial key",
                created_by=admin_id,
            )
        except Exception:
            # A provider created with a key is never kept without it: its
            # routes would refuse every request for want of the key.
            await op_store.delete_provider_definition(provider)
            raise
    provider_registry.register_provider_definition(row)
    # Re-creating a slug a built-in deletion disabled must not leave it
    # silently off: a fresh definition is an explicit decision to serve it.
    if await op_store.clear_provider_disabled(provider):
        resolver = getattr(services, "disabled_provider_resolver", None)
        if resolver is not None:
            resolver.clear_disabled(provider)
        try:
            await services.routing_reconciler.refresh_disabled_providers(op_store)
        except Exception:
            logger.debug("Could not refresh disabled providers in security gate", exc_info=True)
    # The definition holds this provider's name now. A name once given to a
    # built-in provider by this slug goes, so it cannot return should the slug
    # be built-in again.
    await op_store.delete_setting(display_name_setting_key(provider))
    # A newly known provider starts with no cached tier declarations, and
    # ``add_key_to_provider`` below reconciles against that cache — load first so a
    # reserved row for this slug (one that outlived an earlier definition) is
    # enforced from the start rather than after the next mutation or restart.
    await dynamic_keys.load_min_role_declarations_for_provider(op_store, provider)
    if api_key:
        dynamic_keys.add_key_to_provider(provider, api_key)

    await log_admin_action(
        op_store,
        action="provider_definition.create",
        actor=actor,
        target=AuditTarget.provider(provider),
        details={
            "provider": provider,
            "display_name": row.display_name,
            "adapter_kind": row.adapter_kind,
            "default_base_url": row.default_base_url,
            "provider_key_id": key_id,
            "serves_without_key": row.serves_without_key,
        },
    )

    models_by_provider = _models_by_provider(services)
    return await _build_provider_item(
        provider=provider,
        custom_row=row,
        config_spec=None,
        source="custom",
        op_store=op_store,
        models_by_provider=models_by_provider,
    )


async def _update_built_in_provider(
    provider: str,
    payload: UpdateProviderDefinitionRequest,
    *,
    admin_id: str,
    actor: AuditActor,
    op_store,
    services,
    config_specs: dict[str, ConfigProviderSpec],
) -> ProviderDefinitionItem:
    """Rename a built-in provider: its name is all this registry edits of one.

    The name is a ``site_settings`` row, which every backend process reads on
    its next request; the model catalog is not touched. A name typed back to
    the one the provider has without it removes the row, so the provider
    follows its catalog again. Each of its routes sets its own Base URL, edited
    in Routing, so a new Base URL is refused rather than stored where no route
    would read it.
    """
    if provider not in _registry_provider_names(config_specs) | _runtime_route_providers(services):
        raise HTTPException(status_code=404, detail="provider not found")
    config_spec = config_specs.get(provider)
    setting_key = display_name_setting_key(provider)
    stored = await op_store.get_setting(setting_key)
    current = await _build_provider_item(
        provider=provider,
        custom_row=None,
        config_spec=config_spec,
        source="built_in",
        op_store=op_store,
        models_by_provider=_merge_config_models_by_provider(
            _models_by_provider(services),
            config_specs,
        ),
        display_name_override=str((stored or {}).get("value") or "").strip() or None,
    )

    if (
        payload.default_base_url is not None
        and payload.default_base_url.strip() != current.default_base_url
    ):
        raise HTTPException(
            status_code=409,
            detail=(
                f"{current.display_name} is a built-in provider, and each of its routes sets "
                "its own Base URL. Change the Base URL on those routes in Routing."
            ),
        )
    display_name = current.display_name
    if payload.display_name is not None:
        display_name = payload.display_name.strip()
        if not display_name:
            raise HTTPException(status_code=422, detail="display_name must not be blank")
    if display_name == current.display_name:
        return current

    if display_name == _built_in_display_name(provider, config_spec):
        await op_store.delete_setting(setting_key)
    else:
        await op_store.set_setting(setting_key, display_name, "str", admin_id)
    await log_admin_action(
        op_store,
        action="provider_definition.update",
        actor=actor,
        target=AuditTarget.provider(provider),
        details={
            "provider": provider,
            "source": "built_in",
            "display_name": display_name,
            "previous_display_name": current.display_name,
        },
    )
    return current.model_copy(update={"display_name": display_name})


@router.patch(
    "/provider-definitions/{provider}",
    response_model=ProviderDefinitionItem,
)
async def update_provider_definition(
    request: Request,
    provider: str,
    payload: UpdateProviderDefinitionRequest,
    admin_id: str = Depends(verify_admin_access),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    services=Depends(get_services),
) -> ProviderDefinitionItem:
    """Update a provider in the registry.

    A custom provider's name and Base URL are its definition's; a new Base URL
    is probed first and refused while models route to the provider. A built-in
    provider, one that code or the model catalog declares or that only live
    routes name, can only be renamed (see ``_update_built_in_provider``).

    The provider's stored keys survive a new Base URL, and the definition's
    Base URL is one of the origins a route save may send them to without
    confirmation (``provider_routes._origins_given_keys``). So a new Base URL
    is confirmed by the signed-in administrator before it is probed or saved
    (:func:`ask_then_confirm_administrator`): asked for with 403
    ``ADMIN_CONFIRMATION_REQUIRED`` when the request carries no ``password``,
    and refused for ``ADMIN_TOKEN``, which cannot confirm. A rename alone
    needs no confirmation.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not configured")

    provider_slug = _validate_provider_slug(provider)
    config_specs = _configured_provider_specs()
    row = await op_store.get_provider_definition(provider_slug)
    # Classified as the list classifies it: a definition row is a custom
    # provider unless code or the catalog owns the slug.
    if row is None or _is_config_managed_provider(provider_slug, config_specs):
        if row is not None and provider_slug in config_route_provider_labels(config_specs):
            # Boot keeps such a definition (see apply_provider_definitions_at_boot),
            # and the analytics views name a custom provider by its definition, so
            # a name stored here would show in this registry and nowhere else.
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{provider_slug} is both a custom provider and a route provider label "
                    "in the model catalog, so a new name would not show everywhere. "
                    "Rename the route label in the catalog first."
                ),
            )
        return await _update_built_in_provider(
            provider_slug,
            payload,
            admin_id=admin_id,
            actor=actor,
            op_store=op_store,
            services=services,
            config_specs=config_specs,
        )

    display_name = row.display_name
    if payload.display_name is not None:
        display_name = payload.display_name.strip()
        if not display_name:
            raise HTTPException(status_code=422, detail="display_name must not be blank")

    cleaned_base_url = row.default_base_url
    base_url_changed = False
    if payload.default_base_url is not None:
        cleaned_base_url = await _validate_server_base_url(payload.default_base_url)
        _strip_chat_completions(cleaned_base_url)
        base_url_changed = cleaned_base_url != row.default_base_url

    def refuse_while_routed() -> None:
        models = _merge_config_models_by_provider(
            _models_by_provider(services),
            config_specs,
        ).get(provider_slug, set())
        if models:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{row.display_name} is used by {len(models)} model(s). "
                    "Update those routes in Routing before changing the provider Base URL."
                ),
            )

    if base_url_changed:
        refuse_while_routed()
        # The key is the one the new Base URL is probed with, and optional: a
        # server that takes no key is probed without one.
        if not payload.probe_model_id:
            raise HTTPException(
                status_code=422,
                detail="probe_model_id is required when changing Base URL",
            )
        # Last of the checks, so a request refused for another reason spends no
        # sign-in attempt; before the probe, so nothing is sent unconfirmed.
        await ask_then_confirm_administrator(
            request,
            op_store,
            payload.password,
            action=f"Changing where {row.display_name} and its stored API keys are sent",
        )
        await _probe_openai_compat(
            default_base_url=cleaned_base_url,
            api_key=payload.api_key,
            probe_model_id=payload.probe_model_id,
        )
        # The probe can take half a minute, in which a route may have been added.
        refuse_while_routed()

    updated = await op_store.update_provider_definition(
        row,
        display_name=display_name,
        default_base_url=cleaned_base_url,
        updated_by=admin_id,
    )
    if updated is None:
        # Deleted or edited meanwhile: writing the row as it was read would
        # bring the provider back, or undo the other edit.
        if await op_store.get_provider_definition(provider_slug) is None:
            raise HTTPException(status_code=404, detail="provider not found")
        raise HTTPException(
            status_code=409,
            detail=f"{row.display_name} was changed meanwhile. Reload before saving.",
        )
    provider_registry.register_provider_definition(updated)
    # Re-activating a provider makes it known again, and unregistering it earlier
    # dropped its cached declarations while its key rows (and their tiers) survived.
    # Reload so the reservations are visible to the admin views and applied to any
    # pool this provider gets next.
    await dynamic_keys.load_min_role_declarations_for_provider(op_store, provider_slug)

    await log_admin_action(
        op_store,
        action="provider_definition.update",
        actor=actor,
        target=AuditTarget.provider(provider_slug),
        details={
            "provider": provider_slug,
            "display_name": updated.display_name,
            "default_base_url": updated.default_base_url,
            "base_url_changed": base_url_changed,
        },
    )

    models_by_provider = _merge_config_models_by_provider(
        _models_by_provider(services),
        config_specs,
    )
    return await _build_provider_item(
        provider=provider_slug,
        custom_row=updated,
        config_spec=None,
        source="custom",
        op_store=op_store,
        models_by_provider=models_by_provider,
    )


async def _delete_provider_keys(op_store, provider: str) -> int:
    """Delete the provider's keys; 409 while a Nimbus engine is bound to one."""
    try:
        deleted = await op_store.delete_provider_keys_for_provider(provider)
    except nimbus_routes.NimbusRouteConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    # A routing refresh that read the keys before must not publish them after.
    dynamic_keys.count_admin_key_change(provider)
    return deleted


@router.delete(
    "/provider-definitions/{provider}",
    response_model=DeleteProviderDefinitionResponse,
)
async def delete_provider_definition(
    request: Request,
    provider: str,
    payload: DeleteProviderDefinitionRequest | None = Body(None),
    actor: AuditActor = Depends(get_admin_audit_actor),
    op_store=Depends(get_operational_store),
    services=Depends(get_services),
) -> DeleteProviderDefinitionResponse:
    """Delete a provider definition, its stored keys, and its catalog routes.

    A custom provider must be unused, as before. A built-in (config-managed)
    provider is removed from the stored model catalog instead: its routes are
    dropped, models left without a route are dropped with them and with what
    Admin stored for them, its stored keys and any name given to it here are
    deleted, and it is disabled so live routing stops using it at once. The
    catalog edit is what makes the removal survive a restart. It is refused
    with 409 while a model that would be dropped has a route on another
    provider (:func:`_refuse_dropping_models_with_other_routes`).

    Removing a built-in provider rewrites ``MODEL_CATALOG``, which the
    Settings tab changes only once the administrator confirms, so it is
    confirmed first too (:func:`ask_then_confirm_administrator`): asked for
    with 403 ``ADMIN_CONFIRMATION_REQUIRED`` when the request carries no
    ``password`` (in the optional JSON body), and refused for ``ADMIN_TOKEN``,
    which cannot confirm. A refused confirmation is audited. Deleting an unused
    custom provider needs no confirmation.
    """
    if not op_store:
        raise HTTPException(status_code=500, detail="Database not configured")

    provider_slug = _validate_provider_slug(provider)
    config_specs = _configured_provider_specs()
    row = await op_store.get_provider_definition(provider_slug)

    if not _is_config_managed_provider(provider_slug, config_specs):
        if row is None:
            raise HTTPException(status_code=404, detail="provider not found")
        models = _merge_config_models_by_provider(
            _models_by_provider(services),
            config_specs,
        ).get(provider_slug, set())
        if models:
            raise HTTPException(
                status_code=409,
                detail=(
                    f"{row.display_name} is used by {len(models)} model(s). "
                    "Remove those routes in Routing before deleting this provider."
                ),
            )
        deleted_keys = await _delete_provider_keys(op_store, provider_slug)
        deleted = await op_store.delete_provider_definition(provider_slug)
        if not deleted:
            raise HTTPException(status_code=404, detail="provider not found")
        provider_registry.unregister_provider_definition(provider_slug)
        await log_admin_action(
            op_store,
            action="provider_definition.delete",
            actor=actor,
            target=AuditTarget.provider(provider_slug),
            details={
                "provider": provider_slug,
                "display_name": row.display_name,
                "deleted_keys": deleted_keys,
            },
        )
        return DeleteProviderDefinitionResponse(provider=provider_slug, deleted_keys=deleted_keys)

    display_name = row.display_name if row is not None else _display_name(provider_slug)
    # Before the catalog is rewritten: the store refuses such a delete too, but
    # by then the routes are gone and the provider is disabled.
    pinned = nimbus_routes.pinned_keys(await nimbus_routes.load(op_store))
    if pinned and any(key.id in pinned for key in await op_store.list_provider_keys(provider_slug)):
        raise HTTPException(
            status_code=409,
            detail="Unbind the provider's API keys from their Nimbus engines first",
        )
    # Checked again in the transaction that edits the catalog.
    await _refuse_dropping_models_with_other_routes(
        op_store, provider_slug, _catalog_without_provider(provider_slug)[3]
    )
    # Confirmed before anything is written.
    await _confirm_recording_refusal(
        request,
        op_store,
        payload.password if payload is not None else None,
        action="Deleting a built-in provider and its routes from the model catalog",
        actor=actor,
        audited_as="provider_definition.delete",
        provider=provider_slug,
        details={"provider": provider_slug, "display_name": display_name, "source": "built_in"},
    )
    # Built-in: remove the catalog routes first, so a refused catalog write
    # leaves keys, routing, and the registry untouched. Disable immediately
    # after that write, before anything else can fail, so the provider stops
    # serving even if a later step raises; every later step is idempotent,
    # so a retry converges.
    (
        removed_routes,
        removed_models,
        removed_model_ids,
    ) = await _remove_provider_from_catalog_with_models(
        provider_slug, op_store=op_store, updated_by=actor.id or "admin_token"
    )
    await op_store.set_provider_disabled(provider_slug, actor.id)
    reconciler = services.routing_reconciler
    reconciler.security_gate.observe_disabled_providers(
        frozenset({provider_slug}),
        local_fence=True,
    )
    resolver = getattr(services, "disabled_provider_resolver", None)
    if resolver is not None:
        resolver.set_disabled(provider_slug)
    deleted_keys = await _delete_provider_keys(op_store, provider_slug)
    with contextlib.suppress(Exception):
        await dynamic_keys.reconcile_db_keys(op_store)
    await op_store.delete_setting(display_name_setting_key(provider_slug))
    if row is not None:
        await op_store.delete_provider_definition(provider_slug)
        provider_registry.unregister_provider_definition(provider_slug)
    from serving.routing_runtime.refresh import model_router_transition_lock

    for mid in removed_model_ids:
        canonical_mid = reconciler.canonical_model_id(mid)
        async with model_router_transition_lock(services, canonical_mid):
            await reconciler.retire_catalog_model_and_cleanup_visibility(
                canonical_mid,
                op_store=op_store,
            )
    for mid in list(reconciler.live_table.all_bundles()):
        await reconciler.reconcile_after_committed_write(mid, op_store=op_store)

    await log_admin_action(
        op_store,
        action="provider_definition.delete",
        actor=actor,
        target=AuditTarget.provider(provider_slug),
        details={
            "provider": provider_slug,
            "display_name": display_name,
            "deleted_keys": deleted_keys,
            "source": "built_in",
            "removed_routes": removed_routes,
            "removed_models": removed_models,
        },
    )
    return DeleteProviderDefinitionResponse(
        provider=provider_slug,
        deleted_keys=deleted_keys,
        removed_routes=removed_routes,
        removed_models=removed_models,
    )
