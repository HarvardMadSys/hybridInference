"""The startup check: which schemas the gateway starts on, and what it says otherwise."""

from __future__ import annotations

import logging
import re

import pytest

from migrations.compat import (
    UPGRADE_COMMAND,
    SchemaNotReady,
    SchemaState,
    Verdict,
    judge,
    require_schema,
)

CHAIN = ("0001_baseline", "0002_add_note", "0003_stop_reading_tier")


@pytest.mark.parametrize(
    ("state", "verdict"),
    [
        (SchemaState(revision=None, floor=None), Verdict.NOT_MIGRATED),
        (SchemaState(revision="0003_stop_reading_tier", floor=None), Verdict.CURRENT),
        (SchemaState(revision="0001_baseline", floor=None), Verdict.BEHIND),
        # A rolled-back deploy: the database is newer and says this code still runs.
        (SchemaState(revision="0004_add_index", floor=None), Verdict.NEWER_COMPATIBLE),
        (
            SchemaState(revision="0005_drop_tier", floor="0003_stop_reading_tier"),
            Verdict.NEWER_COMPATIBLE,
        ),
        # Newer, and the floor names a revision this code does not have.
        (SchemaState(revision="0007_drop_note", floor="0006_stop_reading_note"), Verdict.TOO_NEW),
    ],
)
def test_judge(state, verdict):
    assert judge(state, CHAIN) is verdict


class _Catalog:
    """Answers :func:`migrations.compat.read_state`'s queries from fixed values."""

    def __init__(self, revision: str | None, floor: str | None) -> None:
        self.revision, self.floor = revision, floor

    async def fetchval(self, sql: str, *args: object) -> object:
        if "to_regclass" in sql:
            return None if self.revision is None else args[0]
        return self.floor

    async def fetch(self, sql: str) -> list[dict[str, str]]:
        return [] if self.revision is None else [{"version_num": self.revision}]


async def test_require_schema_starts_on_the_current_revision():
    state = await require_schema(_Catalog("0003_stop_reading_tier", None), chain=CHAIN)
    assert state.revision == "0003_stop_reading_tier"


async def test_require_schema_warns_on_a_newer_compatible_schema(caplog):
    with caplog.at_level(logging.WARNING, logger="migrations.compat"):
        await require_schema(_Catalog("0004_add_index", None), chain=CHAIN)
    assert "newer than this code" in caplog.text


@pytest.mark.parametrize(
    ("revision", "floor", "names"),
    [
        (None, None, UPGRADE_COMMAND),
        ("0002_add_note", None, UPGRADE_COMMAND),
        ("0007_drop_note", "0006_stop_reading_note", "0006_stop_reading_note"),
    ],
)
async def test_require_schema_refuses(revision, floor, names):
    with pytest.raises(SchemaNotReady, match=re.escape(names)):
        await require_schema(_Catalog(revision, floor), chain=CHAIN)
