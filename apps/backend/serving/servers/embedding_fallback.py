"""Ordered-fallback embedding adapter.

Embedding models do not go through the weighted ``FixedRouter`` that chat
models use — the ``/v1/embeddings`` endpoint dispatches to a single adapter
object looked up by model id. ``FallbackEmbeddingAdapter`` lets an embedding
model declare more than one route (e.g. a primary local sglang endpoint plus a
``staging`` canary) by wrapping the route adapters in order and trying them in
turn: the first backend that succeeds serves the request, and a backend that
fails passes it to the next. A backend that rejects the request's input (a 400
or 422, :func:`rejects_the_input`) ends the walk instead: every other route
would be sent the same input and reject it the same way.

It mimics the embedding-relevant surface of a real adapter so existing consumers
keep working unchanged: ``config`` exposes the *primary* route's ``ModelConfig``
(used for the model catalog, pricing, and provider metadata), and
``serving_config`` exposes the ``ModelConfig`` of the backend whose answer the
current request got — the one that served it (the primary, or a fallback like
the staging canary when the primary is down), or the one whose error ended the
walk — so the endpoint can attribute the log row and cost increment to the real
provider.

A single adapter object is reused across all concurrent requests for a model, so
the served route is tracked in a per-request ``ContextVar`` rather than on the
instance: an instance attribute would let overlapping requests clobber each
other's attribution, whereas a ``ContextVar`` is isolated per asyncio task (i.e.
per request).
"""

from __future__ import annotations

import contextvars
from typing import Any

import aiohttp

from serving.utils.logging import get_logger

logger = get_logger(__name__)

# Per-request record of the backend whose answer the current embedding call
# returns: the one that served it, or the one whose error it raises. Set inside
# ``embeddings()`` and read back through the ``serving_config`` property.
# Defaults to ``None`` (no fallback adapter ran in this context), in which case
# ``serving_config`` falls back to the primary route's config.
_serving_config: contextvars.ContextVar[Any | None] = contextvars.ContextVar(
    "embedding_serving_config", default=None
)

#: The statuses an upstream rejects the request's input with: a malformed
#: request (400) and an unprocessable one (422).
_INPUT_REJECTION_STATUSES = frozenset({400, 422})


def rejects_the_input(exc: BaseException) -> bool:
    """Return whether ``exc`` is a backend's rejection of the request's input.

    An upstream answer (``aiohttp.ClientResponseError``) of 400 or 422, such as
    an input that is too long or empty. Every other route would be sent the
    same input and reject it the same way, so the walk stops at the first
    rejection and the endpoint answers with the backend's own status and
    reason.

    Every other failure falls through to the next route, which may well serve
    the request: another 4xx (a 401 or 407 refuses the gateway's own key for
    that route, and a 404 or 413 can be that route's alone, as a model it has
    not loaded or a smaller body limit), a 408 or 429, a 5xx (``model_queued``
    included), and a failure with no status at all, such as a timeout, a
    connection error, or a refusal this gateway made before sending anything
    (no usable key, no outbound slot).
    """
    return isinstance(exc, aiohttp.ClientResponseError) and exc.status in _INPUT_REJECTION_STATUSES


class FallbackEmbeddingAdapter:
    """Try an ordered list of embedding adapters, falling back on failure.

    Args:
        adapters: Route adapters in priority order (primary first). Must be
            non-empty; the embeddings loader only wraps when there are 2+.
    """

    def __init__(self, adapters: list[Any]) -> None:
        if not adapters:
            raise ValueError("FallbackEmbeddingAdapter requires at least one adapter")
        self._adapters = list(adapters)
        # Catalog/metadata reflect the primary route.
        self.config = self._adapters[0].config

    @property
    def backends(self) -> tuple[Any, ...]:
        """The route adapters this chain tries, in order."""
        return tuple(self._adapters)

    @property
    def serving_config(self) -> Any:
        """``ModelConfig`` of the backend whose answer the current request got.

        The backend that served it, or the one whose error ended the walk: the
        backend that rejected the input, or the last one when every backend
        failed. Reads the per-request ``ContextVar`` so concurrent requests
        through this shared adapter never see each other's attribution. Falls
        back to the primary route's config when no backend was recorded for this
        context (e.g. read outside a request).
        """
        return _serving_config.get() or self.config

    async def embeddings(self, input_data: str | list[str], **params: Any) -> dict[str, Any]:
        """Return embeddings from the first backend that succeeds.

        Tries each adapter in order; a failure is logged and falls through to
        the next, except a rejection of the request's input
        (:func:`rejects_the_input`), which is re-raised at once. When every
        backend fails, the last exception is re-raised. Either way the
        endpoint's existing error handling (status mapping, logging) applies,
        and ``serving_config`` names the backend that raised. ``BaseException``
        (e.g. cancellation) is intentionally not caught.
        """
        # Reset up front so a context that somehow outlives a prior call reports
        # the primary rather than a stale config.
        _serving_config.set(None)
        last_exc: Exception | None = None
        total = len(self._adapters)
        for index, adapter in enumerate(self._adapters):
            config = getattr(adapter, "config", self.config)
            try:
                response = await adapter.embeddings(input_data, **params)
            except Exception as exc:
                # BaseException such as cancellation is intentionally not caught.
                last_exc = exc
                # Until another backend answers, this one's error is the answer:
                # recorded now, a walk that ends on it is attributed to this
                # backend rather than to the primary.
                _serving_config.set(config)
                endpoint = getattr(config, "endpoint_id", None) or "unknown"
                if rejects_the_input(exc):
                    logger.info(
                        "Embedding backend %s rejected the input (%s); not falling back",
                        endpoint,
                        exc,
                    )
                    break
                if index + 1 < total:
                    logger.warning(
                        "Embedding backend %s failed (%s); falling back to next route",
                        endpoint,
                        exc,
                    )
                else:
                    logger.error(
                        "Embedding backend %s failed (%s); no fallback routes left",
                        endpoint,
                        exc,
                    )
                continue
            # A non-raising response counts as served. Fallback is scoped to
            # transport-level failures (connection errors, timeouts, HTTP 5xx
            # and any 4xx but 400 and 422) — i.e. "this backend cannot serve
            # it". A backend that returns HTTP 200 with a malformed body
            # (missing usage, NaN/inf vectors) is NOT treated as a route failure
            # here: the endpoint validates the response after we return and
            # surfaces a 500, rather than falling through to the next route.
            # This keeps the hot path free of a second full EmbeddingResponse
            # validation per request and avoids coupling this wrapper to the
            # response schema; revisit if degraded-but-200 backends become a
            # real failure mode.
            _serving_config.set(config)
            return response
        # The loop always runs at least once (non-empty adapters), so a failure
        # path here guarantees last_exc is set.
        assert last_exc is not None
        raise last_exc
