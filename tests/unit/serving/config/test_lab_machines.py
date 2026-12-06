"""The lab machine switches (``serving/config/lab_machines.py``).

One ``site_settings`` row holds a global switch and one per machine. Both default
to off, and anything that cannot be read is off: a missing row, a failed load, an
invalid entry, a machine the document lacks. Writes are validated; reads are
lenient and drop what they cannot read.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock

import pytest

from serving.config.lab_machines import (
    LAB_MACHINES_SETTING_KEY,
    LabMachine,
    LabMachineResolver,
    LabMachinesDocument,
    decode_document,
    encode_document,
    is_valid_machine_id,
    validate_label,
    validate_status_url,
)

STATUS_URL = "http://host.docker.internal:8016/admin/status"


def _row(value: object) -> dict[str, object]:
    return {"key": LAB_MACHINES_SETTING_KEY, "value": value, "value_type": "json"}


def _store(*rows: object) -> MagicMock:
    store = MagicMock()
    store.get_setting = AsyncMock(side_effect=list(rows))
    return store


@pytest.mark.parametrize(
    ("value", "valid"),
    [
        ("gpu-a", True),
        ("a", True),
        ("0box", True),
        ("a" * 32, True),
        ("a" * 33, False),
        ("-a", False),
        ("GPU-A", False),
        ("gpu_a", False),
        ("gpu a", False),
        ("", False),
        (None, False),
        (1, False),
    ],
)
def test_machine_ids(value: object, valid: bool) -> None:
    assert is_valid_machine_id(value) is valid


def test_labels_are_trimmed_bounded_and_printable() -> None:
    assert validate_label(None) is None
    assert validate_label("   ") is None
    assert validate_label("  GPU box A ") == "GPU box A"
    assert validate_label("x" * 80) == "x" * 80
    for bad in ("x" * 81, "line\nbreak", 5):
        with pytest.raises(ValueError):
            validate_label(bad)


@pytest.mark.parametrize(
    "url",
    [STATUS_URL, "https://lab.example.test/admin/status", "http://10.0.0.5:8016/admin/status"],
)
def test_status_urls_that_are_accepted(url: str) -> None:
    assert validate_status_url(f"  {url} ") == url


@pytest.mark.parametrize(
    "url",
    [
        "ftp://lab.example.test/status",
        "http:///admin/status",
        "lab.example.test/admin/status",
        "http://user:secret@lab.example.test/admin/status",
        "http://user@lab.example.test/admin/status",
        "http://lab.example.test/admin status",
        "http://lab.example.test:99999/admin/status",
        "http://lab.example.test/" + "a" * 512,
        7,
    ],
)
def test_status_urls_that_are_refused(url: object) -> None:
    with pytest.raises(ValueError):
        validate_status_url(url)


def test_a_machine_runs_batch_work_only_with_both_switches_on() -> None:
    machines = {"on": LabMachine(enabled=True), "off": LabMachine(enabled=False)}
    document = LabMachinesDocument(enabled=True, machines=machines)

    assert document.machine_enabled("on") is True
    assert document.machine_enabled("off") is False
    assert document.machine_enabled("unknown") is False
    assert document.with_enabled(False).machine_enabled("on") is False
    assert LabMachinesDocument().machine_enabled("on") is False


def test_a_document_round_trips_and_changes_build_new_documents() -> None:
    document = LabMachinesDocument(enabled=True).with_machine(
        "gpu-a", LabMachine(enabled=True, label="GPU box A", status_url=STATUS_URL)
    )
    assert decode_document(encode_document(document)) == document
    assert json.loads(encode_document(document)) == {
        "enabled": True,
        "machines": {
            "gpu-a": {"enabled": True, "label": "GPU box A", "status_url": STATUS_URL},
        },
    }

    removed = document.without_machine("gpu-a")
    assert removed.machines == {}
    assert document.machine("gpu-a") is not None, "the original is never changed"
    with pytest.raises(ValueError):
        document.with_machine("Not Valid", LabMachine(enabled=True))


def test_reading_drops_what_it_cannot_read_and_counts_it_as_off() -> None:
    raw = json.dumps(
        {
            "enabled": "yes",
            "machines": {
                "good": {"enabled": True, "label": "ok"},
                "Bad Id": {"enabled": True},
                "not-bool": {"enabled": "true"},
                "long-label": {"enabled": True, "label": "x" * 81},
                "has-userinfo": {"enabled": True, "status_url": "http://u:p@h.test/s"},
                "not-object": True,
            },
        }
    )

    document = decode_document(raw)

    assert document.enabled is False, "only true turns the global switch on"
    assert set(document.machines) == {"good"}
    assert decode_document(json.dumps({"enabled": True, "machines": []})).machines == {}
    for unreadable in ("not json", "[1, 2]", "null"):
        with pytest.raises(ValueError):
            decode_document(unreadable)


async def test_the_resolver_is_off_until_loaded_and_reads_the_row() -> None:
    stored = encode_document(
        LabMachinesDocument(enabled=True, machines={"gpu-a": LabMachine(enabled=True)})
    )
    resolver = LabMachineResolver(_store(_row(stored), None))

    assert resolver.machine_enabled("gpu-a") is False
    assert await resolver.load_all() is True
    assert resolver.machine_enabled("gpu-a") is True
    assert resolver.ready is True

    # The row is deleted: back to the default, everything off.
    assert await resolver.load_all() is True
    assert resolver.machine_enabled("gpu-a") is False


async def test_an_unreadable_row_turns_every_machine_off() -> None:
    resolver = LabMachineResolver(_store(_row("{broken")))
    resolver.set_document(
        LabMachinesDocument(enabled=True, machines={"gpu-a": LabMachine(enabled=True)})
    )

    await resolver.load_all()

    assert resolver.machine_enabled("gpu-a") is False
    assert resolver.ready is True


async def test_a_failed_first_load_is_not_ready_and_a_later_failure_keeps_the_last_read() -> None:
    failing = MagicMock()
    failing.get_setting = AsyncMock(side_effect=RuntimeError("down"))
    unread = LabMachineResolver(failing)
    with pytest.raises(RuntimeError):
        await unread.load_all()
    assert unread.ready is False
    assert unread.machine_enabled("gpu-a") is False

    stored = encode_document(
        LabMachinesDocument(enabled=True, machines={"gpu-a": LabMachine(enabled=True)})
    )
    store = MagicMock()
    store.get_setting = AsyncMock(side_effect=[_row(stored), RuntimeError("down")])
    resolver = LabMachineResolver(store)
    await resolver.load_all()
    with pytest.raises(RuntimeError):
        await resolver.load_all()
    assert resolver.ready is True
    assert resolver.machine_enabled("gpu-a") is True


async def test_a_write_makes_the_resolver_ready_and_a_slow_reload_cannot_undo_it() -> None:
    on = encode_document(
        LabMachinesDocument(enabled=True, machines={"gpu-a": LabMachine(enabled=True)})
    )
    gate = asyncio.Event()

    async def slow_read(_key: str) -> dict[str, object]:
        await gate.wait()
        return _row(on)

    store = MagicMock()
    store.get_setting = slow_read
    resolver = LabMachineResolver(store)

    reload = asyncio.create_task(resolver.load_all())
    await asyncio.sleep(0)
    # An admin turns everything off while the read that saw it on is in flight.
    resolver.set_document(LabMachinesDocument())
    gate.set()

    assert await reload is False
    assert resolver.machine_enabled("gpu-a") is False
    assert resolver.ready is True
