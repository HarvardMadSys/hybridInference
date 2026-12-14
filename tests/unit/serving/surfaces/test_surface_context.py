"""The shared execution context (``serving.surfaces.context``, issue #1690).

The headers an execution function reads must answer exactly as the request's
own Starlette ``Headers`` did -- case-insensitively, first value of a repeated
header -- or the session, the admin route pin, the probe marker and the
Messages beta header silently stop being read. The admission wrappers only
ever move the interactive-load count; they never add or drop one.
"""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
from starlette.datastructures import Headers
from starlette.requests import Request

from serving.batch.interactive_load import InteractiveLoad
from serving.observability import rejection_log
from serving.surfaces.context import (
    ORIGIN_HEADERS,
    InteractiveAdmission,
    admission_from,
    origin_headers,
)

_RAW = [
    (b"X-Session-ID", b"raw-mixed-case"),
    (b"x-session-id", b"s-1"),
    (b"x-session-id", b"s-2"),
    (b"anthropic-beta", b"b-1"),
    (b"anthropic-beta", b"b-2"),
    (b"x-route-pin", b"pin"),
    (b"x-probe", b"Synthetic"),
    (b"x-reasoning-passthrough", b"false"),
    (b"session-id", b"agent"),
    (b"authorization", b"Bearer secret"),
    (b"x-api-key", b"secret"),
    (b"cookie", b"c=1"),
]

_LOOKUPS = [
    "X-Session-ID",
    "x-session-id",
    "X-SESSION-ID",
    "Anthropic-Beta",
    "ANTHROPIC-BETA",
    "X-Route-Pin",
    "x-route-pin",
    "X-Probe",
    "X-Reasoning-Passthrough",
    "Session-Id",
]


@pytest.mark.parametrize("name", _LOOKUPS)
def test_origin_headers_answer_every_lookup_as_the_request_headers_do(name):
    full, kept = Headers(raw=list(_RAW)), origin_headers(list(_RAW))

    assert kept.get(name) == full.get(name)
    assert kept.getlist(name) == full.getlist(name)
    assert (name in kept) == (name in full)


def test_origin_headers_keep_nothing_outside_the_list():
    kept = origin_headers(list(_RAW))

    for secret in ("authorization", "x-api-key", "cookie", "Authorization"):
        assert secret not in kept
    assert {name.lower() for name in kept} <= ORIGIN_HEADERS


def _request(raw: list[tuple[bytes, bytes]], path: str = "/v1/chat/completions") -> Request:
    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": path,
            "raw_path": path.encode(),
            "query_string": b"",
            "headers": raw,
            "client": ("203.0.113.9", 4000),
            "server": ("gw", 80),
            "scheme": "http",
            "root_path": "",
            "state": {},
        }
    )


def test_interactive_admission_moves_the_count_and_never_adds_one():
    load = InteractiveLoad()
    with load.track("auto-x") as tracker:
        admission = admission_from(InteractiveAdmission(tracker))
        assert load.in_flight("auto-x") == 1
        admission.retarget("concrete")
        admission.retarget("concrete")
        assert (load.in_flight("auto-x"), load.in_flight("concrete")) == (0, 1)
    assert load.in_flight("concrete") == 0


async def test_a_rejection_logged_by_source_is_the_row_logged_by_request():
    log_store = MagicMock()
    log_store.log_request = AsyncMock()
    settings = MagicMock()
    settings.get_bool = AsyncMock(return_value=True)
    user = {"user_id": "u", "role": "internal", "authenticated": True}
    request = _request([(b"x-probe", b"synthetic")], path="/v1/messages")
    common = {
        "status_code": 404,
        "error_code": "model_not_found",
        "reason": "Model 'm' not found",
        "user": user,
        "model_id": "m",
        "prompt": [{"role": "user", "content": "hi"}],
    }

    await rejection_log.log_rejection(
        request=request, log_store=log_store, runtime_settings=settings, **common
    )
    source = rejection_log.RejectionSource(
        route_path="/v1/messages",
        client_ip=lambda: rejection_log.get_client_ip(request),
        probe_marker=True,
        log_store=log_store,
        runtime_settings=settings,
    )
    await rejection_log.log_rejection_from(source=source, **common)

    by_request, by_source = (call.kwargs for call in log_store.log_request.await_args_list)
    by_request["metadata"].pop("ledger_started_at", None)
    by_source["metadata"].pop("ledger_started_at", None)
    # Outside a request scope neither has a request id, so each row gets a key
    # of its own (one shared key would store only the first).
    keys = (by_request.pop("request_id"), by_source.pop("request_id"))
    assert all(key.startswith("rej_") for key in keys) and keys[0] != keys[1]
    assert by_source == by_request
    assert by_source["metadata"]["synthetic_probe"] is True
