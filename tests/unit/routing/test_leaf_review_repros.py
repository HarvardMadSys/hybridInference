"""Regressions for the leaf execution boundary: bindings and early refusal.

A resolved binding has to reach the execution path, not just the instruction
check, and a binding this router cannot honor has to be refused before any
resource is committed -- a released reservation does not refund spent quota.
No network I/O.
"""

from __future__ import annotations

import pytest

from routing.dispatch import DispatchMismatchError
from tests.fixtures import dispatch_contract as contract, routewise as routewise_fixtures


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_fixed_does_not_record_leaf_rejection_as_provider_failure(streaming):
    """A composite is rejected before I/O and must not create a provider sample."""
    adapter = contract._adapter(
        contract._LOCAL_ENDPOINT, provider="local", base_url=contract._LOCAL_URL
    )
    adapter.reports_leg_outcomes = True
    router = contract._shared_router(adapter)
    with pytest.raises(DispatchMismatchError) as raised:
        if streaming:
            _ = [
                chunk
                async for chunk in router.stream_chat_completion(
                    contract._MODEL_ID, contract._MESSAGES
                )
            ]
        else:
            await router.chat_completion(contract._MODEL_ID, contract._MESSAGES)

    assert adapter.chat_calls + adapter.stream_calls == 0
    assert not getattr(raised.value, "_routing", {}).get("failed_attempts")


def test_routewise_rejects_composite_before_consuming_quota():
    """A reservation release does not refund quota already consumed by commit."""
    router, quota_adapter, api_adapter = routewise_fixtures._make_router_with_quota_and_api(
        prompt_price="3.0", completion_price="15.0"
    )
    routewise_fixtures._warm_envelope(router, lower=0.0000001, upper=0.001)
    for _ in range(25):
        router.predictor.update("test-model", prompt_tokens=0, output_tokens=500)
    quota_adapter.reports_leg_outcomes = True
    pool = routewise_fixtures._quota_pool(router)
    remaining_before = pool.remaining

    with pytest.raises(DispatchMismatchError):
        router._select_decision("test-model", {"prompt_tokens": 1000})

    quota_adapter.chat_completion.assert_not_called()
    api_adapter.chat_completion.assert_not_called()
    assert pool.remaining == remaining_before
