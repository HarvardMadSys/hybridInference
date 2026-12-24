"""Durable phone OTP state, serialized across gateway processes by PostgreSQL."""

from __future__ import annotations

import hmac
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from datetime import datetime

    from serving.storage.base import SignupConsent

#: What a code may be spent on is ``PhoneCodeRequest.purpose``. Every purpose
#: but ``signup`` and ``login`` belongs to a signed-in account, which must still
#: be active when the code is sent and when it is spent. ``OWNER_PURPOSES``
#: confirm the account's owner for a sensitive change, so their codes go only to
#: its own verified number.
OWNER_PURPOSES = ("delete_account", "bind_email", "set_password")
_ACCOUNT_PURPOSES = ("bind", *OWNER_PURPOSES)

#: What a number's sends are counted by. Signing in, registering a number (for
#: a new account or an existing one) and the owner's confirmations each have
#: the cooldown and the allowances to themselves, so asking for one kind of
#: code never uses up another.
_SEND_GROUPS = (("login",), ("signup", "bind"), OWNER_PURPOSES)

#: What :meth:`PostgresPhoneAuthMixin.unbind_user_phone` did.
PHONE_UNBOUND = "unbound"
PHONE_NOT_FOUND = "not_found"
PHONE_LAST_SIGN_IN = "last_sign_in"

#: The ``phone_auth_attempts.ip`` of a request whose client address could not be
#: resolved. Sends from such clients are counted together under it, against a
#: budget of their own; verifications are recorded under it and not counted per
#: address at all. Never a parseable address, so no resolved client shares it --
#: nor ``"unknown"``, which an earlier release counted as one client's address.
UNRESOLVED_IP = "unresolved"

#: The ``phone_auth_attempts.phone`` of a verification that was not a guess at
#: a code: the number had none to guess, or its window was full. Such an
#: attempt counts for the client's address, never against the number. It names
#: neither number nor account, so erasing an account cannot find it and leaves it.
NO_LIVE_CODE = ""


async def _lock(conn: Any, phone: str, ip: str | None, kind: str) -> None:
    # Global ordering prevents deadlocks when requests share one quota key.
    keys = [f"phone-auth:{kind}:phone:{phone}"]
    if ip is not None:
        keys.append(f"phone-auth:{kind}:ip:{ip}")
    for key in sorted(keys):
        await conn.execute("SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", key)


class PostgresPhoneAuthMixin:
    """Persist phone credentials, quotas, and one-time verification challenges."""

    _pool: Any

    async def get_user_by_phone(self, phone: str) -> dict | None:
        """Fetch an account by its canonical phone number."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow("SELECT id FROM users WHERE phone = $1", phone)
        return await self.get_user_by_id(row["id"]) if row else None

    async def create_phone_user(
        self,
        *,
        user_id: str,
        phone: str,
        user_name: str,
        status: str,
        signup_reason: str | None,
        signup_consent: SignupConsent | None = None,
    ) -> bool:
        """Create a verified phone-only identity, refusing duplicate identifiers.

        *signup_consent* is what the account confirmed at sign-up, as for
        :meth:`~serving.storage.base.OperationalStore.create_user`.
        """
        from serving.storage.project_backfill import ensure_default_project

        async with self._pool.acquire() as conn, conn.transaction():
            row = await conn.fetchrow(
                "INSERT INTO users (id, email, password_hash, phone, phone_verified, "
                "user_name, status, signup_reason, signup_consent, research_consent_at) "
                "VALUES ($1, NULL, NULL, $2, TRUE, $3, $4, $5, $6::text, "
                "CASE WHEN $6::text = 'research' THEN NOW() END) "
                "ON CONFLICT DO NOTHING RETURNING id",
                user_id,
                phone,
                user_name,
                status,
                signup_reason,
                signup_consent,
            )
            if row is not None:
                await ensure_default_project(conn, user_id=user_id)
        return row is not None

    async def bind_user_phone(self, user_id: str, phone: str) -> bool:
        """Bind a verified phone atomically without replacing or merging identities."""
        import asyncpg

        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "UPDATE users SET phone = $2, phone_verified = TRUE "
                    "WHERE id = $1 AND status = 'active' AND (phone IS NULL OR phone = $2) "
                    "RETURNING id",
                    user_id,
                    phone,
                )
            return row is not None
        except asyncpg.UniqueViolationError:
            return False

    async def unbind_user_phone(self, user_id: str, phone: str, *, keep_last_sign_in: bool) -> str:
        """Remove *phone* from an account.

        Returns :data:`PHONE_UNBOUND`, :data:`PHONE_NOT_FOUND` when the account
        no longer holds *phone*, or -- with *keep_last_sign_in* --
        :data:`PHONE_LAST_SIGN_IN` when the number is the account's only way
        in: no single sign-on identity, and no password with an email or login
        name to sign in with it (a password alone signs nobody in). Decided
        under a lock on the account, as an identity's removal is, so removing
        the number and the last identity at once cannot each count the other
        as the way in that remains.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            user = await conn.fetchrow(
                "SELECT password_hash, email, login_name, phone FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if user is None or user["phone"] != phone:
                return PHONE_NOT_FOUND
            if keep_last_sign_in:
                by_password = bool(user["password_hash"] and (user["email"] or user["login_name"]))
                identities = await conn.fetchval(
                    "SELECT COUNT(*) FROM user_identities WHERE user_id = $1", user_id
                )
                if not (by_password or identities):
                    return PHONE_LAST_SIGN_IN
            await conn.execute(
                "UPDATE users SET phone = NULL, phone_verified = FALSE WHERE id = $1", user_id
            )
        return PHONE_UNBOUND

    async def bind_user_email(self, user_id: str, email: str) -> bool:
        """Bind or update a verified email atomically without merging identities."""
        import asyncpg

        normalized = email.strip().lower()
        try:
            async with self._pool.acquire() as conn:
                row = await conn.fetchrow(
                    "UPDATE users SET email = $2, email_verified = TRUE "
                    "WHERE id = $1 AND status = 'active' "
                    "RETURNING id",
                    user_id,
                    normalized,
                )
            return row is not None
        except asyncpg.UniqueViolationError:
            return False

    async def reserve_phone_code(
        self,
        *,
        phone: str,
        purpose: str,
        user_id: str | None,
        challenge_id: str,
        code_hash: str,
        ip: str,
        limits: dict[str, int],
    ) -> int:
        """Reserve a send and inactive challenge; return zero or retry delay.

        The cooldown and the number's allowances count its sends for any
        purpose in *purpose*'s group (:data:`_SEND_GROUPS`); the address's
        allowances count every send.
        """
        async with self._pool.acquire() as conn, conn.transaction():
            if user_id:
                owner = await conn.fetchrow(
                    "SELECT status FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if (
                    not owner
                    or owner["status"] == "deleted"
                    or (purpose in _ACCOUNT_PURPOSES and owner["status"] != "active")
                ):
                    return 86400
            await _lock(conn, phone, ip, "send")
            stats = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE same_group AND created_at > NOW() - INTERVAL '1 hour') AS phone_hour,
                    COUNT(*) FILTER (WHERE same_group) AS phone_day,
                    COUNT(*) FILTER (WHERE ip = $2 AND created_at > NOW() - INTERVAL '1 hour') AS ip_hour,
                    COUNT(*) FILTER (WHERE ip = $2) AS ip_day,
                    EXTRACT(EPOCH FROM NOW() - MAX(created_at) FILTER (WHERE same_group)) AS since_last
                FROM (
                    -- An earlier release records no purpose: its sends count for every group.
                    SELECT ip, created_at,
                        phone = $1 AND (purpose IS NULL OR purpose = ANY($3::text[])) AS same_group
                    FROM phone_auth_attempts
                    WHERE kind = 'send' AND created_at > NOW() - INTERVAL '1 day'
                        AND (phone = $1 OR ip = $2)
                ) AS sends
                """,
                phone,
                ip,
                next(group for group in _SEND_GROUPS if purpose in group),
            )
            if stats["since_last"] is not None and stats["since_last"] < limits["cooldown"]:
                return max(1, int(limits["cooldown"] - stats["since_last"]) + 1)
            for key, retry in (
                ("phone_hour", 3600),
                ("phone_day", 86400),
                ("ip_hour", 3600),
                ("ip_day", 86400),
            ):
                if stats[key] >= limits[key]:
                    return retry
            await conn.execute(
                "DELETE FROM phone_auth_attempts WHERE created_at < NOW() - INTERVAL '2 days'"
            )
            await conn.execute(
                "DELETE FROM phone_auth_codes WHERE expires_at < NOW() - INTERVAL '1 day'"
            )
            await conn.execute(
                "INSERT INTO phone_auth_attempts(phone, ip, kind, purpose) "
                "VALUES ($1, $2, 'send', $3)",
                phone,
                ip,
                purpose,
            )
            await conn.execute(
                """
                INSERT INTO phone_auth_codes(phone, purpose, user_id, challenge_id, code_hash, expires_at)
                VALUES ($1, $2, $3, $4, $5, NOW() + $6 * INTERVAL '1 second')
                ON CONFLICT (phone, purpose, user_id) DO UPDATE SET
                    challenge_id = EXCLUDED.challenge_id, code_hash = EXCLUDED.code_hash,
                    expires_at = EXCLUDED.expires_at, attempts = 0, active = FALSE, consumed_at = NULL
                """,
                phone,
                purpose,
                user_id or "",
                challenge_id,
                code_hash,
                limits["expire"],
            )
        return 0

    async def activate_phone_code(self, challenge_id: str) -> bool:
        """Activate only the challenge acknowledged by the SMS provider."""
        async with self._pool.acquire() as conn:
            row = await conn.fetchrow(
                "UPDATE phone_auth_codes SET active = TRUE WHERE challenge_id = $1 "
                "AND expires_at > NOW() AND consumed_at IS NULL RETURNING phone",
                challenge_id,
            )
        return row is not None

    async def invalidate_phone_code(self, challenge_id: str) -> None:
        """Remove a failed delivery without removing another concurrent challenge."""
        async with self._pool.acquire() as conn:
            await conn.execute("DELETE FROM phone_auth_codes WHERE challenge_id = $1", challenge_id)

    async def consume_phone_code(
        self,
        *,
        phone: str,
        purpose: str,
        user_id: str | None,
        code_hash: str,
        ip: str | None,
        max_attempts: int,
        phone_limit: int,
        ip_limit: int,
    ) -> str:
        """Commit verification attempts even on failure; consume once under a row lock.

        *ip* is the client's address bucket, or None when it could not be
        resolved: the attempt is then limited by the number's window and the
        code's attempts alone, and recorded under :data:`UNRESOLVED_IP`.

        The number's window (*phone_limit* per 15 minutes) counts guesses at a
        code sent to it and still good. Any other attempt could not succeed,
        so it takes nothing from the number: its owner's next code still
        works. Past the window a code is not compared, and the answer is
        ``"invalid"``, as for a number without a code. Saying
        ``"rate_limited"`` there would tell which numbers codes are sent to,
        that is, which have an account; only the address's limit says it, and
        that counts every attempt alike.
        """
        ip_key = ip if ip is not None else UNRESOLVED_IP
        async with self._pool.acquire() as conn, conn.transaction():
            if user_id:
                owner = await conn.fetchrow(
                    "SELECT status FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if (
                    not owner
                    or owner["status"] == "deleted"
                    or (purpose in _ACCOUNT_PURPOSES and owner["status"] != "active")
                ):
                    return "invalid"
            await _lock(conn, phone, ip, "verify")
            stats = await conn.fetchrow(
                """
                SELECT
                    COUNT(*) FILTER (WHERE phone = $1 AND created_at > NOW() - INTERVAL '15 minutes') AS phone_count,
                    COUNT(*) FILTER (WHERE ip = $2) AS ip_count
                FROM phone_auth_attempts WHERE kind = 'verify' AND created_at > NOW() - INTERVAL '1 hour'
                    AND (phone = $1 OR ip = $2)
                """,
                # None matches no row: an unresolved request is not counted
                # per address, so nothing is scanned to count it.
                phone,
                ip,
            )
            if ip is not None and stats["ip_count"] >= ip_limit:
                return "rate_limited"
            row = await conn.fetchrow(
                "SELECT *, expires_at > NOW() AS unexpired FROM phone_auth_codes "
                "WHERE phone = $1 AND purpose = $2 AND user_id = $3 FOR UPDATE",
                phone,
                purpose,
                user_id or "",
            )
            guess = (
                row
                and row["active"]
                and row["unexpired"]
                and not row["consumed_at"]
                and row["attempts"] < max_attempts
                and stats["phone_count"] < phone_limit
            )
            await conn.execute(
                "INSERT INTO phone_auth_attempts(phone, ip, kind) VALUES ($1, $2, 'verify')",
                phone if guess else NO_LIVE_CODE,
                ip_key,
            )
            if not guess:
                return "invalid"
            valid = hmac.compare_digest(row["code_hash"], code_hash)
            await conn.execute(
                "UPDATE phone_auth_codes SET attempts = attempts + 1, "
                "consumed_at = CASE WHEN $4 THEN NOW() ELSE consumed_at END "
                "WHERE phone = $1 AND purpose = $2 AND user_id = $3",
                phone,
                purpose,
                user_id or "",
                valid,
            )
            return "ok" if valid else "invalid"

    async def create_phone_session(
        self,
        *,
        session_id: str,
        user_id: str,
        phone: str,
        refresh_token_hash: str,
        jti: str,
        sid: str,
        expires_at: datetime,
        ip: str,
        user_agent: str | None,
    ) -> bool:
        """Issue a session, timestamp, and success event under an active-owner lock."""
        async with self._pool.acquire() as conn, conn.transaction():
            owner = await conn.fetchrow(
                "SELECT status, email, phone, phone_verified FROM users WHERE id = $1 FOR UPDATE",
                user_id,
            )
            if (
                not owner
                or owner["status"] != "active"
                or owner["phone"] != phone
                or not owner["phone_verified"]
            ):
                return False
            await conn.execute(
                "INSERT INTO auth_sessions "
                "(id, user_id, refresh_token_hash, jti, sid, expires_at, revoked) "
                "VALUES ($1, $2, $3, $4, $5, $6, FALSE)",
                session_id,
                user_id,
                refresh_token_hash,
                jti,
                sid,
                expires_at,
            )
            await conn.execute("UPDATE users SET last_login_at = NOW() WHERE id = $1", user_id)
            await conn.execute(
                "INSERT INTO login_events(user_id, email, phone, outcome, failure_reason, ip, user_agent) "
                "VALUES ($1, $2, $3, 'success', NULL, $4, $5)",
                user_id,
                owner["email"],
                phone,
                ip,
                user_agent,
            )
        return True

    async def record_phone_login_event(
        self,
        *,
        phone: str,
        email: str | None,
        outcome: str,
        failure_reason: str | None,
        user_id: str | None,
        ip: str,
        user_agent: str | None,
    ) -> None:
        """Record phone login outcomes without fabricating an email."""
        async with self._pool.acquire() as conn, conn.transaction():
            if user_id:
                owner = await conn.fetchrow(
                    "SELECT status FROM users WHERE id = $1 FOR UPDATE", user_id
                )
                if not owner or owner["status"] == "deleted":
                    return
            await conn.execute(
                "INSERT INTO login_events(user_id, email, phone, outcome, failure_reason, ip, user_agent) "
                "VALUES ($1, $2, $3, $4, $5, $6, $7)",
                user_id,
                email,
                phone,
                outcome,
                failure_reason,
                ip,
                user_agent,
            )
