"""``user_prompt_sample.py`` prints what a client sent in an escaped form."""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest

from ops.db.analysis import user_prompt_sample

EMAIL = "user@example.org"


def _row(**overrides: Any) -> dict[str, Any]:
    return {
        "timestamp": datetime(2026, 12, 1, 9, 30, tzinfo=UTC),
        "request_id": "req-1",
        "model_id": "glm-5.1",
        "provider": "zai",
        "status_code": 200,
        "metadata": {"user_agent": "curl/8.5.0"},
        "request_payload": None,
        "prompt": [{"role": "user", "content": "hi"}],
    } | overrides


class _Pool:
    """A pool whose connection answers the report's two queries."""

    def __init__(self, row: dict[str, Any]) -> None:
        self._row = row

    @asynccontextmanager
    async def acquire(self):
        yield self

    async def fetchrow(self, _sql: str, *_args: Any) -> dict[str, Any]:
        return {"id": "u-1"}

    async def fetch(self, _sql: str, *_args: Any) -> list[dict[str, Any]]:
        return [self._row]

    async def close(self) -> None:
        pass


async def _report(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], row: dict[str, Any]
) -> str:
    async def create_pool(*_args: Any, **_kwargs: Any) -> _Pool:
        return _Pool(row)

    monkeypatch.setattr(user_prompt_sample, "_dsn", lambda: "postgresql://unused")
    monkeypatch.setattr(user_prompt_sample.asyncpg, "create_pool", create_pool)
    assert await user_prompt_sample.main(EMAIL, None, 15, 1200, False) == 0
    return capsys.readouterr().out


@pytest.mark.asyncio
@pytest.mark.parametrize("char", ["\x1b", "\x9b", "\r", "\u202e"])
async def test_the_model_and_user_agent_are_printed_escaped(monkeypatch, capsys, char):
    model, agent = f"glm{char}5", f"curl{char}8"
    row = _row(model_id=model, metadata={"user_agent": agent})

    out = await _report(monkeypatch, capsys, row)

    assert char not in out
    assert f"{model!r} (zai)" in out
    assert f"ua={agent!r}" in out


@pytest.mark.asyncio
async def test_a_request_without_a_user_agent_is_reported(monkeypatch, capsys):
    out = await _report(monkeypatch, capsys, _row(metadata=None))

    assert "2026-12-01T09:30:00+00:00  'glm-5.1' (zai)  http=200  ua=None\n" in out
