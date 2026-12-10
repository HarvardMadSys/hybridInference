"""Regression tests for _coerce_user_row — JSONB preferences decoding.

asyncpg returns JSONB columns as raw JSON strings when no type codec is
registered. Without coercion, get_disabled_models_from_preferences receives
a string instead of a dict and always returns [] — making all model
checkboxes appear enabled in the admin UI regardless of the actual setting.
"""

from __future__ import annotations

import json

import pytest

from serving.storage.postgres_operational import _coerce_user_row

_PREFS = {"disabled_models": ["gpt-4o", "claude-3-opus"]}


def test_coerce_user_row_returns_none_for_none():
    assert _coerce_user_row(None) is None


@pytest.mark.parametrize(
    ("row", "preferences"),
    [
        pytest.param({"id": "u1", "preferences": _PREFS}, _PREFS, id="dict"),
        # Regression: asyncpg may return JSONB as a raw JSON string.
        pytest.param({"id": "u1", "preferences": json.dumps(_PREFS)}, _PREFS, id="json-string"),
        pytest.param({"id": "u1"}, {}, id="missing-key"),
        pytest.param({"id": "u1", "preferences": None}, {}, id="none"),
        pytest.param({"id": "u1", "preferences": "not-valid-json"}, {}, id="malformed-json"),
        pytest.param({"id": "u1", "preferences": json.dumps(["a", "b"])}, {}, id="json-array"),
    ],
)
def test_coerce_user_row_preferences(row, preferences):
    assert _coerce_user_row(row)["preferences"] == preferences


def test_coerce_user_row_does_not_mutate_original():
    prefs_str = json.dumps({"disabled_models": ["m1"]})
    row = {"id": "u1", "preferences": prefs_str}
    _coerce_user_row(row)
    # original dict must be untouched
    assert row["preferences"] == prefs_str
