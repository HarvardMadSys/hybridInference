"""Read the caller's reasoning controls before protocol translation or model defaults."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

if TYPE_CHECKING:
    from collections.abc import Mapping


class InvalidReasoning(ValueError):
    """Conflicting controls. Messages name only protocol fields, never user values."""


@dataclass(frozen=True, slots=True)
class ReasoningIntent:
    """A request's public choice, independent of the selected model and its adapters."""

    mode: Literal["auto", "off", "effort", "on", "adaptive"] = "auto"
    effort: str | None = None
    budget_tokens: int | None = None
    source_fields: tuple[str, ...] = ()

    @property
    def is_explicit(self) -> bool:
        """Whether the caller, rather than a candidate default, supplied a control."""
        return self.mode != "auto"


class NativeOutputEffortConflict(InvalidReasoning):
    """Claude Code combines output effort and disabled thinking on native Messages.

    The pair cannot be translated into a single reasoning effort. Only a
    native Anthropic passthrough can preserve both fields unchanged.
    """

    intent = ReasoningIntent("off", source_fields=("thinking.type", "output_config.effort"))


def _field(body: Mapping[str, Any], name: str, key: str) -> Any:
    group = body.get(name)
    return group.get(key) if isinstance(group, dict) else None


def parse_reasoning(
    body: Mapping[str, Any], surface: Literal["chat", "messages", "responses"]
) -> ReasoningIntent:
    """Collect only the named surface's controls, without retaining or rewriting its body.

    Leave provider-specific extensions and the validation of allowed levels to
    their existing protocols. An effort can accompany a positive budget or
    adaptive thinking. Neither can accompany an explicit switch-off.
    """
    sources: list[str] = []
    efforts: set[str] = set()
    off = on = adaptive = False
    budget = None
    if surface == "responses":
        levels = [("reasoning.effort", _field(body, "reasoning", "effort"))]
    else:
        levels = [("reasoning_effort", body.get("reasoning_effort"))]
        if surface == "messages":
            levels.append(("output_config.effort", _field(body, "output_config", "effort")))
        kind = _field(body, "thinking", "type")
        if kind in ("disabled", "enabled", "adaptive"):
            sources.append("thinking.type")
            off = kind == "disabled"
            on = not off
            adaptive = kind == "adaptive"
        tokens = _field(body, "thinking", "budget_tokens")
        if type(tokens) is int and tokens > 0:
            sources.append("thinking.budget_tokens")
            budget = tokens
            on = True
        if surface == "chat":
            for key in ("thinking", "enable_thinking"):
                template = _field(body, "chat_template_kwargs", key)
                if isinstance(template, bool):
                    sources.append(f"chat_template_kwargs.{key}")
                    off |= not template
                    on |= template

    for name, value in levels:
        if value is None:
            continue
        if not isinstance(value, str) or not value:
            raise InvalidReasoning(f"{name} must be a non-empty string")
        sources.append(name)
        if value == "none":
            off = True
        else:
            efforts.add(value)
            on = True

    if (off and on) or len(efforts) > 1:
        message = "Conflicting reasoning controls: " + ", ".join(sources)
        if (
            surface == "messages"
            and off
            and efforts
            and budget is None
            and body.get("reasoning_effort") is None
        ):
            raise NativeOutputEffortConflict(message)
        raise InvalidReasoning(message)
    fields = tuple(sources)
    if off:
        return ReasoningIntent("off", source_fields=fields)
    effort = next(iter(efforts), None)
    if adaptive:
        return ReasoningIntent("adaptive", effort, budget, fields)
    if effort is not None:
        return ReasoningIntent("effort", effort, budget, fields)
    if on:
        return ReasoningIntent("on", budget_tokens=budget, source_fields=fields)
    return ReasoningIntent()
