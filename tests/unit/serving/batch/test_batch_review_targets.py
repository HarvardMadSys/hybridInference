"""Independent no-silent-loss regressions for Batch target admission."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from serving.batch import targets
from serving.batch.dispatch import dispatch_item
from tests.fixtures.batch_targets import MODEL, _owner, _setup


@pytest.mark.parametrize(
    "metadata",
    [
        {"cache_control": {"type": "ephemeral"}},
        {"citations": [{"type": "char_location", "cited_text": "result"}]},
    ],
)
def test_translated_tool_result_rejects_native_nested_text_metadata(metadata):
    body = {
        "model": "model",
        "max_tokens": 100,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tool1",
                        "content": [{"type": "text", "text": "result", **metadata}],
                    }
                ],
            }
        ],
    }
    assert targets.openai_translation_problem(body) is not None


def test_messages_tool_requirement_rejects_adapter_without_tools():
    body = {
        "model": "model",
        "max_tokens": 100,
        "messages": [{"role": "user", "content": "use tool"}],
        "tools": [{"name": "lookup", "input_schema": {"type": "object"}}],
    }
    adapter = SimpleNamespace(
        native_format="openai",
        config=SimpleNamespace(
            supports_tools=False,
            supported_params=["max_tokens"],
        ),
    )
    assert targets.adapter_problem(adapter, body) is not None


@pytest.mark.parametrize(
    "text",
    [
        {"verbosity": "low"},
        {"format": {"type": "unsupported-format"}},
    ],
)
async def test_responses_rejects_text_options_without_translation(monkeypatch, text):
    from serving.protocols.responses_translator import responses_request_to_chat_params

    monkeypatch.setattr(targets, "_cached_route_model", AsyncMock(return_value=("model", None)))
    body = {"model": "model", "input": "hello", "text": text}
    params, _dropped = responses_request_to_chat_params(body)
    assert "response_format" not in params
    assert "verbosity" not in params
    with pytest.raises(targets.ItemRejected):
        await targets._admit_responses(body, None)


@pytest.mark.parametrize(
    "output",
    [
        [{"type": "input_image", "image_url": "https://example.test/result.png"}],
        [{"type": "input_file", "file_id": "file-result"}],
    ],
)
async def test_responses_rejects_multimodal_tool_output(monkeypatch, output):
    monkeypatch.setattr(targets, "_cached_route_model", AsyncMock(return_value=("model", None)))
    body = {
        "model": "model",
        "input": [
            {"type": "function_call_output", "call_id": "call-review", "output": output},
        ],
    }
    with pytest.raises(targets.ItemRejected, match="only text tool outputs"):
        await targets._admit_responses(body, None)


async def test_responses_rejects_an_image_file_id_even_with_a_url():
    app, services, upstream, _ = _setup()
    upstream.config.input_modalities.append("image")
    ctx = targets.AdmissionContext(
        user_ctx=_owner(),
        routes=services.router.routes,
        services=services,
        visibility_resolver=None,
        embedding_adapters=None,
    )
    image = {"type": "input_image", "image_url": "https://example.test/image.png"}
    parts = [{"type": "input_text", "text": "Describe this."}, image]
    body = {"model": MODEL, "input": [{"role": "user", "content": parts}]}
    assert await targets.admit_item("responses", body, ctx) == MODEL

    image["file_id"] = "file-private"
    with pytest.raises(targets.ItemRejected) as refused:
        await targets.admit_item("responses", body, ctx)
    assert refused.value.param == "input"
    assert "input.0.content.1.file_id" in refused.value.message

    # A batch admitted before the check was added may still be waiting to run.
    result = await dispatch_item(
        app=app, services=services, user_ctx=_owner(), body=body, batch_id="b", target="responses"
    )
    assert result.status_code == 400
    assert result.error["message"] == refused.value.message
    assert upstream.calls == []
