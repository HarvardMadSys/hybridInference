"""Batch chat items that ask for ``logprob_token_ids`` a route would drop.

Such an item is refused when its batch is uploaded, as the interactive route
refuses the request, rather than once the batch has run: a route that drops the
ids answers with ordinary logprobs, and nobody can tell. An item admitted before
its routes changed fails when it runs, for good (a 400, not retried), and no
adapter is called. The routes that count are the ones batch work may use: a
lab route, which serves batch work only, counts, and so do the lab routes a
paused model waits for, while a cloud route outside the batch's range does not
refuse the item.
"""

from __future__ import annotations

from typing import Any

from serving.batch.dispatch import dispatch_item
from serving.batch.targets import check_item
from serving.config.batch_routes import BatchRouteResolver
from serving.config.lab_machines import LabMachine, LabMachineResolver, LabMachinesDocument
from serving.servers.routers.batches import _admission_context
from tests.fixtures.batch_targets import MODEL, _owner, _setup, _Upstream

_BODY = {
    "model": MODEL,
    "messages": [{"role": "user", "content": "Answer A or B."}],
    "logprobs": True,
    "logprob_token_ids": [32, 33],
}
_UNSUPPORTED = f"Model '{MODEL}' does not support logprob_token_ids"


class _VllmUpstream(_Upstream):
    """A self-hosted vLLM route: it forwards ``logprob_token_ids`` and declares them."""

    forwards_logprob_token_ids = True

    def __init__(self) -> None:
        super().__init__()
        self.config.supported_params = [*self.config.supported_params, "logprob_token_ids"]


def _cloud(upstream: _Upstream) -> _Upstream:
    """``upstream`` as a provider's API, which batch work does not use by default."""
    upstream.config.provider = "cloud"
    upstream.config.base_url = "https://cloud.test"
    upstream.config.deployment_type = "provider_api"
    return upstream


def _lab(upstream: _Upstream) -> _Upstream:
    """``upstream`` as a lab route on machine ``lab-a``, which serves batch work only."""
    upstream.config.provider = "lab"
    upstream.config.base_url = "http://localhost:19301"
    upstream.config.endpoint_id = f"{MODEL}:local-19301"
    upstream.config.route_metadata = {"lab_machine": "lab-a"}
    return upstream


def _switch_lab_machine(services: Any, *, on: bool) -> None:
    """Give the router the lab machine switches, with ``lab-a`` switched *on* or off."""
    resolver = BatchRouteResolver(store=None, lab_machines=LabMachineResolver(store=None))
    resolver.lab_machines.set_document(
        LabMachinesDocument(enabled=True, machines={"lab-a": LabMachine(enabled=on)})
    )
    services.router.batch_route_resolver = resolver


def _services(*routes: _Upstream) -> tuple[Any, Any]:
    app, services, _, _ = _setup()
    services.router.register_route(MODEL, [(route, 1.0) for route in routes])
    return app, services


async def _admit(services: Any, body: dict[str, Any]):
    ctx = _admission_context(
        _owner(),
        services=services,
        router_exec=services.router,
        visibility_resolver=services.model_visibility_resolver,
    )
    return await check_item("chat", body, ctx)


async def _dispatch(app: Any, services: Any, body: dict[str, Any]):
    return await dispatch_item(
        app=app,
        services=services,
        user_ctx=_owner(),
        body=body,
        batch_id="batch-ids",
        target="chat",
    )


async def test_an_item_whose_route_would_drop_logprob_token_ids_is_refused_at_upload():
    _, services = _services(_Upstream())

    canonical, problem = await _admit(services, _BODY)

    assert canonical is None
    assert (problem.code, problem.status, problem.param) == (
        "invalid_request",
        400,
        "logprob_token_ids",
    )
    assert problem.message == _UNSUPPORTED


async def test_an_item_that_reached_a_route_that_would_drop_them_fails_for_good():
    upstream = _Upstream()
    app, services = _services(upstream)

    result = await _dispatch(app, services, _BODY)

    assert (result.status_code, result.error["code"]) == (400, "invalid_request")
    assert result.error["message"] == _UNSUPPORTED
    assert result.retryable is False
    assert upstream.calls == []


async def test_an_item_is_admitted_and_served_where_every_batch_route_takes_them():
    """The cloud route would drop them, but batch work never reaches it."""
    local, cloud = _VllmUpstream(), _cloud(_Upstream())
    app, services = _services(local, cloud)

    canonical, problem = await _admit(services, _BODY)
    result = await _dispatch(app, services, _BODY)

    assert (canonical, problem) == (MODEL, None)
    assert result.error is None, result
    [call] = local.calls
    assert call["params"]["logprob_token_ids"] == [32, 33]
    assert cloud.calls == []


async def test_a_lab_route_that_would_drop_them_refuses_an_item_at_upload():
    """A lab route serves batch work, so it counts though the local route takes them."""
    _, services = _services(_VllmUpstream(), _lab(_Upstream()))
    _switch_lab_machine(services, on=True)

    canonical, problem = await _admit(services, _BODY)

    assert canonical is None
    assert (problem.code, problem.status, problem.param) == (
        "invalid_request",
        400,
        "logprob_token_ids",
    )
    assert problem.message == _UNSUPPORTED


async def test_an_item_that_could_reach_a_lab_route_that_would_drop_them_fails_for_good():
    local, lab = _VllmUpstream(), _lab(_Upstream())
    app, services = _services(local, lab)
    _switch_lab_machine(services, on=True)

    result = await _dispatch(app, services, _BODY)

    assert (result.status_code, result.retryable) == (400, False), result
    assert (result.error["code"], result.error["message"]) == ("invalid_request", _UNSUPPORTED)
    assert local.calls == lab.calls == []


async def test_a_paused_models_lab_route_that_would_drop_them_refuses_an_item_at_upload():
    """The item would wait for the lab route, so it is refused now, not when it runs."""
    _, services = _services(_lab(_Upstream()))
    _switch_lab_machine(services, on=False)
    body = {key: value for key, value in _BODY.items() if key != "logprob_token_ids"}

    canonical, problem = await _admit(services, _BODY)

    assert canonical is None
    assert (problem.code, problem.status, problem.param) == (
        "invalid_request",
        400,
        "logprob_token_ids",
    )
    assert problem.message == _UNSUPPORTED
    # The same item without the ids is admitted to wait for the machine.
    assert await _admit(services, body) == (MODEL, None)


async def test_an_item_without_logprob_token_ids_is_unaffected():
    upstream = _Upstream()
    app, services = _services(upstream)
    body = {key: value for key, value in _BODY.items() if key != "logprob_token_ids"}

    canonical, problem = await _admit(services, body)
    result = await _dispatch(app, services, body)

    assert (canonical, problem) == (MODEL, None)
    assert result.error is None, result
    [call] = upstream.calls
    assert call["params"]["logprobs"] is True
    assert "logprob_token_ids" not in call["params"]
