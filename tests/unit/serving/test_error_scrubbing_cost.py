"""The error scrubbers take time in proportion to the text they read.

An error quotes what a caller sent: an upstream's 400 repeats the request, and a
stored ``Model '...' not found`` names the model as it was typed. The scrubbers
run on the event loop, for every failed request and for every row
``/user/recent-requests`` shows, and several of their patterns took time
quadratic in a run of spaces or of dotted labels: one stored row of 4096 spaces
held the loop for about a quarter of a second, a page of 200 for most of a
minute, and a 64 KiB upstream body for longer. Each test times a scrub in the
CPU time of this thread, so a busy machine does not fail it.

The patterns that replaced them must remove exactly what the old ones removed;
:mod:`tests.unit.serving.test_error_scrubbing` holds what each removes, and the
last tests here pin the cases where a faster pattern could have differed.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import aiohttp
import pytest

from serving.exceptions import (
    operator_safe_error,
    scrub_error_for_user,
    scrub_provider_identity,
    user_safe_error_for_log,
    user_safe_upstream_error,
)
from serving.http import MAX_ERROR_BODY_BYTES
from serving.storage.bounded_log import LOGGED_ERROR_MAX_CHARS

if TYPE_CHECKING:
    from collections.abc import Callable

#: The most one message may cost: the old patterns took seconds.
SCRUB_BUDGET_S = 0.05
#: The most a whole upstream body may cost where nothing cuts it first (the
#: provider-key probe scrubs everything it read).
BODY_BUDGET_S = 0.25

#: Runs that made a pattern quadratic, or would have, each repeated to fill the text.
RUNS = {
    "spaces": " ",
    "tabs and newlines": "\t\n",
    "dotted labels": "a.",
    "hyphenated words": "a-",
    "version numbers": "1.",
    "dotted and hyphenated": "a.b-",
    "aiohttp messages": "message='",
    "request urls": " url=a",
    "secret names": "token ",
    "bearer words": "bearer ",
    "commas": ", ",
    "closing brackets": " ]",
    "full stops": " .",
}
_RUN_PARAMS = [pytest.param(run, id=name) for name, run in RUNS.items()]

#: How a stored ``api_logs.error`` reads: a handler's own text, or what
#: ``format_exception_for_db`` writes for an upstream's answer.
STORED = {
    "own text": "Model 'a{}b' not found",
    "upstream answer": (
        "ClientResponseError: 400, message='Bad request: {} (see the docs)', "
        "url='https://up.example/v1'"
    ),
    "streamed body": (
        "ClientPayloadError: Response payload is not completed | "
        "upstream_body=Bad request: {} (see the docs)"
    ),
}


def _cpu_seconds(scrub: Callable[[], object]) -> float:
    """The CPU time this thread spends in *scrub*."""
    started = time.thread_time()
    scrub()
    return time.thread_time() - started


def _filled(run: str, length: int) -> str:
    """*run* repeated to exactly *length* characters."""
    return (run * (length // len(run) + 1))[:length]


def _upstream_error(body: str) -> aiohttp.ClientResponseError:
    """An upstream's 400 that answered *body*."""
    exc = aiohttp.ClientResponseError(
        request_info=None,  # type: ignore[arg-type]
        history=(),
        status=400,
        message="Bad Request",
    )
    exc.error_body = body  # type: ignore[attr-defined]
    return exc


@pytest.mark.parametrize("run", _RUN_PARAMS)
@pytest.mark.parametrize(
    "scrub",
    [
        pytest.param(user_safe_upstream_error, id="user_safe_upstream_error"),
        pytest.param(
            lambda text: scrub_error_for_user(_upstream_error(text), "req_1", 400),
            id="scrub_error_for_user",
        ),
        pytest.param(
            lambda text: operator_safe_error(_upstream_error(text)), id="operator_safe_error"
        ),
        pytest.param(
            lambda text: operator_safe_error(ValueError(text)), id="operator_safe_error-exception"
        ),
    ],
)
def test_an_upstream_body_of_64_kib_is_scrubbed_in_milliseconds(run, scrub):
    text = f"Bad request: {_filled(run, MAX_ERROR_BODY_BYTES)} (see the docs)"

    assert _cpu_seconds(lambda: scrub(text)) < SCRUB_BUDGET_S


@pytest.mark.parametrize("run", _RUN_PARAMS)
@pytest.mark.parametrize("stored", STORED.values(), ids=STORED.keys())
def test_a_stored_error_of_4096_characters_is_scrubbed_in_milliseconds(run, stored):
    row = stored.format(_filled(run, LOGGED_ERROR_MAX_CHARS - len(stored) + 2))
    assert len(row) == LOGGED_ERROR_MAX_CHARS

    assert _cpu_seconds(lambda: user_safe_error_for_log(row, 400)) < SCRUB_BUDGET_S


@pytest.mark.parametrize("run", _RUN_PARAMS)
@pytest.mark.parametrize("strip_vendor_names", [True, False])
def test_a_whole_upstream_body_is_scrubbed_in_linear_time(run, strip_vendor_names):
    text = f"Bad request: {_filled(run, MAX_ERROR_BODY_BYTES)} (see the docs)"

    cost = _cpu_seconds(
        lambda: scrub_provider_identity(text, strip_vendor_names=strip_vendor_names)
    )

    assert cost < BODY_BUDGET_S


def test_a_cut_never_leaves_the_start_of_a_key():
    """Only the start of a long text is scrubbed, and a key the cut falls in is dropped.

    Cut after ``sk-abc``, a key no longer has the shape that redacts it, and the
    URL before it is removed whole: the start of the key would be what is shown.
    """
    max_len = 50
    url = "https://up.example/" + "p" * (max_len * 4 - 26)
    raw = f"{url} sk-abcdef0123456789 was refused"
    assert raw[max_len * 4 - 6 : max_len * 4] == "sk-abc"

    assert "abc" not in (operator_safe_error(ValueError(raw), max_len=max_len) or "")
    assert "abc" not in (user_safe_upstream_error(raw, max_len=max_len) or "")


def test_a_cut_never_leaves_the_start_of_an_address():
    max_len = 50
    url = "https://up.example/" + "p" * (max_len * 4 - 29)
    raw = f"{url} 10.20.30.40:8000 refused the connection"
    assert raw[max_len * 4 - 9 : max_len * 4] == "10.20.30."

    assert "10.20" not in (user_safe_upstream_error(raw, max_len=max_len) or "")


def test_a_word_longer_than_any_name_is_cut_where_the_text_is():
    shown = user_safe_upstream_error("error: " + "x" * 3000)

    assert shown == "error: " + "x" * 492 + "…"


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        # A name is removed where a label run starts, also inside a longer run.
        ("see _abc.example.com now", "see _abc. now"),
        ("see ...api.openai.com now", "see... now"),
        ("see -foo.com now", "see - now"),
        ("a.co-op and b.dev-x", "op and -x"),
        ("x a.b.c.d.e.f.g.com.", "x."),
        ("deep.label.chain.v1.2 api.example.io", "deep.label.chain.v1.2"),
        ("path /srv/app.py and data.json", "path /srv/app.py and data.json"),
        # Each request URL goes with the comma and the spaces before it.
        ("x url=a, url=b y", "x y"),
        ("failed, url='https://h.example/v1', url=URL('https://h2.example') done", "failed done"),
        # Spaces before punctuation go, however many there are.
        ("word  , then x \t . y", "word, then x. y"),
    ],
)
def test_the_faster_patterns_remove_what_the_old_ones_did(raw, shown):
    assert scrub_provider_identity(raw) == shown


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        (
            "Cannot connect to host engine-a:8000 ssl:default "
            "[Connect call failed ('10.0.0.12', 8000)]",
            "Cannot connect to host ssl:default [Connect call failed]",
        ),
        ("upstream 10.0.0.12:8000 refused ( see [::1]:80 ) ]", "upstream refused ( see)]"),
        (
            "400, message='Bad request , see docs ]', url='http://10.0.0.5:9000/v1'",
            "Bad request, see docs]",
        ),
        # The first message= whose quote closes before ", url=" or the end.
        ("message=\"x\", url=a message='y'", "x"),
        ("400, message='a' and message='b', url='https://h.example'", "a' and message='b"),
    ],
)
def test_the_user_sees_what_they_saw_before(raw, shown):
    assert user_safe_upstream_error(raw) == shown
