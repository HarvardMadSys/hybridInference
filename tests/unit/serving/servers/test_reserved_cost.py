"""What a request reserves against its caller's limits while it runs (M19).

The prompt (its body's size, within the model's context window) and the output
it allows (the output-limit fields its API reads, within the model's output
limit), at the dearest of the model's routes, bounded by
``quota.estimate_request_cost``. An auto model's at the dearest of the models
its tier may serve the caller; a batch item's from the body its attempt sends,
by the same estimate.
"""

from __future__ import annotations

import json
import math
import types
from typing import Any

import pytest
from fastapi.routing import APIRoute, _IncludedRouter

from serving import quota
from serving.adapters.anthropic_translator import anthropic_request_to_openai
from serving.protocols.responses_translator import responses_request_to_chat_params
from serving.schemas import ChatCompletionRequest
from serving.servers.concurrency import (
    ESTIMATE_SURFACE_ATTRIBUTE,
    OUTPUT_LIMIT_FIELDS,
    _reserved_cost,
    enforce_user_concurrency,
    estimated_as,
    request_cost_estimate,
)
from serving.servers.routers.playground import PlaygroundChatRequest, _playground_slot
from serving.storage.batch_store import (
    TARGET_CHAT,
    TARGET_EMBEDDINGS,
    TARGET_MESSAGES,
    TARGET_RESPONSES,
)


def _config(
    prompt: str,
    completion: str,
    *,
    context: int = 100_000,
    max_output: int = 8_000,
    model_type: str = "chat",
) -> Any:
    return types.SimpleNamespace(
        id="m",
        pricing={"prompt": prompt, "completion": completion},
        context_length=context,
        max_output_length=max_output,
        model_type=model_type,
    )


def _router(*configs: Any) -> Any:
    adapters = [(types.SimpleNamespace(config=config), 1.0) for config in configs]
    return types.SimpleNamespace(routes={"m": types.SimpleNamespace(adapters=adapters)})


def _routes(**configs: Any) -> Any:
    """A router with a route for each model named, served at its config."""
    return types.SimpleNamespace(
        routes={
            model: types.SimpleNamespace(adapters=[(types.SimpleNamespace(config=config), 1.0)])
            for model, config in configs.items()
        }
    )


def _endpoint(surface: str | None) -> Any:
    """A route's endpoint serving *surface*'s API; one that names none for None."""

    async def endpoint() -> None:
        return None

    return endpoint if surface is None else estimated_as(surface)(endpoint)


def _request(payload: dict[str, Any], *, pad_to: int = 0, surface: str | None = "chat") -> Any:
    """The request admission read, on a route serving *surface* (Chat Completions by default)."""
    body = json.dumps(payload).encode()
    body += b" " * max(0, pad_to - len(body))
    route = types.SimpleNamespace(endpoint=_endpoint(surface))
    return types.SimpleNamespace(_body=body, _json=payload, scope={"route": route})


def _cost(prompt_tokens: int, output_tokens: int, prompt: float, completion: float) -> float:
    return (prompt_tokens * prompt + output_tokens * completion) / 1_000_000


def test_the_prompt_and_the_output_asked_for_at_the_dearest_route():
    request = _request({"model": "m", "max_tokens": 1_000}, pad_to=40_000)
    router = _router(_config("1", "2"), _config("3", "4"))

    reserved = _reserved_cost(request, "m", router=router, embedding_adapters={})

    assert reserved == pytest.approx(_cost(10_000, 1_000, 3, 4))


def test_without_max_tokens_the_model_output_limit_is_reserved():
    request = _request({"model": "m"}, pad_to=4_000)

    reserved = _reserved_cost(
        request, "m", router=_router(_config("1", "2")), embedding_adapters={}
    )

    assert reserved == pytest.approx(_cost(1_000, 8_000, 1, 2))


def test_the_estimate_stays_within_what_the_model_can_take():
    request = _request({"model": "m", "max_tokens": 10**9}, pad_to=8_000_000)

    reserved = _reserved_cost(
        request, "m", router=_router(_config("1", "2", context=50_000)), embedding_adapters={}
    )

    assert reserved == pytest.approx(_cost(50_000, 8_000, 1, 2))


def test_an_embedding_reserves_its_input_only():
    embedding = types.SimpleNamespace(config=_config("4", "9", model_type="embedding"))
    request = _request({"model": "e", "input": "x"}, pad_to=400_000)

    reserved = _reserved_cost(
        request, "e", router=types.SimpleNamespace(routes={}), embedding_adapters={"e": embedding}
    )

    assert reserved == pytest.approx(_cost(100_000, 0, 4, 0))


@pytest.mark.parametrize(
    ("model", "incoming"),
    [
        ("unknown", _request({"model": "unknown"}, pad_to=40_000)),
        ("m", types.SimpleNamespace()),  # the body was not read
        (None, _request({}, pad_to=40_000)),
    ],
    ids=["unknown-model", "body-not-read", "no-model"],
)
def test_without_a_price_or_a_body_the_flat_minimum_is_reserved(model, incoming):
    reserved = _reserved_cost(
        incoming, model, router=_router(_config("9", "9")), embedding_adapters={}
    )

    assert reserved == quota.ESTIMATED_REQUEST_COST_USD


def test_the_estimate_is_bounded_both_ways():
    small = quota.estimate_request_cost(
        prompt_tokens=10, output_tokens=10, prompt_price=0.1, completion_price=0.1
    )
    large = quota.estimate_request_cost(
        prompt_tokens=10**7, output_tokens=10**6, prompt_price=75, completion_price=150
    )
    nan = quota.estimate_request_cost(
        prompt_tokens=10, output_tokens=10, prompt_price=math.nan, completion_price=1
    )

    assert small == quota.ESTIMATED_REQUEST_COST_USD
    assert large == nan == quota.MAX_RESERVED_REQUEST_COST_USD


# -- every API and a batch item: the body sent and the field its API forwards --------

#: Every output-limit field a body may carry, each set to 1: the ones its API
#: ignores must not shrink the estimate.
_TINY = {"max_tokens": 1, "max_completion_tokens": 1, "max_output_tokens": 1}


@pytest.mark.parametrize(
    ("surface", "payload", "output_tokens"),
    [
        pytest.param(
            "chat", {"max_output_tokens": 1, "max_tokens": 600}, 600, id="chat-max_tokens"
        ),
        pytest.param(
            "chat", {"max_completion_tokens": 700}, 700, id="chat-max_completion_tokens-alone"
        ),
        pytest.param(
            "chat",
            {"max_tokens": 600, "max_completion_tokens": 500},
            500,
            id="chat-both-the-smaller",
        ),
        pytest.param(
            "chat",
            {"max_tokens": 500, "max_completion_tokens": 600},
            500,
            id="chat-both-the-smaller-first",
        ),
        pytest.param("chat", {"max_output_tokens": 1}, 8_000, id="chat-max_output_tokens-alone"),
        pytest.param("chat", {}, 8_000, id="chat-no-limit"),
        pytest.param("messages", {**_TINY, "max_tokens": 600}, 600, id="messages-max_tokens"),
        pytest.param(
            "messages", {"max_completion_tokens": 1}, 8_000, id="messages-max_tokens-absent"
        ),
        pytest.param(
            "responses", {**_TINY, "max_output_tokens": 500}, 500, id="responses-max_output_tokens"
        ),
        pytest.param("responses", {"max_tokens": 1}, 8_000, id="responses-max_tokens-alone"),
        pytest.param(
            "responses",
            {"max_completion_tokens": 1},
            8_000,
            id="responses-max_completion_tokens-alone",
        ),
        pytest.param(None, _TINY, 8_000, id="unknown-api"),
    ],
)
def test_the_output_is_the_limit_the_api_reads(surface, payload, output_tokens):
    """A field its API ignores never shrinks the estimate; without those it reads, the limit.

    Chat Completions reads ``max_tokens`` and its alias ``max_completion_tokens``
    and runs with the smaller (``max_output_tokens`` is dropped), Messages
    ``max_tokens``, and Responses ``max_output_tokens`` alone. Trusting the
    first field present, a body that set an ignored one to 1 was reserved at
    the flat minimum while it ran with the limit it also sent, or with none.
    """
    payload = {"model": "m", **payload}
    body = json.dumps(payload).encode() + b" " * 40_000

    reserved = request_cost_estimate(
        body,
        payload,
        ["m"],
        surface=surface,
        router=_router(_config("2", "10")),
        embedding_adapters={},
    )

    assert reserved == pytest.approx(_cost(len(body) // 4, output_tokens, 2, 10))


@pytest.mark.parametrize("asked", [0, -5, 2.5, "900", True, None], ids=repr)
def test_a_limit_that_is_not_a_positive_integer_reserves_the_output_limit(asked):
    payload = {"model": "m", "max_tokens": asked}
    body = json.dumps(payload).encode()

    reserved = request_cost_estimate(
        body,
        payload,
        ["m"],
        surface="chat",
        router=_router(_config("2", "10")),
        embedding_adapters={},
    )

    assert reserved == pytest.approx(_cost(len(body) // 4, 8_000, 2, 10))


def test_an_embeddings_input_is_estimated_alone():
    embedding = types.SimpleNamespace(config=_config("4", "9", model_type="embedding"))
    payload = {"model": "e", "input": ["x"]}
    body = json.dumps(payload).encode() + b" " * 40_000

    reserved = request_cost_estimate(
        body,
        payload,
        ["e"],
        surface="embeddings",
        router=types.SimpleNamespace(routes={}),
        embedding_adapters={"e": embedding},
    )

    assert reserved == pytest.approx(_cost(len(body) // 4, 0, 4, 0))


def test_the_embeddings_api_writes_no_output_whatever_its_model_is_typed():
    """A catalog's ``type: embedding`` leaves the route's config typed ``chat``."""
    embedding = types.SimpleNamespace(config=_config("4", "9", max_output=8_000))
    payload = {"model": "e", "input": ["x"]}
    body = json.dumps(payload).encode() + b" " * 40_000

    reserved = request_cost_estimate(
        body,
        payload,
        ["e"],
        surface="embeddings",
        router=types.SimpleNamespace(routes={}),
        embedding_adapters={"e": embedding},
    )

    assert reserved == pytest.approx(_cost(len(body) // 4, 0, 4, 9))


def test_a_body_that_is_not_bytes_is_estimated_at_the_flat_minimum():
    reserved = request_cost_estimate(
        None,
        {"model": "m"},
        ["m"],
        surface="chat",
        router=_router(_config("9", "9")),
        embedding_adapters={},
    )

    assert reserved == quota.ESTIMATED_REQUEST_COST_USD


# -- the API a request is estimated as: the one its route declares ---------------------


@pytest.mark.parametrize(
    ("surface", "output_tokens"),
    [("chat", 1), ("messages", 600), ("responses", 500), (None, 8_000)],
    ids=["chat", "messages", "responses", "undeclared"],
)
def test_a_request_is_estimated_as_the_api_its_route_declares(surface, output_tokens):
    """Admission runs before the route, so the route says which fields its API reads.

    Chat reads ``max_completion_tokens`` as ``max_tokens``, the smaller of the
    two; Messages and Responses ignore it.
    """
    request = _request(
        {"model": "m", "max_tokens": 600, "max_output_tokens": 500, "max_completion_tokens": 1},
        pad_to=40_000,
        surface=surface,
    )

    reserved = _reserved_cost(
        request, "m", router=_router(_config("2", "10")), embedding_adapters={}
    )

    assert reserved == pytest.approx(_cost(10_000, output_tokens, 2, 10))


def test_a_request_read_outside_a_route_trusts_no_output_field():
    request = types.SimpleNamespace(
        _body=json.dumps({"model": "m", "max_tokens": 1}).encode(), _json={"max_tokens": 1}
    )

    reserved = _reserved_cost(
        request, "m", router=_router(_config("2", "10")), embedding_adapters={}
    )

    assert reserved == pytest.approx(_cost(len(request._body) // 4, 8_000, 2, 10))


def test_an_api_the_estimate_does_not_know_cannot_be_declared():
    with pytest.raises(ValueError, match="unknown API"):
        estimated_as("completions")


def test_a_declaration_marks_the_endpoint_itself():
    async def endpoint() -> None:
        return None

    assert estimated_as("responses")(endpoint) is endpoint
    assert getattr(endpoint, ESTIMATE_SURFACE_ATTRIBUTE) == "responses"


# -- an auto model: the models its tier may serve the caller --------------------------


def test_an_auto_model_reserves_at_the_dearest_model_its_tier_may_serve():
    """Each price and limit at the dearest of every candidate's routes, as for one model's."""
    router = _routes(
        cheap=_config("1", "2", context=200_000, max_output=4_000),
        dear=_config("15", "75", context=50_000, max_output=32_000),
    )
    request = _request({"model": "auto"}, pad_to=400_000)

    reserved = _reserved_cost(
        request, "auto", router=router, embedding_adapters={}, candidates=["cheap", "dear"]
    )

    assert reserved == pytest.approx(_cost(100_000, 32_000, 15, 75))


def test_an_auto_model_whose_tier_offers_the_caller_nothing_reserves_the_flat_minimum():
    request = _request({"model": "auto"}, pad_to=40_000)

    reserved = _reserved_cost(
        request,
        "auto",
        router=_routes(dear=_config("15", "75")),
        embedding_adapters={},
        candidates=[],
    )

    assert reserved == quota.ESTIMATED_REQUEST_COST_USD


# -- the name a model is found by: as given, and as the Anthropic alias map gives it ---


def test_a_model_registered_under_an_id_the_alias_map_rewrites_is_estimated_at_its_route():
    """Chat Completions serves a model registered as ``claude-opus-4-6`` by that route.

    Looked up only as the alias map rewrites it (``claude-opus-4.6``, not
    registered here), the request found no route and was reserved at the
    flat minimum while it ran at $15/$75 per million.
    """
    router = _routes(**{"claude-opus-4-6": _config("15", "75")})
    request = _request({"model": "claude-opus-4-6", "max_tokens": 1_000}, pad_to=4_000)

    reserved = _reserved_cost(request, "claude-opus-4-6", router=router, embedding_adapters={})

    assert reserved == pytest.approx(_cost(1_000, 1_000, 15, 75))


def test_a_registered_id_the_alias_map_rewrites_is_estimated_at_the_dearer_of_its_routes():
    """Chat Completions serves it by its own route, Messages by its alias's: either may run it."""
    router = _routes(
        **{"claude-sonnet-4-5": _config("15", "75"), "claude-sonnet-4.6": _config("3", "15")}
    )
    request = _request({"model": "claude-sonnet-4-5", "max_tokens": 1_000}, pad_to=4_000)

    reserved = _reserved_cost(request, "claude-sonnet-4-5", router=router, embedding_adapters={})

    assert reserved == pytest.approx(_cost(1_000, 1_000, 15, 75))


def test_an_anthropic_display_name_is_estimated_at_the_model_it_is_an_alias_of():
    """Messages serves ``claude-3-opus-latest`` by the registry id the alias map gives it."""
    router = _routes(**{"claude-opus-4.7": _config("15", "75")})
    request = _request(
        {"model": "claude-3-opus-latest", "max_tokens": 1_000}, pad_to=4_000, surface="messages"
    )

    reserved = _reserved_cost(request, "claude-3-opus-latest", router=router, embedding_adapters={})

    assert reserved == pytest.approx(_cost(1_000, 1_000, 15, 75))


def test_an_auto_candidate_registered_under_an_id_the_alias_map_rewrites_counts():
    """A tier's candidates are route ids, served as they are named.

    Looked up as the alias map rewrites them, ``claude-opus-4-6`` dropped out
    and the request was reserved at the cheaper candidate alone.
    """
    router = _routes(cheap=_config("1", "2"), **{"claude-opus-4-6": _config("15", "75")})
    request = _request({"model": "auto"}, pad_to=4_000)

    reserved = _reserved_cost(
        request,
        "auto",
        router=router,
        embedding_adapters={},
        candidates=["cheap", "claude-opus-4-6"],
    )

    assert reserved == pytest.approx(_cost(1_000, 8_000, 15, 75))


# -- the field each API forwards, as the APIs themselves read it -----------------------


def _chat(**limits: Any) -> ChatCompletionRequest:
    return ChatCompletionRequest.model_validate({"model": "m", "messages": [], **limits})


def test_the_chat_request_forwards_the_smaller_of_its_two_limits_as_max_tokens():
    """``ChatCompletionRequest`` reads ``max_completion_tokens`` as ``max_tokens``.

    Its output-limit fields fold into the one ``max_tokens`` every reader of the
    request sees and the route forwards; ``max_output_tokens`` is not one.
    """
    assert OUTPUT_LIMIT_FIELDS["chat"] == ("max_tokens", "max_completion_tokens")
    assert _chat(**{**_TINY, "max_tokens": 600}).max_tokens == 1
    assert _chat(max_completion_tokens=700).max_tokens == 700
    assert _chat(max_tokens=600, max_completion_tokens=700).max_tokens == 600
    assert _chat(max_tokens=600).max_tokens == 600
    assert _chat(max_output_tokens=1).max_tokens is None
    for schema in (ChatCompletionRequest, PlaygroundChatRequest):
        assert {"max_tokens", "max_completion_tokens"} <= set(schema.model_fields)
        assert "max_output_tokens" not in schema.model_fields


@pytest.mark.parametrize("limits", [{"max_completion_tokens": 0}, {"max_completion_tokens": -1}])
def test_a_chat_alias_that_is_not_a_count_is_refused_as_max_tokens_is(limits):
    with pytest.raises(ValueError, match="max_completion_tokens"):
        _chat(**limits)


def test_the_responses_translation_forwards_max_output_tokens_alone():
    params, _dropped = responses_request_to_chat_params({**_TINY, "max_output_tokens": 500})
    without, _dropped = responses_request_to_chat_params(
        {"max_tokens": 9, "max_completion_tokens": 9}
    )

    assert OUTPUT_LIMIT_FIELDS["responses"] == ("max_output_tokens",)
    assert params == {"max_tokens": 500}
    assert without == {}


def test_the_messages_translation_forwards_max_tokens_alone():
    _messages, params = anthropic_request_to_openai(
        {"model": "m", "messages": [{"role": "user", "content": "hi"}], **_TINY, "max_tokens": 600}
    )

    assert OUTPUT_LIMIT_FIELDS["messages"] == ("max_tokens",)
    assert params == {"max_tokens": 600}


def test_every_batch_target_is_an_api_the_estimate_knows():
    """A batch item is estimated as the API its target names (``BatchScheduler._estimated_cost``)."""
    targets = {TARGET_CHAT, TARGET_EMBEDDINGS, TARGET_MESSAGES, TARGET_RESPONSES}

    assert targets == set(OUTPUT_LIMIT_FIELDS)


#: Every route its admission estimates, and the API it serves.
ADMITTED = {
    "/v1/chat/completions": "chat",
    "/completion": "chat",
    "/v1/completions": "chat",
    "/v1/responses": "responses",
    "/v1/messages": "messages",
    "/anthropic/v1/messages": "messages",
    "/v1/embeddings": "embeddings",
    "/internal/playground/chat": "chat",
    "/internal/playground/responses": "responses",
    "/internal/playground/messages": "messages",
}


def _calls(dependant: Any) -> list[Any]:
    """Every dependency *dependant* resolves, its own dependencies' included."""
    calls: list[Any] = []
    for dependency in dependant.dependencies:
        calls.append(dependency.call)
        calls.extend(_calls(dependency))
    return calls


def test_every_route_admission_estimates_declares_the_api_it_serves(monkeypatch):
    """A route its admission estimates without a declaration would trust no field at all.

    The estimate is made before the route runs (``enforce_user_concurrency``,
    and the playground's slot), so only the route can say which output-limit
    field its API forwards.
    """
    from serving.servers.app import create_app

    monkeypatch.setenv("USER_AUTH_ENABLED", "0")

    def routes(entries):
        for entry in entries:
            if isinstance(entry, _IncludedRouter):
                yield from entry.effective_route_contexts()
            elif isinstance(entry, APIRoute):
                yield entry

    seen: dict[str, str | None] = {}
    for route in routes(create_app().routes):
        calls = _calls(route.dependant)
        if enforce_user_concurrency in calls or _playground_slot in calls:
            seen[route.path] = getattr(route.endpoint, ESTIMATE_SURFACE_ATTRIBUTE, None)

    assert seen == ADMITTED
