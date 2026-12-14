"""The order a claim locks the users it served in."""

from serving.storage import batch_store


def test_a_claim_locks_the_users_it_served_in_user_id_order_keeping_the_service_order():
    # Served bob, then carol, then alice: two claims serving them in other
    # orders must still lock their rows in one order (by id), or each could
    # hold a row the other waits for. The seqs keep the service order, which
    # the next claim's round robin reads.
    users, seqs = batch_store._users_in_lock_order(["bob", "carol", "alice"], [11, 12, 13])

    assert users == ["alice", "bob", "carol"]
    assert seqs == [13, 11, 12]


def test_opposite_service_orders_lock_alike():
    first = batch_store._users_in_lock_order(["u2", "u1"], [1, 2])
    second = batch_store._users_in_lock_order(["u1", "u2"], [3, 4])

    assert first[0] == second[0] == ["u1", "u2"]
