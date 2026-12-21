"""Unit tests for Claude adapter image conversion.

Tests that OpenAI-format image_url blocks are correctly converted to
Claude's image format, including:
- Base64 data URLs
- Data URLs with extra parameters (;name=, ;charset=)
- URL-encoded (non-base64) data URLs
- Regular HTTP/HTTPS URLs
- MIME type normalization (image/jpg -> image/jpeg)
- Image conversion in tool results
"""

import base64

import pytest

from serving.adapters.base import ModelConfig
from serving.adapters.claude import ClaudeAdapter
from serving.adapters.claude_format import (
    convert_content_block,
    convert_content_blocks,
    parse_data_url,
)


@pytest.fixture
def claude_adapter():
    """Create a Claude adapter instance for testing."""
    config = ModelConfig(
        id="claude-test",
        name="Claude Test",
        provider="claude",
        base_url="https://test.example.com",
        api_key="test-key",
        context_length=200000,
        max_output_length=4096,
        supports_tools=True,
    )
    return ClaudeAdapter(config)


class TestConvertContentBlock:
    """Tests for claude_format.convert_content_block."""

    def test_string_content(self):
        """Test that string content is wrapped in text block."""
        result = convert_content_block("Hello world")
        assert result == {"type": "text", "text": "Hello world"}

    def test_unknown_block_with_text_field(self):
        """Test that unknown blocks with text field are converted to text."""
        block = {"type": "unknown", "text": "Some text"}
        result = convert_content_block(block)
        assert result == {"type": "text", "text": "Some text"}

    def test_unknown_block_serialized_to_json(self):
        """Test that unknown blocks without text are JSON serialized."""
        block = {"type": "custom", "data": {"key": "value"}}
        result = convert_content_block(block)
        assert result["type"] == "text"
        assert "custom" in result["text"]
        assert "key" in result["text"]

    def test_image_url_missing_url(self):
        """Test image_url block with missing url returns error text."""
        block = {"type": "image_url", "image_url": {}}
        result = convert_content_block(block)

        assert result["type"] == "text"
        assert "Invalid image" in result["text"] or "no URL" in result["text"]


class TestParseDataUrl:
    """Tests for claude_format.parse_data_url."""

    @pytest.mark.parametrize(
        ("prefix", "media_type"),
        [
            pytest.param("data:image/jpeg;base64,", "image/jpeg", id="base64-jpeg"),
            pytest.param("data:image/png;base64,", "image/png", id="base64-png"),
            pytest.param("data:image/gif;base64,", "image/gif", id="base64-gif"),
            pytest.param("data:image/webp;base64,", "image/webp", id="base64-webp"),
            pytest.param("data:image/jpg;base64,", "image/jpeg", id="jpg-alias-normalized"),
            pytest.param(
                "data:image/jpeg;name=photo.jpg;base64,", "image/jpeg", id="name-parameter"
            ),
            pytest.param(
                "data:image/png;charset=utf-8;base64,", "image/png", id="charset-parameter"
            ),
            # A missing media type defaults to image/jpeg.
            pytest.param("data:;base64,", "image/jpeg", id="default-media-type"),
            # The ;base64 marker is recognized case-insensitively.
            pytest.param("data:image/jpeg;BASE64,", "image/jpeg", id="uppercase-base64-marker"),
        ],
    )
    def test_base64_data_url(self, prefix, media_type):
        data = base64.b64encode(b"fake image data").decode("ascii")

        result = parse_data_url(prefix + data)

        assert result == {
            "type": "image",
            "source": {"type": "base64", "media_type": media_type, "data": data},
        }

    def test_url_encoded_data_url(self):
        """Test URL-encoded (non-base64) data URL."""
        # URL-encode some bytes
        raw_bytes = b"\x89PNG\r\n\x1a\n"
        url_encoded = "%89PNG%0D%0A%1A%0A"
        data_url = f"data:image/png,{url_encoded}"

        result = parse_data_url(data_url)

        assert result["type"] == "image"
        assert result["source"]["type"] == "base64"
        assert result["source"]["media_type"] == "image/png"
        # Verify the data was re-encoded as base64
        decoded = base64.b64decode(result["source"]["data"])
        assert decoded == raw_bytes

    def test_unsupported_mime_type(self):
        """Test that unsupported MIME types return error text."""
        data = base64.b64encode(b"not an image").decode("ascii")
        data_url = f"data:application/pdf;base64,{data}"

        result = parse_data_url(data_url)

        assert result["type"] == "text"
        assert "Unsupported image type" in result["text"]

    def test_data_url_missing_comma(self):
        """Test data URL without comma separator."""
        result = parse_data_url("data:image/jpeg;base64")

        assert result["type"] == "text"
        assert "Invalid data URL format" in result["text"]


class TestConvertContentBlocks:
    """Tests for claude_format.convert_content_blocks."""

    def test_none_content(self):
        """Test None content returns empty list."""
        result = convert_content_blocks(None)
        assert result == []


class TestConvertMessagesWithImages:
    """Tests for _convert_messages with image content."""

    def test_tool_result_with_image(self, claude_adapter):
        """Test tool result containing image is converted."""
        data = base64.b64encode(b"screenshot").decode("ascii")
        messages = [
            {"role": "user", "content": "Take a screenshot"},
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {"name": "screenshot", "arguments": "{}"},
                    }
                ],
            },
            {
                "role": "tool",
                "tool_call_id": "call_1",
                "content": [
                    {"type": "text", "text": "Screenshot captured:"},
                    {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{data}"}},
                ],
            },
        ]

        result = claude_adapter._convert_messages(messages)

        # Find the tool_result block
        tool_result = None
        for msg in result:
            if msg["role"] == "user":
                for block in msg["content"]:
                    if block.get("type") == "tool_result":
                        tool_result = block
                        break

        assert tool_result is not None, "Should have tool_result block"
        content = tool_result["content"]
        assert len(content) == 2
        assert content[0]["type"] == "text"
        assert content[1]["type"] == "image"
        assert content[1]["source"]["type"] == "base64"

    def test_assistant_message_with_http_image(self, claude_adapter):
        """Test assistant message with HTTP URL image."""
        messages = [
            {"role": "user", "content": "Find an image"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Found this:"},
                    {"type": "image_url", "image_url": {"url": "https://example.com/result.png"}},
                ],
            },
        ]

        result = claude_adapter._convert_messages(messages)

        assistant_msgs = [m for m in result if m["role"] == "assistant"]
        content = assistant_msgs[0]["content"]
        assert content[1]["type"] == "image"
        assert content[1]["source"]["type"] == "url"
