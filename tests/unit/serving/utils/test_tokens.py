"""Tests for serving.utils.tokens — prompt token estimation.

Focus on multimodal content handling: image/audio blocks must contribute a
small flat estimate rather than having their (often large, base64) payloads run
through the text tokenizer. Also pins encoding cost to linear time on inputs
the pre-tokenizer cannot split.
"""

from __future__ import annotations

import json
import math
import time
from typing import Any

import pytest
import tiktoken

from serving.utils import tokens as tokens_mod
from serving.utils.tokens import (
    AUDIO_TOKEN_ESTIMATE,
    DEFAULT_OUTPUT_IMAGE_TOKENS,
    DEFAULT_OUTPUT_PROMPT_HEADROOM,
    DEFAULT_OUTPUT_TEMPLATE_TOKENS,
    IMAGE_TOKEN_ESTIMATE,
    VIDEO_TOKEN_ESTIMATE,
    default_output_limit,
    dispatched_output_cap,
    estimate_prompt_tokens,
    estimate_prompt_tokens_bounded,
    estimate_text_tokens,
    output_allowance,
    requested_token_count,
    tokenize_text,
)

# Every special token of the encoding this module uses (cl100k_base).
CL100K_SPECIAL_TOKENS = sorted(tiktoken.get_encoding("cl100k_base").special_tokens_set)


class TestEstimatePromptTokensText:
    """Plain-text behavior is unchanged by multimodal support."""

    def test_empty_messages(self):
        assert estimate_prompt_tokens([]) == 0

    def test_simple_string_content(self):
        messages = [{"role": "user", "content": "Hello world"}]
        # role + content + per-message overhead (4) + end overhead (3)
        expected = estimate_text_tokens("user") + estimate_text_tokens("Hello world") + 4 + 3
        assert estimate_prompt_tokens(messages) == expected

    def test_none_content(self):
        messages = [{"role": "assistant", "content": None}]
        expected = estimate_text_tokens("assistant") + 4 + 3
        assert estimate_prompt_tokens(messages) == expected


class TestEstimatePromptTokensMultimodal:
    """List/structured content is counted structurally, not stringified."""

    def test_text_blocks_counted(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Hello"},
                    {"type": "text", "text": "world"},
                ],
            }
        ]
        expected = (
            estimate_text_tokens("user")
            + estimate_text_tokens("Hello")
            + estimate_text_tokens("world")
            + 4
            + 3
        )
        assert estimate_prompt_tokens(messages) == expected

    def test_image_block_uses_flat_estimate(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "What is this?"},
                    {"type": "image_url", "image_url": {"url": "https://x/img.png"}},
                ],
            }
        ]
        expected = (
            estimate_text_tokens("user")
            + estimate_text_tokens("What is this?")
            + IMAGE_TOKEN_ESTIMATE
            + 4
            + 3
        )
        assert estimate_prompt_tokens(messages) == expected

    def test_base64_image_blob_not_tokenized_as_text(self):
        """A large inline data URL must not inflate the token count."""
        huge_data_url = "data:image/png;base64," + ("A" * 200_000)
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {"type": "image_url", "image_url": {"url": huge_data_url}},
                ],
            }
        ]
        result = estimate_prompt_tokens(messages)
        # The 200k-char blob would be ~50k tokens if stringified. It must not be.
        assert result < 1000

    def test_audio_block_uses_flat_estimate(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "transcribe"},
                    {
                        "type": "input_audio",
                        "input_audio": {"data": "B" * 100_000, "format": "wav"},
                    },
                ],
            }
        ]
        expected = (
            estimate_text_tokens("user")
            + estimate_text_tokens("transcribe")
            + AUDIO_TOKEN_ESTIMATE
            + 4
            + 3
        )
        assert estimate_prompt_tokens(messages) == expected

    def test_video_block_uses_flat_estimate(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "describe"},
                    {
                        "type": "video_url",
                        "video_url": {"url": "data:video/mp4;base64," + ("C" * 300_000)},
                    },
                ],
            }
        ]
        expected = (
            estimate_text_tokens("user")
            + estimate_text_tokens("describe")
            + VIDEO_TOKEN_ESTIMATE
            + 4
            + 3
        )
        # A large inline video blob must contribute the flat estimate, not its size.
        assert estimate_prompt_tokens(messages) == expected

    def test_unknown_block_counts_embedded_text_only(self):
        messages = [
            {
                "role": "user",
                "content": [
                    {"type": "weird", "text": "kept", "blob": "X" * 50_000},
                ],
            }
        ]
        expected = estimate_text_tokens("user") + estimate_text_tokens("kept") + 4 + 3
        assert estimate_prompt_tokens(messages) == expected


class TestSpecialTokenTextIsOrdinaryText:
    """Literal special-token text must be counted, never raised on.

    tiktoken's ``encode()`` defaults to ``disallowed_special="all"``, which
    raises ``ValueError`` for input containing e.g. ``<|endoftext|>``. The text
    is user-controlled (pasting a tokenizer doc is enough) and this module only
    estimates counts for accounting/routing, so it must encode such text as the
    ordinary characters it is.
    """

    def test_tokenize_text_with_endoftext(self):
        token_ids = tokenize_text("hello <|endoftext|> world")
        assert token_ids
        assert all(isinstance(t, int) for t in token_ids)

    @pytest.mark.parametrize("special", CL100K_SPECIAL_TOKENS)
    def test_every_special_token_of_the_encoding(self, special):
        """Not just ``<|endoftext|>`` -- the whole special set for cl100k_base."""
        text = f"prefix {special} suffix"
        assert estimate_text_tokens(text) > 0
        assert tokenize_text(text)

    def test_special_token_text_is_not_encoded_as_a_special_id(self):
        """It must tokenize as plain characters, not collapse to one special id."""
        token_ids = tokenize_text("<|endoftext|>")
        assert len(token_ids) > 1

    def test_special_token_in_message_content(self):
        messages = [{"role": "user", "content": "explain <|endoftext|> please"}]
        assert estimate_prompt_tokens(messages) > 0

    def test_special_token_in_multimodal_text_block(self):
        messages = [
            {
                "role": "user",
                "content": [{"type": "text", "text": "what is <|fim_prefix|>?"}],
            }
        ]
        assert estimate_prompt_tokens(messages) > 0


class TestOrdinaryTextUnchanged:
    """Exact counts, pinned, so the special-token fix is provably non-regressive."""

    @pytest.mark.parametrize(
        ("text", "expected"),
        [
            ("Hello world", 2),
            ("user", 1),
            ("The quick brown fox jumps over the lazy dog.", 10),
            ("def f(x):\n    return x + 1\n", 11),
        ],
    )
    def test_counts_match_pinned_values(self, text, expected):
        assert estimate_text_tokens(text) == expected
        assert len(tokenize_text(text)) == expected

    def test_empty_string(self):
        assert estimate_text_tokens("") == 0
        assert tokenize_text("") == []


class TestNoTiktokenFallback:
    """The heuristic branch still works when no encoding is available."""

    @pytest.fixture
    def no_encoding(self, monkeypatch):
        monkeypatch.setattr(tokens_mod, "_get_tiktoken_encoding", lambda: None)

    def test_estimate_text_tokens_uses_char_heuristic(self, no_encoding):
        # 4 characters ~= 1 token, with a floor of 1 for non-empty input.
        assert estimate_text_tokens("a" * 40) == 10
        assert estimate_text_tokens("ab") == 1
        assert estimate_text_tokens("") == 0

    def test_tokenize_text_uses_byte_chunks(self, no_encoding):
        token_ids = tokenize_text("abcdefgh")
        assert token_ids == [
            int.from_bytes(b"abcd", byteorder="big"),
            int.from_bytes(b"efgh", byteorder="big"),
        ]
        assert tokenize_text("") == []

    def test_special_token_text_is_fine_in_the_fallback_too(self, no_encoding):
        assert estimate_text_tokens("<|endoftext|>") > 0
        assert tokenize_text("<|endoftext|>")


class TestUnsplittableRunsEncodeInLinearTime:
    """Runs the pre-tokenizer cannot split must not cost quadratic time.

    One character repeated, or letters/CJK with no space or punctuation, form a
    single pre-token, and tiktoken before 0.13 merged such a piece in quadratic
    time: 64K "。" took ~7 s and 256K ~2 min. Estimation runs synchronously on
    request paths, several of them on the event loop, so one such input froze
    every other request and stream. 0.13 fixed the merge, and these keep the
    lock on a version that has the fix.
    """

    @pytest.mark.parametrize(
        "text",
        [
            "。" * 128_000,
            "a" * 128_000,
            " " * 128_000,
            "".join(chr(0x4E00 + (i * 7919) % 20_000) for i in range(128_000)),
        ],
        ids=["punctuation-run", "letter-run", "whitespace-run", "cjk-without-punctuation"],
    )
    def test_estimate_stays_fast(self, text):
        start = time.perf_counter()
        assert estimate_text_tokens(text) > 0
        assert tokenize_text(text)
        elapsed = time.perf_counter() - start
        # Tens of ms on tiktoken 0.13+; 7-60 s on 0.12. The bound leaves slow CI room.
        assert elapsed < 2.0, f"encoding took {elapsed:.1f}s; is tiktoken older than 0.13?"


#: The fields the chat API reads as its output limit: ``max_tokens`` and its alias.
CHAT_LIMIT_FIELDS = ("max_tokens", "max_completion_tokens")


class TestOutputAllowance:
    """The output a client's request asks for in the fields its API reads: admission reserves it.

    Nothing bills it.
    """

    @pytest.mark.parametrize(
        ("payload", "limit", "fields", "expected"),
        [
            ({"max_tokens": 700}, 2048, ("max_tokens",), 700),
            ({"max_tokens": 64_000}, 2048, ("max_tokens",), 2048),
            ({"max_output_tokens": 1800}, 4096, ("max_output_tokens",), 1800),
            # Only the fields its API reads count: the upstream never sees another.
            ({"max_completion_tokens": 300, "max_tokens": 900}, 4096, ("max_tokens",), 900),
            ({"max_completion_tokens": 300}, 4096, ("max_tokens",), 4096),
            ({"max_tokens": 300}, 4096, ("max_output_tokens",), 4096),
            # Chat reads both of its names and runs with the smaller.
            ({"max_completion_tokens": 300, "max_tokens": 900}, 4096, CHAT_LIMIT_FIELDS, 300),
            ({"max_completion_tokens": 900, "max_tokens": 300}, 4096, CHAT_LIMIT_FIELDS, 300),
            ({"max_completion_tokens": 300}, 4096, CHAT_LIMIT_FIELDS, 300),
            ({"max_completion_tokens": 64_000}, 4096, CHAT_LIMIT_FIELDS, 4096),
            ({"max_completion_tokens": 0, "max_tokens": 900}, 4096, CHAT_LIMIT_FIELDS, 900),
            # An API not known: no field can be trusted.
            ({"max_tokens": 300}, 4096, (), 4096),
            ({}, 4096, ("max_tokens",), 4096),
            ({"max_tokens": 700}, 0, ("max_tokens",), 700),
            ({}, None, ("max_tokens",), 0),
            (None, 4096, ("max_tokens",), 4096),
        ],
        ids=[
            "asked",
            "within-the-route",
            "responses",
            "only-the-fields-read",
            "an-unread-field-asks-nothing",
            "another-apis-field-asks-nothing",
            "chat-the-smaller-alias",
            "chat-the-smaller-max-tokens",
            "chat-the-alias-alone",
            "chat-the-alias-within-the-route",
            "chat-an-alias-that-is-not-a-count",
            "unknown-api",
            "none-asked",
            "no-route-limit",
            "neither",
            "no-payload",
        ],
    )
    def test_what_is_asked_within_the_route(self, payload, limit, fields, expected):
        assert output_allowance(payload, limit, fields) == expected

    @pytest.mark.parametrize("asked", [True, 0, -5, 1.5, "700", None])
    def test_a_count_that_is_not_one_asks_for_nothing(self, asked):
        assert output_allowance({"max_tokens": asked}, 2048, ("max_tokens",)) == 2048
        assert output_allowance({"max_completion_tokens": asked}, 2048, CHAT_LIMIT_FIELDS) == 2048


class TestRequestedTokenCount:
    """A count as a lenient upstream reads it from the body it was sent: never less."""

    @pytest.mark.parametrize(
        ("value", "count"),
        [
            (700, 700),
            (0, 0),
            (-5, 0),
            (1.5, 2),
            (700.0, 700),
            ("700", 700),
            (" 64000 ", 64_000),
            ("1e3", 1000),
            ("700.2", 701),
            (True, 0),
            (False, 0),
            (None, 0),
            ("", 0),
            ("lots", 0),
            ("nan", 0),
            (float("inf"), 0),
            ("-inf", 0),
            ([700], 0),
        ],
    )
    def test_count(self, value, count):
        assert requested_token_count(value) == count


class TestDispatchedOutputCap:
    """The most output a request as sent lets the upstream generate."""

    @pytest.mark.parametrize(
        ("payload", "fields", "limit", "cap"),
        [
            ({"max_tokens": 64_000}, ("max_tokens",), 2048, 64_000),
            ({"max_tokens": 700}, ("max_tokens",), 2048, 700),
            ({}, ("max_tokens",), 2048, 2048),
            # A field the adapter does not send on is not read, whatever its value.
            ({"max_completion_tokens": 1}, ("max_tokens",), 4096, 4096),
            ({"max_output_tokens": 1, "max_tokens": 1500}, ("max_tokens",), 4096, 1500),
            # Both sent: the larger, as the upstream may honour either.
            (
                {"max_tokens": 1500, "max_completion_tokens": 3000},
                ("max_tokens", "max_completion_tokens"),
                4096,
                3000,
            ),
            (
                {"max_tokens": 3000, "max_completion_tokens": 1},
                ("max_tokens", "max_completion_tokens"),
                4096,
                3000,
            ),
            ({"max_tokens": "1500"}, ("max_tokens",), 4096, 1500),
            ({"max_tokens": 0}, ("max_tokens",), 4096, 4096),
            ({"max_tokens": None}, ("max_tokens",), 4096, 4096),
            ({}, ("max_tokens",), 0, 0),
            ({}, ("max_tokens",), None, 0),
            (None, ("max_tokens",), 4096, 4096),
            ({"max_tokens": 700}, (), 4096, 4096),
        ],
        ids=[
            "beyond-the-route-limit",
            "within-it",
            "none-sent",
            "max-completion-tokens-not-sent",
            "max-output-tokens-not-sent",
            "the-larger-of-two",
            "a-smaller-second",
            "numeric-string",
            "zero",
            "null",
            "no-route-limit",
            "unknown-route-limit",
            "no-payload",
            "no-fields",
        ],
    )
    def test_cap(self, payload, fields, limit, cap):
        assert dispatched_output_cap(payload, *fields, route_limit=limit) == cap


#: A route's output limit in the tests below.
LIMIT = 8_192
QUESTION = [{"role": "user", "content": "What is the capital of France?"}]
#: About 3,000 tokens of text, under ``INLINE_ESTIMATE_MAX_CHARS``: counted exactly.
PAGE = "The quick brown fox jumps over the lazy dog. " * 300


def _sized(messages: list[dict[str, Any]]) -> int:
    """The tokens a prompt of text alone is sized at: its estimate, the headroom, the template."""
    estimate = estimate_prompt_tokens_bounded(messages)
    return math.ceil(estimate * DEFAULT_OUTPUT_PROMPT_HEADROOM) + DEFAULT_OUTPUT_TEMPLATE_TOKENS


class TestDefaultOutputLimit:
    """The output limit an OpenAI-compatible route sends with a request that set none.

    The route's ``max_output_length`` when the prompt, sized from above, leaves
    room for all of it in the route's window; 0 -- nothing sent, as before --
    otherwise: an engine refuses a request whose prompt and ``max_tokens``
    exceed its window, and a prompt that long already stops where it ends.
    """

    def test_a_short_prompt_is_sent_the_route_limit(self):
        assert default_output_limit(QUESTION, context_length=131_072, max_output_length=LIMIT) == (
            LIMIT
        )

    @pytest.mark.parametrize(("room", "expected"), [(0, LIMIT), (-1, 0)], ids=["fits", "short"])
    def test_the_limit_is_sent_only_while_the_prompt_leaves_room_for_it(self, room, expected):
        messages = [{"role": "user", "content": PAGE}]
        window = _sized(messages) + LIMIT + room

        assert (
            default_output_limit(messages, context_length=window, max_output_length=LIMIT)
            == expected
        )

    def test_a_prompt_near_the_window_is_sent_no_limit(self):
        """The prompt fits the window but not with the whole limit: nothing is sent, as before.

        The engine stops where its window ends, and sent the limit it would
        have refused the request.
        """
        messages = [{"role": "user", "content": PAGE * 7}]  # about 21,000 tokens

        assert default_output_limit(messages, context_length=32_768, max_output_length=16_384) == 0

    @pytest.mark.parametrize(
        ("context_length", "max_output_length"),
        [(131_072, 0), (131_072, None), (131_072, -1), (0, LIMIT), (None, LIMIT), (LIMIT, LIMIT)],
        ids=[
            "embedding-limit",
            "no-limit",
            "negative-limit",
            "no-window",
            "unknown-window",
            "full",
        ],
    )
    def test_without_room_for_a_limit_none_is_sent(self, context_length, max_output_length):
        assert (
            default_output_limit(
                QUESTION, context_length=context_length, max_output_length=max_output_length
            )
            == 0
        )

    def test_tool_calls_and_tool_definitions_take_room_too(self):
        """A coding agent's tool calls and tools, which the text estimate leaves out, still count."""
        call = {
            "id": "call_1",
            "type": "function",
            "function": {
                "name": "write_file",
                "arguments": json.dumps({"content": "print('hello world')\n" * 500}),
            },
        }
        messages = [
            {"role": "user", "content": "Write the file."},
            {"role": "assistant", "content": None, "tool_calls": [call]},
            {"role": "tool", "tool_call_id": "call_1", "content": "ok"},
        ]
        tools = [
            {
                "type": "function",
                "function": {
                    "name": "write_file",
                    "description": "Write a file to the workspace. " * 200,
                    "parameters": {"type": "object"},
                },
            }
        ]
        first = messages[:1]

        # Each window fits the messages' text and the whole limit, and no more.
        assert (
            default_output_limit(
                messages, context_length=_sized(messages) + LIMIT, max_output_length=LIMIT
            )
            == 0
        )
        assert (
            default_output_limit(
                first, tools=tools, context_length=_sized(first) + LIMIT, max_output_length=LIMIT
            )
            == 0
        )
        assert (
            default_output_limit(
                first, context_length=_sized(first) + LIMIT, max_output_length=LIMIT
            )
            == LIMIT
        )

    def test_reasoning_the_messages_carry_takes_room_too(self):
        messages = [
            {"role": "user", "content": "Hi"},
            {"role": "assistant", "content": "Hello", "reasoning_content": "Let me think. " * 500},
            {"role": "user", "content": "And now?"},
        ]

        assert (
            default_output_limit(
                messages, context_length=_sized(messages) + LIMIT, max_output_length=LIMIT
            )
            == 0
        )

    def test_an_image_is_sized_as_a_vision_encoder_may_size_it(self):
        image = {
            "type": "image_url",
            "image_url": {"url": "data:image/png;base64," + "A" * 100_000},
        }
        one = [{"role": "user", "content": [{"type": "text", "text": "What is this?"}, image]}]
        two = [
            {"role": "user", "content": [{"type": "text", "text": "What is this?"}, image, image]}
        ]
        window = _sized(one) + DEFAULT_OUTPUT_IMAGE_TOKENS + LIMIT

        assert default_output_limit(one, context_length=window, max_output_length=LIMIT) == LIMIT
        assert default_output_limit(two, context_length=window, max_output_length=LIMIT) == 0

    @pytest.mark.parametrize(
        "block",
        [
            {"type": "input_audio", "input_audio": {"data": "UklGR", "format": "wav"}},
            {"type": "video_url", "video_url": {"url": "https://media.example/clip.mp4"}},
            {"type": "file", "file": {"file_id": "file-1"}},
        ],
        ids=["audio", "video", "file"],
    )
    def test_media_the_gateway_cannot_size_is_sent_no_limit(self, block):
        messages = [{"role": "user", "content": [{"type": "text", "text": "Summarize."}, block]}]

        assert default_output_limit(messages, context_length=10**6, max_output_length=LIMIT) == 0

    def test_a_body_it_cannot_read_is_sent_no_limit_without_raising(self):
        assert (
            default_output_limit(["not a message"], context_length=131_072, max_output_length=LIMIT)
            == 0
        )
