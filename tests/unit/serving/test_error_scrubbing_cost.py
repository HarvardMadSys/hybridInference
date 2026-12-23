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

Only the start of a long message is scrubbed. The tests of a cut pin that what
it shows is the start of what scrubbing the whole message shows, wherever it
falls in a name, an address or a key written as an error quotes one. A stored
row whose writer cut it holds only the start of an error, and the tests of the
writer's cut pin that it shows the start of what the live answer showed.
"""

from __future__ import annotations

import time
from typing import TYPE_CHECKING

import aiohttp
import pytest

from serving.exceptions import (
    generic_message_for_status,
    operator_safe_error,
    scrub_error_for_user,
    scrub_provider_identity,
    user_safe_error_for_log,
    user_safe_upstream_error,
)
from serving.http import MAX_ERROR_BODY_BYTES
from serving.storage.bounded_log import LOGGED_ERROR_MAX_CHARS
from serving.utils.errors import TRUNCATED_SUFFIX, format_exception_for_db

if TYPE_CHECKING:
    from collections.abc import Callable

#: The most one message may cost: the old patterns took seconds.
SCRUB_BUDGET_S = 0.05
#: The most a whole upstream body may cost where nothing cuts it first (the
#: provider-key probe scrubs everything it read).
BODY_BUDGET_S = 0.25

#: Runs that made a pattern quadratic, or would have, each repeated to fill the
#: text; and the two that cost the linear patterns most, the last two, each of
#: whose repeats has the shape of an IP literal that ``ipaddress`` refuses only
#: by raising.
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
    "bracketed numbers": "[1]",
    "colon-separated numbers": ":1: ",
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

#: How each message of the tests of a cut starts: words enough that a cut after
#: them leaves some.
LEAD = "Upstream said: the request failed. "
#: Where the scrubber once cut a message, 2000 characters in, and showed what
#: scrubbing all of it removes: the text before that cut, the text after it, and
#: what all of the message shows of the two after :data:`LEAD` (``None``:
#: nothing, for a quota phrase).
ONCE_CUT = {
    "a host a timeout names": (
        "Connection to engine-a",
        " timed out (connect timeout=10)",
        "Connection to timed out (connect timeout=10)",
    ),
    "an internal host in a long word": (
        "x" * 300 + ",host=gpu-node-7.cluster.inter",
        "nal, end",
        "x" * 300 + ",host=, end",
    ),
    "a vendor in a long word": ("y" * 300 + "/open", "ai/ end", "y" * 300 + "// end"),
    "a key in a long word": (
        "z" * 300 + ":sk-proj-ab",
        "cdefghijklmnop end",
        "z" * 300 + ":[REDACTED] end",
    ),
    "a quota phrase": ("You exceeded your current quo", "ta, please check your plan.", None),
}
_ONCE_CUT_PARAMS = [pytest.param(*case, id=name) for name, case in ONCE_CUT.items()]
#: Host names as long as a name can be, 253 characters in labels of up to 63.
#: What a cut leaves of one is shown unless the cut drops all of it, with the
#: words after it that decide whether it goes. Only the ``timed out`` after it
#: gets the first removed; the second ends in a suffix only an internal
#: resolver answers.
_LONG_LABELS = ("gpu-node-7-" + "a" * 52, "rack-" + "b" * 58, "zone-" + "d" * 58)
LONG_NAME = ".".join([*_LONG_LABELS, "pool-" + "e" * 56])
LONG_HOST = ".".join([*_LONG_LABELS, "pool-" + "e" * 47, "internal"])
#: Names, addresses and keys a cut can fall in, with the words around them, and
#: what of each a user must never be shown.
CUT_IN = {
    "a host a timeout names": ("Connection to engine-a timed out (connect timeout=10)", "engine"),
    "a long host a timeout names": (
        f"Connection to {LONG_NAME} timed out (connect timeout=10)",
        "gpu",
    ),
    "a host a socket address names": ("Connect call failed ('gpu-node-7', 8000, 0, 0) end", "gpu"),
    "an internal host in a long word": (
        "x" * 300 + ",host=gpu-node-7.cluster.internal, end",
        "gpu",
    ),
    "a long internal host in a long word": ("x" * 300 + f",host={LONG_HOST}, end", "gpu"),
    "a vendor in a long word": ("y" * 300 + "/openai/ end", "/o"),
    "a key in a long word": ("z" * 300 + ":sk-proj-abcdefghijklmnop end", "sk-"),
    "a public host in a long word": ("w" * 300 + "@api.example.com end", "api."),
    "an address": ("upstream 10.20.30.40:8000 refused the connection", "10."),
    "a key after a url": ("https://up.example/v1 sk-abcdef0123456789 was refused", "sk-"),
}
_CUT_IN_PARAMS = [pytest.param(*case, id=name) for name, case in CUT_IN.items()]
#: Of those, the ones an operator is never shown either: an operator sees vendor
#: names and the gateway's own addresses.
_OPERATOR_CUT_IN_PARAMS = [
    pytest.param(*CUT_IN[name], id=name)
    for name in ("a key in a long word", "a public host in a long word", "a key after a url")
]
#: Quota phrases a cut can fall in, each with the marker that hides it: a marker
#: of one word, and one of four, as many as a marker has.
QUOTA_PHRASES = {
    "a one-word marker": ("You exceeded your current quota", "quota"),
    "a four-word marker": ("Sorry, the balance is too low", "balance is too low"),
}
_QUOTA_PARAMS = [pytest.param(*case, id=name) for name, case in QUOTA_PHRASES.items()]
#: Where :func:`operator_safe_error` cuts a message, for the 500 characters it
#: returns at most: four times that, and the 512 characters a cut can lose.
OPERATOR_CUT = 4 * 500 + 512
#: How ``format_exception_for_db`` stores a streamed answer, up to the body it quotes.
STREAMED = "ClientPayloadError: Response payload is not completed | upstream_body="
#: Characters of a long error ``format_exception_for_db`` keeps, before the
#: :data:`TRUNCATED_SUFFIX` that marks where it cut the error.
KEPT_BY_THE_WRITER = len(format_exception_for_db(ValueError("x" * 8000))) - len(TRUNCATED_SUFFIX)
#: Text after the part of an upstream's body a test looks at: enough that the
#: writer cuts the error wherever the test puts the cut.
AFTER = " and the rest of what the upstream said"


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


def _padded(text: str, *, end: int) -> str:
    """:data:`LEAD`, then spaces, then *text*, which ends at character *end*."""
    return LEAD + " " * (end - len(LEAD) - len(text)) + text


@pytest.mark.parametrize(("before", "after", "shown"), _ONCE_CUT_PARAMS)
def test_a_message_the_scrubber_once_cut_is_scrubbed_whole(before, after, shown):
    """A message no longer than a stored row shows what scrubbing all of it shows.

    The scrubber once read the first 2000 characters of a message only, and
    what it showed depended on where that cut fell: the start of a name or a
    key the cut fell in no longer had the shape that removes it, a host was kept
    because the ``timed out`` after it lay past the cut, and a quota phrase the
    cut split went unseen.
    """
    raw = _padded(before, end=2000) + after

    assert user_safe_upstream_error(raw) == (None if shown is None else LEAD + shown)


@pytest.mark.parametrize(("before", "after", "shown"), _ONCE_CUT_PARAMS)
def test_a_stored_row_shows_what_scrubbing_all_of_it_shows(before, after, shown):
    """A row as long as the request log keeps shows a user what scrubbing all of it shows."""
    stored = "ClientPayloadError: Response payload is not completed | upstream_body="
    row = stored + _padded(before, end=LOGGED_ERROR_MAX_CHARS - len(stored) - len(after)) + after
    assert len(row) == LOGGED_ERROR_MAX_CHARS

    assert user_safe_error_for_log(row, 400) == (
        generic_message_for_status(400) if shown is None else LEAD + shown
    )


def _streamed_answer(body: str) -> aiohttp.ClientPayloadError:
    """A streamed answer that broke off, quoting the upstream's *body*."""
    answer = aiohttp.ClientPayloadError("Response payload is not completed")
    answer.error_body = body  # type: ignore[attr-defined]
    return answer


def _cut_by_the_writer(text: str, *, back: int) -> tuple[aiohttp.ClientPayloadError, str]:
    """An answer whose body holds *text*, and its row, cut *back* characters before *text* ends."""
    answer = _streamed_answer(_padded(text, end=KEPT_BY_THE_WRITER - len(STREAMED) + back) + AFTER)
    row = format_exception_for_db(answer)
    assert row.endswith(text[: len(text) - back] + TRUNCATED_SUFFIX)
    return answer, row


@pytest.mark.parametrize(("text", "secret"), _CUT_IN_PARAMS)
def test_a_row_its_writer_cut_shows_the_start_of_what_the_live_answer_shows(text, secret):
    """A row its writer cut shows none of a name, an address or a key the cut fell in.

    ``format_exception_for_db`` keeps the start of a long error, cut where its
    length falls, and marks the cut. The row was then scrubbed as if it were
    the whole message: the start of what the cut fell in, and a host whose
    ``timed out`` lay past it, were shown, which the live answer, scrubbing the
    whole body, removes.
    """
    for back in range(min(len(text), 48) + 1):
        answer, row = _cut_by_the_writer(text, back=back)
        live = scrub_error_for_user(answer, None, 502)

        shown = user_safe_error_for_log(row, 502)

        assert shown is not None and secret not in shown
        assert secret not in live and live.startswith(shown)


@pytest.mark.parametrize(("phrase", "marker"), _QUOTA_PARAMS)
def test_a_row_its_writer_cut_in_a_quota_marker_shows_none_of_the_marker(phrase, marker):
    """A quota marker the writer's cut split is not shown, as the live answer shows none of it.

    The quota check finds no marker in what is left of one, and the rest of
    the message was shown up to the cut. What the row shows now ends four
    words before the cut, and no marker has more: it is a start of the message
    before the marker.
    """
    for back in range(1, len(marker)):
        answer, row = _cut_by_the_writer(phrase, back=back)
        assert scrub_error_for_user(answer, None, 502) == generic_message_for_status(502)

        shown = user_safe_error_for_log(row, 502)

        assert shown is not None and (LEAD + phrase[: -len(marker)]).startswith(shown)


def test_a_row_its_writer_cut_loses_characters_of_its_own_text():
    """What a cut row loses is counted in its own text, not in the writer's mark.

    A row whose last four words are longer than 512 characters loses its last
    512. Counting the 14 characters of the mark among them would keep 14 more
    of what the cut leaves in doubt.
    """
    _, row = _cut_by_the_writer("y" * 600, back=1)

    assert user_safe_error_for_log(row, 502) == LEAD + "y" * (599 - 512)


@pytest.mark.parametrize(
    ("cut", "text", "secret"),
    [
        *(pytest.param(LOGGED_ERROR_MAX_CHARS, *case, id=name) for name, case in CUT_IN.items()),
        *(
            pytest.param(2000, *CUT_IN[name], id=f"{name}-2000")
            for name in ("a host a timeout names", "a key in a long word")
        ),
    ],
)
def test_a_user_sees_the_start_of_what_scrubbing_all_of_a_message_shows(cut, text, secret):
    """Wherever a cut falls in a name, an address or a key, it shows none of it.

    A message longer than a stored row is cut at that length, and loses what
    the cut leaves in doubt. Each *back* puts the cut that many characters
    before the end of *text*; at 2000 characters, where the scrubber once cut,
    the message is now scrubbed whole.
    """
    whole = user_safe_upstream_error(LEAD + text)
    assert whole is not None and secret not in whole

    for back in range(min(len(text), 48) + 1):
        shown = user_safe_upstream_error(_padded(text, end=cut + back))

        assert shown is not None and secret not in shown
        assert whole.startswith(shown)


@pytest.mark.parametrize(("phrase", "marker"), _QUOTA_PARAMS)
def test_a_quota_marker_a_cut_splits_is_found_whole(phrase, marker):
    """A message cut inside a quota marker shows nothing, as all of it does.

    The quota check reads past the cut as far as the longest marker reaches,
    so it finds a marker the cut splits. Were it to stop at the cut, what is
    left of the marker would go with the last four words, and the start of a
    message that names a quota would be shown.
    """
    assert user_safe_upstream_error(LEAD + phrase + AFTER) is None

    for back in range(1, len(marker)):
        raw = _padded(phrase, end=LOGGED_ERROR_MAX_CHARS + back) + AFTER

        assert user_safe_upstream_error(raw) is None


@pytest.mark.parametrize(
    ("cut", "text", "secret"),
    [
        *((OPERATOR_CUT, *case.values) for case in _OPERATOR_CUT_IN_PARAMS),
        (2000, *CUT_IN["a key in a long word"]),
    ],
)
def test_an_operator_sees_the_start_of_what_scrubbing_all_of_a_message_shows(cut, text, secret):
    """An operator's message is cut the same way, past four times its longest length.

    At 2000 characters, where the scrubber once cut it, it is now scrubbed whole.
    """
    whole = operator_safe_error(ValueError(LEAD + text))
    assert whole is not None and secret not in whole

    for back in range(min(len(text), 48) + 1):
        shown = operator_safe_error(ValueError(_padded(text, end=cut + back)))

        assert shown is not None and secret not in shown
        assert whole.startswith(shown)


def _after_a_long_word(text: str, *, end: int) -> str:
    """``error:``, a word thousands of characters long, then *text*, which ends at *end*."""
    return "error: " + "x" * (end - len("error: ") - 1 - len(text)) + " " + text


@pytest.mark.parametrize(("text", "secret"), _CUT_IN_PARAMS)
def test_a_cut_after_a_long_word_keeps_the_start_of_the_word(text, secret):
    """A message of a long word and a few short ones keeps the start of the long word.

    Wherever the cut falls in the short words, the last four words hold nearly
    all of the message, so the cut drops 512 characters instead, which hold
    whatever it falls in.
    """
    for back in range(min(len(text), 48) + 1):
        shown = user_safe_upstream_error(
            _after_a_long_word(text, end=LOGGED_ERROR_MAX_CHARS + back)
        )

        assert shown is not None and secret not in shown
        assert shown == "error: " + "x" * 492 + "…"


@pytest.mark.parametrize(("text", "secret"), _OPERATOR_CUT_IN_PARAMS)
def test_an_operator_keeps_the_start_of_a_long_word_too(text, secret):
    """An operator's message of a long word and a few short ones loses the same characters."""
    for back in range(min(len(text), 48) + 1):
        shown = operator_safe_error(ValueError(_after_a_long_word(text, end=OPERATOR_CUT + back)))

        assert shown is not None and secret not in shown
        assert shown == "error: " + "x" * 492 + "…"


def test_a_cut_that_leaves_a_few_short_words_shows_nothing():
    """A message whose cut scrubs to a few short words shows none of them.

    They are the last four words, any of which the cut can leave in doubt: here
    the host of the socket address the cut falls in, which the whole message
    does not show.
    """
    whole = "Connect call failed ('gpu-node-7'," + " " * 64 + "8000)"
    cut = "Connect call failed ('gpu-node-7'," + " " * LOGGED_ERROR_MAX_CHARS + "8000)"

    assert user_safe_upstream_error(whole) == "Connect call failed"
    assert user_safe_upstream_error(cut) is None


def test_a_cut_in_a_socket_address_with_more_whitespace_shows_none_of_its_host():
    """A socket address padded with more whitespace than Python prints still loses its host.

    Scrubbing closes the whitespace up before the last words are counted, so
    the host is among them wherever the cut falls. A bracket standing apart can
    stay, though scrubbing the whole message removes it: it holds nothing.
    """
    text = "Connect call failed (\t'gpu-node-7' ,\n 8000 ,  0 ,\t0 ) end"
    assert user_safe_upstream_error(LEAD + text) == LEAD + "Connect call failed end"

    for back in range(len(text) + 1):
        shown = user_safe_upstream_error(_padded(text, end=LOGGED_ERROR_MAX_CHARS + back))

        assert shown is not None and "gpu" not in shown


@pytest.mark.parametrize(
    ("raw", "shown"),
    [
        # A name is removed where a label run starts, also inside a longer run.
        ("see _abc.example.com now", "see _abc. now"),
        ("see ...api.openai.com now", "see... now"),
        ("see -foo.com now", "see - now"),
        ("a.co-op and b.dev-x", "op and -x"),
        ("x a.b.c.d.e.f.g.com.", "x."),
        ("deep.label.chain.v1.2 svc.example.io", "deep.label.chain.v1.2"),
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
