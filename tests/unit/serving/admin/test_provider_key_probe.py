"""How a failed provider-key probe is classified and reported to an admin.

The detail an admin sees quotes what the upstream answered, and an upstream may
echo the very key being verified; ``probe_error_detail`` must never return it.
Also covered: the reason codes the admin UI branches on, how the upstream's
message is read out of an error body, and which route is picked to probe with.
"""

from __future__ import annotations

import json
import time
from types import SimpleNamespace

import aiohttp
import pytest

from serving.admin import provider_key_probe as probe
from serving.http import MAX_ERROR_BODY_BYTES

KEY = "sk-live-0123456789abcdefSECRET"


def _http_error(status: int, body: object = "") -> aiohttp.ClientResponseError:
    exc = aiohttp.ClientResponseError(request_info=None, history=(), status=status)  # type: ignore[arg-type]
    exc.error_body = body  # type: ignore[attr-defined]
    return exc


# --- the key never reaches the admin -----------------------------------------


@pytest.mark.parametrize(
    ("exc", "in_its_place"),
    [
        (_http_error(401, f'{{"error": {{"message": "invalid key {KEY}"}}}}'), "[redacted]"),
        (_http_error(500, f"upstream exploded while using {KEY} ({KEY})".encode()), "[redacted]"),
        # The scrub of an Authorization value then takes the whole credential.
        (
            RuntimeError(f"connect failed for Authorization: Bearer {KEY}"),
            "Authorization: [REDACTED]",
        ),
    ],
    ids=["json-body", "bytes-body", "exception-text"],
)
def test_the_verified_key_is_redacted_from_every_detail(exc, in_its_place):
    detail = probe.probe_error_detail(exc, timeout_seconds=20, api_key=KEY)

    assert KEY not in detail
    assert in_its_place in detail


def test_a_long_upstream_body_is_cut_to_a_bounded_detail():
    detail = probe.probe_error_detail(_http_error(502, "x" * 5000), timeout_seconds=20)

    assert detail.startswith("Provider key verification failed with HTTP 502: ")
    assert detail.endswith("...")
    assert len(detail) <= len("Provider key verification failed with HTTP 502: ") + 503


@pytest.mark.parametrize("run", [" ", "a."], ids=["spaces", "dotted"])
def test_a_whole_upstream_body_is_scrubbed_in_linear_time(run):
    """The probe scrubs all it read: up to 64 KiB, in milliseconds, whatever it holds."""
    body = "error: " + run * (MAX_ERROR_BODY_BYTES // len(run)) + " end"

    started = time.thread_time()
    detail = probe.probe_error_detail(_http_error(400, body), timeout_seconds=20, api_key=KEY)
    elapsed = time.thread_time() - started

    assert detail.startswith("Provider key verification failed with HTTP 400: error:")
    assert elapsed < 0.25


def test_each_failure_kind_reads_as_what_happened():
    assert (
        probe.probe_error_detail(TimeoutError(), timeout_seconds=20)
        == "Provider key verification timed out after 20s"
    )
    assert (
        probe.probe_error_detail(_http_error(503), timeout_seconds=20)
        == "Provider key verification failed with HTTP 503"
    )
    assert (
        probe.probe_error_detail(ValueError(), timeout_seconds=20)
        == "Provider key verification failed: ValueError"
    )


# --- reason codes ------------------------------------------------------------


@pytest.mark.parametrize(
    ("exc", "reason"),
    [
        (TimeoutError(), "timeout"),
        (_http_error(401), "auth_failed"),
        (_http_error(403), "auth_failed"),
        # A redirect is how some providers answer a bad key with their login page.
        (_http_error(302), "auth_failed"),
        (_http_error(500), "unexpected"),
        (RuntimeError("boom"), "unexpected"),
        (
            _http_error(
                403, json.dumps({"error": {"message": probe.FEATHERLESS_PLAN_API_DISABLED_MESSAGE}})
            ),
            "plan_api_disabled",
        ),
    ],
    ids=["timeout", "401", "403", "302", "500", "other", "plan-disabled"],
)
def test_reason_codes(exc, reason):
    assert probe.probe_error_reason(exc) == reason


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ('{"error": {"message": "nested"}}', "nested"),
        (b'{"message": "top level bytes"}', "top level bytes"),
        ('{"detail": "as detail"}', "as detail"),
        ('{"error": "a string, not an object"}', ""),
        ('["not", "an", "object"]', ""),
        ("not json", ""),
        ("", ""),
        # Deeper than the JSON parser goes: RecursionError, not a decode error.
        pytest.param("[" * MAX_ERROR_BODY_BYTES, "", id="nested-deeper-than-the-parser"),
    ],
)
def test_the_upstream_message_is_read_from_any_common_shape(body, message):
    assert probe._upstream_error_message(_http_error(400, body)) == message


def test_a_403_nested_deeper_than_the_json_parser_goes_is_an_auth_failure():
    assert probe.probe_error_reason(_http_error(403, "[" * MAX_ERROR_BODY_BYTES)) == "auth_failed"


# --- which route probes a key -------------------------------------------------


def _adapter(**config):
    defaults = {
        "id": "m",
        "provider": "acme",
        "base_url": "https://api.acme.test/v1",
        "model_type": "chat",
    }
    return SimpleNamespace(config=SimpleNamespace(**{**defaults, **config}))


def _services(*adapters):
    routes = {f"r{i}": SimpleNamespace(adapters=[(a, 1.0)]) for i, a in enumerate(adapters)}
    return SimpleNamespace(router=SimpleNamespace(routes=routes))


def test_only_a_usable_chat_route_of_that_provider_is_picked():
    usable = _adapter(id="chat-model")
    services = _services(
        _adapter(provider="other"),
        _adapter(model_type="embedding"),
        _adapter(base_url=None),
        _adapter(id=None),
        usable,
    )

    picked = probe.find_verification_adapter(services, "acme")

    assert picked is usable


def test_a_running_gateway_picks_from_the_published_models():
    """Its shared router holds no routes once the models are published."""
    retired, usable = _adapter(id="retired"), _adapter(id="chat-model")
    bundles = {
        name: SimpleNamespace(
            model_id=name, model_type=kind, route=SimpleNamespace(adapters=[(adapter, 1.0)])
        )
        for name, kind, adapter in (
            ("embeds", "embedding", _adapter(id="embeds")),
            ("retired", "chat", retired),
            ("live", "chat", usable),
        )
    }
    services = _services()
    services.live_routing_table = SimpleNamespace(
        initial_seed_completed=True,
        all_bundles=lambda: bundles,
        is_model_retired=lambda model_id: model_id == "retired",
    )

    assert probe.find_verification_adapter(services, "acme") is usable
