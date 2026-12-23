"""A task pauses after three runs in a row that find its host offline."""

from __future__ import annotations

import itertools
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.account_authority import account_checks_scope
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.fire import build_on_fire
from omnigent.server.scheduled.schedule import timer_rule
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.scheduled.test_claimed_fire import _ConversationStore
from tests.server.scheduled.test_fire import (
    FakeAgentStore,
    FakeHostRegistry,
    FakeHostStore,
    _deps,
    _drain,
    _FakeAgent,
    _FakeHost,
)

_AGENT_ID = uuid.uuid4().hex
_HOST_ID = uuid.uuid4().hex


def _create_task(store: SqlAlchemyScheduledTaskStore, **kwargs: Any) -> Any:
    with account_checks_scope(False):
        return store.create(
            uuid.uuid4().hex, "nightly", "go", kwargs.pop("rrule", "FREQ=HOURLY"),
            "alice", _AGENT_ID, "UTC",
            host_id=_HOST_ID, workspace="/repo", **kwargs,
        )  # fmt: skip


def _finish(store: SqlAlchemyScheduledTaskStore, task_id: str, outcome: str) -> Any:
    """Record one run: an error code for a failure, else its status."""
    status = outcome if outcome in {"succeeded", "skipped"} else "failed"
    with account_checks_scope(False):
        return store.create_run(
            uuid.uuid4().hex,
            task_id,
            status,
            1,
            error="boom" if status == "failed" else None,
            error_code=outcome if status == "failed" else None,
        )


@pytest.mark.parametrize(
    ("outcomes", "state"),
    [
        (["host_offline"], "active"),
        (["host_offline"] * 2, "active"),
        (["host_offline"] * 3, "paused"),
        (["no_online_host", "host_offline", "no_online_host"], "paused"),
        (["host_offline", "host_offline", "succeeded", "host_offline", "host_offline"], "active"),
        (["host_offline", "host_offline", "timeout", "host_offline", "host_offline"], "active"),
        (["timeout"] * 4, "active"),
        (["host_offline", "host_offline", "skipped", "host_offline"], "paused"),
    ],
)
def test_breaker_counts_consecutive_offline_failures(
    db_uri: str, outcomes: list[str], state: str
) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(store)

    runs = [_finish(store, task.id, outcome) for outcome in outcomes]

    assert store.get(task.id).state == state
    assert (runs[-1].error or "").startswith("Paused after 3 runs") == (state == "paused")


@pytest.mark.parametrize("change", ["resume", "new_host"])
def test_resume_or_new_host_restarts_the_count(db_uri: str, change: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(store)
    for _ in range(3):
        _finish(store, task.id, "host_offline")

    with account_checks_scope(False):
        if change == "resume":
            store.update(task.id, state="active")
        else:
            store.update(task.id, host_id=uuid.uuid4().hex, state="active")
    for _ in range(2):
        _finish(store, task.id, "host_offline")
    assert store.get(task.id).state == "active"

    _finish(store, task.id, "host_offline")
    assert store.get(task.id).state == "paused"


def test_a_running_run_that_fails_offline_counts(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(store)
    for _ in range(3):
        with account_checks_scope(False):
            run = store.create_run(uuid.uuid4().hex, task.id, "running", 1)
            failed = store.update_run(
                run.id, status="failed", finished_at=2, error_code="host_offline"
            )

    assert failed is not None and failed.error is not None
    assert failed.error.startswith("Paused after 3 runs")
    assert store.get(task.id).state == "paused"


def test_timers_are_exempt(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(
        store,
        kind="timer",
        rrule=timer_rule(60, repeat=True),
        session_mode="continue",
        session_id=uuid.uuid4().hex,
        first_run_at=1_800_000_000,
    )

    for _ in range(4):
        _finish(store, task.id, "host_offline")

    assert store.get(task.id).state == "active"


@pytest.mark.asyncio
async def test_fires_stop_once_the_offline_host_trips_the_breaker(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(store)
    ticks = itertools.count(1_800_000_000, 60)
    monkeypatch.setattr(
        fire_mod, "time", SimpleNamespace(time=lambda: next(ticks), monotonic=time.monotonic)
    )
    on_fire = build_on_fire(
        _deps(
            store,
            agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
            conversation_store=_ConversationStore(),
            host_store=FakeHostStore({_HOST_ID: _FakeHost(_HOST_ID, "alice")}),
            host_registry=FakeHostRegistry(online=set()),
        )
    )

    for _ in range(5):
        with account_checks_scope(False):
            await on_fire(0, task.id)
            await _drain()

    runs, _ = store.list_runs(task.id)
    assert [run.error_code for run in runs] == ["host_offline"] * 3
    assert store.get(task.id).state == "paused"
