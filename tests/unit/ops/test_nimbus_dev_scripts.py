"""Regression tests for ops/dev Nimbus scripts consuming structured stream chunks.

Both ``ops/dev/nimbus_lease_bench.py`` and ``ops/dev/nimbus_managed_stability.py``
call ``router.stream_chat_completion(...)`` directly. They must consume the
structured ``dict`` chunks (plus string control sentinels such as
``"data: [DONE]\\n\\n"``) without calling ``.strip()`` or ``json.loads()`` on
chunk dicts.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock

import pytest

from routing.routers import FixedRouter
from serving.adapters.base import ModelConfig
from serving.adapters.openai_compat import OpenAICompatAdapter

if TYPE_CHECKING:
    import types

_REPO_ROOT = Path(__file__).resolve().parents[3]
_OPS_DEV = _REPO_ROOT / "ops" / "dev"


def _load_ops_dev_module(
    monkeypatch: pytest.MonkeyPatch, name: str, path: Path
) -> types.ModuleType:
    """Import an ``ops/dev`` helper script without requiring optional ZMQ/manager extras."""
    if "zmq" not in sys.modules:
        monkeypatch.setitem(sys.modules, "zmq", MagicMock())
    for mod_name in (
        "llm_nimbus",
        "llm_nimbus.manager",
        "llm_nimbus.manager.client",
        "llm_nimbus.manager.contract",
    ):
        if mod_name not in sys.modules:
            monkeypatch.setitem(sys.modules, mod_name, MagicMock())
    monkeypatch.syspath_prepend(str(_OPS_DEV))

    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, name, module)
    spec.loader.exec_module(module)
    return module


def _make_router_with_sse_frames(model: str, frames: list[str]) -> FixedRouter:
    adapter = OpenAICompatAdapter(
        ModelConfig(
            id=model,
            name=model,
            provider="local",
            base_url="http://127.0.0.1:12003/v1",
            endpoint_id="local",
            processor="default",
        )
    )

    async def fake_stream_post(*_args: Any, **_kwargs: Any):
        for frame in frames:
            yield frame

    adapter.http = MagicMock(stream_post=fake_stream_post)
    router = FixedRouter()
    router.register_route(model, [(adapter, 1.0)])
    return router


@pytest.mark.unit
@pytest.mark.asyncio
async def test_nimbus_lease_bench_request_consumes_structured_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _load_ops_dev_module(
        monkeypatch, "nimbus_lease_bench", _OPS_DEV / "nimbus_lease_bench.py"
    )
    prompt_len = 32
    tokens = 3
    frames = [
        f"data: {json.dumps({'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': 'L'}, 'finish_reason': 'length' if n == tokens else None}], 'usage': {'prompt_tokens': prompt_len, 'completion_tokens': n, 'total_tokens': prompt_len + n}})}"
        for n in range(1, tokens + 1)
    ]
    frames.append(
        f"data: {json.dumps({'object': 'chat.completion.chunk', 'choices': [], 'usage': {'prompt_tokens': prompt_len, 'completion_tokens': tokens, 'total_tokens': prompt_len + tokens}})}"
    )
    frames.append("data: [DONE]")

    router = _make_router_with_sse_frames(bench.MODEL, frames)
    args = argparse.Namespace(prompt=prompt_len, tokens=tokens, check_policy=None)

    times = await bench.request(router, 1, args)
    assert len(times) == tokens


@pytest.mark.unit
@pytest.mark.asyncio
async def test_nimbus_managed_stability_stream_consumes_structured_chunks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bench = _load_ops_dev_module(
        monkeypatch, "nimbus_lease_bench", _OPS_DEV / "nimbus_lease_bench.py"
    )
    stability = _load_ops_dev_module(
        monkeypatch, "nimbus_managed_stability", _OPS_DEV / "nimbus_managed_stability.py"
    )
    tokens = 3
    frames = [
        f"data: {json.dumps({'object': 'chat.completion.chunk', 'choices': [{'index': 0, 'delta': {'content': 'L'}, 'finish_reason': 'length' if n == tokens else None}]})}"
        for n in range(1, tokens + 1)
    ]
    frames.append("data: [DONE]")

    router = _make_router_with_sse_frames(bench.MODEL, frames)
    await stability.stream(router, tokens=tokens)
