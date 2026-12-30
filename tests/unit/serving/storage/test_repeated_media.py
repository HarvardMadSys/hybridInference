"""A row leaves out the inline media of its conversation's earlier turns.

(serving/storage/repeated_media.py)
"""

from __future__ import annotations

import copy
import json
from typing import Any

import pytest

from serving.storage.bounded_log import LOGGED_CONTENT_MAX_CHARS, bound_log_payload
from serving.storage.payload_dedup import strip_duplicated_payload_keys
from serving.storage.repeated_media import MIN_OMITTED_CHARS, media_marker, omit_repeated_media
from serving.storage.utils import conversation_shape

BASE64 = "iVBORw0KGgo" + "Ab9/" * 5_000
PNG = f"data:image/png;base64,{BASE64}"


def _image(url: str = PNG) -> dict[str, Any]:
    return {"type": "image_url", "image_url": {"url": url, "detail": "high"}}


def _conversation(part: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {"role": "system", "content": "s"},
        {"role": "user", "content": [{"type": "text", "text": "look"}, part]},
        {"role": "assistant", "content": "seen"},
        {"role": "user", "content": "and now?"},
    ]


def test_media_of_an_earlier_turn_is_left_out_and_the_rest_kept() -> None:
    messages = _conversation(_image())
    original = copy.deepcopy(messages)

    stored, omitted = omit_repeated_media(messages)

    assert omitted == 1
    assert stored[1]["content"] == [
        {"type": "text", "text": "look"},
        {"type": "image_url", "image_url": {"url": media_marker(PNG), "detail": "high"}},
    ]
    assert stored[1]["content"][1]["image_url"]["url"].startswith(
        f"data:image/png;base64,[omitted: {len(PNG)} chars, "
    )
    assert [stored[i] for i in (0, 2, 3)] == [messages[i] for i in (0, 2, 3)]
    assert messages == original


def test_media_of_the_newest_turn_is_kept() -> None:
    # Everything after the last answer is new: a tool's screenshot, two user messages.
    messages = [
        *_conversation(_image())[:3],
        {"role": "tool", "tool_call_id": "c", "content": [_image(PNG + "AAAA")]},
        {"role": "user", "content": [_image(PNG + "BBBB")]},
    ]
    stored, omitted = omit_repeated_media(messages)
    assert omitted == 1
    assert stored[3:] == messages[3:]


@pytest.mark.parametrize(
    "messages",
    [
        pytest.param(_conversation(_image())[:2], id="first-turn"),
        # A reply to continue answers nothing yet.
        pytest.param(_conversation(_image())[:3], id="prefill"),
        pytest.param(
            _conversation(_image("https://example.com/" + "a" * MIN_OMITTED_CHARS)), id="link"
        ),
        pytest.param(_conversation(_image("data:image/gif;base64,R0lGOD")), id="tiny"),
        pytest.param(_conversation({"type": "text", "text": PNG}), id="text"),
        pytest.param(
            _conversation({"type": "document", "source": {"type": "text", "data": "word " * 1000}}),
            id="plain-text-document",
        ),
        pytest.param(
            [
                {"role": "user", "content": "draw"},
                {"role": "assistant", "content": [_image()]},
                {"role": "user", "content": "bluer"},
            ],
            id="made-by-the-model",
        ),
        pytest.param("a prompt", id="string"),
        pytest.param(None, id="none"),
        pytest.param([], id="empty"),
        pytest.param([None, 3, {"role": "assistant"}, {"role": "user"}], id="odd-messages"),
    ],
)
def test_what_has_no_earlier_copy_is_returned_as_it_is(messages: Any) -> None:
    stored, omitted = omit_repeated_media(messages)
    assert stored is messages
    assert omitted == 0


@pytest.mark.parametrize(
    ("part", "where"),
    [
        pytest.param({"type": "input_image", "image_url": PNG}, ("image_url",), id="responses"),
        pytest.param(
            {"type": "input_audio", "input_audio": {"data": BASE64, "format": "wav"}},
            ("input_audio", "data"),
            id="audio",
        ),
        pytest.param(
            {
                "type": "image",
                "source": {"type": "base64", "media_type": "image/png", "data": BASE64},
            },
            ("source", "data"),
            id="messages-image",
        ),
        pytest.param(
            {
                "type": "document",
                "source": {"type": "base64", "media_type": "application/pdf", "data": BASE64},
            },
            ("source", "data"),
            id="messages-document",
        ),
        pytest.param(
            {"type": "file", "file": {"filename": "a.pdf", "file_data": PNG}},
            ("file", "file_data"),
            id="file",
        ),
        pytest.param(
            {"type": "file", "file": {"filename": "a.pdf", "file_data": BASE64}},
            ("file", "file_data"),
            id="file-bare-base64",
        ),
        pytest.param({"type": "video", "video": [PNG]}, ("video", 0), id="video-frames"),
        pytest.param(
            {
                "type": "document",
                "source": {
                    "type": "content",
                    "content": [{"type": "image", "source": {"type": "base64", "data": BASE64}}],
                },
            },
            ("source", "content", 0, "source", "data"),
            id="document-of-parts",
        ),
    ],
)
def test_every_shape_of_inline_media_is_recognized(
    part: dict[str, Any], where: tuple[str | int, ...]
) -> None:
    stored, omitted = omit_repeated_media(_conversation(part))
    assert omitted == 1
    expected = copy.deepcopy(part)
    held: Any = expected
    for key in where[:-1]:
        held = held[key]
    held[where[-1]] = media_marker(held[where[-1]])
    assert stored[1]["content"][1] == expected


def test_media_in_a_tool_result_is_left_out() -> None:
    image = {"type": "image", "source": {"type": "base64", "data": BASE64}}
    stored, omitted = omit_repeated_media(
        _conversation({"type": "tool_result", "tool_use_id": "t", "content": [image, image]})
    )
    assert omitted == 2
    result = stored[1]["content"][1]
    assert result["tool_use_id"] == "t"
    assert {part["source"]["data"] for part in result["content"]} == {media_marker(BASE64)}


@pytest.mark.parametrize(
    ("raw", "marker"),
    [
        pytest.param(BASE64, "[omitted: 20011 chars, 27fb4ae733f42ee8]", id="bare"),
        pytest.param(
            PNG, "data:image/png;base64,[omitted: 20033 chars, bf9e028017b65c17]", id="data-url"
        ),
        pytest.param(
            "data:" + BASE64, "data:[omitted: 20016 chars, 7d8ca40227a1d8d4]", id="no-comma"
        ),
        pytest.param("", "[omitted: 0 chars, e3b0c44298fc1c14]", id="empty"),
    ],
)
def test_original_and_stored_marker_compare_alike(raw: str, marker: str) -> None:
    assert media_marker(raw) == marker
    assert media_marker(marker) == marker


def test_only_a_complete_marker_is_left_alone() -> None:
    marker = "[omitted: 8192 chars, 0123456789abcdef]"
    for value in (
        "x" + marker,
        "data:image/png;base64," + marker + "\n",
        "data:image/png;base64,more," + marker,
        "data:" + "x" * 251 + "," + marker,  # Comma beyond the prefix limit.
        marker.replace("8192", "08192"),
        marker.replace("8192", "٨١٩٢"),
        marker.replace("8192", "9" * MIN_OMITTED_CHARS),
        marker.replace("abcdef", "abcde"),
        marker.replace("abcdef", "ABCDEF"),
    ):
        assert media_marker(value) != value


def test_a_marker_tells_different_media_apart() -> None:
    assert media_marker(PNG) == media_marker("".join(list(PNG)))
    # A lone surrogate is a character JSON can carry and UTF-8 cannot.
    others = {media_marker(PNG + "A"), media_marker("B" + PNG[1:]), media_marker("\ud800" * 2000)}
    assert media_marker(PNG) not in others
    assert len(others) == 3
    # Alike at both ends, as recordings that start and end in silence are.
    silence = "A" * 50_000
    assert media_marker(silence + "b" * 30_000 + silence) != media_marker(
        silence + "c" * 30_000 + silence
    )


# --- the row -------------------------------------------------------------------


def _row(messages: Any, status: int = 200) -> dict[str, Any]:
    return {
        "prompt": messages,
        "status_code": status,
        "params": {},
        "metadata": {"user_id": "u1"},
        "request_payload": {"model": "m", "messages": messages},
    }


def test_a_row_counts_what_it_left_out_and_stores_the_messages_once() -> None:
    row = _row(_conversation(_image()))
    original = copy.deepcopy(row)

    stored = bound_log_payload(row)

    assert stored["metadata"] == {"user_id": "u1", "media_omitted": 1}
    assert BASE64 not in json.dumps(stored)
    # The body's messages changed alike, so the storage layer still drops them.
    assert strip_duplicated_payload_keys(
        stored["request_payload"], stored_messages=stored["prompt"]
    ) == {"model": "m"}
    assert conversation_shape(stored["prompt"]) == conversation_shape(row["prompt"])
    assert row == original


def test_a_body_with_its_own_copy_of_the_messages_changes_alike() -> None:
    row = _row(_conversation(_image()))
    row["request_payload"]["messages"] = copy.deepcopy(row["prompt"])
    stored = bound_log_payload(row)
    assert stored["request_payload"]["messages"] == stored["prompt"]


def test_a_conversation_heavy_with_old_images_is_no_longer_cut() -> None:
    old = f"data:image/png;base64,{'Ab9/' * (LOGGED_CONTENT_MAX_CHARS // 8)}"
    messages = [
        *_conversation(_image(old)),
        {"role": "assistant", "content": "a"},
        *_conversation(_image(old))[1:],
        {"role": "assistant", "content": "b"},
        {"role": "user", "content": "the question"},
    ]
    stored = bound_log_payload(_row(messages))
    assert "payload_truncated" not in stored["metadata"]
    assert len(stored["prompt"]) == len(messages)
    assert stored["prompt"][-1] == messages[-1]


def test_a_row_without_repeated_media_is_not_copied() -> None:
    row = _row(_conversation({"type": "text", "text": "words"}))
    assert bound_log_payload(row) is row
