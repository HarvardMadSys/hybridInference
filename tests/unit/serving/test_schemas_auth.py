"""Display names (``users.user_name``): what a person may choose, and a provider's cleaned.

A name is copied into line-based reports, plain-text mail and admin pages, so
every way a person sets one refuses control characters, line and paragraph
separators and bidirectional embedding, override and isolate controls. Real
names keep every other character: the full-width and no-break spaces, and the
zero-width non-joiner and joiner that Persian, Indic and emoji sequences need.
A provider's name is cleaned instead, on the event loop of a sign-in, so in a
time that no length of name can stretch.
"""

from __future__ import annotations

import random
import time
from typing import TYPE_CHECKING

import pytest
from pydantic import ValidationError

from serving.schemas_admin import CreateServiceAccountRequest
from serving.schemas_auth import (
    DISPLAY_NAME_MAX_LENGTH,
    DISPLAY_NAME_MIN_LENGTH,
    PhoneSignupRequest,
    SetupAdminRequest,
    SignupRequest,
    UserProfileUpdate,
    check_display_name,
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


#: Every name at one field, and one name at each other: all of them run ``check_display_name``.
HOSTILE_AT = [("signup", name) for name in HOSTILE] + [
    (chooser, "line feed") for chooser in CHOOSERS if chooser != "signup"
]
REAL_AT = [("signup", name) for name in REAL] + [
    (chooser, "no-break space") for chooser in CHOOSERS if chooser != "signup"
]


@pytest.mark.parametrize(
    ("choose", "field", "name"),
    [pytest.param(*CHOOSERS[at], HOSTILE[name], id=f"{name}-{at}") for at, name in HOSTILE_AT],
)
def test_a_name_with_a_refused_character_is_refused_on_its_field(choose, field, name):
    with pytest.raises(ValidationError) as excinfo:
        choose(name)

    (error,) = excinfo.value.errors()
    assert error["loc"] == (field,)
    assert "control characters" in error["msg"]


@pytest.mark.parametrize(
    ("choose", "name"),
    [pytest.param(CHOOSERS[at][0], REAL[name], id=f"{name}-{at}") for at, name in REAL_AT],
)
def test_a_real_name_is_kept_as_written(choose, name):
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
        # Runs with only spaces between them count as one, and none of their
        # refused characters stays, whatever stands next to it.
        ("Ada\n\x00 \x01\tLovelace", "Ada Lovelace"),
        ("ab\x85 \u202ecd", "ab cd"),
        # Any other refused character is dropped.
        ("Ev\x00il", "Evil"),
        ("Ev \x00il", "Ev il"),
        ("ev\x1b[31mil", "ev[31mil"),
        ("ev\u202eil", "evil"),
        ("ev\u2066il\u2069", "evil"),
        # So is a lone surrogate (a JSON "\ud800" escape), which no database
        # can store, and the spaces beside it count as with any other.
        ("Al\ud800ice", "Alice"),
        ("Ada \udfff\n Lovelace", "Ada Lovelace"),
        ("Ann\ud83d\ude00", "Ann"),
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


@pytest.mark.parametrize(
    "sent", [None, "", "   ", "\x01\x02", "\u202e\n", "Z", "\nZ\t", "\ud800\udfff", "Z\udc00"]
)
def test_a_providers_name_too_short_once_cleaned_is_no_name(sent):
    assert display_name_from_provider(sent) is None


@pytest.mark.parametrize(
    ("sent", "stored"),
    [
        pytest.param("\x00" * 995 + "Alice" + " Example" * 10_000, "Alice", id="ends at 1000"),
        pytest.param("\x00" * 997 + "Alice", "Ali", id="cut at 1000"),
        pytest.param("\x00" * 999 + "Alice", None, id="too short at 1000"),
    ],
)
def test_only_the_first_thousand_characters_of_a_providers_name_are_read(sent, stored):
    # A display name keeps 50 characters, so a real name ends long before.
    assert display_name_from_provider(sent) == stored


@pytest.mark.parametrize(
    "sent",
    [
        pytest.param("Alice" + " " * 100_000 + "Example", id="inner run of spaces"),
        pytest.param("Alice" + "\x00" * 100_000 + "Example", id="inner run of controls"),
        pytest.param("Alice" + "\ud800" * 100_000 + "Example", id="inner run of surrogates"),
        pytest.param("Alice" + "\t " * 50_000 + "Example", id="tabs and spaces"),
        pytest.param("a\x00" * 50_000, id="letters and controls"),
    ],
)
def test_a_providers_name_of_any_length_is_cleaned_at_once(sent):
    """A name of 100,000 characters is cleaned in well under a millisecond.

    Cleaning runs on the event loop of a sign-in. A pattern that rescanned a
    run of spaces from each of its positions took tens of seconds on the
    first of these, and held up every other request on the worker meanwhile.
    The bound is a thousand times what cleaning needs, so only time that grows
    faster than the name can fail it.
    """
    started = time.perf_counter()
    display_name_from_provider(sent)

    assert time.perf_counter() - started < 1.0


#: Letters, the spaces and joiners real names hold, refused characters, both
#: whitespace and not, and lone surrogates: what the random names below are
#: made of.
_PROVIDER_NAME_ALPHABET = [
    *("a", "Z", "\u738b", "\U0001f468"),
    *(" ", " ", "\u3000", "\xa0", "\u200c", "\u200d"),
    *("\t", "\n", "\r", "\x1f", "\x85", "\u2028", "\u2029"),
    *("\x00", "\x1b", "\x7f", "\x9b", "\u202e", "\u2066"),
    *("\ud800", "\udfff"),
]


def _refused(char: str) -> bool:
    try:
        check_display_name(char)
    except ValueError:
        return True
    return False


def _dropped(char: str) -> bool:
    """Whether cleaning takes *char* out: a refused character or a lone surrogate."""
    return _refused(char) or "\ud800" <= char <= "\udfff"


def _cleaned_one_character_at_a_time(sent: str) -> str | None:
    """A provider's name cleaned as ``display_name_from_provider`` says, kept simple.

    A run of dropped characters and spaces with a dropped character in it
    becomes one space when it holds whitespace and nothing otherwise; a run of
    spaces alone stays. Then the name is trimmed, cut and kept if long enough.
    The names it is given are far shorter than the characters read.
    """
    cleaned: list[str] = []
    run: list[str] = []

    def end_run() -> None:
        if not any(_dropped(char) for char in run):
            cleaned.extend(run)
        elif any(char.isspace() for char in run):
            cleaned.append(" ")
        run.clear()

    for char in sent:
        if char == " " or _dropped(char):
            run.append(char)
        else:
            end_run()
            cleaned.append(char)
    end_run()
    name = "".join(cleaned).strip()[:DISPLAY_NAME_MAX_LENGTH].rstrip()
    return name if len(name) >= DISPLAY_NAME_MIN_LENGTH else None


def test_a_random_providers_name_is_cleaned_as_described():
    """Random names: cleaned as the rule says, and nothing refused or unstorable is left.

    A match that may begin only where no space stands before it, the obvious
    way to make the old pattern linear, leaves a refused character after a
    run that took the spaces in front of it; about half of these names catch
    that.
    """
    for seed in range(200):
        rng = random.Random(seed)
        sent = "".join(rng.choice(_PROVIDER_NAME_ALPHABET) for _ in range(rng.randint(0, 70)))

        stored = display_name_from_provider(sent)

        assert stored == _cleaned_one_character_at_a_time(sent), seed
        if stored is not None:
            assert check_display_name(stored) == stored, seed
            # No lone surrogate is left: UTF-8, and so PostgreSQL, can hold it.
            stored.encode("utf-8")
