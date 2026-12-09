"""Display names (``users.user_name``): what a person may choose, and a provider's cleaned.

A name is copied into line-based reports, plain-text mail and admin pages, so
every way a person sets one refuses control characters, line and paragraph
separators and bidirectional embedding, override and isolate controls. Real
names keep every other character: the full-width and no-break spaces, and the
zero-width non-joiner and joiner that Persian, Indic and emoji sequences need.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from serving.schemas_admin import CreateServiceAccountRequest
from serving.schemas_auth import (
    PhoneSignupRequest,
    SetupAdminRequest,
    SignupRequest,
    UserProfileUpdate,
    display_name_from_provider,
)

if TYPE_CHECKING:
    from collections.abc import Callable

pytestmark = pytest.mark.unit

STRONG_PASSWORD = "Very-long-passw0rd!"

#: A name with a character no display name may hold, between ordinary letters
#: so that trimming the ends cannot remove it.
HOSTILE = {
    "line feed": "Mallory\nUser ID: 01TRUSTED",
    "carriage return": "ev\ril",
    "crlf": "ev\r\nil",
    "tab": "Mallory\tadmin",
    "nul": "ev\x00il",
    "escape": "ev\x1b[31mil",
    "unit separator": "ev\x1fil",
    "delete": "ev\x7fil",
    "next line (C1)": "ev\x85il",
    "C1 control": "ev\x9bil",
    "line separator": "ev\u2028il",
    "paragraph separator": "ev\u2029il",
    "right-to-left override": "ev\u202eil",
    "left-to-right embedding": "ev\u202ail",
    "right-to-left isolate": "ev\u2067il",
    "pop directional isolate": "ev\u2069il",
    "only controls": "\x01\x02",
    "forged report row": "Mallory\n../../../forged\tadmin",
}

#: Real names that must keep being accepted, character for character.
REAL = {
    "ascii": "Ada Lovelace",
    "apostrophe and accent": "Seán O'Brien",
    "cjk": "王哲",
    "full-width space": "山田\u3000太郎",
    "no-break space": "Jean\xa0Dupont",
    "zero-width non-joiner": "می\u200cخواهم",  # noqa: RUF001
    "emoji with zero-width joiners": "Ann \U0001f468\u200d\U0001f469\u200d\U0001f467",
    "left-to-right mark": "\u200eשרה Cohen",
}


def _signup(name: str) -> str:
    return SignupRequest(
        email="a@example.com", password=STRONG_PASSWORD, user_name=name, accepted_tos=True
    ).user_name


def _phone_signup(name: str) -> str:
    return PhoneSignupRequest(
        phone="+8613800138000", code="123456", user_name=name, accepted_tos=True
    ).user_name


def _profile(name: str) -> str | None:
    return UserProfileUpdate(user_name=name).user_name


def _setup(name: str) -> str | None:
    return SetupAdminRequest(
        setup_code="code", login_name="admin", password=STRONG_PASSWORD, display_name=name
    ).display_name


def _service_account(name: str) -> str:
    return CreateServiceAccountRequest(name=name).name


#: Every request a person sets a display name with, and the field it is in.
CHOOSERS: dict[str, tuple[Callable[[str], str | None], str]] = {
    "signup": (_signup, "user_name"),
    "phone signup": (_phone_signup, "user_name"),
    "profile": (_profile, "user_name"),
    "first-run setup": (_setup, "display_name"),
    "service account": (_service_account, "name"),
}


@pytest.mark.parametrize(("choose", "field"), CHOOSERS.values(), ids=CHOOSERS.keys())
@pytest.mark.parametrize("name", HOSTILE.values(), ids=HOSTILE.keys())
def test_a_name_with_a_refused_character_is_refused_on_its_field(choose, field, name):
    with pytest.raises(ValidationError) as excinfo:
        choose(name)

    (error,) = excinfo.value.errors()
    assert error["loc"] == (field,)
    assert "control characters" in error["msg"]


@pytest.mark.parametrize(("choose", "field"), CHOOSERS.values(), ids=CHOOSERS.keys())
@pytest.mark.parametrize("name", REAL.values(), ids=REAL.keys())
def test_a_real_name_is_kept_as_written(choose, field, name):
    assert choose(name) == name


@pytest.mark.parametrize(
    "choose", [_signup, _phone_signup, _profile, _setup], ids=lambda f: f.__name__
)
def test_a_line_break_at_either_end_is_trimmed_as_before(choose):
    assert choose(" \tAda Lovelace\r\n") == "Ada Lovelace"


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        ("Alice Example", "Alice Example"),
        ("  Alice Example  ", "Alice Example"),
        # A break becomes a space, and the spaces around it go with it.
        ("Ada\nLovelace", "Ada Lovelace"),
        ("Ada \r\n Lovelace", "Ada Lovelace"),
        ("Ada\u2028\u2029Byron", "Ada Byron"),
        ("Mallory\n../../../forged\tadmin", "Mallory ../../../forged admin"),
        # Any other refused character is dropped.
        ("Ev\x00il", "Evil"),
        ("Ev \x00il", "Ev il"),
        ("ev\x1b[31mil", "ev[31mil"),
        ("ev\u202eil", "evil"),
        ("ev\u2066il\u2069", "evil"),
        # What real names hold stays.
        ("山田\u3000太郎", "山田\u3000太郎"),
        ("می\u200cخواهم", "می\u200cخواهم"),  # noqa: RUF001
        # Cut to the longest display name, without a trailing space.
        ("x" * 80, "x" * 50),
        ("x" * 49 + " y", "x" * 49),
    ],
)
def test_a_providers_name_is_cleaned_instead_of_refused(sent, stored):
    assert display_name_from_provider(sent) == stored


@pytest.mark.parametrize("sent", [None, "", "   ", "\x01\x02", "\u202e\n", "Z", "\nZ\t"])
def test_a_providers_name_too_short_once_cleaned_is_no_name(sent):
    assert display_name_from_provider(sent) is None
