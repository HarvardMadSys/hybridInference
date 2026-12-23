"""The hybrid streaming path inspects and tags structured chunks with zero JSON work.

Every chunk of a stream served through ``HybridRouter`` is a structured ``dict``
(with non-JSON SSE control lines such as ``"data: [DONE]\\n\\n"`` passed
through as ``str``). Neither the frame helpers nor ``HybridRouter`` parses or
re-serializes JSON for content or routing chunks.

What must hold: which chunks are client-visible, how ``_routing`` dicts are
tagged without mutating inputs (while every other chunk goes out untouched),
and that zero ``json.loads`` or ``json.dumps`` calls occur across the entire
hybrid streaming path.
"""

from __future__ import annotations

import copy
import json
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import pytest

from routing.decisions import RoutingDecision
from routing.hybrid import HybridRouter
from routing.hybrid_stream_frames import carries_routing, is_client_visible, tag_backend_chunk

if TYPE_CHECKING:
    from collections.abc import AsyncGenerator

_MODEL_ID = "frames-model"
_MESSAGES = [{"role": "user", "content": "hi"}]


# Every shape a stream can carry, the awkward ones included:
# (chunk, expected_carries_routing, expected_visible, expected_tagged_or_same)
_CORPUS: list[tuple[Any, bool, bool, Any]] = [
    (
        {"choices": [], "_routing": {"provider": "p", "endpoint_id": "m:a"}},
        True,
        False,
        {"choices": [], "_routing": {"provider": "p", "endpoint_id": "m:a", "backend": "cloud"}},
    ),
    (
        {"choices": [], "usage": {"prompt_tokens": 1}, "_routing": {"upstream_cost_usd": 0.1}},
        True,
        True,
        {
            "choices": [],
            "usage": {"prompt_tokens": 1},
            "_routing": {"upstream_cost_usd": 0.1, "backend": "cloud"},
        },
    ),
    (
        {"choices": [], "_routing": {"provider": "p", "backend": "local"}},
        True,
        False,
        {"choices": [], "_routing": {"provider": "p", "backend": "local"}},
    ),
    (
        {"choices": [], "_routing": "not-a-dict"},
        True,
        False,
        {"choices": [], "_routing": "not-a-dict"},
    ),
    (
        {"choices": [{"delta": {"content": "hello"}}]},
        False,
        True,
        {"choices": [{"delta": {"content": "hello"}}]},
    ),
    (
        {"choices": [{"delta": {"content": 'quoting "_routing" in prose'}}]},
        False,
        True,
        {"choices": [{"delta": {"content": 'quoting "_routing" in prose'}}]},
    ),
    (
        {"model": "_routing", "choices": []},
        False,
        True,
        {"model": "_routing", "choices": []},
    ),
    ([1, 2, 3], False, True, [1, 2, 3]),
    ("data: [DONE]\n\n", False, True, "data: [DONE]\n\n"),
    (
        'data: {"choices": [], "_routing": {"provider": "p"}}\n\n',
        False,
        True,
        'data: {"choices": [], "_routing": {"provider": "p"}}\n\n',
    ),
    (
        'data: {"choices": [], "_routing": {"provider": broken}\n\n',
        False,
        True,
        'data: {"choices": [], "_routing": {"provider": broken}\n\n',
    ),
    ("data: not json at all\n\n", False, True, "data: not json at all\n\n"),
    ("", False, True, ""),
    (
        b'data: {"choices": [], "_routing": {}}\n\n',
        False,
        True,
        b'data: {"choices": [], "_routing": {}}\n\n',
    ),
]


@pytest.mark.unit
@pytest.mark.parametrize(
    ("chunk", "expected_carries", "expected_visible", "_expected_tagged"),
    _CORPUS,
    ids=[repr(entry[0]) for entry in _CORPUS],
)
def test_visibility_and_routing_detection(
    chunk, expected_carries, expected_visible, _expected_tagged
):
    assert carries_routing(chunk) is expected_carries
    assert is_client_visible(chunk) is expected_visible


@pytest.mark.unit
@pytest.mark.parametrize(
    ("chunk", "_expected_carries", "_expected_visible", "expected_tagged"),
    _CORPUS,
    ids=[repr(entry[0]) for entry in _CORPUS],
)
def test_tagging_preserves_behavior_without_mutating_input(
    chunk, _expected_carries, _expected_visible, expected_tagged
):
    original = copy.deepcopy(chunk)
    tagged = tag_backend_chunk(chunk, "cloud")
    assert tagged == expected_tagged
    assert chunk == original
    if not (isinstance(chunk, dict) and isinstance(chunk.get("_routing"), dict)):
        assert tagged is chunk


@pytest.mark.unit
def test_helpers_perform_zero_json_work_on_content_and_routing_chunks(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("structured chunk triggered JSON parsing or encoding")

    monkeypatch.setattr(json, "loads", refuse)
    monkeypatch.setattr(json, "dumps", refuse)

    content = {"choices": [{"delta": {"content": "hello"}}]}
    assert not carries_routing(content)
    assert is_client_visible(content) is True
    assert tag_backend_chunk(content, "cloud") is content

    routing = {"choices": [], "_routing": {"provider": "p", "endpoint_id": "m:a"}}
    assert carries_routing(routing) is True
    assert is_client_visible(routing) is False
    tagged = tag_backend_chunk(routing, "cloud", stamp=lambda r: r.update({"extra": True}))
    assert tagged == {
        "choices": [],
        "_routing": {"provider": "p", "endpoint_id": "m:a", "backend": "cloud", "extra": True},
    }
    assert routing["_routing"] == {"provider": "p", "endpoint_id": "m:a"}


# ---------------------------------------------------------------------------
# Through HybridRouter's stream
# ---------------------------------------------------------------------------


@dataclass
class _ForceBackend:
    backend_name: str

    def select_backend(self, model_id, messages, *, routing_options=None, **params):
        return RoutingDecision(backend=self.backend_name, target=None)

    def fallback_backends(self, model_id, messages, decision, *, routing_options=None, **params):
        return ()


@dataclass
class _ScriptedBackend:
    """Streams a fixed list of chunks and records the observations it is given."""

    backend_name: str
    frames: tuple[dict[str, Any] | str, ...] = ()
    observations: list[str] = field(default_factory=list)

    @property
    def name(self) -> str:
        return self.backend_name

    async def chat_completion(self, model_id, messages, **kwargs) -> dict[str, Any]:
        raise AssertionError("not used")

    async def stream_chat_completion(
        self, model_id, messages, **kwargs
    ) -> AsyncGenerator[dict[str, Any] | str]:
        for frame in self.frames:
            yield frame

    def record_observation(self, obs) -> None:
        self.observations.append(obs.endpoint_id)

    def get_provider_status(self) -> dict[str, dict[str, Any]]:
        return {}

    def owns_observation(self, obs) -> bool:
        return False

    def serves(self, model_id: str) -> bool:
        return True


def _stream_frames(
    content_chunks: int, *, trailing: dict[str, Any] | None = None
) -> tuple[dict[str, Any] | str, ...]:
    frames: list[dict[str, Any] | str] = [
        {"choices": [], "_routing": {"provider": "p", "endpoint_id": "m:primary"}}
    ]
    frames += [{"choices": [{"delta": {"content": f"t{i}"}}]} for i in range(content_chunks)]
    if trailing is not None:
        frames.append({"choices": [], "_routing": trailing})
    frames.append("data: [DONE]\n\n")
    return tuple(frames)


async def _drain(router: HybridRouter, request_id: str) -> list[Any]:
    return [
        chunk
        async for chunk in router.stream_chat_completion(
            _MODEL_ID, _MESSAGES, request_id=request_id
        )
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_hybrid_router_performs_zero_json_parses_or_encodes(monkeypatch):
    calls = {"loads": 0, "dumps": 0}
    real_loads = json.loads
    real_dumps = json.dumps

    def counting_loads(*args, **kwargs):
        calls["loads"] += 1
        return real_loads(*args, **kwargs)

    def counting_dumps(*args, **kwargs):
        calls["dumps"] += 1
        return real_dumps(*args, **kwargs)

    monkeypatch.setattr(json, "loads", counting_loads)
    monkeypatch.setattr(json, "dumps", counting_dumps)

    for content_chunks, trailing in (
        (10, None),
        (200, {"provider": "p", "endpoint_id": "m:primary", "upstream_cost_usd": 0.1}),
    ):
        calls["loads"] = 0
        calls["dumps"] = 0
        cloud = _ScriptedBackend("cloud", frames=_stream_frames(content_chunks, trailing=trailing))
        router = HybridRouter(
            policy=_ForceBackend("cloud"), local=_ScriptedBackend("local"), cloud=cloud
        )
        chunks = await _drain(router, f"req-{content_chunks}")
        expected_len = content_chunks + (3 if trailing is not None else 2)
        assert len(chunks) == expected_len
        assert chunks[0]["_routing"]["backend"] == "cloud"
        if trailing is not None:
            assert chunks[-2]["_routing"]["backend"] == "cloud"
        assert calls == {"loads": 0, "dumps": 0}
