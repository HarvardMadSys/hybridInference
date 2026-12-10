"""In-memory sliding-window limits for the routes that mail an address they are given.

``POST /auth/forgot-password`` and ``POST /auth/resend-verification`` take an
address from anyone and mail a link to the account that has it;
``POST /auth/email/bind`` mails a link to any address a signed-in account
names. Unlimited, one loop floods a person's inbox and spends the deployment's
mail quota and sender reputation. Each request is counted in one-hour windows:

* Per address and kind of mail: :data:`MAIL_REQUESTS_PER_ADDRESS_PER_HOUR`,
  whether or not an account has the address, so a refusal says nothing about
  whether one does. A reset or verification link is mailed only to an
  account's stored address, so those windows are keyed by the address as
  asked, trimmed and lowercased: a request for any other spelling mails
  nothing, and must not use up the window of the address it resembles. A bind link is mailed to
  the very address the request names, so its window is keyed by the inbox
  (:func:`inbox_key`): ``name+tag`` and, at Gmail, a dotted local part reach
  one inbox and share its window. A bind's link is a kind of its own: if it
  counted as a verification mail, whoever binds someone's address could keep
  that person's own verification link from being sent again, and anyone could
  hold back a bind with requests to resend one.
* Per client address: :data:`MAIL_REQUESTS_PER_IP_PER_HOUR`, every kind
  together, IPv6 bucketed to its /64 (:func:`normalize_ip_bucket`), so one
  source cannot spread a flood over many inboxes.
* Per signed-in account, for a bind: :data:`MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR`,
  whatever addresses it names and wherever it asks from, so one account cannot
  spread a flood over many inboxes either.

Only requests that every window lets through are recorded, as the signup
limiter does: a refused request never extends its own refusal. Whoever keeps
asking for someone else's address cannot keep that person from resetting a
password either, because every request let through mails a working link to
that person's own inbox (a new one each time, and the links mailed before it
stay good until they expire). The per-address window also bounds how many
links an account collects. A signed-in account can use up the bind window of
someone else's inbox, and so hold back that person's own bind of the address
for an hour. A bind is counted before the address is looked up, so that a
refusal does not say whether it is taken: a request for an address no other
account holds mails that person a link, which adds nothing unless the account
that asked confirms it, but one for an address another account holds, or an
``ADMIN_EMAILS`` address, mails nothing, and that person is not told.

A request whose client address could not be resolved -- every browser behind
the console's proxy without trusted-proxy settings is ``"unknown"`` -- is not
counted per client at all. One window shared by every such client would be a
cap on the whole deployment that any one of them could use up, and ten
requests an hour would stop every password reset. The per-address window
still applies, so an inbox still receives at most its few mails an hour, and
so does the per-account window, so an account still sends at most its few.

State is per-process and lost on restart; with several uvicorn workers the
limits multiply by the worker count. Mirrors
:mod:`serving.utils.signup_rate_limit`.
"""

from __future__ import annotations

import asyncio
import time
from collections import deque
from typing import Literal

from serving.utils.request_ip import normalize_ip_bucket

MailKind = Literal["password_reset", "verification", "bind_email"]

#: Requests one address may receive of one kind of mail in any hour.
MAIL_REQUESTS_PER_ADDRESS_PER_HOUR = 3
#: Requests for any kind of mail one client address may make in any hour.
MAIL_REQUESTS_PER_IP_PER_HOUR = 10
#: Requests one signed-in account may make in any hour, whatever the addresses.
MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR = 5

_HOUR_SECONDS = 3600
_SWEEP_EVERY = 1024

_address_requests: dict[tuple[str, str], deque[float]] = {}
_ip_requests: dict[str, deque[float]] = {}
_account_requests: dict[str, deque[float]] = {}
_lock = asyncio.Lock()
_sweep_counter = 0


def _now() -> float:
    return time.time()


def _sweep_inactive(buckets: dict, cutoff: float) -> None:
    for key in list(buckets):
        bucket = buckets[key]
        while bucket and bucket[0] < cutoff:
            bucket.popleft()
        if not bucket:
            del buckets[key]


#: Domains whose mailboxes ignore dots in the local part, and the one they share.
_DOTLESS_DOMAINS = frozenset({"gmail.com", "googlemail.com"})


def inbox_key(email: str) -> str:
    """The inbox *email* delivers to, as far as the address itself tells.

    Lowercased, without a ``+tag`` on the local part, which most providers
    deliver to the address without it, and at Gmail without the dots, which
    it ignores. An address that is only a tag, or has no ``@``, is kept as
    written, lowercased. Only a bind's window is keyed so
    (:func:`address_key`).
    """
    address = email.strip().lower()
    local, at, domain = address.rpartition("@")
    if not at:
        return address
    local = local.split("+", 1)[0] or local
    if domain in _DOTLESS_DOMAINS:
        local = local.replace(".", "") or local
        domain = "gmail.com"
    return f"{local}@{domain}"


def address_key(kind: MailKind, email: str) -> str:
    """The per-address window a request for *kind* of mail to *email* counts in.

    A bind link goes to the address named, so the window is the inbox's
    (:func:`inbox_key`). A reset or verification link goes only to the stored
    address of an account, which a request for another spelling of it never
    reaches, so the window is the address as asked, trimmed and lowercased.
    """
    if kind == "bind_email":
        return inbox_key(email)
    return email.strip().lower()


def _window(buckets: dict, key: object, cutoff: float) -> deque[float]:
    """Return *key*'s bucket, created if new, without the requests before *cutoff*."""
    bucket = buckets.setdefault(key, deque())
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    return bucket


async def check_and_record_mail_request(
    kind: MailKind, email: str, ip: str | None, *, account: str | None = None
) -> tuple[bool, str | None]:
    """Return whether a request to mail *kind* to *email* from *ip* may go ahead.

    *ip* is the client's resolved address, or None when it could not be
    resolved; such a request is not counted per client. *account* is the
    signed-in account that asked, for a route that has one; it is counted per
    account as well. Returns (True, None) and records the request when its
    windows have room, or (False, reason) without recording it: ``"ip"`` for
    the client address, ``"account"`` for the account, ``"address"`` for the
    address asked about. The check runs before the account the address names
    is looked up, so the answer is the same whether one exists.
    """
    global _sweep_counter

    now = _now()
    cutoff = now - _HOUR_SECONDS
    window_key = (kind, address_key(kind, email))
    ip_key = normalize_ip_bucket(ip) if ip is not None else None

    async with _lock:
        _sweep_counter += 1
        if _sweep_counter >= _SWEEP_EVERY:
            _sweep_counter = 0
            _sweep_inactive(_address_requests, cutoff)
            _sweep_inactive(_ip_requests, cutoff)
            _sweep_inactive(_account_requests, cutoff)

        ip_bucket = _window(_ip_requests, ip_key, cutoff) if ip_key is not None else None
        if ip_bucket is not None and len(ip_bucket) >= MAIL_REQUESTS_PER_IP_PER_HOUR:
            return False, "ip"
        account_bucket = (
            _window(_account_requests, account, cutoff) if account is not None else None
        )
        if account_bucket is not None and len(account_bucket) >= MAIL_REQUESTS_PER_ACCOUNT_PER_HOUR:
            return False, "account"
        address_bucket = _window(_address_requests, window_key, cutoff)
        if len(address_bucket) >= MAIL_REQUESTS_PER_ADDRESS_PER_HOUR:
            return False, "address"
        if ip_bucket is not None:
            ip_bucket.append(now)
        if account_bucket is not None:
            account_bucket.append(now)
        address_bucket.append(now)

    return True, None


def reset_mail_rate_limit_state() -> None:
    """Wipe all recorded requests. Test-only helper."""
    global _sweep_counter
    _address_requests.clear()
    _ip_requests.clear()
    _account_requests.clear()
    _sweep_counter = 0
