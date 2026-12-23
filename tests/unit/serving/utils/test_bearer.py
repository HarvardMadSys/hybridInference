"""Reading the token of an Authorization header."""

from __future__ import annotations

import pytest

from serving.utils.bearer import bearer_token


@pytest.mark.parametrize(
    ("header", "token"),
    [
        ("Bearer key", "key"),
        ("bearer key", "key"),
        ("BEARER key", "key"),
        ("Bearer  key ", " key "),
        ("Bearer ", ""),
        ("Bearer", None),
        ("Bearerkey", None),
        ("Basic key", None),
        ("", None),
        (None, None),
    ],
)
def test_the_scheme_is_matched_in_any_case_and_the_token_kept_as_sent(header, token):
    assert bearer_token(header) == token
