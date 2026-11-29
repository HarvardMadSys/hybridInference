"""A component for the live configuration applier, projecting key ``A`` (``bad`` is
invalid, ``boom`` fails to prepare), and a snapshot of configuration rows for it.

They lived in ``tests/unit/serving/config/test_live.py``, which other test modules
imported. Imported from a test module, the helpers loaded a second copy of it; from here
there is one.
"""

from __future__ import annotations

import asyncio
from typing import Any

from serving.config import live, revisions
from serving.config.app_config_store import ConfigRow

KEYS = ("A", "B")


def snapshot(
    revision: int,
    *,
    a: str | None = "1",
    z: str | None = None,
    active: bool = True,
    epoch: str = "epoch-one",
    schema_version: int = 1,
    keys: tuple[str, ...] = KEYS,
    contract: bool = True,
) -> revisions.SourceSnapshot:
    rows: dict[str, ConfigRow] = {}
    if a is not None:
        rows["A"] = ConfigRow("A", a)
    if z is not None:
        rows["Z"] = ConfigRow("Z", z)
    groups = {}
    if contract:
        groups["test.group"] = revisions.GroupContract(
            "test.group", schema_version, keys, active=active
        )
    return revisions.SourceSnapshot(
        source="app_config",
        version=revisions.SourceVersion(epoch, revision),
        contracts=revisions.Contracts(groups),
        rows=rows,
    )


class Component:
    """Projects key A; ``bad`` is invalid, ``boom`` fails to prepare."""

    def __init__(self) -> None:
        self.prepared: list[str] = []
        self.discarded: list[str] = []
        self.retired: list[str] = []
        self.gate: asyncio.Event | None = None
        self.started = asyncio.Event()
        self.retire_failures = 0
        self.prepare_hang = False

    def baseline(self) -> tuple[str, str]:
        return "boot", "view:boot"

    def project(self, snap: revisions.SourceSnapshot) -> str:
        row = snap.rows.get("A")
        value = row.value if row is not None else "boot"
        if value == "bad":
            raise live.InvalidConfig("value_invalid", ("A",))
        return value

    def same(self, desired: str, active: str) -> bool:
        return desired == active

    async def prepare(self, desired: str, active: str) -> str:
        self.prepared.append(desired)
        self.started.set()
        if self.prepare_hang:
            await asyncio.Event().wait()
        if self.gate is not None:
            await self.gate.wait()
        if desired == "boom":
            raise RuntimeError("secret-looking failure https://hooks.example/abc")
        return f"view:{desired}"

    async def discard(self, prepared: str) -> None:
        self.discarded.append(prepared)

    async def retire(self, previous: str) -> None:
        if self.retire_failures:
            self.retire_failures -= 1
            raise RuntimeError("still in use")
        self.retired.append(previous)

    def mirror(self, desired: str) -> dict[str, str]:
        return {"A": desired, "B": ""}

    def describe(self, view: str) -> dict[str, Any]:
        return {"view": view}

    def paused(self, view: str) -> bool:
        return view == "view:off"
