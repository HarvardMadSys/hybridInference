"""The shared route compilation (tests/fixtures/route_contexts.py) changes no app's behaviour."""

from __future__ import annotations

import asyncio
import dataclasses

import httpx
import pytest
from fastapi import APIRouter, Depends, FastAPI, routing

from tests.fixtures import route_contexts


async def caller() -> str:
    return "nobody"


async def refuse() -> None:
    raise RuntimeError("a dependency of the include ran")


class Whoami:
    """Resolved by name from this module, as the gateway's annotations are."""

    def __init__(self) -> None:
        self.name = "real"


async def whoami(name: str = Depends(caller)) -> dict[str, str]:
    return {"name": name}


async def annotated(who: Whoami = Depends()) -> dict[str, str]:
    return {"name": who.name}


@pytest.fixture
def router() -> APIRouter:
    router = APIRouter()
    router.get("/whoami")(whoami)
    router.get("/annotated")(annotated)
    return router


def _app(router: APIRouter, **include) -> FastAPI:
    app = FastAPI()
    app.include_router(router, **include)
    return app


async def _get(app: FastAPI, path: str) -> httpx.Response:
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.get(path)


def _contexts(app: FastAPI) -> list:
    return [
        context
        for _, context in routing._iter_routes_with_context(app.router.routes)
        if context is not None and isinstance(context.original_route, routing.APIRoute)
    ]


async def test_apps_share_the_compiled_route_and_not_their_overrides(router):
    first, second, plain = _app(router), _app(router), _app(router)
    both_inside = asyncio.Barrier(2)

    def override(name: str):
        async def overridden() -> str:
            await both_inside.wait()
            return name

        return overridden

    first.dependency_overrides[caller] = override("first")
    second.dependency_overrides[caller] = override("second")

    async with asyncio.timeout(10):
        answers = await asyncio.gather(_get(first, "/whoami"), _get(second, "/whoami"))

    assert [answer.json()["name"] for answer in answers] == ["first", "second"]
    assert (await _get(plain, "/whoami")).json() == {"name": "nobody"}
    # Not vacuous: FastAPI still compiles through the shared path.
    dependants = [_contexts(app)[0].dependant for app in (first, second, plain)]
    assert dependants[0] is dependants[1] is dependants[2]


async def test_include_arguments_are_the_apps_own(router):
    assert (await _get(_app(router), "/whoami")).status_code == 200

    prefixed = _app(router, prefix="/v2", tags=["two"])
    assert (await _get(prefixed, "/v2/whoami")).status_code == 200
    assert (await _get(prefixed, "/whoami")).status_code == 404
    assert _contexts(prefixed)[0].tags == ["two"]
    with pytest.raises(RuntimeError, match="dependency of the include ran"):
        await _get(_app(router, dependencies=[Depends(refuse)]), "/whoami")


async def test_a_patched_name_or_route_is_compiled_afresh(router, monkeypatch):
    assert (await _get(_app(router), "/annotated")).json() == {"name": "real"}

    class Patched:
        def __init__(self) -> None:
            self.name = "patched"

    with monkeypatch.context() as patch:
        # FastAPI resolves the string annotation when it compiles the route.
        patch.setitem(globals(), "Whoami", Patched)
        assert (await _get(_app(router), "/annotated")).json() == {"name": "patched"}
        patch.setattr(router.routes[0], "endpoint", annotated)
        assert (await _get(_app(router), "/whoami")).json() == {"name": "patched"}

    assert (await _get(_app(router), "/annotated")).json() == {"name": "real"}
    assert (await _get(_app(router), "/whoami")).json() == {"name": "nobody"}


def test_the_gateways_routes_compile_as_fastapi_compiles_them():
    from serving.servers.app import create_app

    app = create_app()
    assert len(_contexts(app)) > 100

    compile_route = routing._EffectiveRouteContext.from_api_route.compile_route
    compared = {field.name for field in dataclasses.fields(routing._EffectiveRouteContext)} - {
        # Compared by the callables they lead to, below; or built anew each time.
        *("dependant", "_flat_dependant", "body_field", "response_field", "stream_item_field"),
        *("response_fields", "param_convertors"),
    }
    for included in _included_routers(app.router.routes):
        for context in included.effective_candidates():
            route = getattr(context, "original_route", None)
            if not isinstance(route, routing.APIRoute):
                continue
            own = compile_route(original_route=route, include_context=included.include_context)
            for name in compared:
                assert getattr(context, name) == getattr(own, name), (context.path, name)
            assert list(route_contexts.calls(context.dependant)) == list(
                route_contexts.calls(own.dependant)
            )


def _included_routers(routes):
    for route in routes:
        if isinstance(route, routing._IncludedRouter):
            yield route
            yield from _included_routers(route.effective_candidates())
