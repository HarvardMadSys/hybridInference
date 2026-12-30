"""Read a route's JSON body only once its caller is authenticated.

FastAPI reads and decodes a route's declared body model before it runs any
dependency, authentication included: an anonymous request makes the server
decode whatever it sent before refusing it. Most routes that declare one take a
small body, and ``RequestBodyLimitMiddleware`` holds them to a small limit. A
route that legitimately takes a large body declares none, and reads it through
:func:`json_body_after` instead, a dependency that depends on the route's
authentication -- so nothing is read until the caller is known -- and answers
an invalid body exactly as FastAPI would, with the 422 that names the fields.

Every reader of an inference request's JSON body decodes it through
:func:`decode_json_body`, which counts its values first, and a handler that
goes on to serve the request for long (a stream) takes it with
:func:`take_json_body`, which leaves the request no copy of it.
"""

from __future__ import annotations

import contextlib
import email.message
import functools
import json
from typing import TYPE_CHECKING, Any, TypeVar

from fastapi import Depends, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from pydantic_core import from_json

from serving.protocols.request_limits import body_values_problem
from serving.servers.middleware.body_limit import too_large_detail
from serving.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable

logger = get_logger(__name__)

ModelT = TypeVar("ModelT", bound=BaseModel)


#: Where :func:`decode_json_body` keeps how a body failed, to raise it again.
#: Starlette keeps a decoded body for the next reader (``Request.json`` sets
#: ``_json``) but not a failure, so each reader decoded such a body again.
_FAILURE = "_json_body_failure"


async def decode_json_body(request: Request) -> Any:
    """Decode *request*'s JSON body once, its values counted first.

    The decoder builds every value a body holds, and the per-element limits
    are counted only once it has, so this is where that cost is refused: a
    body of more values than a request needs
    (:func:`~serving.protocols.request_limits.body_values_problem`) raises
    ``HTTPException`` 413, in the request body limit's error shape, before
    anything decodes it. A caller that answers a failed decode itself must let
    that through.

    The decoded value is kept on the request, where ``Request.json`` keeps it,
    so the concurrency gate, an experiment's copy and the handler share one
    decode. So is a refusal, and a body that is not valid JSON, which
    Starlette does not keep: every later reader gets the same error, raised
    afresh, without counting or decoding the body again. A
    ``json.JSONDecodeError`` keeps its position; any other failure (bytes that
    are not UTF-8, a number of more digits than ``int`` converts) is raised as
    a ``ValueError``. A body that cannot be read raises as ``Request.body``
    does, and is not kept: the client went away.
    """
    if hasattr(request, "_json"):
        return request._json
    failure = getattr(request, _FAILURE, None)
    if failure is None:
        raw = await request.body()
        problem = body_values_problem(raw)
        if problem is not None:
            logger.warning(
                "request_body_too_many_values",
                extra={"path": request.url.path, "method": request.method, "body_bytes": len(raw)},
            )
            failure = functools.partial(
                HTTPException, status_code=413, detail=too_large_detail(problem)
            )
        else:
            # Reads text that is mostly ASCII in less time than json.loads. What
            # it refuses (a lone surrogate, deep nesting, a body that is not JSON)
            # json.loads reads or refuses below, with its own error.
            with contextlib.suppress(ValueError):
                request._json = from_json(raw, cache_strings="keys")
                return request._json
            try:
                return await request.json()
            except json.JSONDecodeError as exc:
                failure = functools.partial(_decode_error, exc.msg, exc.pos, exc.lineno, exc.colno)
            except Exception as exc:
                failure = functools.partial(
                    ValueError, f"Request body is not valid JSON: {type(exc).__name__}"
                )
        setattr(request, _FAILURE, failure)
    raise failure()


def _decode_error(msg: str, pos: int, lineno: int, colno: int) -> json.JSONDecodeError:
    """A ``json.JSONDecodeError`` at a kept position, without the document it was raised on."""
    error = json.JSONDecodeError(msg, "", 0)
    error.args = (f"{msg}: line {lineno} column {colno} (char {pos})",)
    error.pos, error.lineno, error.colno = pos, lineno, colno
    return error


def release_json_body(request: Request) -> None:
    """Leave *request* no copy of its body, once its handler holds what it reads of it.

    For a handler that goes on to serve the request for long: a stream, which
    can run for minutes. The request lives as long, and with it Starlette's
    copies of the body, its bytes and its decoded value, whatever the handler
    itself keeps or drops of it. Assigned rather than deleted, as
    :func:`~serving.observability.rejection_log.release_cached_body` releases
    a refused request's, so a later read finds an empty body instead of
    reading a finished receive channel. Nothing reads the body after its
    handler: the concurrency gate and an experiment's copy read it before.
    """
    request._body = b""
    request._json = None


async def take_json_body(request: Request) -> Any:
    """Decode *request*'s JSON body (:func:`decode_json_body`) and release it (:func:`release_json_body`)."""
    body = await decode_json_body(request)
    release_json_body(request)
    return body


def _is_json(content_type: str | None) -> bool:
    """Whether FastAPI would decode a body of this type as JSON."""
    if not content_type:
        return False
    message = email.message.Message()
    message["content-type"] = content_type
    if message.get_content_maintype() != "application":
        return False
    subtype = message.get_content_subtype()
    return subtype == "json" or subtype.endswith("+json")


async def validated_json_body(request: Request, model: type[ModelT]) -> ModelT:
    """Decode and validate *request*'s body as a declared body model of *model*.

    The answers are FastAPI's own: 400 when the body cannot be read, and a
    ``RequestValidationError`` (422) for invalid JSON, a missing body or a
    schema mismatch, with each error's ``loc`` under ``body``. A JSON body is
    decoded through :func:`decode_json_body`, which keeps the result, so a
    dependency that already read it (the concurrency gate reads the model) is
    not decoded again.
    """
    try:
        raw = await request.body()
    except Exception:
        raise HTTPException(status_code=400, detail="There was an error parsing the body") from None
    payload: Any = None
    if raw:
        if _is_json(request.headers.get("content-type")):
            try:
                payload = await decode_json_body(request)
            except HTTPException:
                raise
            except json.JSONDecodeError as exc:
                raise RequestValidationError(
                    [
                        {
                            "type": "json_invalid",
                            "loc": ("body", exc.pos),
                            "msg": "JSON decode error",
                            "input": {},
                            "ctx": {"error": exc.msg},
                        }
                    ]
                ) from None
            except Exception:
                raise HTTPException(
                    status_code=400, detail="There was an error parsing the body"
                ) from None
        else:
            payload = raw
    if payload is None:
        raise RequestValidationError(
            [{"type": "missing", "loc": ("body",), "msg": "Field required", "input": None}]
        )
    try:
        # As FastAPI validates a body field (``from_attributes`` changes only
        # the error a non-JSON body gets).
        return model.model_validate(payload, from_attributes=True)
    except ValidationError as exc:
        raise RequestValidationError(
            [{**error, "loc": ("body", *error["loc"])} for error in exc.errors(include_url=False)]
        ) from None


def json_body_after(
    dependency: Callable[..., Any], model: type[ModelT]
) -> Callable[..., Awaitable[ModelT]]:
    """A dependency that reads *model* from the body once *dependency* has run.

    *dependency* is the route's authentication. FastAPI runs a dependency's
    own dependencies first and caches each per request, so the route may name
    *dependency* again for its result without running it twice.
    """

    async def read_body(request: Request, _caller: Any = Depends(dependency)) -> ModelT:
        return await validated_json_body(request, model)

    return read_body


def json_body_schema(model: type[BaseModel]) -> dict[str, Any]:
    """``openapi_extra`` that still describes *model* as the route's JSON body."""
    return {
        "requestBody": {
            "required": True,
            "content": {"application/json": {"schema": model.model_json_schema()}},
        }
    }


async def read_bounded_body(request: Request, max_bytes: int) -> bytes | None:
    """Read *request*'s raw body up to *max_bytes*, returning ``None`` if exceeded.

    Checks the declared ``Content-Length`` header before streaming and stops as
    soon as the running total passes *max_bytes*, so an oversized payload is
    never buffered past the limit.

    Args:
        request: Incoming FastAPI request.
        max_bytes: Maximum accepted body size in bytes.

    Returns:
        The raw body bytes, or ``None`` when the header is invalid or the body
        exceeds *max_bytes*.
    """
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            if int(declared) > max_bytes:
                return None
        except ValueError:
            return None
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > max_bytes:
            return None
        chunks.append(chunk)
    return b"".join(chunks)
