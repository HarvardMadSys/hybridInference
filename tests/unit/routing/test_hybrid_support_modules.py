"""Direct contracts for the helpers that carry hybrid routing metadata.

``HybridRouter`` builds its attempt history and commits a stream from two sets of
pure helpers: the ``_routing`` records/merges in
:mod:`routing.hybrid_attempt_history` and the SSE frame tests in
:mod:`routing.hybrid_stream_frames`. The router-level tests cover the outcome of
a fallback; these pin the metadata shape and the exact framing the serving layer
and the request log read.
"""

from __future__ import annotations

import json

import pytest

from routing.decisions import RoutingTarget
from routing.hybrid_attempt_history import (
    attach_attempt_history,
    attempt_history_chunk,
    merge_attempt_history,
)


def _decode(frame: str) -> dict:
    assert frame.startswith("data: ")
    assert frame.endswith("\n\n")
    return json.loads(frame[len("data: ") :].strip())


# ---------------------------------------------------------------------------
# attempt_record
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# merge_attempt_history / attach_attempt_history
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_merge_attempt_history_creates_metadata_and_marks_the_fallback() -> None:
    response: dict = {"choices": []}

    merge_attempt_history(response, [{"endpoint_id": "combo:local"}])

    assert response["_routing"] == {
        "fallback": True,
        "failed_attempts": [{"endpoint_id": "combo:local"}],
    }


@pytest.mark.unit
def test_merge_attempt_history_does_not_overwrite_an_existing_fallback_flag() -> None:
    response: dict = {"_routing": {"fallback": "reported-by-backend"}}

    merge_attempt_history(response, [{"endpoint_id": "combo:local"}])

    assert response["_routing"]["fallback"] == "reported-by-backend"


@pytest.mark.unit
def test_attach_attempt_history_adds_the_merged_records_to_the_error() -> None:
    exc = RuntimeError("every backend failed")
    exc._routing = {"endpoint_id": "combo:local"}  # type: ignore[attr-defined]

    attach_attempt_history(exc, [{"endpoint_id": "combo:local"}])

    assert exc._routing == {  # type: ignore[attr-defined]
        "endpoint_id": "combo:local",
        "failed_attempts": [{"endpoint_id": "combo:local"}],
    }


@pytest.mark.unit
def test_attach_attempt_history_deduplicates_by_endpoint() -> None:
    """The raised error already names its own attempt; the caller sees each once."""
    exc = RuntimeError("every backend failed")
    exc._routing = {  # type: ignore[attr-defined]
        "failed_attempts": [
            {"endpoint_id": "combo:local", "error_type": "ConnectionError"},
            {"endpoint_id": "combo:zai-api", "error_type": "TimeoutError"},
        ]
    }

    attach_attempt_history(
        exc,
        [
            {"endpoint_id": "combo:local", "error_type": "ConnectionError"},
            {"endpoint_id": "combo:local-2", "error_type": "ConnectionError"},
        ],
    )

    assert [attempt["endpoint_id"] for attempt in exc._routing["failed_attempts"]] == [  # type: ignore[attr-defined]
        "combo:local",
        "combo:zai-api",
        "combo:local-2",
    ]


@pytest.mark.unit
def test_attach_attempt_history_only_annotates_an_error_that_carries_routing() -> None:
    """A surfaced error without ``_routing`` is left exactly as it was.

    The router annotates the error it is about to raise, and only the errors a
    dispatch produced carry that block. Inventing one here would report metadata
    for an exception no backend ever raised, so the record is skipped instead.
    """
    exc = RuntimeError("not from a router")

    attach_attempt_history(exc, [{"endpoint_id": "combo:local"}])

    assert not hasattr(exc, "_routing")


@pytest.mark.unit
def test_attach_attempt_history_is_a_no_op_without_attempts() -> None:
    exc = RuntimeError("no plan")
    exc._routing = {"endpoint_id": "combo:local"}  # type: ignore[attr-defined]

    attach_attempt_history(exc, [])

    assert exc._routing == {"endpoint_id": "combo:local"}  # type: ignore[attr-defined]


# ---------------------------------------------------------------------------
# tag_backend / tag_preference
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# attempt_history_chunk
# ---------------------------------------------------------------------------


@pytest.mark.unit
def test_attempt_history_chunk_explains_the_preference() -> None:
    attempts = [{"endpoint_id": "combo:local"}]
    target = RoutingTarget(endpoint_id="combo:zai-api")

    payload = _decode(
        attempt_history_chunk(attempts, target=target, resolved_endpoint="combo:zai-api")
    )

    assert payload["_routing"] == {
        "fallback": True,
        "failed_attempts": attempts,
        "preferred_endpoint_id": "combo:zai-api",
        "preferred_target": "endpoint:combo:zai-api",
        "preference_in_range": True,
    }


# ---------------------------------------------------------------------------
# is_client_visible
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# tag_backend_chunk
# ---------------------------------------------------------------------------
