"""Tests for OpenAICompatAdapter message cleaning and image handling."""

from __future__ import annotations

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import (
    OpenAICompatAdapter,
    _normalize_text_content,
)


def _make_adapter(
    *,
    id: str = "test-model",
    input_modalities: list[str] | None = None,
    provider: str = "zhipu",
    base_url: str = "http://mock.local/v1",
) -> OpenAICompatAdapter:
    config = ModelConfig(
        id=id,
        name="Test Model",
        provider=provider,
        base_url=base_url,
        input_modalities=input_modalities if input_modalities is not None else ["text"],
    )
    return OpenAICompatAdapter(config)


# --- _normalize_text_content ---


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        pytest.param("hello", "hello", id="string-passthrough"),
        pytest.param(["a", "b", "c"], "a\nb\nc", id="list-of-strings"),
        # image_url blocks have no 'text' key, so they are silently dropped.
        pytest.param(
            [
                {"type": "text", "text": "Hello"},
                {"type": "image_url", "image_url": {"url": "https://example.com/img.png"}},
                {"type": "text", "text": "What is this?"},
            ],
            "Hello\nWhat is this?",
            id="drops-image-url-blocks",
        ),
        pytest.param(
            [{"type": "image_url", "image_url": {"url": "https://example.com/img.png"}}],
            "",
            id="empty-result",
        ),
        # A bare dict block (not wrapped in a list) is flattened to its text.
        pytest.param({"type": "text", "text": "Hello"}, "Hello", id="single-dict-block-flattened"),
        # A bare image dict block flattens to empty text (no 'text' field).
        pytest.param(
            {"type": "image_url", "image_url": {"url": "https://example.com/x.png"}},
            "",
            id="single-image-dict-dropped",
        ),
    ],
)
def test_normalize_text_content(content, expected):
    assert _normalize_text_content(content) == expected


# --- _clean_message with image handling ---


class TestCleanMessageNoImageSupport:
    """When input_modalities does not include 'image', image content is stripped."""

    def test_clean_message_plain_string_untouched(self):
        adapter = _make_adapter(input_modalities=["text"])
        message = {"role": "user", "content": "Just text"}
        result = adapter._clean_message(message)
        assert result["content"] == "Just text"

    def test_clean_message_with_image_support_passes_through(self):
        adapter = _make_adapter(input_modalities=["text", "image"])
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is this?"},
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.com/x.png"},
                },
            ],
        }
        result = adapter._clean_message(message)
        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2


class TestCleanMessageAudioSupport:
    """Audio-capable models forward structured content untouched."""

    def test_clean_message_with_audio_support_passes_through(self):
        adapter = _make_adapter(input_modalities=["text", "audio"])
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Transcribe this"},
                {
                    "type": "input_audio",
                    "input_audio": {"data": "QUJD", "format": "wav"},
                },
            ],
        }
        result = adapter._clean_message(message)
        assert isinstance(result["content"], list)
        assert len(result["content"]) == 2

    def test_clean_message_text_only_strips_audio(self):
        adapter = _make_adapter(input_modalities=["text"])
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "Transcribe this"},
                {
                    "type": "input_audio",
                    "input_audio": {"data": "QUJD", "format": "wav"},
                },
            ],
        }
        result = adapter._clean_message(message)
        # Audio block has no 'text' key, so it is dropped to plain text.
        assert isinstance(result["content"], str)
        assert result["content"] == "Transcribe this"


class TestZaiModelsDoNotSupportImage:
    """All ZAI route models use input_modalities=['text'] — no images.

    This test verifies that sending image content to a ZAI model
    results in the images being stripped (silently) rather than
    causing a crash.  The ideal behavior would be to raise an error
    instead, but that requires upstream changes.

    ZAI models: glm-4.7, glm-5, glm-5.1, glm-5-turbo.
    """

    def test_image_stripped_in_clean_message(self):
        adapter = _make_adapter(id="glm-4.7", input_modalities=["text"])
        message = {
            "role": "user",
            "content": [
                {"type": "text", "text": "What is in this image?"},
                {
                    "type": "image_url",
                    "image_url": {"url": "https://example.com/photo.jpg"},
                },
            ],
        }
        result = adapter._clean_message(message)
        # Currently: image is silently stripped, content becomes plain text
        assert isinstance(result["content"], str)
        assert "What is in this image?" in result["content"]
        assert "image_url" not in str(result["content"])
        # The image URL itself should NOT appear in the final content
        assert "photo.jpg" not in result["content"]


# --- tool media leave the tool message before the payload is built ---


def test_prepare_messages_moves_a_responses_tool_image_to_a_user_message():
    """Codex's ``view_image`` reaches the chat payload outside the tool message.

    A tool message holds text only; an image route used to forward the image
    part inside it, which OpenAI refuses and other upstreams refuse or drop.
    """
    from serving.protocols.responses_translator import responses_input_to_messages

    messages = responses_input_to_messages(
        [
            {"type": "function_call", "call_id": "c1", "name": "view_image", "arguments": "{}"},
            {
                "type": "function_call_output",
                "call_id": "c1",
                "output": [{"type": "input_image", "image_url": "data:image/png;base64,x"}],
            },
        ]
    )
    adapter = _make_adapter(input_modalities=["text", "image"])

    prepared = adapter._prepare_messages(messages)

    assert [m["role"] for m in prepared] == ["assistant", "tool", "user"]
    assert isinstance(prepared[1]["content"], str)
    assert prepared[2]["content"][1] == {
        "type": "image_url",
        "image_url": {"url": "data:image/png;base64,x"},
    }
