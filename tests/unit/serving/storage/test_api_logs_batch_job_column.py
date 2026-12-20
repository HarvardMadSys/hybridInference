"""Batch and account attribution in the production api_logs INSERT."""

from __future__ import annotations

import pytest

from serving.accounting import (
    AccountingPolicy,
    bind_accounting_policy,
    get_accounting_policy,
)
from tests.fixtures.api_log_capture import _log, _store_with_capture


@pytest.fixture(autouse=True)
def _usd_accounting_policy():
    """Bind the identity USD policy for these tests and restore the prior one.

    The insert arguments are asserted against the identity-rate expectation, so
    the module must not inherit a CNY policy (or any other) left bound by an
    earlier test; restoring it afterwards keeps this file from changing them too.
    """
    previous = get_accounting_policy()
    bind_accounting_policy(AccountingPolicy())
    try:
        yield
    finally:
        bind_accounting_policy(previous)


@pytest.mark.asyncio
async def test_a_batch_rows_job_lands_in_its_own_column():
    store, conn = _store_with_capture()
    await _log(
        store,
        metadata={
            "user_id": "u-1",
            "agent_job_id": "job-1",
            "batch_job_id": "batch_1",
            "api_key_id": 42,
            "project_id": "project-1",
        },
        pricing={"prompt": "1.0", "completion": "1.0"},
        store_full_content=False,
    )

    # args[0] is the SQL, so args[N] holds the value of $N.
    args = conn.execute.await_args.args
    sql = " ".join(args[0].split())
    assert "agent_job_id, batch_job_id, key_id, project_id, cost_amount, accounting_currency" in sql
    assert "$40, $41" in sql
    # Under the USD policy the trigger copies the computed cost_usd to cost_amount.
    assert type(args[17]) is float and args[17] == pytest.approx(2e-6)
    assert args[36:] == ("job-1", "batch_1", 42, "project-1", None, "USD")
