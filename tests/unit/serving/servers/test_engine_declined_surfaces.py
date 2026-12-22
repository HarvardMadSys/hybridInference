"""A lease decline with no available fallback returns 503 on the chat surface.

The gateway buffers an upstream stream for non-streaming calls to a leased
engine so that Nimbus receives token progress throughout generation.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from serving.adapters.upstream_limiter import (
    UpstreamConcurrencyLimiter,
    reset_upstream_limiter,
)
from serving.servers.routers import completions
from serving.servers.routers.completions import ChatOptions


@pytest.fixture(autouse=True)
def _limiter():
    reset_upstream_limiter(UpstreamConcurrencyLimiter(initial_limit=8, max_limit=8))
    yield
    reset_upstream_limiter()


def _route(*admissions: str | None) -> SimpleNamespace:
    return SimpleNamespace(
        adapters=[
            (
                SimpleNamespace(
                    config=SimpleNamespace(
                        admission=admission,
                        deployment_type="self_hosted",
                        admission_lease_socket="/run/nimbus/test.sock" if admission else None,
                        base_url="http://localhost:18000/v1",
                    )
                ),
                1.0,
            )
            for admission in admissions
        ]
    )


def test_a_request_for_json_is_not_buffered_even_then():
    # Only the non-streaming path checks a reply against its requested format.
    options = ChatOptions(runtime_settings=None, buffers_for_admission=True)
    params = {"response_format": {"type": "json_object"}}

    assert not completions._buffers_for_admission(options, params, _route("nimbus"))
