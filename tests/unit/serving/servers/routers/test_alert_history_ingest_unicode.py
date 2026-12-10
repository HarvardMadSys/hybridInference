r"""The alert-history ingest names each event that holds text no UTF-8 can encode.

A ``\ud83d`` escape without the other half of its pair decodes to a lone
surrogate. In a field with a length or pattern constraint pydantic refused it
with a 422, but ``model_id`` and ``endpoint_id`` have none: the event reached
its digest, which encodes it, and the request answered 500. The contract
(``docs/developer/alert-history.md``) says an invalid body is a 422
``invalid_request`` whose details name the index, field path and code, and a
source drops only the events a 422 names. Every request here goes through
``create_app()``, behind the middlewares it has in a deployment, none of which
may answer for the ingest.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from routing.routers import FixedRouter
from serving.servers.app import create_app
from serving.servers.deps import AppServices
from serving.servers.routers import alert_history_ingest
from serving.servers.routers.alert_history_auth import WriterCredential, require_history_writer
from serving.storage.alert_history_store import ItemResult

PATH = "/internal/alert-history/events"
#: Sent inside each lone surrogate's string, and never in an answer.
MARKER = "SYNTHETIC-HISTORY-MARKER"


@pytest.fixture
def committed(monkeypatch) -> list[Any]:
    """The records a commit was given; the commit itself is not made."""
    records: list[Any] = []

    async def commit(runtime, batch, snapshot):
        records.extend(batch)
        results = [
            ItemResult(record.origin_record_id, "inserted", f"rec-{i}")
            for i, record in enumerate(batch)
        ]
        return results, dt.datetime.now(dt.UTC)

    monkeypatch.setattr(
        alert_history_ingest,
        "get_runtime",
        lambda: SimpleNamespace(ingest_slots=asyncio.Semaphore(1)),
    )
    monkeypatch.setattr(alert_history_ingest, "_commit", commit)
    return records


@pytest.fixture
def client(committed) -> TestClient:
    """The real application, with one writer credential let in."""
    app = create_app()
    settings = MagicMock()
    settings.get_bool = AsyncMock(return_value=False)
    app.state.services = AppServices(
        router=FixedRouter(),
        db_logger=None,
        log_store=None,
        runtime_settings=settings,
        operational_store=MagicMock(),
    )
    app.dependency_overrides[require_history_writer] = lambda: WriterCredential(
        id="writer",
        sha256="0" * 64,
        expires_at=dt.datetime(2099, 1, 1, tzinfo=dt.UTC),
        source="status_monitor",
        source_namespace="example-monitor",
        deployment_id="example-deployment",
        target_environments=("production",),
    )
    return TestClient(app, raise_server_exceptions=False)


def _occurred_at() -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(minutes=5)).isoformat()


def _event(index: int, **fields: Any) -> dict[str, Any]:
    return {
        "origin_record_id": f"inc:i1:g1:{index}",
        "kind": "condition_triggered",
        "occurred_at": _occurred_at(),
        "target_environment": "production",
        "source_instance_id": "monitor-1",
        **fields,
    }


def _message(body: str) -> dict[str, Any]:
    return {
        "title": "Model unavailable",
        "body": body,
        "format": "plain",
        "format_version": "1",
        "redacted": False,
        "truncated": False,
    }


def _post(client: TestClient, document: dict[str, Any]) -> Any:
    """POST *document* as JSON that writes every non-ASCII character as a ``\\u`` escape."""
    return client.post(
        PATH, content=json.dumps(document).encode(), headers={"content-type": "application/json"}
    )


def _refusal(*details: dict[str, Any]) -> dict[str, Any]:
    return {
        "error": {
            "type": "invalid_request",
            "message": "The body holds a string that is not valid Unicode.",
            "details": list(details),
        }
    }


LONE = f"{MARKER}\ud83d"
PAIR = f"{MARKER}\U0001f600"

#: Fields of event 1 that hold the text, and the field path a refusal names.
FIELDS = {
    "message body": (lambda text: {"message": _message(text)}, "events.1.message.body"),
    "model_id": (lambda text: {"model_id": text}, "events.1.model_id"),
    "endpoint_id": (lambda text: {"endpoint_id": text}, "events.1.endpoint_id"),
    "fact": (lambda text: {"facts": {"model": text}}, "events.1.facts.model"),
    "fact name": (lambda text: {"facts": {text: 1}}, "events.1.facts"),
    "field name": (lambda text: {text: 1}, "events.1"),
}


@pytest.mark.parametrize(("fields", "field"), FIELDS.values(), ids=FIELDS.keys())
def test_a_lone_surrogate_in_an_event_names_that_event_alone(
    client: TestClient, committed: list[Any], fields: Any, field: str
) -> None:
    """A 422 naming event 1: its source drops it and resends the others."""
    response = _post(
        client, {"schema_version": 1, "events": [_event(0), _event(1, **fields(LONE)), _event(2)]}
    )

    assert response.status_code == 422, response.text
    assert response.json() == _refusal({"index": 1, "field": field, "code": "string_unicode"})
    assert MARKER not in response.text
    assert committed == []


#: The fields above that take free text; a name is held to its pattern anyway.
TEXT_FIELDS = {name: FIELDS[name] for name in ("message body", "model_id", "endpoint_id", "fact")}


@pytest.mark.parametrize(("fields", "field"), TEXT_FIELDS.values(), ids=TEXT_FIELDS.keys())
def test_an_escaped_pair_in_an_event_is_committed_as_its_character(
    client: TestClient, committed: list[Any], fields: Any, field: str
) -> None:
    """A pair, the way JSON writes an emoji, is one character: committed as before."""
    response = _post(
        client, {"schema_version": 1, "events": [_event(0), _event(1, **fields(PAIR)), _event(2)]}
    )

    assert response.status_code == 200, response.text
    assert [result["status"] for result in response.json()["results"]] == ["inserted"] * 3
    assert [record.origin_record_id for record in committed] == [
        "inc:i1:g1:0",
        "inc:i1:g1:1",
        "inc:i1:g1:2",
    ]
    assert PAIR in json.dumps(committed[1].content(), ensure_ascii=False)


def test_the_bytes_of_a_lone_surrogate_are_refused_like_its_escape(client: TestClient) -> None:
    """``json`` decodes a surrogate's own three bytes too, to the same lone surrogate."""
    body = json.dumps({"schema_version": 1, "events": [_event(0, model_id="m-LONE")]})
    raw = body.replace("m-LONE", "m-\ud800").encode("utf-8", "surrogatepass")

    response = client.post(PATH, content=raw, headers={"content-type": "application/json"})

    assert response.status_code == 422, response.text
    assert response.json() == _refusal(
        {"index": 0, "field": "events.0.model_id", "code": "string_unicode"}
    )


def test_every_event_at_fault_is_named(client: TestClient, committed: list[Any]) -> None:
    response = _post(
        client,
        {
            "schema_version": 1,
            "events": [
                _event(0, model_id=LONE),
                _event(1),
                _event(2, message=_message(LONE), endpoint_id=LONE),
            ],
        },
    )

    # One detail an event, naming the first field at fault in it.
    assert response.status_code == 422, response.text
    assert [(d["index"], d["field"]) for d in response.json()["error"]["details"]] == [
        (0, "events.0.model_id"),
        (2, "events.2.message.body"),
    ]
    assert committed == []


def test_a_lone_surrogate_outside_the_events_names_no_event(
    client: TestClient, committed: list[Any]
) -> None:
    """The source's own status at fault: it resends its events without it."""
    status = {
        "source_instance_id": "monitor-1",
        "target_environment": "production",
        "observed_at": dt.datetime.now(dt.UTC).isoformat(),
        "rules_snapshot": {"model": LONE},
    }

    in_status = _post(client, {"schema_version": 1, "events": [_event(0)], "source_status": status})
    in_a_name = _post(client, {"schema_version": 1, "events": [_event(0)], LONE: 1})

    assert in_status.status_code == 422, in_status.text
    assert in_status.json() == _refusal(
        {"index": None, "field": "source_status.rules_snapshot.model", "code": "string_unicode"}
    )
    assert in_a_name.status_code == 422, in_a_name.text
    assert in_a_name.json() == _refusal({"index": None, "field": "", "code": "string_unicode"})
    assert committed == []
