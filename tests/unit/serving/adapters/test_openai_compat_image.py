"""Tests for OpenAICompatAdapter message cleaning and image handling."""

from __future__ import annotations

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import (
    OpenAICompatAdapter,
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


# --- _clean_message with image handling ---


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


# --- the id a client gives a picture stays in the gateway ---


@pytest.mark.parametrize("role", ["user", "tool"])
@pytest.mark.parametrize("bare", [False, True], ids=["list of parts", "one part"])
def test_a_pictures_id_is_not_sent(role, bare):
    """The engine then names the picture by its content."""
    adapter = _make_adapter(input_modalities=["text", "image"])
    picture = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA"}}
    named = {**picture, "uuid": "page-1"}
    message = {"role": role, "content": named if bare else [named]}

    (*_, prepared) = adapter._prepare_messages([message])

    assert prepared["role"] == "user"  # where a tool's picture goes too
    sent = prepared["content"]
    assert (sent if isinstance(sent, dict) else sent[-1]) == picture
    assert named["uuid"] == "page-1"  # the request itself is not changed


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
