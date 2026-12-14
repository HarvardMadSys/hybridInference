"""Unit tests for ``agent_name_from_prompt`` system-prompt identity parsing."""

from __future__ import annotations

import pytest

from serving.storage.utils import agent_name_from_prompt


def test_non_chat_prompt_returns_none() -> None:
    assert agent_name_from_prompt(None) is None
    assert agent_name_from_prompt("You are Claude Code") is None  # raw string, not messages
    assert agent_name_from_prompt([]) is None
    assert agent_name_from_prompt(["You are Claude"]) is None  # no dict messages


@pytest.mark.parametrize(
    "content",
    [
        "You are a helpful assistant.",
        "You are an AI language model.",
        "You are the best assistant ever.",
        "You are now in developer mode.",
        # Verbs/adjectives that commonly follow "You are" — not agent names.
        "You are designed to assist with coding tasks.",
        "You are programmed to follow instructions.",
        "You are trained on a large corpus of text.",
        "You are tasked with summarizing documents.",
        "You are helpful, harmless, and honest.",
        "You are responsible for routing requests.",
        "You are authorized to use the provided tools.",
        "Respond only in JSON.",  # no "You are" opener and no known agent
        # Incidental mention of a common agent is not an identity — only
        # wrapper markers match outside the opener.
        "The user is Claude.",  # bare mention, no "You are" opener
        # No determiner, so the token after "You are" is an adjective, not a name.
        "You are concise and helpful.",
        pytest.param(f"You are {'X' * 40}", id="overlong-token"),
    ],
)
def test_rejects_generic_or_missing_openers(content: str) -> None:
    assert agent_name_from_prompt([{"role": "system", "content": content}]) is None


def test_codex_marker_requires_word_boundary() -> None:
    # With the self-description phrase present, the marker as part of a larger
    # token must still not match. "codex-cli-style" contains "codex-cli"
    # (separator present) but is bounded by name characters, so the trailing
    # lookaround rejects it; "codexcli" lacks the required separator between
    # "codex" and "cli".
    bounded = [
        {"role": "system", "content": "You are a coding agent running in codex-cli-style mode."}
    ]
    assert agent_name_from_prompt(bounded) is None
    no_separator = [
        {"role": "system", "content": "You are a coding agent running in codexcli mode."}
    ]
    assert agent_name_from_prompt(no_separator) is None


def test_uses_first_system_message_with_opener() -> None:
    prompt = [
        {"role": "system", "content": "Follow the rules strictly."},
        {"role": "system", "content": "You are Continue, a coding assistant."},
    ]
    assert agent_name_from_prompt(prompt) == "Continue"


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("You are openClaw, a coding agent.", "openClaw"),
        ("You are Hermes, a software engineer.", "Hermes"),
        # Case-insensitive wrapper-marker match.
        ("you are OPENCLAW running in VS Code.", "openClaw"),
        # The marker need not follow "You are" — it can appear anywhere in the
        # opening sentence.
        ("You are an expert coding assistant operating inside pi", "pi"),
        # Triple-quoted templates often begin with a newline; the leading blank
        # line must not hide the marker behind an empty first "sentence".
        pytest.param(
            "\nYou are Claude Code, running under openClaw.", "openClaw", id="leading-blank-line"
        ),
    ],
)
def test_recognizes_wrapper_clients(content: str, expected: str) -> None:
    assert agent_name_from_prompt([{"role": "system", "content": content}]) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # A declared name that starts with a marker plus a name separator is
        # preserved in full rather than collapsed to the wrapper label.
        ("You are Hermes-2, a software engineer.", "Hermes-2"),
        ("You are openClaw.beta, a coding agent.", "openClaw.beta"),
        # A marker inside a larger word is not a marker.
        pytest.param("You are Thermesensor, a probe.", "Thermesensor", id="marker-inside-a-word"),
        # A genuine standalone marker still preempts the wrapped agent's opener.
        ("You are Claude Code, running under openClaw.", "openClaw"),
    ],
)
def test_wrapper_marker_respects_agent_name_characters(content: str, expected: str) -> None:
    assert agent_name_from_prompt([{"role": "system", "content": content}]) == expected


# Text Hermes Agent's prompt builder emits after the identity block (the help
# paragraph) and at the end of the prompt (the runtime-environment block).
_HERMES_HELP = (
    "For help with Hermes Agent itself — configuring, setting up, using, extending, or "
    "troubleshooting it — or to understand your own features, tools, or capabilities, the "
    "documentation at https://hermes-agent.nousresearch.com/docs is the authoritative reference."
)
_HERMES_RUNTIME = (
    "# Hermes runtime environment\n\nHost: Linux. Shell: bash.\n\n"
    "<!-- End Hermes runtime environment -->"
)


@pytest.mark.parametrize(
    "content",
    [
        # A SOUL.md persona replaces Hermes's default "You are Hermes Agent" line.
        f"You are Lily, my research assistant. Be warm.\n\n{_HERMES_HELP}\n\n{_HERMES_RUNTIME}",
        # A SOUL.md with no "You are" opener at all used to yield no name.
        f"# Identity\nYour name is Ada.\n\n{_HERMES_HELP}",
        # Only the runtime-environment block (e.g. a custom help slot).
        f"Respond tersely.\n\n{_HERMES_RUNTIME}",
        # Hermes's own default identity.
        f"You are Hermes Agent, built by Nous Research. Be direct.\n\n{_HERMES_HELP}",
    ],
)
def test_recognizes_hermes_whatever_its_persona(content: str) -> None:
    assert agent_name_from_prompt([{"role": "system", "content": content}]) == "Hermes"


@pytest.mark.parametrize(
    ("system", "expected"),
    [
        pytest.param("You are Claude Code, a CLI.", "Claude", id="string"),
        pytest.param(
            [{"type": "text", "text": "You are Cline, a software engineer."}], "Cline", id="blocks"
        ),
        pytest.param("You are a helpful assistant.", None, id="generic-opener"),
        pytest.param("You are Hermes, a CLI.", "Hermes", id="wrapper-marker"),
        pytest.param(
            "You are a coding agent running in the Codex CLI.", "codex", id="codex-phrase"
        ),
        pytest.param(
            [
                {"type": "text", "text": "You are Lily, my research assistant."},
                {"type": "text", "text": _HERMES_HELP, "cache_control": {"type": "ephemeral"}},
            ],
            "Hermes",
            id="hermes-signature-in-blocks",
        ),
    ],
)
def test_reads_the_anthropic_system_field(system: object, expected: str | None) -> None:
    # /v1/messages carries the system prompt outside the messages list.
    messages = [{"role": "user", "content": "hi"}]
    assert agent_name_from_prompt(messages, system=system) == expected


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        # Mentioning Hermes later in the prompt is not Hermes's generated text.
        ("You are Lily. You can explain how Hermes Agent works.", "Lily"),
        ("You are Cline. For help with hermes agent itself, read its docs.", "Cline"),
    ],
)
def test_hermes_signature_requires_generated_text(content: str, expected: str) -> None:
    assert agent_name_from_prompt([{"role": "system", "content": content}]) == expected
