"""What the native passthrough does with each request of a recorded Claude Code session.

Claude Code 2.1.341 in auto mode -- its default permission mode in a terminal,
and ``--permission-mode auto`` with ``-p`` -- asks the provider to review its tool
calls: the ``safeguards`` field, with the ``dangerous-tool-use-`` beta. Anthropic
runs that review as part of the request, at no charge, and returns its verdicts
in the response's ``safeguard_results``. The passthrough forwards the request as
sent and returns the response as the provider sent it.

Each session is every Messages request one run of Claude Code sent, through a
stand-in that answered as the passthrough does (``CLAUDE_CODE_SESSIONS``) but,
like a provider that does not run the review, returned no ``safeguard_results``.
Each request is replayed here, with the header it carried, and must be refused
or forwarded as it was answered: refused with the same message and nothing sent,
or forwarded as sent. Without the review's verdicts, Claude Code checked its tool
calls with classifier requests of its own, ordinary requests the gateway bills,
unless its feature-flag fetching was turned off: then it had no such fallback and
ran no tool call it could not have checked, until a setting turned the review
off. Other sessions show the settings that choose the classifier's model, a
classifier model the gateway does not serve, by default or named by a setting,
and what Claude Code does when a beta it sends is refused by name, as the
gateway refuses a beta it has not reviewed.
"""

from __future__ import annotations

from typing import Any

import pytest

from serving.adapters import anthropic
from serving.adapters.anthropic import ServerToolRefused
from tests.fixtures.anthropic_upstream import (
    call_native,
    claude_code_session_requests,
    claude_code_sessions,
    record_upstream,
)

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]

#: The beta that asks for the review, with the ``safeguards`` field.
REVIEW_BETA = "dangerous-tool-use-2026-09-03"
#: The beta that marks each main request of an auto-mode session.
AUTO_MODE_BETA = "afk-mode-2026-01-31"
#: The model of the classifier's requests, unless a setting or the session's model names another.
CLASSIFIER_MODEL = "claude-sonnet-5"
#: A session model whose classifier requests ask for it rather than for the default.
SONNET_4_6 = "claude-sonnet-4.6"

SETTINGS = claude_code_sessions("settings")
BETA_REFUSED = claude_code_sessions("beta-refused")
UNSERVED = claude_code_sessions("unserved")


@pytest.fixture
def upstream(monkeypatch):
    """Record every upstream call; answer each with a minimal message."""
    return record_upstream(monkeypatch)


def _betas(request: dict[str, Any]) -> list[str]:
    return request["anthropic-beta"].split(",")


def _sent_for(session: dict[str, Any], purpose: str) -> list[dict[str, Any]]:
    """The requests of *session* answered as sent for *purpose*."""
    return [
        request for request in session["requests"] if request["answered"].get("sent_for") == purpose
    ]


def _refuse_unreviewed(monkeypatch: pytest.MonkeyPatch, session: dict[str, Any]) -> tuple[str, ...]:
    """Refuse the beta families *session* was recorded with refused, as if unreviewed.

    Returns their prefixes (``family-``).
    """
    reviewed = anthropic._FREE_BETA
    unreviewed = tuple(f"{family}-" for family in session["unreviewed"])

    class _WithoutUnreviewed:
        @staticmethod
        def fullmatch(beta: str) -> Any:
            return None if beta.startswith(unreviewed) else reviewed.fullmatch(beta)

    monkeypatch.setattr(anthropic, "_FREE_BETA", _WithoutUnreviewed)
    return unreviewed


async def _replay(request: dict[str, Any]) -> Any:
    """Send *request* through the adapter as Claude Code sent it: streamed or not, its betas."""
    body = request["body"]
    return await call_native(
        bool(body.get("stream")), body, {"anthropic-beta": request["anthropic-beta"]}
    )


@pytest.mark.parametrize(
    "recorded", [pytest.param(request, id=name) for name, request in claude_code_session_requests()]
)
async def test_each_request_is_refused_or_forwarded_as_it_was_answered(upstream, recorded):
    """A refused request is refused with the message Claude Code read; any other is sent as is."""
    answered = recorded["answered"]

    if answered["status"] == 400:
        with pytest.raises(ServerToolRefused) as refused:
            await _replay(recorded)
        assert refused.value.status == 400
        assert refused.value.message == answered["message"]
        assert upstream == []
        return

    await _replay(recorded)

    (sent,) = upstream
    assert sent["json"] == {**recorded["body"], "model": "claude-x"}
    assert sent["headers"]["anthropic-beta"] == recorded["anthropic-beta"]


def _asked_for_review(request: dict[str, Any]) -> bool:
    """Whether *request* asked for the review of tool calls: the field, sent with its beta."""
    if "safeguards" not in request["body"]:
        return False
    assert REVIEW_BETA in _betas(request)
    return True


@pytest.mark.parametrize(("name", "session"), sorted(claude_code_sessions().items()))
async def test_an_auto_mode_session_asks_for_the_review_and_goes_through(upstream, name, session):
    """Nothing is refused: the review is forwarded as asked for, and every other request too.

    The stand-in returned no review results, as a provider that does not run the
    review would; Claude Code then asked for it in no later request and checked its
    tool calls with requests of its own, to its classifier model.
    """
    requests = session["requests"]
    asked = [index for index, request in enumerate(requests) if _asked_for_review(request)]

    assert all(request["answered"]["status"] == 200 for request in requests)
    (first,) = asked
    review = requests[first]
    assert review["answered"]["sent_for"] == "conversation"
    assert [safeguard["type"] for safeguard in review["body"]["safeguards"]] == [
        "dangerous_tool_use"
    ]
    await _replay(review)
    (sent,) = upstream
    assert sent["json"] == {**review["body"], "model": "claude-x"}
    assert sent["headers"]["anthropic-beta"] == review["anthropic-beta"]

    classifier = _sent_for(session, "auto-mode classifier")
    assert classifier
    (session_model,) = {request["body"]["model"] for request in _sent_for(session, "conversation")}
    # A session on claude-sonnet-4.6 classifies with its own model; any other, with the default.
    expected = session_model if session_model == SONNET_4_6 else CLASSIFIER_MODEL
    assert {request["body"]["model"] for request in classifier} == {expected}
    assert requests.index(classifier[0]) > first
    for request in _sent_for(session, "conversation"):
        assert AUTO_MODE_BETA in _betas(request)


async def test_a_session_on_sonnet_4_6_classifies_with_it_and_without_the_long_context():
    """``--model claude-sonnet-4.6``: its classifier requests ask for that model, unrefused.

    Unlike ``ANTHROPIC_DEFAULT_SONNET_MODEL`` set to that model, which asks for the
    1M-token context on the classifier's requests (see the ``settings`` sessions),
    the session's own model is asked for without it.
    """
    session = claude_code_sessions()["2.1.341-auto-print-claude-sonnet-4.6"]
    classifier = _sent_for(session, "auto-mode classifier")

    assert classifier
    for request in classifier:
        assert request["body"]["model"] == SONNET_4_6
        assert not any(beta.startswith("context-1m-") for beta in _betas(request))
        assert (
            anthropic.unbilled_work_refusal(
                request["body"], {"anthropic-beta": request["anthropic-beta"]}
            )
            is None
        )
    assert all(request["answered"]["status"] == 200 for request in session["requests"])
    assert session["exit_status"] == 0


async def test_without_review_results_an_interactive_session_stops_asking_even_after_clear():
    """Typed in turn with a ``/clear`` between: the second conversation never asks again."""
    sessions = claude_code_sessions()
    interactive = [name for name in sessions if "-auto-interactive-" in name]
    assert interactive

    for name in interactive:
        requests = sessions[name]["requests"]
        asked = [index for index, request in enumerate(requests) if _asked_for_review(request)]
        conversations = {
            request["body"]["messages"][0]["content"][-1]["text"]
            for request in _sent_for(sessions[name], "conversation")
        }
        assert len(asked) == 1, name
        assert conversations == {"say ok", "say ok again"}, name
        assert len(_sent_for(sessions[name], "auto-mode classifier")) == 2, name


@pytest.mark.parametrize(
    "name",
    [
        "2.1.341-auto-print-claude-opus-5-5-nonessential-traffic-off",
        "2.1.341-auto-print-claude-opus-5-5-telemetry-off",
        "2.1.341-auto-print-claude-opus-5-5-feature-flags-off",
        "2.1.341-auto-print-claude-opus-5-5-do-not-track",
        "2.1.341-auto-interactive-claude-opus-5-5-telemetry-off",
    ],
)
async def test_with_feature_flag_fetching_off_every_request_asks_for_the_review(upstream, name):
    """``CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC``, ``DISABLE_TELEMETRY`` or the like.

    Each request of the conversation asks for the review, and is forwarded as sent.
    Claude Code has no classifier of its own to fall back to: without the review's
    verdicts, which the stand-in did not return, the Bash call did not run. Run with
    ``-p``, Claude Code exited with 1; in a terminal it asked for approval instead.
    """
    session = SETTINGS[name]
    requests = session["requests"]

    for request in _sent_for(session, "conversation"):
        assert _asked_for_review(request)
    for request in requests:
        assert request["answered"]["status"] == 200
        await _replay(request)
    assert len(upstream) == len(requests)
    assert not _sent_for(session, "auto-mode classifier")
    if "exit_status" in session:
        assert session["exit_status"] == 1


@pytest.mark.parametrize(
    "name",
    [
        "2.1.341-auto-print-claude-opus-5-5-auto-mode-server-off",
        "2.1.341-auto-print-claude-opus-5-5-experimental-betas-off",
        "2.1.341-auto-print-claude-opus-5-5-nonessential-traffic-off-auto-mode-server-off",
        "2.1.341-auto-print-claude-opus-5-5-telemetry-off-experimental-betas-off",
        "2.1.341-auto-interactive-claude-opus-5-5-telemetry-off-auto-mode-server-off",
    ],
)
async def test_with_the_server_review_turned_off_nothing_is_refused(upstream, name):
    """``CLAUDE_CODE_AUTO_MODE_SERVER=0`` or ``CLAUDE_CODE_DISABLE_EXPERIMENTAL_BETAS=1``.

    Claude Code stays in auto mode, asks for no review, and checks its tool calls
    with its classifier from the first request on, feature-flag fetching on or off.
    """
    session = SETTINGS[name]
    requests = session["requests"]

    for request in requests:
        assert not _asked_for_review(request)
        assert REVIEW_BETA not in _betas(request)
        assert request["answered"]["status"] == 200
        await _replay(request)

    assert len(upstream) == len(requests)
    assert _sent_for(session, "auto-mode classifier")
    if "exit_status" in session:
        assert session["exit_status"] == 0


async def test_the_classifier_asks_for_the_model_its_setting_names(upstream):
    """``CLAUDE_CODE_AUTO_MODE_MODEL`` moves the classifier's requests to another model."""
    session = SETTINGS["2.1.341-auto-print-claude-opus-5-5-classifier-claude-opus-4.7"]

    classifier = _sent_for(session, "auto-mode classifier")
    assert classifier
    assert {request["body"]["model"] for request in classifier} == {
        session["settings"]["CLAUDE_CODE_AUTO_MODE_MODEL"]
    }
    assert all(request["answered"]["status"] == 200 for request in session["requests"])


def _moved_to_the_session_model(requests: list[dict[str, Any]], at: int) -> None:
    """Request *at* was a classification; the next is the same one, to the session's model."""
    failed, moved = requests[at], requests[at + 1]
    (session_model,) = {
        request["body"]["model"]
        for request in requests
        if request["answered"].get("sent_for") == "conversation"
    }
    assert moved["answered"]["sent_for"] == "auto-mode classifier"
    assert moved["body"]["model"] == session_model
    assert moved["body"]["messages"] == failed["body"]["messages"]
    assert moved["body"]["system"] == failed["body"]["system"]
    # Every later classification goes to the session's model at once.
    for later in requests[at + 1 :]:
        if later["answered"]["sent_for"] == "auto-mode classifier":
            assert later["body"]["model"] == session_model


@pytest.mark.parametrize(
    "name",
    [
        "2.1.341-auto-print-claude-opus-5-5-sonnet-claude-sonnet-4.6",
        "2.1.341-auto-interactive-claude-opus-5-5-sonnet-claude-sonnet-4.6",
    ],
)
async def test_a_sonnet_setting_moves_the_classifier_once_its_long_context_is_refused(name):
    """``ANTHROPIC_DEFAULT_SONNET_MODEL`` names the classifier's model too.

    Set to ``claude-sonnet-4.6``, the classifier's request also asks for the 1M-token
    context, billed at long-context prices, and is refused once. Claude Code sends
    that classification, and every later one, to the session's model.
    """
    session = SETTINGS[name]
    requests = session["requests"]
    refused = [
        index for index, request in enumerate(requests) if request["answered"]["status"] != 200
    ]

    (at,) = refused
    assert requests[at]["body"]["model"] == session["settings"]["ANTHROPIC_DEFAULT_SONNET_MODEL"]
    assert requests[at]["answered"]["message"].startswith(
        "Unexpected value(s) `context-1m-2025-08-07` for the `anthropic-beta` header"
    )
    _moved_to_the_session_model(requests, at)


@pytest.mark.parametrize(
    ("name", "session"),
    sorted((name, session) for name, session in UNSERVED.items() if "settings" not in session),
)
async def test_a_classifier_model_the_gateway_does_not_serve_is_asked_for_once(
    upstream, name, session
):
    """``claude-sonnet-5``, the classifier's default model, through a gateway without it.

    The classification is answered with the gateway's 404, once: Claude Code sends
    it, and every later one, to the session's model. Nothing else fails, and the
    request that did would have been forwarded, were the model served.
    """
    requests = session["requests"]
    failed = [
        index for index, request in enumerate(requests) if request["answered"]["status"] != 200
    ]

    (at,) = failed
    assert requests[at]["answered"] == {
        "status": 404,
        "message": f"Model '{CLASSIFIER_MODEL}' not found",
    }
    assert requests[at]["body"]["model"] not in session["served"]
    assert (
        anthropic.unbilled_work_refusal(
            requests[at]["body"], {"anthropic-beta": requests[at]["anthropic-beta"]}
        )
        is None
    )
    _moved_to_the_session_model(requests, at)
    for request in requests[:at] + requests[at + 1 :]:
        await _replay(request)
    assert len(upstream) == len(requests) - 1


async def test_a_classifier_model_a_setting_names_and_the_gateway_does_not_serve_stops_the_call(
    upstream,
):
    """``CLAUDE_CODE_AUTO_MODE_MODEL`` naming a model the gateway does not serve.

    Unlike the default model, it is not replaced by the session's: every
    classification asks for it and gets the gateway's 404, so the Bash call did not
    run, and ``claude -p`` exited with 1. The gateway refused nothing: each
    classification would have been forwarded, were the model served, and the
    conversation's requests were.
    """
    session = UNSERVED["2.1.341-auto-print-claude-opus-5-5-classifier-claude-opus-4.7"]
    named = session["settings"]["CLAUDE_CODE_AUTO_MODE_MODEL"]
    requests = session["requests"]
    failed = [request for request in requests if request["answered"]["status"] != 200]

    assert named not in session["served"]
    assert failed
    for request in failed:
        assert request["body"]["model"] == named
        assert request["answered"] == {"status": 404, "message": f"Model '{named}' not found"}
        assert (
            anthropic.unbilled_work_refusal(
                request["body"], {"anthropic-beta": request["anthropic-beta"]}
            )
            is None
        )
    assert not _sent_for(session, "auto-mode classifier")
    for request in _sent_for(session, "conversation"):
        await _replay(request)
    assert len(upstream) == len(requests) - len(failed)
    assert session["exit_status"] == 1


@pytest.mark.parametrize(
    "name",
    [
        "2.1.341-auto-print-claude-opus-5-5-thinking-token-count",
        "2.1.341-auto-print-claude-opus-5-5-afk-mode",
    ],
)
async def test_a_beta_refused_by_name_is_sent_again_without_it_and_left_out(
    upstream, monkeypatch, name
):
    """Claude Code 2.1.341 recovers the same way from a beta the gateway has not reviewed.

    Recorded through a stand-in that also refused the families in ``unreviewed``:
    Claude Code read the refusal's opening, the sentence Anthropic's API refuses
    a beta with, sent the request again without the beta, left it out of every
    later request, went on checking its actions with the classifier, and finished.
    """
    session = BETA_REFUSED[name]
    unreviewed = _refuse_unreviewed(monkeypatch, session)
    requests = session["requests"]

    for recorded in requests:
        if recorded["answered"]["status"] == 400:
            with pytest.raises(ServerToolRefused) as refused:
                await _replay(recorded)
            assert refused.value.message == recorded["answered"]["message"]
        else:
            await _replay(recorded)
    assert len(upstream) == sum(request["answered"]["status"] == 200 for request in requests)

    (at,) = [
        index
        for index, request in enumerate(requests)
        if request["answered"].get("message", "").startswith("Unexpected value(s) ")
    ]
    beta = next(beta for beta in _betas(requests[at]) if beta.startswith(unreviewed))
    assert requests[at]["answered"]["message"].startswith(f"Unexpected value(s) `{beta}` ")
    assert requests[at + 1]["body"] == requests[at]["body"]
    assert _betas(requests[at + 1]) == [sent for sent in _betas(requests[at]) if sent != beta]
    for later in requests[at + 1 :]:
        assert later["answered"]["status"] == 200
        assert not any(sent.startswith(unreviewed) for sent in _betas(later))
    assert _sent_for(session, "auto-mode classifier")
    assert session["exit_status"] == 0


async def test_claude_code_2_1_42_stops_at_a_beta_refused_by_name(upstream, monkeypatch):
    """It does not read the refusal's opening: it shows the error and sends nothing more."""
    session = BETA_REFUSED["2.1.42-print-claude-opus-4-6-prompt-caching-scope"]
    _refuse_unreviewed(monkeypatch, session)
    (only,) = session["requests"]

    with pytest.raises(ServerToolRefused) as refused:
        await _replay(only)

    assert refused.value.message == only["answered"]["message"]
    assert refused.value.message.startswith(
        "Unexpected value(s) `prompt-caching-scope-2026-01-05` "
    )
    assert upstream == []
    assert session["exit_status"] == 1
