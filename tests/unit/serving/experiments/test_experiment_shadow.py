"""Shadow replay: the services a shadow runs with, and what it never touches of the user's.

The isolation tests send each covered surface's requests, streaming and not,
through a test gateway whose experiment sends every shadow to a target that
answers, hangs or fails, and check that the user's request is answered and
recorded as with no experiment, and that the shadow wrote nothing of the user's.
The same requests check that each arm's answer is recorded in full.
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import aiohttp
import pytest

from routing.routers import FixedRouter
from serving.experiments import isolation
from serving.experiments.shadow import (
    SHADOW_LOG_STORE,
    CapturingLogger,
    RouterView,
)
from tests.fixtures.experiments import (
    CALLER,
    CANDIDATE,
    MODEL,
    FakeResponseStore,
    FakeResultStore,
    Upstream,
    engine_variant,
    gateway,
    model_config,
    offer_experiments,
    prompt_variant,
    running_experiment,
    with_timeout,
)


@pytest.fixture(autouse=True)
def _auth_disabled(monkeypatch):
    monkeypatch.setenv("USER_AUTH_ENABLED", "0")
    offer_experiments(monkeypatch)


@pytest.fixture(autouse=True)
def _no_breaches():
    isolation.reset_breaches()
    yield
    assert isolation.breaches() == {}, "a shadow's write reached a guard"


# -- the services ---------------------------------------------------------------


def test_the_router_view_reads_the_route_table_and_nothing_else():
    live = SimpleNamespace(
        routes={"chat-a": "route"},
        batch_route_resolver="resolver",
        endpoint_health_registry="health",
        eligible_adapters=lambda *a: [],
    )
    view = RouterView(live)
    assert view.routes == {"chat-a": "route"}
    assert view.batch_route_resolver == "resolver"
    for name in ("endpoint_health_registry", "eligible_adapters", "chat_completion"):
        with pytest.raises(AttributeError):
            getattr(view, name)
    # A reader that tolerates a missing attribute finds none.
    assert getattr(view, "endpoint_health_registry", None) is None


def test_the_log_store_is_present_and_never_used():
    assert SHADOW_LOG_STORE
    with pytest.raises(AttributeError):
        SHADOW_LOG_STORE.log_request  # noqa: B018
    with pytest.raises(AttributeError):
        SHADOW_LOG_STORE.persist_enabled  # noqa: B018


def test_the_logger_keeps_its_first_row_and_counts_the_rest():
    logger = CapturingLogger()
    row = {"request_id": "shd_1", "status_code": 200}
    logger.schedule_log("shd_1", row)
    row["status_code"] = 500
    logger.schedule_log("shd_1", {"status_code": 500})
    assert logger.row == {"request_id": "shd_1", "status_code": 200}
    assert logger.extra_rows == 1
    # It writes nowhere.
    assert logger._log_store is None


# -- isolation ------------------------------------------------------------------

_SURFACES = {
    "chat": ("/v1/chat/completions", {"messages": [{"role": "user", "content": "Hi"}]}),
    "completion": ("/completion", {"messages": [{"role": "user", "content": "Hi"}]}),
    "responses": ("/v1/responses", {"input": "Hi"}),
    "messages": (
        "/v1/messages",
        {"max_tokens": 256, "messages": [{"role": "user", "content": "Hi"}]},
    ),
}


def _target(behaviour: str) -> tuple[Upstream, asyncio.Event | None]:
    if behaviour == "hangs":
        gate = asyncio.Event()
        return Upstream(model_config("candidate"), text="B answer", gate=gate), gate
    if behaviour == "fails":
        error = aiohttp.ClientConnectionError("refused")
        return Upstream(model_config("candidate"), text="B answer", error=error), None
    return Upstream(model_config("candidate"), text="B answer"), None


@pytest.mark.parametrize("behaviour", ["answers", "hangs", "fails"])
@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
async def test_the_user_is_answered_and_recorded_as_ever_whatever_the_shadow_does(
    surface, stream, behaviour
):
    path, body = _SURFACES[surface]
    candidate, gate = _target(behaviour)
    # Only the hanging target needs the timeout to fire; the others get one a
    # slow CI runner cannot reach, so an answering shadow is never cut short.
    timeout_s = 0.5 if behaviour == "hangs" else 5.0
    experiment = with_timeout(
        running_experiment(variant=engine_variant(route_id=CANDIDATE)), timeout_s
    )
    response_store = FakeResponseStore()
    gw = await gateway(
        candidate, experiments=(experiment,), response_store=response_store, user_ctx=CALLER
    )
    try:
        response = await gw.post(path, json_body={"model": MODEL, "stream": stream, **body})
        assert response.status_code == 200, response.text
        assert "A answer" in response.text
        assert "B answer" not in response.text
        if behaviour == "hangs":
            # Answered while the shadow still waits on its target.
            assert gw.runner.running
        [row] = await gw.logged()
        await gw.shadows_end()
    finally:
        if gate is not None:
            gate.set()
        await gw.close()
    # The user's row alone, as with no experiment.
    assert len(gw.log_store.rows) == 1
    assert row["status_code"] == 200
    assert row["metadata"]["endpoint_id"] == f"{MODEL}:prod"
    # The user's own turn only.
    assert len(response_store.saves) == (1 if surface == "responses" else 0)
    # A target reached through a leaf, or a Messages shadow's records of its
    # own, keeps no health or prefill in the router's.
    assert CANDIDATE not in gw.router.endpoint_health_registry.snapshot()
    assert CANDIDATE not in gw.router.prefill_load.snapshot()
    assert len(gw.prod.calls) == 1
    [paired] = gw.store.merged().values()
    assert paired.primary.status_code == 200
    expected = {"answers": "ok", "hangs": "timeout", "fails": "error"}[behaviour]
    assert paired.shadow.status == expected, paired.shadow
    if behaviour == "fails":
        assert paired.shadow.error_class == "connection"
    assert paired.shadow.endpoint_id == CANDIDATE or behaviour != "answers"


class _ChecksWeather(Upstream):
    """An upstream that says it will check, then calls ``get_weather`` for *city*."""

    def __init__(self, location: str, city: str) -> None:
        super().__init__(model_config(location), text="Let me check.")
        self.arguments = json.dumps({"city": city})

    async def chat_completion(self, messages: list[dict], **params) -> dict:
        await self._wait(messages, params)
        call = {
            "id": f"call_{self.config.endpoint_id}",
            "type": "function",
            "function": {"name": "get_weather", "arguments": self.arguments},
        }
        return self.format_response(
            content=self.text, model=self.config.id, tool_calls=[call], finish_reason="tool_calls"
        )

    async def stream_chat_completion(self, messages: list[dict], **params):
        await self._wait(messages, params)
        yield self.format_stream_chunk(self.text, self.config.id)
        # The arguments arrive in two pieces, as an engine streams them.
        half = len(self.arguments) // 2
        opening = {
            "index": 0,
            "id": f"call_{self.config.endpoint_id}",
            "type": "function",
            "function": {"name": "get_weather", "arguments": self.arguments[:half]},
        }
        rest = {"index": 0, "function": {"arguments": self.arguments[half:]}}
        yield self.format_tool_chunk([opening], self.config.id)
        yield self.format_tool_chunk([rest], self.config.id)
        yield self.format_stream_chunk("", self.config.id, finish_reason="tool_calls")
        yield "data: [DONE]\n\n"


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
async def test_each_arms_answer_is_kept_with_its_tool_calls(surface, stream):
    path, body = _SURFACES[surface]
    experiment = with_timeout(
        running_experiment(variant=engine_variant(route_id=CANDIDATE), store_text=True), 5.0
    )
    gw = await gateway(
        _ChecksWeather("candidate", "Lyon"),
        experiments=(experiment,),
        prod=_ChecksWeather("prod", "Paris"),
        response_store=FakeResponseStore(),
        user_ctx=CALLER,
        store=FakeResultStore(persist_text=True),
    )
    try:
        response = await gw.post(path, json_body={"model": MODEL, "stream": stream, **body})
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    [paired] = gw.store.merged().values()
    # The user's answer read from the row their request logged, the shadow's
    # from the row its replay built: each with its call, and told apart.
    assert paired.primary.response_text == (
        'Let me check.\n[tool_call] get_weather({"city": "Paris"})'
    )
    assert paired.shadow.response_text == (
        'Let me check.\n[tool_call] get_weather({"city": "Lyon"})'
    )
    assert paired.primary.response_hash != paired.shadow.response_hash


def _said(messages: list[dict]) -> list[tuple[str, str]]:
    """Each message's role and text, its text parts joined."""
    said = []
    for message in messages:
        content = message["content"]
        if isinstance(content, list):
            content = "".join(part.get("text", "") for part in content)
        said.append((message["role"], content))
    return said


@pytest.mark.parametrize("stream", [False, True], ids=["whole", "stream"])
@pytest.mark.parametrize("surface", sorted(_SURFACES))
async def test_a_prompt_variants_shadow_carries_its_change_and_the_users_request_does_not(
    surface, stream
):
    path, body = _SURFACES[surface]
    candidate = Upstream(model_config("candidate"), text="B answer")
    experiment = running_experiment(
        variant=prompt_variant(system="Answer formally.", user="Be concise.")
    )
    gw = await gateway(
        candidate,
        experiments=(experiment,),
        response_store=FakeResponseStore(),
        user_ctx=CALLER,
    )
    try:
        response = await gw.post(path, json_body={"model": MODEL, "stream": stream, **body})
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    assert "A answer" in response.text and "B answer" not in response.text
    [users] = gw.prod.calls
    [shadows] = candidate.calls
    assert _said(users["messages"]) == [("user", "Hi")]
    assert _said(shadows["messages"]) == [
        ("system", "Answer formally."),
        ("user", "Hi\n\nBe concise."),
    ]
    [paired] = gw.store.merged().values()
    assert paired.variant_kind == "prompt"
    assert paired.shadow.status == "ok"
    assert paired.shadow.endpoint_id == CANDIDATE


async def test_a_responses_shadow_reads_the_users_history_and_stores_no_turn():
    history = json.dumps([{"role": "user", "content": "Earlier"}])
    response_store = FakeResponseStore({("resp_prev", CALLER["user_id"]): (history, len(history))})
    candidate = Upstream(model_config("candidate"), text="B answer")
    gw = await gateway(candidate, response_store=response_store, user_ctx=CALLER)
    try:
        response = await gw.post(
            "/v1/responses",
            json_body={"model": MODEL, "input": "And now?", "previous_response_id": "resp_prev"},
        )
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200, response.text
    # Both arms read the history as its owner.
    assert response_store.reads == [("resp_prev", "u-1"), ("resp_prev", "u-1")]
    [shadow_call] = candidate.calls
    assert [m["content"] for m in shadow_call["messages"]] == ["Earlier", "And now?"]
    # The user's turn is stored; the shadow's never is.
    [saved] = response_store.saves
    assert saved["previous_response_id"] == "resp_prev"
    [paired] = gw.store.merged().values()
    assert paired.shadow.status == "ok"


class _RecordingRouter(FixedRouter):
    """A Fixed router that keeps the observations it is given."""

    def __init__(self) -> None:
        super().__init__()
        self.observations: list = []

    def record_observation(self, obs) -> None:
        self.observations.append(obs)


async def test_a_router_target_learns_from_its_shadows_and_the_users_router_never_does():
    lab = Upstream(model_config("one", model="lab"), text="B answer")
    router = _RecordingRouter()
    experiment = running_experiment(
        variant=engine_variant(mode="router", model="lab", route_id=None)
    )
    gw = await gateway(
        experiments=(experiment,),
        extra_routes={"lab": [(lab, 1.0)]},
        roles={"lab": "admin"},
        router=router,
        user_ctx=CALLER,
    )
    try:
        response = await gw.post()
        await gw.logged()
        await gw.shadows_end()
    finally:
        await gw.close()
    assert response.status_code == 200
    assert len(lab.calls) == 1
    assert len(gw.prod.calls) == 1
    by_model = {}
    for obs in router.observations:
        by_model.setdefault(obs.model_id, []).append(obs.endpoint_id)
    # Each router learns from its own model's requests only.
    assert by_model == {MODEL: [f"{MODEL}:prod"], "lab": ["lab:one"]}
    [paired] = gw.store.merged().values()
    assert (paired.target_mode, paired.target_model) == ("router", "lab")
    assert paired.shadow.endpoint_id == "lab:one"
    assert paired.shadow.status == "ok"


async def test_a_router_target_only_admins_may_use_gets_copies_of_a_users_requests():
    lab = Upstream(model_config("one", model="lab"), text="B answer")
    variant = engine_variant(mode="router", model="lab", route_id=None)
    gw = await gateway(
        experiments=(running_experiment(variant=variant),),
        extra_routes={"lab": [(lab, 1.0)]},
        roles={"lab": "admin"},
        user_ctx=CALLER,
    )
    # As bootstrap does: from then on each attempt is checked against its model's role.
    gw.services.routing_reconciler.seed_from_services()
    try:
        assert (await gw.post()).status_code == 200
        await gw.shadows_end()
    finally:
        await gw.close()
    assert len(lab.calls) == 1
