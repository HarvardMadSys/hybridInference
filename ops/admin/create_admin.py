#!/usr/bin/env python3
"""Create or promote a user to admin tier in the hybridInference database.

Usage:
    python ops/admin/create_admin.py --email admin@example.com
    python ops/admin/create_admin.py --email admin@example.com --username admin

Promoting an account that exists shows what the account is and asks you to type
its address to confirm (``--yes`` skips the question). A promoted account keeps
the password its owner chose, so an account whose address was never verified,
or that is not active (waiting for approval, suspended), is refused unless
``--promote-unverified`` is given: whoever registered the address first would
otherwise sign in as an administrator.

Run it from the project root in the project's environment (`make setup-dev`
installs `serving` editable, which is what makes it importable).
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from typing import TYPE_CHECKING, Any

import asyncpg
from dotenv import load_dotenv

from serving.utils.jwt import generate_ulid
from serving.utils.password import MAX_NEW_PASSWORD_LENGTH, hash_password

if TYPE_CHECKING:
    from collections.abc import Mapping


#: What a promotion reads about the account, and shows before it asks.
_ACCOUNT_SQL = """
SELECT u.id, u.email, u.role, u.status, u.email_verified, u.created_at,
       u.password_hash IS NOT NULL AS has_password,
       u.phone IS NOT NULL AS has_phone,
       (SELECT COUNT(*) FROM user_identities i WHERE i.user_id = u.id) AS identities,
       (SELECT COUNT(*) FROM api_keys k
         WHERE k.user_id = u.id AND k.status <> 'revoked') AS live_keys
FROM users u
WHERE u.email = $1
"""

#: The promotion, only if the account is still as it was shown.
_PROMOTE_SQL = (
    "UPDATE users SET role = 'admin', status = 'active', email_verified = TRUE "
    "WHERE id = $1 AND role <> 'admin' AND status = $2 AND email_verified = $3"
)


def promotion_problem(account: Mapping[str, Any]) -> str | None:
    """Return why *account* is not promoted without ``--promote-unverified``, or None.

    Its owner chose its password when signing up, and a promoted account keeps
    it. Only a verified address shows that the owner holds the mailbox, and an
    account waiting for approval or suspended was never let in.
    """
    if not account["email_verified"]:
        return "its email address was never verified"
    if account["status"] != "active":
        return f"its status is {account['status']}"
    return None


def describe(account: Mapping[str, Any]) -> str:
    """Return what an operator needs to see to recognise *account* as their own."""
    identities = int(account["identities"] or 0)
    ways = [
        name
        for name, present in (
            ("a password", account["has_password"]),
            ("a mobile number", account["has_phone"]),
            (f"{identities} single sign-on identit{'y' if identities == 1 else 'ies'}", identities),
        )
        if present
    ]
    created = account["created_at"]
    return "\n".join(
        (
            f"  id:             {account['id']}",
            f"  created:        {created.isoformat(timespec='minutes') if created else 'unknown'}",
            f"  status:         {account['status']}",
            f"  email verified: {'yes' if account['email_verified'] else 'no'}",
            f"  signs in with:  {', '.join(ways) or 'nothing'}",
            f"  live API keys:  {account['live_keys']}",
        )
    )


def _confirmed(email: str) -> bool:
    """Ask the operator to type *email*; False when they do not, or cannot be asked."""
    try:
        answer = input(f"Type {email} to promote this account to admin: ")
    except EOFError:
        return False
    return answer.strip().lower() == email.strip().lower()


async def _promote(
    conn: Any, account: Mapping[str, Any], *, promote_unverified: bool, assume_yes: bool
) -> None:
    print(f"An account with this address exists:\n{describe(account)}")
    problem = promotion_problem(account)
    if problem and not promote_unverified:
        print(
            f"Error: not promoted, because {problem}. Its owner chose its password when "
            "signing up, and a promoted account keeps it, so whoever registered this address "
            "first would sign in as an administrator. Sign in to the account and verify its "
            "address, or remove it in Admin -> Users and run this again to create a new one. "
            "Pass --promote-unverified only for an account you know is yours.",
            file=sys.stderr,
        )
        sys.exit(1)
    if not assume_yes and not _confirmed(account["email"]):
        print("Not promoted.", file=sys.stderr)
        sys.exit(1)
    result = await conn.execute(
        _PROMOTE_SQL, account["id"], account["status"], account["email_verified"]
    )
    if result != "UPDATE 1":
        print("Error: the account changed meanwhile; run this again.", file=sys.stderr)
        sys.exit(1)
    print(f"Promoted existing user to admin: {account['email']} (id={account['id']})")


async def _run(
    email: str,
    username: str,
    password: str | None,
    db_config: dict,
    *,
    promote_unverified: bool = False,
    assume_yes: bool = False,
) -> None:
    # Sign-in looks accounts up by their lowercase address.
    email = email.strip().lower()
    pool = await asyncpg.create_pool(**db_config, min_size=1, max_size=2, command_timeout=30)
    try:
        async with pool.acquire() as conn:
            existing = await conn.fetchrow(_ACCOUNT_SQL, email)

            if existing:
                if existing["role"] == "admin":
                    print(
                        f"User already exists with admin role: {existing['email']} "
                        f"(id={existing['id']})"
                    )
                    return
                if password:
                    print("Note: --password is not used: a promoted account keeps its password.")
                await _promote(
                    conn, existing, promote_unverified=promote_unverified, assume_yes=assume_yes
                )
                return

            if not password:
                password = getpass.getpass(f"Password for new admin <{email}>: ")
                if not password:
                    print("Error: password cannot be empty", file=sys.stderr)
                    sys.exit(1)
                if getpass.getpass("Confirm password: ") != password:
                    print("Error: passwords do not match", file=sys.stderr)
                    sys.exit(1)

            if len(password) > MAX_NEW_PASSWORD_LENGTH:
                print(
                    f"Error: password must be at most {MAX_NEW_PASSWORD_LENGTH} characters long",
                    file=sys.stderr,
                )
                sys.exit(1)

            user_id = generate_ulid()
            password_hash = hash_password(password)
            # Shown no terms, like the first-run setup administrator: a
            # deployment that asks for research consent asks at sign-in.
            await conn.execute(
                """
                INSERT INTO users (id, email, password_hash, user_name, role, status,
                                   email_verified, signup_consent)
                VALUES ($1, $2, $3, $4, 'admin', 'active', TRUE, 'none')
                """,
                user_id,
                email,
                password_hash,
                username,
            )
            print(f"Created admin user '{username}' <{email}> (id={user_id})")
    finally:
        await pool.close()


def main() -> None:
    """Parse CLI arguments and create or promote a user to admin."""
    parser = argparse.ArgumentParser(description="Create or promote a user to admin tier")
    parser.add_argument("--email", required=True, help="Email address (used as unique lookup key)")
    parser.add_argument(
        "--username",
        default=None,
        help="Username for new accounts (defaults to --email; ignored when promoting)",
    )
    parser.add_argument(
        "--password",
        default=None,
        help="Password for new accounts (prompted securely if omitted; ignored when promoting)",
    )
    parser.add_argument(
        "--promote-unverified",
        action="store_true",
        help="Also promote an account whose address is unverified or that is not active. "
        "It keeps the password whoever registered it chose: use only for your own account",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="Promote an existing account without asking to confirm it",
    )
    args = parser.parse_args()
    username = args.username or args.email

    load_dotenv()

    db_user = os.getenv("DB_USER")
    db_password_env = os.getenv("DB_PASSWORD")
    db_name = os.getenv("DB_NAME")

    if not db_user or not db_password_env or not db_name:
        print("Error: DB_USER, DB_PASSWORD, and DB_NAME must be set in .env", file=sys.stderr)
        sys.exit(1)

    db_config = {
        "host": os.getenv("DB_HOST", "localhost"),
        "port": int(os.getenv("DB_PORT", "5432")),
        "database": db_name,
        "user": db_user,
        "password": db_password_env,
    }

    asyncio.run(
        _run(
            args.email,
            username,
            args.password,
            db_config,
            promote_unverified=args.promote_unverified,
            assume_yes=args.yes,
        )
    )


if __name__ == "__main__":
    main()
