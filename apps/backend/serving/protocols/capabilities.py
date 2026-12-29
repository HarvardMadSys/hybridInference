"""Three-tier protocol capability gating for Anthropic Messages routing.

Classifies Anthropic Messages request features into three tiers so mixed-protocol
pools (combining OpenAI-compatible engines such as SGLang/OpenRouter with native
Anthropic routes) maximize route coverage without silently dropping features
that require a native Anthropic upstream:

- **Tier 1 — Soft Hints**: ``cache_control`` on ``system``, ``messages``, or
  ``tools``. NEVER excludes OpenAI/SGLang routes; native routes receive them
  verbatim while OpenAI translation strips them on that attempt's copy.
- **Tier 2 — Translatable / Capability-Scoped**: input ``modalities``,
  ``reasoning_scope``, ``output_config.format`` JSON schema (requiring a
  native route or an OpenAI route advertising ``supports_structured_output``),
  and unstripped verifiable ``thinking.signature`` / ``redacted_thinking``
  (recorded in ``soft_hints``: pure-OpenAI pools continue serving via
  translation that keeps thinking text and drops signatures, while mixed pools
  prefer eligible native Anthropic routes when available).
- **Tier 3 — Native-Only Hard Gate**: unreadable ``document`` blocks
  (PDF/URL/Files API via :func:`has_unreadable_document`), ``citations``,
  and Anthropic built-in server tools (``tool.type`` not in ``(None, "custom")``).
  Restricts ``endpoint_scope`` to ``native_format != "openai"`` routes;
  returns 400 when zero enabled routes can serve it, or 503 when enabled native
  routes exist but none are currently available.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from routing.endpoints import endpoint_id_for_adapter
from routing.routers import adapter_supports_modalities
from serving.adapters.anthropic import unbilled_work_refusal
from serving.adapters.anthropic_translator import has_unreadable_document
from serving.schemas import message_modalities

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping, Sequence

__all__ = [
    "CapabilityDecision",
    "CapabilityRefusal",
    "CapabilityRequirements",
    "ProtocolCapabilityGate",
    "has_anthropic_server_tools",
    "has_cache_control",
    "has_citations",
    "has_output_config_format",
    "has_verifiable_thinking_signature",
]


@dataclass(frozen=True, slots=True)
class CapabilityRefusal:
    """Pre-dispatch refusal produced by :class:`ProtocolCapabilityGate`."""

    status: int
    message: str
    error_code: str


@dataclass(frozen=True, slots=True)
class CapabilityRequirements:
    """Three-tier protocol features detected on one Anthropic Messages body."""

    soft_hints: frozenset[str] = frozenset()
    modalities: frozenset[str] = frozenset()
    requires_structured_output: bool = False
    native_only_reasons: tuple[str, ...] = ()
    has_unreadable_document: bool = False

    @property
    def requires_native(self) -> bool:
        """Whether at least one Tier-3 native-only feature is present."""
        return bool(self.native_only_reasons)


@dataclass(frozen=True, slots=True)
class CapabilityDecision:
    """Result of gating a model's routes against a request's protocol needs."""

    requirements: CapabilityRequirements
    endpoint_scope: frozenset[str] | None
    refusal: CapabilityRefusal | None = None


def _modality_phrase(modalities: Iterable[str]) -> str:
    names = sorted(modalities) or ["non-text"]
    if len(names) == 1:
        return names[0]
    return ", ".join(names[:-1]) + " and " + names[-1]


def _unsupported_modality_message(model_id: str, modalities: Iterable[str]) -> str:
    return (
        f"Model '{model_id}' has no enabled route that accepts {_modality_phrase(modalities)} input"
    )


def _unreadable_document_message(model_id: str) -> str:
    return (
        f"Model '{model_id}' reads documents as text only, not from a PDF, URL or file source: "
        "send the document's text instead"
    )


def _native_only_message(model_id: str, reqs: CapabilityRequirements) -> str:
    if reqs.has_unreadable_document:
        return _unreadable_document_message(model_id)
    reason_labels = {
        "citations": "citations",
        "server_tools": "Anthropic built-in tools",
        "thinking_signature": "signed thinking blocks",
    }
    labels = [reason_labels.get(r, r) for r in reqs.native_only_reasons]
    joined = ", ".join(labels) if labels else "native Anthropic features"
    return f"Model '{model_id}' has no enabled native Anthropic route that supports {joined}"


def has_cache_control(body: Mapping[str, Any]) -> bool:
    """Return whether Tier-1 ``cache_control`` hints appear on system, messages, or tools."""
    if body.get("cache_control") is not None:
        return True
    system = body.get("system")
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and block.get("cache_control") is not None:
                return True
    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and block.get("cache_control") is not None:
                        return True
    tools = body.get("tools")
    if isinstance(tools, list):
        for tool in tools:
            if isinstance(tool, dict) and tool.get("cache_control") is not None:
                return True
    return False


def has_output_config_format(body: Mapping[str, Any]) -> bool:
    """Return whether ``output_config.format`` structured output schema is requested."""
    output_cfg = body.get("output_config")
    return isinstance(output_cfg, dict) and output_cfg.get("format") is not None


def _is_valid_output_config_format(body: Mapping[str, Any]) -> bool:
    """Return whether ``output_config.format`` is a valid Anthropic/OpenAI json_schema spec."""
    output_cfg = body.get("output_config")
    if not isinstance(output_cfg, dict):
        return False
    fmt = output_cfg.get("format")
    return (
        isinstance(fmt, dict)
        and fmt.get("type") == "json_schema"
        and isinstance(fmt.get("schema"), dict)
    )


def _is_translatable_output_format(body: Mapping[str, Any]) -> bool:
    """Return whether ``output_config.format`` can be translated to OpenAI ``response_format``."""
    return _is_valid_output_config_format(body)


def _citations_enabled(value: Any) -> bool:
    if value is None or value is False:
        return False
    if isinstance(value, dict):
        if not value:
            return False
        return value.get("enabled") is not False
    return bool(value)


def has_citations(body: Mapping[str, Any]) -> bool:
    """Return whether any block (or top-level field) enables Anthropic ``citations``."""
    if _citations_enabled(body.get("citations")):
        return True
    system = body.get("system")
    if isinstance(system, list):
        for block in system:
            if isinstance(block, dict) and _citations_enabled(block.get("citations")):
                return True
    messages = body.get("messages")
    if isinstance(messages, list):
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            content = msg.get("content")
            if isinstance(content, list):
                for block in content:
                    if isinstance(block, dict) and _citations_enabled(block.get("citations")):
                        return True
    return False


def has_anthropic_server_tools(body: Mapping[str, Any]) -> bool:
    """Return whether ``tools`` declares an Anthropic built-in tool (``type`` not None/'custom')."""
    tools = body.get("tools")
    if not isinstance(tools, list):
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        tool_type = tool.get("type")
        if tool_type not in (None, "custom"):
            return True
    return False


def has_verifiable_thinking_signature(body: Mapping[str, Any]) -> bool:
    """Return whether assistant history carries an unstripped verifiable thinking signature."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return False
    for msg in messages:
        if not isinstance(msg, dict) or msg.get("role") != "assistant":
            continue
        content = msg.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "thinking":
                sig = block.get("signature")
                if isinstance(sig, str) and bool(sig.strip()):
                    return True
            elif btype == "redacted_thinking" and bool(block.get("data")):
                return True
    return False


class ProtocolCapabilityGate:
    """Evaluates 3-tier Anthropic Messages capabilities against a model's routes."""

    @staticmethod
    def analyze(
        body: Mapping[str, Any],
        *,
        foreign_thinking_stripped: bool = False,
    ) -> CapabilityRequirements:
        """Inspect *body* and classify Tier-1 hints, Tier-2 translatables, and Tier-3 gates."""
        soft_hints: set[str] = set()
        if has_cache_control(body):
            soft_hints.add("cache_control")

        modalities = message_modalities(dict(body))
        requires_structured_output = has_output_config_format(body)

        native_reasons: list[str] = []
        unreadable_doc = has_unreadable_document(dict(body))
        if unreadable_doc:
            native_reasons.append("unreadable_document")
        if has_citations(body):
            native_reasons.append("citations")
        if has_anthropic_server_tools(body):
            native_reasons.append("server_tools")
        if not foreign_thinking_stripped and has_verifiable_thinking_signature(body):
            soft_hints.add("thinking_signature")

        return CapabilityRequirements(
            soft_hints=frozenset(soft_hints),
            modalities=modalities,
            requires_structured_output=requires_structured_output,
            native_only_reasons=tuple(native_reasons),
            has_unreadable_document=unreadable_doc,
        )

    def evaluate(
        self,
        body: dict[str, Any],
        *,
        model_id: str,
        enabled_adapters: Sequence[Any],
        eligible_adapters: Sequence[Any],
        base_scope: frozenset[str] | None = None,
        extra_headers: dict[str, str] | None = None,
        foreign_thinking_stripped: bool = False,
    ) -> CapabilityDecision:
        """Compute narrowed ``endpoint_scope`` or an up-front 400/503 refusal.

        Args:
            body: Pristine pre-sanitization Anthropic request body.
            model_id: Caller-facing model name (for refusal messages).
            enabled_adapters: Routes with runtime weight > 0 (ignoring circuit state).
            eligible_adapters: Routes currently admitted (weight > 0, circuit closed).
            base_scope: Optional upstream restriction (e.g. ``reasoning_scope``).
            extra_headers: Forwarded Anthropic headers (for ``unbilled_work_refusal``).
            foreign_thinking_stripped: True if ``auto_mode`` will strip foreign thinking.
        """
        reqs = self.analyze(body, foreign_thinking_stripped=foreign_thinking_stripped)

        def _in_scope(adapters: Sequence[Any]) -> list[Any]:
            if base_scope is None:
                return list(adapters)
            return [a for a in adapters if endpoint_id_for_adapter(a) in base_scope]

        enabled_pool = _in_scope(enabled_adapters)
        eligible_pool = _in_scope(eligible_adapters)
        narrowed = False

        # Validate output_config.format shape up front before any route claim or
        # irreversible RouteWise quota reservation (invalid schemas fail with 400
        # on both native Anthropic and OpenAI-compatible upstreams).
        if reqs.requires_structured_output and not _is_valid_output_config_format(body):
            return CapabilityDecision(
                requirements=reqs,
                endpoint_scope=frozenset(),
                refusal=CapabilityRefusal(
                    status=400,
                    message=(
                        "Invalid output_config.format: expected "
                        "{'type': 'json_schema', 'schema': {...}}"
                    ),
                    error_code="invalid_request",
                ),
            )

        # Tier 3: Native-Only Hard Gate.
        if reqs.requires_native:
            enabled_native = [
                a for a in enabled_pool if getattr(a, "native_format", "openai") != "openai"
            ]
            if not enabled_native:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=400,
                        message=_native_only_message(model_id, reqs),
                        error_code="invalid_request",
                    ),
                )
            # Check unbilled work up front before route claim so paid server tools
            # (or unpriced options) fail with a 400 rather than claiming a route.
            if any(getattr(a, "native_format", None) == "anthropic" for a in enabled_native) and (
                unbillable := unbilled_work_refusal(body, extra_headers)
            ):
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=400,
                        message=unbillable,
                        error_code="invalid_request",
                    ),
                )
            eligible_native = [
                a for a in eligible_pool if getattr(a, "native_format", "openai") != "openai"
            ]
            if not eligible_native:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=503,
                        message=f"No provider is currently available for model '{model_id}'",
                        error_code="no_provider_available",
                    ),
                )
            enabled_pool = enabled_native
            eligible_pool = eligible_native
            narrowed = True

        # Tier 2: Translatable / capability-scoped checks.
        if reqs.modalities:
            enabled_mod = [
                a for a in enabled_pool if adapter_supports_modalities(a, reqs.modalities)
            ]
            if not enabled_mod:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=400,
                        message=_unsupported_modality_message(model_id, reqs.modalities),
                        error_code="unsupported_modality",
                    ),
                )
            eligible_mod = [
                a for a in eligible_pool if adapter_supports_modalities(a, reqs.modalities)
            ]
            if not eligible_mod:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=503,
                        message=f"No provider is currently available for model '{model_id}'",
                        error_code="no_provider_available",
                    ),
                )
            enabled_pool = enabled_mod
            eligible_pool = eligible_mod

        if reqs.requires_structured_output:
            translatable_schema = _is_translatable_output_format(body)

            def _supports_schema(adapter: Any) -> bool:
                if getattr(adapter, "native_format", "openai") != "openai":
                    return True
                return translatable_schema and bool(
                    getattr(getattr(adapter, "config", None), "supports_structured_output", False)
                )

            enabled_so = [a for a in enabled_pool if _supports_schema(a)]
            if not enabled_so:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=400,
                        message=(
                            f"Model '{model_id}' has no enabled route that supports "
                            "output_config.format structured output"
                        ),
                        error_code="invalid_request",
                    ),
                )
            eligible_so = [a for a in eligible_pool if _supports_schema(a)]
            if not eligible_so:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=503,
                        message=f"No provider is currently available for model '{model_id}'",
                        error_code="no_provider_available",
                    ),
                )
            enabled_pool = enabled_so
            eligible_pool = eligible_so
            narrowed = True

        # Top-level ``reasoning_effort`` is an OpenAI-dialect gateway alias not
        # accepted by native Anthropic passthrough (not in ``_FORWARDED_FIELDS``).
        # When no Tier-3 native-only feature requires native and OpenAI routes
        # are enabled in a mixed pool, narrow to OpenAI routes rather than
        # failing with native Anthropic's unbilled-field 400.
        if (
            not reqs.requires_native
            and body.get("reasoning_effort") is not None
            and any(getattr(a, "native_format", "openai") == "openai" for a in enabled_pool)
        ):
            enabled_oai = [
                a for a in enabled_pool if getattr(a, "native_format", "openai") == "openai"
            ]
            eligible_oai = [
                a for a in eligible_pool if getattr(a, "native_format", "openai") == "openai"
            ]
            if not eligible_oai:
                return CapabilityDecision(
                    requirements=reqs,
                    endpoint_scope=frozenset(),
                    refusal=CapabilityRefusal(
                        status=503,
                        message=f"No provider is currently available for model '{model_id}'",
                        error_code="no_provider_available",
                    ),
                )
            enabled_pool = enabled_oai
            eligible_pool = eligible_oai
            narrowed = True

        # Soft native preference for historical signed thinking / redacted_thinking:
        # pure-OpenAI pools keep serving via translation (#2137 keeps thinking
        # text and drops signatures), while mixed pools prefer eligible native
        # Anthropic routes when available.
        if "thinking_signature" in reqs.soft_hints and any(
            getattr(a, "native_format", "openai") == "openai" for a in enabled_pool
        ):
            eligible_native = [
                a for a in eligible_pool if getattr(a, "native_format", "openai") != "openai"
            ]
            if eligible_native:
                enabled_pool = [
                    a for a in enabled_pool if getattr(a, "native_format", "openai") != "openai"
                ]
                eligible_pool = eligible_native
                narrowed = True

        # Up-front unbilled-work check whenever any native Anthropic route is in play.
        if any(getattr(a, "native_format", None) == "anthropic" for a in enabled_pool) and (
            unbillable := unbilled_work_refusal(body, extra_headers)
        ):
            return CapabilityDecision(
                requirements=reqs,
                endpoint_scope=frozenset(),
                refusal=CapabilityRefusal(
                    status=400,
                    message=unbillable,
                    error_code="invalid_request",
                ),
            )

        if narrowed:
            scope = frozenset(endpoint_id_for_adapter(a) for a in enabled_pool)
            if base_scope is not None:
                scope = scope & base_scope
            return CapabilityDecision(requirements=reqs, endpoint_scope=scope, refusal=None)
        return CapabilityDecision(requirements=reqs, endpoint_scope=base_scope, refusal=None)
