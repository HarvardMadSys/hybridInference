"""Join codes: their shape, how one is compared, and whose address it takes."""

from __future__ import annotations

import re

import pytest

from serving.auth.join_codes import generate_join_code, hash_join_code, join_code_takes_email


def test_codes_are_random_and_easy_to_read_out():
    codes = {generate_join_code() for _ in range(200)}
    assert len(codes) == 200
    for code in codes:
        assert re.fullmatch(r"[A-HJ-NP-Z2-9]{4}(-[A-HJ-NP-Z2-9]{4}){2}", code)


@pytest.mark.parametrize(
    "typed", ["abcd-efgh-jkm2", " ABCD EFGH JKM2 ", "abcdefghjkm2", "ABCD\u2013EFGH\u2013JKM2"]
)
def test_a_code_is_the_same_however_it_is_typed(typed):
    assert hash_join_code(typed) == hash_join_code("ABCD-EFGH-JKM2")


@pytest.mark.parametrize(
    ("rule", "email", "taken"),
    [
        (None, "a@anywhere.io", True),
        ("campus.edu", "a@Campus.EDU", True),
        ("campus.edu", "a@evilcampus.edu", False),
        ("*.campus.edu", "a@x.y.campus.edu", True),
        ("*.campus.edu", "a@evilcampus.edu", False),
        ("*.campus.edu", "a@campus.edu.evil.io", False),
        # Rules are stored in the xn-- form; an address may arrive in either.
        ("xn--bcher-kva.example", "a@bücher.example", True),
    ],
)
def test_the_domain_a_code_takes(rule, email, taken):
    assert join_code_takes_email(rule, email) is taken
