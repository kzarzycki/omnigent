"""``omnigent automations`` lists every automation with its finding mode."""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator

import httpx
import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.cli import cli
from omnigent.server.routes.scheduled_tasks import create_scheduled_tasks_router
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


@pytest.fixture()
def tasks(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> Iterator[SqlAlchemyScheduledTaskStore]:
    """The store behind a server the CLI is pointed at."""
    store = SqlAlchemyScheduledTaskStore(db_uri)
    app = FastAPI()
    app.include_router(
        create_scheduled_tasks_router(
            store,
            agent_store=SqlAlchemyAgentStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
        ),
        prefix="/v1",
    )
    monkeypatch.setattr("omnigent.cli._load_effective_config", dict)
    monkeypatch.setattr("omnigent.cli._resolve_attach_server", lambda *_a, **_k: "http://test")
    monkeypatch.setattr("omnigent.chat._remote_headers", lambda **_k: {})
    with TestClient(app) as server:
        monkeypatch.setattr(httpx, "Client", lambda **_k: server)
        yield store


def _create(store: SqlAlchemyScheduledTaskStore, name: str, **settings: str) -> str:
    return store.create(
        uuid.uuid4().hex, name, "check", "FREQ=DAILY", None, uuid.uuid4().hex, "UTC", **settings
    ).id


def test_every_automation_is_listed_with_its_finding_mode(
    tasks: SqlAlchemyScheduledTaskStore,
) -> None:
    expected = {
        _create(tasks, "bills"): ("bills", "active", "event"),
        _create(tasks, "updater", finding_mode="state"): ("updater", "active", "state"),
        _create(tasks, "paused check", state="paused"): ("paused check", "paused", "event"),
    }
    result = CliRunner().invoke(cli, ["automations", "--json"])
    assert result.exit_code == 0, result.output
    listed = {
        task["id"]: (task["name"], task["state"], task["finding_mode"])
        for task in json.loads(result.output)
    }
    assert listed == expected

    table = CliRunner().invoke(cli, ["automations"])
    assert table.exit_code == 0, table.output
    for task_id, (name, state, mode) in expected.items():
        assert [mode, state, task_id, *name.split()] in [
            line.split() for line in table.output.splitlines()
        ]


def test_no_automations(tasks: SqlAlchemyScheduledTaskStore) -> None:
    result = CliRunner().invoke(cli, ["automations"])
    assert result.output.strip() == "No automations."
