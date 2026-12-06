"""Lab machines that lend their GPUs to batch work, and the switches that let them.

A lab route is a catalog route whose ``route_metadata`` names a lab machine
(``routing.endpoints.lab_machine_for_adapter``): a machine shared with people
who need its GPUs back on demand, so its engines are preemptible and it serves
batch work only, never interactive traffic. Whether it serves batch work at all
is up to two switches an administrator sets: one for every lab machine and one
per machine. Both default to off, and anything unknown reads as off: a missing
document, a failed load, an invalid entry, or a machine routes name that the
document does not.

The switches are one ``site_settings`` row (:data:`LAB_MACHINES_SETTING_KEY`)
holding JSON::

    {"enabled": false,
     "machines": {"gpu-a": {"enabled": true, "label": "GPU box A",
                            "status_url": "http://host.docker.internal:8016/admin/status"}}}

Batch routing reads them synchronously (``serving.config.batch_routes``), so
:class:`LabMachineResolver` keeps an in-process snapshot: loaded at boot,
replaced after each admin write, and reloaded every few seconds so a write made
by another process converges.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from threading import RLock
from typing import Any
from urllib.parse import urlsplit

from serving.utils.logging import get_logger

logger = get_logger(__name__)

#: The ``site_settings`` key of the lab machine switches.
LAB_MACHINES_SETTING_KEY = "batch_lab_machines"
#: Its ``value_type``.
LAB_MACHINES_VALUE_TYPE = "json"
#: What a machine id looks like, in a route's ``route_metadata`` and in the switches.
LAB_MACHINE_ID_PATTERN = r"^[a-z0-9][a-z0-9-]{0,31}$"
_LAB_MACHINE_ID_RE = re.compile(LAB_MACHINE_ID_PATTERN)
#: The longest label a machine may carry.
MAX_LABEL_LENGTH = 80
#: The longest status address a machine may carry.
MAX_STATUS_URL_LENGTH = 512
_STATUS_URL_SCHEMES = frozenset({"http", "https"})
_CONTROL_OR_SPACE = re.compile(r"[\s\x00-\x1f\x7f]")


def is_valid_machine_id(value: Any) -> bool:
    """Return whether *value* is a machine id a switch can name."""
    return isinstance(value, str) and _LAB_MACHINE_ID_RE.fullmatch(value) is not None


def validate_label(value: Any) -> str | None:
    """Return a machine's label, trimmed; an empty one is no label.

    Raises:
        ValueError: The label is not text, is longer than
            :data:`MAX_LABEL_LENGTH` characters or holds a control character.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("label must be a string or null")
    label = value.strip()
    if not label:
        return None
    if len(label) > MAX_LABEL_LENGTH:
        raise ValueError(f"label must be at most {MAX_LABEL_LENGTH} characters")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in label):
        raise ValueError("label must not contain control characters")
    return label


def validate_status_url(value: Any) -> str | None:
    """Return a machine's status address, trimmed; an empty one is no address.

    Raises:
        ValueError: The address is not an http or https URL with a host, is
            longer than :data:`MAX_STATUS_URL_LENGTH` characters, holds a space
            or control character, or carries user information (the key goes in
            a header, never in the address).
    """
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("status_url must be a string or null")
    url = value.strip()
    if not url:
        return None
    if len(url) > MAX_STATUS_URL_LENGTH:
        raise ValueError(f"status_url must be at most {MAX_STATUS_URL_LENGTH} characters")
    if _CONTROL_OR_SPACE.search(url):
        raise ValueError("status_url must not contain spaces or control characters")
    try:
        parts = urlsplit(url)
        _port = parts.port
    except ValueError:
        raise ValueError("status_url must be an http or https URL") from None
    if parts.scheme.lower() not in _STATUS_URL_SCHEMES or not parts.hostname:
        raise ValueError("status_url must be an http or https URL with a host")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise ValueError("status_url must not carry a user name or password")
    return url


@dataclass(frozen=True, slots=True)
class LabMachine:
    """One machine's switch, the name it shows under, and where its proxy reports."""

    enabled: bool = False
    label: str | None = None
    status_url: str | None = None


@dataclass(frozen=True, slots=True)
class LabMachinesDocument:
    """Every lab machine switch: the global one and one per machine id.

    Never mutated: a change builds a new document (:meth:`with_enabled`,
    :meth:`with_machine`, :meth:`without_machine`).
    """

    enabled: bool = False
    machines: dict[str, LabMachine] = field(default_factory=dict)

    def machine(self, machine_id: str) -> LabMachine | None:
        """Return a machine's entry, or None when the document has none."""
        return self.machines.get(machine_id)

    def machine_enabled(self, machine_id: str) -> bool:
        """Whether lab routes on *machine_id* may serve batch work: both switches on."""
        if not self.enabled:
            return False
        machine = self.machines.get(machine_id)
        return machine is not None and machine.enabled

    def with_enabled(self, enabled: bool) -> LabMachinesDocument:
        """Return this document with the global switch set to *enabled*."""
        return LabMachinesDocument(enabled=enabled, machines=dict(self.machines))

    def with_machine(self, machine_id: str, machine: LabMachine) -> LabMachinesDocument:
        """Return this document with *machine_id*'s entry set to *machine*."""
        if not is_valid_machine_id(machine_id):
            raise ValueError("machine id must match " + LAB_MACHINE_ID_PATTERN)
        machines = dict(self.machines)
        machines[machine_id] = machine
        return LabMachinesDocument(enabled=self.enabled, machines=machines)

    def without_machine(self, machine_id: str) -> LabMachinesDocument:
        """Return this document without *machine_id*'s entry, which turns it off."""
        machines = {key: value for key, value in self.machines.items() if key != machine_id}
        return LabMachinesDocument(enabled=self.enabled, machines=machines)


def encode_document(document: LabMachinesDocument) -> str:
    """Serialize a document into its stored ``site_settings`` value."""
    return json.dumps(
        {
            "enabled": document.enabled,
            "machines": {
                machine_id: {
                    "enabled": machine.enabled,
                    "label": machine.label,
                    "status_url": machine.status_url,
                }
                for machine_id, machine in sorted(document.machines.items())
            },
        },
        sort_keys=True,
    )


def _decode_machine(machine_id: Any, raw: Any) -> LabMachine:
    if not is_valid_machine_id(machine_id):
        raise ValueError("machine id must match " + LAB_MACHINE_ID_PATTERN)
    if not isinstance(raw, dict):
        raise ValueError("a machine entry must be an object")
    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError("a machine's enabled must be true or false")
    return LabMachine(
        enabled=enabled,
        label=validate_label(raw.get("label")),
        status_url=validate_status_url(raw.get("status_url")),
    )


def decode_document(raw: Any) -> LabMachinesDocument:
    """Parse a stored value, leniently: what cannot be read is off.

    A global switch that is not ``true`` is off, and a machine entry that is
    invalid (a bad id, a switch that is not a boolean, a label or status
    address that would be refused on write) is left out, so its machine is off.
    Each one left out is logged.

    Raises:
        ValueError: The value is not JSON, or not a JSON object.
    """
    try:
        payload = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
    except ValueError as exc:
        raise ValueError("the lab machine switches are not valid JSON") from exc
    if not isinstance(payload, dict):
        raise ValueError("the lab machine switches must be a JSON object")
    enabled = payload.get("enabled") is True
    raw_machines = payload.get("machines")
    machines: dict[str, LabMachine] = {}
    if isinstance(raw_machines, dict):
        for machine_id, entry in raw_machines.items():
            try:
                machines[machine_id] = _decode_machine(machine_id, entry)
            except ValueError as exc:
                logger.warning(
                    "Ignoring an invalid lab machine entry (it counts as off): %s",
                    exc,
                    extra={"event": "lab_machine_entry_invalid"},
                )
    elif raw_machines is not None:
        logger.warning(
            "Ignoring the lab machine entries: machines is not an object (all count as off)",
            extra={"event": "lab_machine_entry_invalid"},
        )
    return LabMachinesDocument(enabled=enabled, machines=machines)


class LabMachineResolver:
    """Hold the lab machine switches for synchronous reads during batch routing.

    Writes and reloads are fenced by one generation counter, as
    ``OffloadRouteResolver`` does: a reload publishes its result only if no
    admin write and no newer reload happened while its query was in flight, so
    a slow read can never bring back a switch that was just turned off.
    """

    def __init__(self, store: Any) -> None:
        self._store = store
        self._document = LabMachinesDocument()
        self._generation = 0
        self._lock = RLock()
        # "never" until a load is attempted, "failed" while none has succeeded.
        self._load_state = "never"
        #: Serializes this process's admin writes, so two of them do not race
        #: one another's read of the row; other processes are fenced by the
        #: write's compare-and-set.
        self.write_lock = asyncio.Lock()

    @property
    def ready(self) -> bool:
        """Whether the snapshot reflects the stored switches.

        False from a failed first load until a load or a write succeeds: an
        unread snapshot is unknown, and every machine reads as off meanwhile.
        A later failed reload keeps the last good snapshot.
        """
        with self._lock:
            return self._load_state != "failed"

    async def load_all(self) -> bool:
        """Reload the switches and return whether the published snapshot changed."""
        with self._lock:
            self._generation += 1
            generation = self._generation
        try:
            row = await self._store.get_setting(LAB_MACHINES_SETTING_KEY)
        except Exception:
            with self._lock:
                if self._load_state == "never":
                    self._load_state = "failed"
            raise
        document = LabMachinesDocument()
        if row is not None:
            try:
                document = decode_document(row.get("value"))
            except ValueError:
                logger.warning(
                    "Ignoring the stored lab machine switches (every machine counts as off)",
                    extra={"event": "lab_machine_switches_invalid"},
                    exc_info=True,
                )
        with self._lock:
            if generation != self._generation:
                return False
            changed = document != self._document
            self._document = document
            self._load_state = "loaded"
            return changed

    def document(self) -> LabMachinesDocument:
        """Return the current snapshot (never mutated, so safe to keep)."""
        with self._lock:
            return self._document

    def set_document(self, document: LabMachinesDocument) -> None:
        """Publish the document an admin write just stored."""
        with self._lock:
            self._generation += 1
            self._document = document
            self._load_state = "loaded"

    def machine_enabled(self, machine_id: str) -> bool:
        """Whether lab routes on *machine_id* may serve batch work now."""
        with self._lock:
            return self._document.machine_enabled(machine_id)
