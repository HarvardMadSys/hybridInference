"""Bounded token estimates: exact for short prompts, sampled and cheap for long ones."""

from __future__ import annotations

import argparse
import asyncio
import collections
import inspect
import json
import random
import re
import statistics
import threading
from typing import Any

import pytest

from serving.utils import tokens
from serving.utils.tokens import (
    INLINE_ESTIMATE_MAX_CHARS,
    estimate_prompt_tokens,
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
    run_tokenization,
    tool_and_reasoning_texts,
)


@pytest.fixture(autouse=True)
def _repeatable_phases(monkeypatch: pytest.MonkeyPatch) -> None:
    """Draw each estimate's sample phase from a fixed seed, so a test repeats."""
    monkeypatch.setattr(tokens, "_SAMPLE_PHASE", random.Random(20261107))


_WORDS = [
    "def",
    "return",
    "import",
    "class",
    "self",
    "value",
    "config",
    "request",
    "response",
    "the",
    "of",
    "and",
    "to",
    "in",
    "is",
    "for",
    "with",
    "that",
    "this",
    "await",
    "async",
    "yield",
    "lambda",
    "None",
    "True",
    "False",
    "print",
    "data",
]


def _prose(rng: random.Random, chars: int) -> str:
    words: list[str] = []
    size = 0
    while size < chars:
        word = rng.choice(_WORDS)
        words.append(word)
        size += len(word) + 1
    return " ".join(words)


def _conversation(rng: random.Random, chars: int) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [{"role": "system", "content": _prose(rng, 20_000)}]
    size = 20_000
    turn = 0
    while size < chars:
        text = _prose(rng, rng.randint(200, 15_000))
        if turn % 3 == 0:
            messages.append({"role": "user", "content": [{"type": "text", "text": text}]})
        elif turn % 3 == 1:
            messages.append({"role": "assistant", "content": text})
        else:
            # CJK tool output, which tokenizes far denser per character.
            cjk = "".join(
                rng.choice("的一是不了人我在有他这为之大来以个中上们") for _ in range(2000)
            )
            messages.append({"role": "tool", "content": text + cjk})
        size += len(text)
        turn += 1
    return messages


@pytest.mark.parametrize(
    "messages",
    [
        [],
        [{"role": "user", "content": "Hello there"}],
        [
            {"role": "system", "content": "Be brief."},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is in this image?"},
                    {
                        "type": "image_url",
                        "image_url": {"url": "data:image/png;base64," + "A" * 10},
                    },
                ],
            },
            {"role": "assistant", "content": None},
            {"role": "tool", "content": {"type": "text", "text": "result"}},
        ],
    ],
    ids=["empty", "one", "multimodal"],
)
def test_a_prompt_within_the_budget_is_counted_exactly(messages: list[dict[str, Any]]) -> None:
    assert estimate_prompt_tokens_bounded(messages) == estimate_prompt_tokens(messages)


def test_the_sample_is_right_on_average() -> None:
    messages = _conversation(random.Random(5), 600_000)
    exact = estimate_prompt_tokens(messages)
    estimates = [estimate_prompt_tokens_bounded(messages) for _ in range(40)]
    assert abs(statistics.mean(estimates) - exact) <= 0.015 * exact


def _hidden_from_fixed_windows(payload: str, size: int) -> list[dict[str, Any]]:
    """*size* bytes of the ASCII *payload*, with spaces where fixed windows read.

    The windows used to be centred at fixed offsets, the middle of each
    stride, so a caller who put spaces there had the sample read little else
    and billed a long prompt as a few thousand tokens.
    """
    width = tokens._SAMPLE_WINDOW_BYTES
    windows = INLINE_ESTIMATE_MAX_CHARS // width
    stride = size / windows
    # The sample's offsets run over the role text, then the content.
    cursor = len("user")
    used = 0
    pieces: list[str] = []
    for index in range(windows):
        centre = int((index + 0.5) * stride)
        dense = centre - width - cursor
        pieces.append(payload[used : used + dense])
        used += dense
        pieces.append(" " * (2 * width))
        cursor = centre + width
    pieces.append(payload[used : used + size - cursor])
    content = "".join(pieces)
    assert len(content) == size - len("user")
    return [{"role": "user", "content": content}]


def _numbers(rng: random.Random, chars: int) -> str:
    """Dense text: a JSON list of floats, about two bytes a token."""
    return json.dumps([round(rng.random(), 6) for _ in range(chars // 9)])


def test_a_prompt_hidden_from_fixed_windows_is_billed_in_full_on_average() -> None:
    messages = _hidden_from_fixed_windows(_numbers(random.Random(8), 450_000), 400_000)
    exact = estimate_prompt_tokens(messages)
    estimates = [estimate_prompt_tokens_bounded(messages) for _ in range(32)]
    assert statistics.mean(estimates) >= 0.95 * exact


def _python_source() -> str:
    return inspect.getsource(argparse)


def _english() -> str:
    docs = [inspect.getdoc(value) for value in vars(collections).values()]
    docs += [inspect.getdoc(value) for value in vars(argparse).values()]
    return "\n\n".join(doc for doc in docs if doc)


def _cjk(rng: random.Random) -> str:
    sentences = []
    for _ in range(4000):
        words = "".join(
            rng.choice("的一是不了人我在有他这为之大来以个中上们说时年") for _ in range(18)
        )
        # Full-width full stop, comma, question and exclamation marks.
        sentences.append(words + rng.choice("\u3002\uff0c\uff1f\uff01"))
    return "".join(sentences)


def _padded_table(rng: random.Random) -> str:
    names = ["alpha", "beta", "gamma", "delta", "epsilon", "zeta", "theta", "kappa"]
    rows = (" | ".join(f"{rng.choice(names):<18}" for _ in range(5)) for _ in range(4000))
    return "\n".join(f"| {row} |" for row in rows)


_HONEST_TEXTS = {
    "prose of code words": lambda: _prose(random.Random(10), 200_000),
    "english docstrings": _english,
    "python source": _python_source,
    "python indented by 8": lambda: re.sub(
        r"^( +)", lambda m: m.group(1) * 2, _python_source(), flags=re.M
    ),
    "python indented by tabs": lambda: re.sub(
        r"^((?:    )+)", lambda m: "\t" * (len(m.group(1)) // 4), _python_source(), flags=re.M
    ),
    "chinese": lambda: _cjk(random.Random(11)),
    "padded table": lambda: _padded_table(random.Random(12)),
    "indented json": lambda: json.dumps(
        {"items": [{"id": i, "tags": ["a", "b"], "meta": {"ok": True}} for i in range(3000)]},
        indent=4,
    ),
}


@pytest.mark.parametrize("kind", list(_HONEST_TEXTS))
def test_the_floor_never_raises_an_honest_estimate(kind: str) -> None:
    text = _HONEST_TEXTS[kind]()
    while len(text) < 4 * INLINE_ESTIMATE_MAX_CHARS:
        text += "\n" + text
    exact = estimate_text_tokens(text)
    # Below the exact count, so an honest prompt is billed by its sample alone.
    assert tokens._dense_floor([text], [tokens._utf8_size(text)]) < exact
    messages = [{"role": "user", "content": text}]
    assert abs(estimate_prompt_tokens_bounded(messages) - estimate_prompt_tokens(messages)) <= (
        0.05 * exact
    )


def _reply(**fields: Any) -> dict[str, Any]:
    return {"role": "assistant", "content": None, **fields}


def _turn(kind: str, **fields: Any) -> dict[str, Any]:
    return {"role": "user", "content": [{"type": kind, **fields}]}


# Where a message holds text besides its content: chat's fields, then the
# blocks of an Anthropic message.
_TEXT_ELSEWHERE = {
    "reasoning": lambda text: _reply(reasoning_content=text),
    "tool call": lambda text: _reply(
        tool_calls=[{"id": "c1", "function": {"name": "edit", "arguments": text}}]
    ),
    "custom tool call": lambda text: _reply(
        tool_calls=[{"id": "c1", "custom": {"name": "edit", "input": text}}]
    ),
    "thinking": lambda text: _turn("thinking", thinking=text, signature="c2ln" * 500),
    "tool_use": lambda text: _turn("tool_use", id="c1", name="edit", input={"new": text}),
    "tool_result": lambda text: _turn("tool_result", tool_use_id="c1", content=text),
    "tool_result blocks": lambda text: _turn(
        "tool_result", content=[{"type": "text", "text": text}]
    ),
    "document": lambda text: _turn("document", source={"type": "text", "data": text}),
    "document blocks": lambda text: _turn(
        "document", source={"type": "content", "content": [{"type": "text", "text": text}]}
    ),
    "document context": lambda text: _turn("document", title="Notes", context=text),
    "document in a tool_result": lambda text: _turn(
        "tool_result", content=[{"type": "document", "source": {"type": "text", "data": text}}]
    ),
    "search_result": lambda text: _turn(
        "search_result", title="Notes", source="a.md", content=[{"type": "text", "text": text}]
    ),
}


@pytest.mark.parametrize(
    ("place", "text"),
    [
        *((place, "alpha beta gamma " * 600) for place in _TEXT_ELSEWHERE),
        ("tool_use", "解析器一次读一个词。" * 300),
    ],
)
def test_text_outside_the_content_is_counted_once(place: str, text: str) -> None:
    message = _TEXT_ELSEWHERE[place](text)
    estimate = estimate_prompt_tokens_bounded(
        [message], extra_texts=tool_and_reasoning_texts([message])
    )
    as_content = estimate_prompt_tokens_bounded([{"role": "user", "content": text}])
    assert as_content - 5 <= estimate <= as_content + 15


def test_media_outside_the_content_is_not_counted_as_text() -> None:
    payload = {"type": "base64", "media_type": "application/pdf", "data": "A" * 100_000}
    media = [{"type": "image", "source": payload}, {"type": "document", "source": payload}]
    result = {"type": "tool_result", "content": media}
    assert tool_and_reasoning_texts([{"role": "user", "content": [result, *media]}]) == ()


def test_texts_are_collected_whatever_shape_the_messages_have() -> None:
    nested: Any = "at the bottom"
    for _ in range(5_000):
        nested = [{"type": "tool_result", "content": nested}]
    odd = [None, 1, {"type": ["document"]}, {"type": "document", "source": "a.pdf"}]
    messages = [
        None,
        {"tool_calls": "none"},
        {"tool_calls": [None, {"function": "none"}]},
        {"content": odd},
        {"content": nested},
    ]
    assert tool_and_reasoning_texts(messages) == ("at the bottom",)
    assert tool_and_reasoning_texts(None) == ()


@pytest.mark.asyncio
async def test_tokenization_runs_off_the_event_loop() -> None:
    loop_thread = threading.get_ident()
    seen: list[int] = []
    text = "word " * 400_000

    def count(value: str) -> int:
        seen.append(threading.get_ident())
        return estimate_text_tokens(value)

    ticks = 0

    async def ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.001)
            ticks += 1

    ticking = asyncio.create_task(ticker())
    try:
        result = await run_tokenization(count, text)
    finally:
        ticking.cancel()
    assert result == estimate_text_tokens(text)
    assert seen and seen[0] != loop_thread
    # The loop kept running while the text was encoded.
    assert ticks > 0
