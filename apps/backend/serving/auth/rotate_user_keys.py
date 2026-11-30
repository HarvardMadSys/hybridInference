"""Rotate every end user's API keys from the command line.

Usage::

    python -m serving.auth.rotate_user_keys                 # dry run: counts only
    python -m serving.auth.rotate_user_keys --apply         # asks for confirmation
    python -m serving.auth.rotate_user_keys --apply --yes   # no prompt

Run it where the backend runs, for example in the standard container::

    docker exec -it hybridinference-backend python -m serving.auth.rotate_user_keys

Each active key gets a new secret exactly as the console's Regenerate does: the
operational store's ``rotate_key`` swaps its hash, prefix and ciphertext under
the account's key lock, so the key keeps its name, limits, quota, spend and
history, and the old secret stops authenticating when the row commits. Other
backend processes cache an authenticated key for at most 30 seconds, so the old
secret is refused everywhere within that time.

The new secrets are never printed. Their owners read them in the console, which
decrypts ``api_key_encrypted`` (API keys → Reveal). Every rotation is written to
the admin audit log as ``regenerate_key``, attributed to the system.

By default only end users' keys are rotated: accounts that are service accounts
or hold the ``internal`` or ``admin`` role are skipped, because the deployment's
own monitors and workers authenticate with those keys and would stop until
their configuration is updated. ``--include-internal`` rotates them too.

It reads the ``DB_*`` settings from the environment and the stored settings
from the database, as the gateway does, for ``API_KEY_SECRET``: the secret the
keys are hashed and encrypted with, generated on first boot and kept in Admin →
Settings. It checks the secret before it changes anything.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections import Counter
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

#: The active keys and the account each belongs to. A key whose account row is
#: missing comes back with a NULL role and is reported, never rotated.
_CANDIDATES_SQL = (
    "SELECT k.account_id, k.key_prefix, u.role, u.is_service_account "
    "FROM api_keys k LEFT JOIN users u ON u.id = k.account_id "
    "WHERE k.status = 'active' ORDER BY k.id"
)

#: The audit action the console's Regenerate writes, so the history reads alike.
AUDIT_ACTION = "regenerate_key"


class RotateKeysError(Exception):
    """The rotation did not start; the message tells the operator why."""


@dataclass(frozen=True)
class Candidate:
    """One active key and what the command does with it."""

    account_id: str | None
    key_prefix: str
    role: str | None
    is_service_account: bool
    #: Why it is not rotated, or None when it is.
    skip_reason: str | None


@dataclass
class Outcome:
    """What an applied run did."""

    rotated: int = 0
    vanished: list[str] = field(default_factory=list)
    failed: list[tuple[str, str]] = field(default_factory=list)
    audit_failed: list[str] = field(default_factory=list)


def classify(rows: Sequence[Any], *, include_internal: bool, only: set[str]) -> list[Candidate]:
    """Decide, for each active key in *rows*, whether it is rotated."""
    from serving.config.settings import has_role

    candidates = []
    for row in rows:
        role = row["role"]
        service = bool(row["is_service_account"])
        reason: str | None = None
        if only and row["key_prefix"] not in only:
            reason = "not named by --only-prefix"
        elif row["account_id"] is None or role is None:
            reason = "no account"
        elif not include_internal and (service or has_role(role, "internal")):
            reason = "service account" if service else f"{role} account"
        candidates.append(Candidate(row["account_id"], row["key_prefix"], role, service, reason))
    return candidates


def describe_plan(candidates: Sequence[Candidate]) -> list[str]:
    """Return the lines that tell the operator what a run would do."""
    rotate = [c for c in candidates if c.skip_reason is None]
    by_role = Counter("service" if c.is_service_account else c.role for c in rotate)
    skipped = Counter(c.skip_reason for c in candidates if c.skip_reason is not None)
    accounts = len({c.account_id for c in rotate})
    lines = [f"Active keys: {len(candidates)}."]
    lines.append(f"To rotate: {len(rotate)} keys of {accounts} accounts.")
    for role, count in sorted(by_role.items()):
        lines.append(f"  {role}: {count}")
    if skipped:
        lines.append("Skipped:")
        for reason, count in sorted(skipped.items()):
            lines.append(f"  {reason}: {count}")
    return lines


def load_stored_settings() -> bool:
    """Load the gateway's stored settings, where ``API_KEY_SECRET`` lives.

    Returns:
        Whether they were loaded; without them only the environment is read.
    """
    from serving.config.manage import load_stored_configuration

    return load_stored_configuration()


def check_key_secret() -> None:
    """Fail before any change when ``API_KEY_SECRET`` cannot hash or encrypt.

    Raises:
        RotateKeysError: If the secret is missing.
    """
    from serving.servers.auth import decrypt_api_key, encrypt_api_key, hash_api_key

    try:
        hash_api_key("hyi-probe")
        round_trip = decrypt_api_key(encrypt_api_key("hyi-probe"))
    except ValueError as exc:
        raise RotateKeysError(f"{exc}. Nothing was changed.") from exc
    if round_trip != "hyi-probe":
        raise RotateKeysError("API_KEY_SECRET does not round-trip a key. Nothing was changed.")


async def rotate(
    store: Any,
    candidates: Sequence[Candidate],
    progress: Callable[[str], None] = lambda _line: None,
) -> Outcome:
    """Rotate every candidate that is not skipped, one key per transaction.

    A failure on one key is recorded and the run goes on, so an interrupted
    or partial run can be finished with ``--only-prefix`` for the keys listed.
    """
    from serving.audit import AuditActor, AuditTarget
    from serving.servers.auth import encrypt_api_key, generate_api_key, hash_api_key

    outcome = Outcome()
    todo = [c for c in candidates if c.skip_reason is None]
    for index, candidate in enumerate(todo, 1):
        api_key = generate_api_key()
        new_prefix = api_key[:12]
        try:
            rotated = await store.rotate_key(
                candidate.account_id,
                candidate.key_prefix,
                new_key_hash=hash_api_key(api_key),
                new_key_prefix=new_prefix,
                api_key_encrypted=encrypt_api_key(api_key),
            )
        except Exception as exc:
            outcome.failed.append((candidate.key_prefix, f"{type(exc).__name__}: {exc}"))
            continue
        if rotated is None:
            # Revoked, deleted or rotated by its owner since the listing.
            outcome.vanished.append(candidate.key_prefix)
            continue
        outcome.rotated += 1
        try:
            await store.log_admin_action(
                action=AUDIT_ACTION,
                details={
                    "actor": "operator",
                    "bulk_rotation": True,
                    "old_key_prefix": candidate.key_prefix,
                    "new_key_prefix": new_prefix,
                },
                actor=AuditActor.system(),
                target=AuditTarget.user(candidate.account_id),
            )
        except Exception:
            outcome.audit_failed.append(new_prefix)
        if index % 100 == 0:
            progress(f"... {index}/{len(todo)}")
    return outcome


def describe_outcome(outcome: Outcome) -> list[str]:
    """Return the lines that report an applied run."""
    lines = [f"Rotated {outcome.rotated} keys. Their owners see the new keys under Reveal."]
    if outcome.vanished:
        lines.append(
            f"{len(outcome.vanished)} keys were no longer active when reached "
            "(revoked or rotated meanwhile): " + ", ".join(outcome.vanished)
        )
    if outcome.failed:
        lines.append(f"{len(outcome.failed)} keys FAILED and still hold their old secret:")
        lines.extend(f"  {prefix}: {error}" for prefix, error in outcome.failed)
        lines.append(
            "Retry them with: " + " ".join(f"--only-prefix {p}" for p, _ in outcome.failed)
        )
    if outcome.audit_failed:
        lines.append(
            f"{len(outcome.audit_failed)} rotations have no audit entry (new prefixes): "
            + ", ".join(outcome.audit_failed)
        )
    return lines


async def _run(args: argparse.Namespace, confirm: Callable[[int], bool]) -> int:
    import asyncpg
    from pydantic import ValidationError

    from serving.config.settings import DatabaseSettings
    from serving.storage.postgres_operational import PostgresOperationalStore

    try:
        settings = DatabaseSettings()
    except ValidationError as exc:
        raise RotateKeysError(f"The database settings are invalid: {exc}") from exc
    where = f"{settings.db_user}@{settings.db_host}:{settings.db_port}/{settings.db_name}"
    try:
        pool = await asyncpg.create_pool(
            host=settings.db_host,
            port=settings.db_port,
            database=settings.db_name,
            user=settings.db_user,
            password=settings.db_password,
            min_size=1,
            max_size=2,
            command_timeout=30,
        )
    except (OSError, asyncpg.PostgresError) as exc:
        raise RotateKeysError(f"Could not connect to the database {where}: {exc}") from exc
    try:
        async with pool.acquire() as conn:
            rows = await conn.fetch(_CANDIDATES_SQL)
        candidates = classify(
            rows, include_internal=args.include_internal, only=set(args.only_prefix or ())
        )
        print(f"Database: {where}")
        for line in describe_plan(candidates):
            print(line)
        count = sum(1 for c in candidates if c.skip_reason is None)
        if not args.apply:
            print("Dry run: nothing was changed. Add --apply to rotate.")
            return 0
        if count == 0:
            print("Nothing to rotate.")
            return 0
        if not args.yes and not confirm(count):
            print("Cancelled. Nothing was changed.", file=sys.stderr)
            return 1
        outcome = await rotate(PostgresOperationalStore(pool), candidates, print)
    finally:
        await pool.close()
    for line in describe_outcome(outcome):
        print(line)
    return 1 if outcome.failed else 0


def _confirm_interactively(count: int) -> bool:
    try:
        answer = input(
            f"Every client using these {count} keys stops working. Type {count} to go on: "
        )
    except EOFError:
        return False
    return answer.strip() == str(count)


def main(argv: Sequence[str] | None = None, confirm: Callable[[int], bool] | None = None) -> int:
    """Rotate the keys the command line selects.

    Returns:
        The process exit status: 0 on success, 1 on failure or cancellation.
    """
    parser = argparse.ArgumentParser(
        prog="python -m serving.auth.rotate_user_keys",
        description="Give every end user's active API key a new secret. Dry run unless --apply.",
    )
    parser.add_argument("--apply", action="store_true", help="rotate; without it, only count")
    parser.add_argument("--yes", action="store_true", help="with --apply, skip the confirmation")
    parser.add_argument(
        "--include-internal",
        action="store_true",
        help="also rotate keys of service accounts and internal and admin accounts",
    )
    parser.add_argument(
        "--only-prefix",
        action="append",
        metavar="PREFIX",
        help="rotate only the key with this prefix (repeatable), e.g. to retry failures",
    )
    args = parser.parse_args(argv)
    try:
        load_stored_settings()
        check_key_secret()
        return asyncio.run(_run(args, confirm or _confirm_interactively))
    except RotateKeysError as exc:
        print(exc, file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print(
            "\nInterrupted. Keys already rotated stay rotated, and a plain re-run would "
            "rotate them again; check the audit log for regenerate_key with bulk_rotation "
            "and finish the rest with --only-prefix.",
            file=sys.stderr,
        )
        return 1


if __name__ == "__main__":
    sys.exit(main())
