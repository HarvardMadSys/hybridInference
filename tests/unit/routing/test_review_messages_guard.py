"""Transient combination checks for #2595 and the Experiments dispatch guard."""

from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from routing.backends_leaf import LEAF_EXECUTOR_PARAM, LeafBackend
from serving.adapters import attempt_context as ctx
from serving.servers.routers.anthropic_messages import _MESSAGES_RESPONSE_KEY, _MessagesLeafExecutor


class SwitchOff(RuntimeError):
    pass


@pytest.mark.parametrize("gated", [False, True])
@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("phase", ["plain", "allow", "pre", "send"])
async def test_messages_with_experiment_guard(gated, stream, phase):
    sent = []
    budget = []
    active = phase != "pre"
    expected = b'event: message_stop\ndata: {"type":"message_stop"}\n\n'
    captured = []

    def check():
        if not active:
            raise SwitchOff()

    class Gate:
        def check_attempt(self, **kwargs):
            assert LEAF_EXECUTOR_PARAM not in kwargs["params"]
            budget.append(kwargs["at_send_time"])

    class Native:
        native_format = "anthropic"
        config = SimpleNamespace(endpoint_id="m:native", provider="native")

        def send(self, body):
            nonlocal active
            assert body["model"] == "m"
            assert ctx.get_dispatch_guard() is None
            assert ctx.get_attempt_state().model == "m"
            captured.append(ctx.get_attempt_state().send_validator)
            if phase == "send":
                active = False
            ctx.validate_upstream_send(self, api_key=None)
            sent.append("native")

        async def messages(self, body, **kwargs):
            self.send(body)
            return {"type": "message"}

        async def stream_messages(self, body, **kwargs):
            self.send(body)
            yield expected

    leaf = LeafBackend(
        Native(), endpoint_id="m:native", model_id="m", dispatch_gate=Gate() if gated else None
    )
    executor = _MessagesLeafExecutor(
        raw_body={"model": "m", "messages": [{"role": "user", "content": "test"}]},
        request_id="test",
        extra_headers=None,
        auto_selection=None,
        resolved=None,
        intent=None,
        openai_routes=[],
        session_id=None,
    )
    params = {LEAF_EXECUTOR_PARAM: executor}
    with ctx.push_attempt_state(model="m", provider="native"):
        state = ctx.raw_attempt_state()
        with ctx.push_dispatch_guard(check if phase != "plain" else None):
            with pytest.raises(SwitchOff) if phase in ("pre", "send") else nullcontext():
                if stream:
                    chunks = [c async for c in leaf.stream_chat_completion([], **params)]
                    assert chunks == [expected]
                else:
                    result = await leaf.chat_completion([], **params)
                    assert result[_MESSAGES_RESPONSE_KEY] == {"type": "message"}
            assert ctx.raw_attempt_state() is state
            assert ctx.get_dispatch_guard() is (check if phase != "plain" else None)
        assert ctx.get_dispatch_guard() is None

    assert sent == ([] if phase in ("pre", "send") else ["native"])
    assert (executor.last_endpoint_id is None) == (phase == "pre")
    assert budget.count(True) == int(gated and phase in ("allow", "plain"))
    for c in captured:
        if c is not None:
            with pytest.raises(RuntimeError, match="attempt has ended"):
                c(leaf.adapter)
