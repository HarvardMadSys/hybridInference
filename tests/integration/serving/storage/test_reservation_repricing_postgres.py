"""Reprice one in-flight admission after a routing change, using real PostgreSQL."""

from __future__ import annotations

import asyncio
from decimal import Decimal

import asyncpg
import pytest

from tests.fixtures import shared_spend_postgres as bank

pytestmark = [pytest.mark.dbtest, pytest.mark.asyncio]

db = bank.db
USER = bank.PREFIX + "reprice"


def _limit(ledger, scope, *, cap=0.05, peer=False):
    # A different user of the same project must consume shared headroom, too.
    if scope == "project":
        user = bank.PREFIX + "peer" if peer else USER
        return bank.check(ledger, user, project_id="p-ss-reprice", project_daily=cap)
    if scope == "key":
        return bank.check(ledger, USER, key_id=91873, key_daily=cap)
    return bank.check(ledger, USER, daily=cap)


@pytest.mark.parametrize("scope", ["account", "key", "project"])
@pytest.mark.parametrize("change", ["increase", "decrease", "refuse"])
async def test_reprice_accounts_for_every_other_hold(db, scope, change):
    """Exclude just the caller's old amount and leave both rows intact on refusal."""
    owner = _limit(db.a, scope)
    other = _limit(db.b, scope, peer=True)
    lower = change == "decrease"
    held, refusal = await owner.reserve(0.02 if lower else 0.01)
    assert held is not None and refusal is None
    peer, refusal = await other.reserve(0.03)
    assert peer is not None and refusal is None
    before = {row["reservation_id"]: row for row in await bank._rows(db.pool)}
    assert set(before) == {held.reservation_id, peer.reservation_id}
    assert before[peer.reservation_id]["amount"] == Decimal("0.03")

    # On a tighter limit the peer alone leaves less than the minimum admission.
    if change == "refuse":
        owner = _limit(db.a, scope, cap=0.039)
    revised, refusal = await owner.reserve(0.01 if lower else 0.12, replacing=held)
    after = {row["reservation_id"]: row for row in await bank._rows(db.pool)}
    assert after.keys() == before.keys()
    assert after[peer.reservation_id] == before[peer.reservation_id]
    if change == "refuse":
        assert revised is None and refusal is not None
        assert (refusal.scope, refusal.window) == (scope, "day")
        assert after == before
        assert held.amount == Decimal("0.01")
    else:
        assert revised is held and refusal is None
        expected = Decimal("0.01" if lower else "0.02")
        assert held.amount == after[held.reservation_id]["amount"] == expected
        bank._charge(db.a, held, 0.0025, key=held.key_id, project=held.project_id)

    held.release()
    peer.release()
    assert await db.a.flush(5) and await db.b.flush(5)
    assert await bank._rows(db.pool) == []
    assert await bank._members(db.pool) == {
        held.reservation_id: "released" if change == "refuse" else "settled",
        peer.reservation_id: "released",
    }
    assert await bank._account(db.pool, USER) == (
        Decimal(0) if change == "refuse" else Decimal("0.0025")
    )


@pytest.mark.parametrize("step", ["inserted", "committed"])
async def test_cancel_reprice_releases_the_original_id_once(db, step):
    owner = bank.check(db.a, USER)
    held, refusal = await owner.reserve(0.01)
    assert held is not None and refusal is None
    gate = bank.Gate(step)
    db.a.pause = gate
    task = asyncio.create_task(owner.reserve(0.12, replacing=held))
    try:
        await asyncio.wait_for(gate.reached.wait(), 5)
        # Another connection sees the new price only after COMMIT.
        (row,) = await bank._rows(db.pool, USER)
        assert row["reservation_id"] == held.reservation_id
        assert row["amount"] == Decimal("0.01" if step == "inserted" else "0.12")
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        db.a.pause = None
        held.release()
    assert await db.a.flush(5)
    assert db.a.fully_settled()
    assert await bank._rows(db.pool, USER) == []
    assert await bank._members(db.pool) == {held.reservation_id: "released"}
    assert await bank._account(db.pool, USER) == 0


async def test_reprice_recovers_lost_commit_reply_without_another_update(db):
    owner = bank.check(db.a, USER)
    held, refusal = await owner.reserve(0.01)
    assert held is not None and refusal is None
    stages = []

    async def lose_first_reply(step):
        stages.append(step)
        if step == "committed" and stages.count(step) == 1:
            raise asyncpg.ConnectionDoesNotExistError("lost reply after reprice commit")

    db.a.pause = lose_first_reply
    revised, refusal = await owner.reserve(0.12, replacing=held)
    assert stages.count("locked") == 2
    assert stages.count("inserted") == stages.count("committed") == 1
    assert revised is held and refusal is None
    (row,) = await bank._rows(db.pool, USER)
    assert row["reservation_id"] == held.reservation_id
    assert row["amount"] == held.amount == Decimal("0.12")
    bank._charge(db.a, held, 0.0025)
    held.release()
    assert await db.a.flush(5)
    assert await bank._rows(db.pool, USER) == []
    assert await bank._members(db.pool) == {held.reservation_id: "settled"}
    assert await bank._account(db.pool, USER) == Decimal("0.0025")


async def test_waiting_peer_cannot_spend_the_difference_during_reprice(db):
    owner = bank.check(db.a, USER, daily=0.05)
    held, refusal = await owner.reserve(0.01)
    assert held is not None and refusal is None
    gate = bank.Gate("inserted")
    db.a.pause = gate
    peer = bank.check(db.b, USER, daily=0.05)

    async def waiting():
        return await bank._advisory_waiters(db.pool) > 0

    async with asyncio.TaskGroup() as group:
        update = group.create_task(owner.reserve(0.045, replacing=held))
        await asyncio.wait_for(gate.reached.wait(), 5)
        contender = group.create_task(peer.reserve(0.03))
        try:
            await bank._until(waiting)
            assert not contender.done()
        finally:
            gate.go.set()

    assert update.result() == (held, None)
    assert held.amount == Decimal("0.045")
    denied, refusal = contender.result()
    assert denied is None and refusal is not None and refusal.scope == "account"
    held.release()
    assert await db.a.flush(5)
    assert await bank._rows(db.pool, USER) == []
    assert await bank._members(db.pool) == {held.reservation_id: "released"}
    assert await bank._account(db.pool, USER) == 0
