"""The order a claim locks the users it served in."""

from serving.storage import batch_store


def test_opposite_service_orders_lock_alike():
    first = batch_store._users_in_lock_order(["u2", "u1"], [1, 2])
    second = batch_store._users_in_lock_order(["u1", "u2"], [3, 4])

    assert first[0] == second[0] == ["u1", "u2"]
