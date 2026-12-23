"""Nimbus desired state belongs to the gateway. The optional manager owns the processes."""

from __future__ import annotations

import json
from typing import Any

import aiohttp
from llm_nimbus.manager.client import ManagerClient
from llm_nimbus.manager.contract import validate_document

from serving.config.app_config import config_value
from serving.utils.logging import get_logger

SETTING_KEY = "nimbus_managed_instances"
logger = get_logger(__name__)


def decode_document(value: str | None) -> dict[str, Any]:
    """A missing row is the initial state. Never turn an unreadable row into a stop."""
    if value is None:
        return {"epoch": "0", "revision": 0, "instances": {}}
    return validate_document(json.loads(value))


async def load_document(op_store: Any) -> dict[str, Any]:
    """Read the latest committed state, or the caller's transaction-bound view."""
    row = await op_store.get_setting(SETTING_KEY)
    return decode_document(row["value"] if row is not None else None)


async def manager_state(
    document: dict[str, Any] | None = None,
    *,
    force_id: str | None = None,
    force_pid: int | None = None,
) -> dict[str, Any] | None:
    """Read the manager or reconcile a committed snapshot. Never persist the HF token."""
    client = ManagerClient()
    try:
        if not client.socket.is_socket():
            return None
        if document is None:
            return await client.state()
        return await client.reconcile(
            document,
            force_id=force_id,
            force_pid=force_pid,
            token=config_value("HF_TOKEN"),
        )
    except (OSError, aiohttp.ClientError, ValueError):
        # Neither the request headers nor an exception containing them belongs in logs.
        pass
    return None


async def reconcile_manager(op_store: Any) -> None:
    """Retry missed updates after manager or worker restarts. No DB reads on unmanaged sites."""
    try:
        if op_store is not None and ManagerClient().socket.is_socket():
            await manager_state(await load_document(op_store))
    except Exception as exc:
        logger.warning("Cannot refresh managed Nimbus instances (%s)", type(exc).__name__)
