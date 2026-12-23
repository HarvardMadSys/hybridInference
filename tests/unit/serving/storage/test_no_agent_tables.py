"""The gateway creates no cloud-agent tables (task H4 acceptance).

Eleven tables belonged to the agent job store, which left with the cloud agent.
What stays is named in ``RETAINED_TABLES``: ``agent_grants``, because this
gateway mints and verifies the capability a sandbox calls models with,
``identity_auth_codes``, because it issues the codes a detached service
exchanges for an identity, and the two agent-invitation tables, which revision
0016 created for invitations that were withdrawn and revision 0042 drops.
Execution state — jobs, attempts, threads, hosts — stays in the
cloud agent's database.

Checked by reading the DDL rather than by booting against a database, so it
runs in the default tier. The `dbtest` tier does not run in CI — a fact this
migration learned the hard way, when a lifecycle test turned out to have been
broken for six days without anything noticing — so an acceptance criterion
parked there is an acceptance criterion nobody checks.

**A returning table is the symptom this exists for.** Nothing else would
notice: a `CREATE TABLE IF NOT EXISTS` pasted back in from an old branch
succeeds silently, and the gateway would quietly own agent state again, one
table at a time, with the cloud agent's own copy diverging beside it.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
BACKEND = REPO_ROOT / "apps" / "backend"


#: What this gateway still owns, and why. All are contract, not execution.
RETAINED_TABLES = {
    "agent_grants": "this gateway mints and verifies inference grants (C5)",
    "identity_auth_codes": "this gateway issues identity authorization codes (C2)",
    "agent_invite_tokens": "created by 0016 for the withdrawn invitations, dropped by 0042",
    "agent_provisioned_accounts": "created by 0016 for the withdrawn invitations, dropped by 0042",
}

_CREATE = re.compile(r"CREATE\s+TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([A-Za-z_][A-Za-z0-9_]*)", re.I)


def _created_tables() -> set[str]:
    """Every table name this backend's source asks a database to create."""
    names: set[str] = set()
    for path in BACKEND.rglob("*.py"):
        if "__pycache__" in str(path):
            continue
        names.update(match.lower() for match in _CREATE.findall(path.read_text(encoding="utf-8")))
    return names


@pytest.mark.parametrize(("table", "why"), sorted(RETAINED_TABLES.items()))
def test_a_retained_table_is_still_created_here(table: str, why: str) -> None:
    """The other direction, and the more useful one.

    A sweep that removed agent tables enthusiastically would take these too,
    and the symptom is not a missing table — it is sign-in failing, or every
    grant mint answering 500, some deploys later.
    """
    assert table in _created_tables(), f"{table} must still be created here: {why}"


def test_no_agent_table_is_created_that_this_file_does_not_name() -> None:
    """Catches an agent table, departed or *new*, that nobody named above.

    The failure mode this migration exists to prevent is the gateway growing
    agent state back. A name nobody chose to allow should fail here and be an
    explicit decision, not an omission.
    """
    unexpected = sorted(
        name
        for name in _created_tables()
        if name.startswith("agent_") and name not in RETAINED_TABLES
    )
    assert not unexpected, (
        f"this gateway creates agent tables that H4 did not sanction: {unexpected}. "
        "Agent state lives in the cloud agent's database."
    )
