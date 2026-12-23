"""Compile each included route once per process instead of once per app.

FastAPI compiles a route again for every app that includes its router (signature,
dependencies, Pydantic models), on that app's first request: about a second of CPU
for the gateway's table, paid by nearly every test that builds an app.
:func:`install` keeps the compiled result on the route and gives each app a copy
that names the app itself, so ``dependency_overrides`` stay the app's own.

A result is reused only while everything it was compiled from is unchanged: the
route's attributes, the include arguments, and the module globals the string
annotations of its handler and dependencies name, which a test may monkeypatch.
"""

from __future__ import annotations

import copy
import dataclasses
import inspect
import re
from typing import TYPE_CHECKING, Any

from fastapi import routing

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from fastapi.dependencies.models import Dependant

_CACHE_ATTR = "_tests_compiled_contexts"
#: A route is included in few distinct ways; tests that pass a new dependency
#: each time must not grow the list for the whole run.
_MAX_VARIANTS = 8
_NAME = re.compile(r"[^\W\d]\w*")
_MISSING = object()

GlobalReads = tuple[tuple[dict[str, Any], str, Any], ...]


@dataclasses.dataclass
class _Compiled:
    include: Any
    attributes: dict[str, Any]
    global_reads: GlobalReads
    context: Any

    def matches(self, include: Any, attributes: dict[str, Any]) -> bool:
        return (
            self.include.included_router is include.included_router
            and self.include == include
            and self.attributes == attributes
            and all(names.get(name, _MISSING) is value for names, name, value in self.global_reads)
        )


def calls(dependant: Dependant) -> Iterator[Callable[..., Any]]:
    if dependant.call is not None:
        yield dependant.call
    for dependency in dependant.dependencies:
        yield from calls(dependency)


def _global_reads(dependant: Dependant) -> GlobalReads:
    """The globals FastAPI looked up to resolve the string annotations under *dependant*."""
    reads: dict[tuple[int, str], tuple[dict[str, Any], str, Any]] = {}
    for call in calls(dependant):
        function: Any = inspect.unwrap(call)
        if inspect.isclass(function):
            function = function.__init__
        elif not hasattr(function, "__globals__"):
            function = type(function).__call__
        function = getattr(function, "__func__", function)
        names = getattr(function, "__globals__", None)
        if names is None:
            continue
        for annotation in getattr(function, "__annotations__", {}).values():
            if isinstance(annotation, str):
                for name in _NAME.findall(annotation):
                    reads[id(names), name] = (names, name, names.get(name, _MISSING))
    return tuple(reads.values())


def install() -> None:
    """Replace FastAPI's per-app compilation with the shared one, once per process.

    ``_EffectiveRouteContext`` is private to FastAPI. A release that renames it
    or changes what it takes fails here or in
    ``tests/unit/repo/test_route_contexts.py``, never silently.
    """
    context_class = routing._EffectiveRouteContext
    compile_route = context_class.from_api_route
    if hasattr(compile_route, "compile_route"):
        return
    if list(inspect.signature(compile_route).parameters) != ["original_route", "include_context"]:
        raise RuntimeError(
            "FastAPI changed how it compiles included routes; update tests/fixtures/route_contexts.py"
        )

    def from_api_route(*, original_route: Any, include_context: Any) -> Any:
        app = include_context.dependency_overrides_provider
        include = dataclasses.replace(include_context, dependency_overrides_provider=None)
        attributes = {k: v for k, v in vars(original_route).items() if k != _CACHE_ATTR}
        # Kept on the route, so it goes when a test's own router does.
        variants = vars(original_route).setdefault(_CACHE_ATTR, [])
        compiled = next((v for v in variants if v.matches(include, attributes)), None)
        if compiled is None:
            context = compile_route(original_route=original_route, include_context=include)
            compiled = _Compiled(include, attributes, _global_reads(context.dependant), context)
            variants.append(compiled)
            del variants[:-_MAX_VARIANTS]
        context = copy.copy(compiled.context)
        context.dependency_overrides_provider = app
        return context

    # FastAPI's own, for the test that compares the two.
    from_api_route.compile_route = compile_route  # type: ignore[attr-defined]
    context_class.from_api_route = staticmethod(from_api_route)  # type: ignore[assignment]
