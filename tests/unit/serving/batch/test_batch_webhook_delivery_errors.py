"""A failed webhook delivery says what kind of failure it was, and nothing it resolved.

``deliver`` stored ``"<exception type>: <aiohttp's text>"`` as the event's
``last_error``, which the webhook's owner reads in the console. aiohttp's
connection errors quote the address the gateway connected to or was refused,
so an owner who pointed their host at the gateway's own network read back
where their name resolved there. The stored text now names the failure's kind
(``delivery_failure``); the full error goes to the operators' log.

Names resolve through a stand-in for the event loop's ``getaddrinfo``. Nothing
leaves the machine.
"""

from __future__ import annotations

import asyncio
import logging
import socket
from types import SimpleNamespace

import aiohttp
import pytest

from serving.batch import webhooks

pytestmark = pytest.mark.unit

INTERNAL = "10.20.30.40"


def _resolve_to(monkeypatch, address: str | None) -> None:
    """Make every name resolve to *address*, or fail to resolve when it is None."""
    loop = asyncio.get_running_loop()

    async def fake_getaddrinfo(host, port, *args, **kwargs):
        if address is None:
            raise socket.gaierror(socket.EAI_NONAME, "Name or service not known")
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)


async def _deliver(url: str, *, allow_private: bool = False) -> tuple[bool, int | None, str | None]:
    return await webhooks.deliver(
        url=url,
        secret=webhooks.new_secret(),
        event_id="evt_1",
        payload={"id": "evt_1"},
        allow_private=allow_private,
    )


@pytest.mark.asyncio
async def test_a_refused_internal_address_is_not_named(monkeypatch, caplog):
    _resolve_to(monkeypatch, INTERNAL)
    caplog.set_level(logging.INFO, logger=webhooks.logger.name)

    delivered, status, error = await _deliver("https://hooks.example.com/h")

    assert (delivered, status) == (False, None)
    assert error == "The webhook host resolves to an address that is not allowed."
    # The operators still see what happened.
    logged = [
        r for r in caplog.records if getattr(r, "event", None) == "batch_webhook_delivery_failed"
    ]
    assert len(logged) == 1
    assert INTERNAL in logged[0].getMessage()
    assert logged[0].event_id == "evt_1"


@pytest.mark.asyncio
async def test_a_host_that_does_not_resolve_is_said_so(monkeypatch):
    _resolve_to(monkeypatch, None)

    delivered, _status, error = await _deliver("https://hooks.example.com/h")

    assert not delivered
    assert error == "The webhook host does not resolve."


@pytest.mark.asyncio
async def test_a_connection_that_fails_names_no_address_or_port(monkeypatch):
    # A port nothing listens on, at an address this deployment allows.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    _resolve_to(monkeypatch, "127.0.0.1")

    delivered, _status, error = await _deliver(
        f"https://hooks.example.com:{port}/h", allow_private=True
    )

    assert not delivered
    assert error == "Could not connect to the receiver."


def _key() -> SimpleNamespace:
    return SimpleNamespace(host="hooks.example.com", port=443, ssl=True)


@pytest.mark.parametrize(
    ("exc", "message"),
    [
        (
            aiohttp.ClientConnectorCertificateError(_key(), Exception("self-signed")),
            "The receiver's TLS certificate could not be verified.",
        ),
        (
            aiohttp.ClientConnectorError(_key(), OSError(13, f"webhook connection to {INTERNAL}")),
            "The webhook host resolves to an address that is not allowed.",
        ),
        (
            OSError(13, f"webhook connection to {INTERNAL} refused"),
            "The webhook host resolves to an address that is not allowed.",
        ),
        (
            aiohttp.ClientConnectorError(_key(), ConnectionRefusedError(111, INTERNAL)),
            "Could not connect to the receiver.",
        ),
        (TimeoutError(), "The receiver did not answer within 10 seconds."),
        (aiohttp.SocketTimeoutError(INTERNAL), "The receiver did not answer within 10 seconds."),
        (
            aiohttp.ServerDisconnectedError(INTERNAL),
            "The receiver closed the connection without answering.",
        ),
        (aiohttp.ClientPayloadError(INTERNAL), "The delivery failed (ClientPayloadError)."),
    ],
    ids=[
        "certificate",
        "guard",
        "guard-unwrapped",
        "refused",
        "timeout",
        "read-timeout",
        "disconnected",
        "other",
    ],
)
def test_each_failure_is_named_by_its_kind(exc, message):
    assert webhooks.delivery_failure(exc) == message
    assert INTERNAL not in message
