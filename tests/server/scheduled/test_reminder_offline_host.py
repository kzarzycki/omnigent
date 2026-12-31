"""A one-time message into a session waits for the session's offline host.

The store and the persistent scheduler are real; dispatch and the host registry are fakes.
"""

from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.server.routes._sessions.orchestration import HOST_OFFLINE_HOLD_S
from omnigent.server.routes.scheduled_tasks import _next_run_at
from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
from omnigent.server.scheduled.fire import ClaimedRunExecutor, build_offline_until
from omnigent.server.scheduled.schedule import TRIGGER_SERVICE_NAMES
from omnigent.stores.scheduled_task_store import sqlalchemy_store
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.scheduled.test_claimed_fire import (
    _CONV_ID,
    _HOST_ID,
    _deps,
    store,  # noqa: F401 - fixture
)
from tests.server.scheduled.test_dispatch_scheduler import _drain, _task
from tests.server.scheduled.test_fire import (
    FakeAgentStore,
    FakeHostRegistry,
    _ExistingConversationStore,
    _FakeAgent,
    _FakeConversation,
)
from tests.server.scheduled.test_scheduler import FakeClock

_MINUTE = 60
_CREATED_AT = 1_800_000_000  # 08:00 UTC


class _Reminder:
    """A due one-time task, its scheduler, and the host it waits for."""

    def __init__(
        self,
        store: SqlAlchemyScheduledTaskStore,  # noqa: F811
        *,
        session_host_id: str | None = _HOST_ID,
    ) -> None:
        self.store = store
        self.task: ScheduledTask = _task(
            store,
            rrule="FREQ=HOURLY;COUNT=1",
            session_mode="continue",
            session_id=_CONV_ID,
            host_id=_HOST_ID,
            workspace="/repo",
        )
        assert self.task.next_run_at is not None
        self.due = self.task.next_run_at
        self.hosts = FakeHostRegistry(online=set())
        self.delivered: list[str] = []
        self.clock = FakeClock(self.due)
        conversation = _FakeConversation(
            id=_CONV_ID,
            agent_id=self.task.agent_id,
            host_id=session_host_id,
            workspace="/repo",
        )
        self.deps = replace(
            _deps(store, conversation_store=_ExistingConversationStore(conversation)),
            host_registry=self.hosts,
            agent_store=FakeAgentStore({self.task.agent_id: _FakeAgent(self.task.agent_id)}),
        )
        self.scheduler = self.new_scheduler()

    def new_scheduler(self, *, offline_until: Any = None) -> PersistentTaskScheduler:
        async def dispatch(conv: Any, task: ScheduledTask) -> None:
            if self.hosts.get(_HOST_ID) is None:
                raise RuntimeError("no runner can be reached or woken")
            self.delivered.append(task.prompt)

        executor = ClaimedRunExecutor(self.deps, launch_dispatch=dispatch)
        return PersistentTaskScheduler(
            self.store,
            executor.fire,
            executor.recover,
            offline_until=offline_until or build_offline_until(self.deps),
            now=self.clock.now,
        )

    async def poll_after(self, seconds: float) -> None:
        self.clock.advance(seconds)
        await self.scheduler.poll_once()
        await _drain(self.scheduler)

    def runs(self) -> list[ScheduledTaskRun]:
        return self.store.list_runs(self.task.id)[0]


async def test_reminder_is_delivered_once_after_the_host_returns(store) -> None:  # noqa: F811
    reminder = _Reminder(store)
    await reminder.poll_after(0)
    await reminder.poll_after(3 * _MINUTE)
    saved = store.get(reminder.task.id)
    assert (saved.state, reminder.runs(), reminder.delivered) == ("active", [], [])

    # A restarted server has only the stored cursor to go on.
    reminder.scheduler = reminder.new_scheduler()
    await reminder.poll_after(HOST_OFFLINE_HOLD_S - 10 * _MINUTE)
    reminder.hosts.online.add(_HOST_ID)
    await reminder.poll_after(3 * _MINUTE)
    # Sent at the first check after the host is back, and not again.
    assert reminder.delivered == [reminder.task.prompt]
    await reminder.poll_after(HOST_OFFLINE_HOLD_S)

    assert reminder.delivered == [reminder.task.prompt]
    assert [run.status for run in reminder.runs()] == ["succeeded"]
    assert store.get(reminder.task.id).state == "completed"


async def test_reminder_past_the_maximum_age_fails_undelivered(store) -> None:  # noqa: F811
    reminder = _Reminder(store)
    deadline = reminder.due + int(HOST_OFFLINE_HOLD_S)
    await reminder.poll_after(0)
    await reminder.poll_after(HOST_OFFLINE_HOLD_S - _MINUTE)
    # The last wait ends at the deadline rather than a full interval past it.
    assert store.get(reminder.task.id).next_run_at == deadline

    await reminder.poll_after(_MINUTE)
    reminder.hosts.online.add(_HOST_ID)
    await reminder.poll_after(3 * _MINUTE)

    assert reminder.delivered == []
    [run] = reminder.runs()
    assert (run.status, run.error_code) == ("failed", "host_offline")
    assert store.get(reminder.task.id).state == "completed"


async def _waiting_reminder(
    store: SqlAlchemyScheduledTaskStore,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> _Reminder:
    """A reminder an hour past due, still waiting for its host."""
    # Created in the morning: a reminder still waiting after midnight would find its
    # new daily time already past.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: _CREATED_AT)
    reminder = _Reminder(store)
    # The store stamps edits with its own clock; keep it on the test's.
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(reminder.clock.now()))
    await reminder.poll_after(0)
    await reminder.poll_after(60 * _MINUTE)
    return reminder


async def _host_returns(reminder: _Reminder) -> None:
    reminder.hosts.online.add(_HOST_ID)
    await reminder.poll_after(3 * _MINUTE)


def _pause_resume(store: SqlAlchemyScheduledTaskStore, task_id: str) -> None:  # noqa: F811
    store.update(task_id, state="paused")
    store.update(task_id, state="active")


def _change_timezone(store: SqlAlchemyScheduledTaskStore, task_id: str) -> None:  # noqa: F811
    store.update(task_id, timezone="Europe/Warsaw")


def _change_timezone_while_paused(
    store: SqlAlchemyScheduledTaskStore,  # noqa: F811
    task_id: str,
) -> None:
    store.update(task_id, state="paused")
    store.update(task_id, timezone="Europe/Warsaw")
    store.update(task_id, state="active")


@pytest.mark.parametrize("edit", [_pause_resume, _change_timezone, _change_timezone_while_paused])
async def test_edit_keeps_a_waiting_reminder_due(store, monkeypatch, edit) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)
    edit(store, reminder.task.id)
    await _host_returns(reminder)

    assert reminder.delivered == [reminder.task.prompt]
    assert [run.status for run in reminder.runs()] == ["succeeded"]


async def test_resume_past_the_maximum_age_completes_unsent(store, monkeypatch) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)
    store.update(reminder.task.id, state="paused")
    reminder.clock.advance(HOST_OFFLINE_HOLD_S)
    store.update(reminder.task.id, state="active")
    await _host_returns(reminder)

    assert (store.get(reminder.task.id).state, reminder.delivered) == ("completed", [])


@pytest.mark.parametrize("paused", [False, True])
async def test_rescheduled_waiting_reminder_follows_the_new_time(
    store,  # noqa: F811
    monkeypatch,
    paused,
) -> None:
    reminder = await _waiting_reminder(store, monkeypatch)
    if paused:
        store.update(reminder.task.id, state="paused")
    store.update(reminder.task.id, rrule="FREQ=DAILY;COUNT=1")
    store.update(reminder.task.id, state="active")
    new_time = store.get(reminder.task.id).next_run_at
    assert new_time is not None and new_time > reminder.clock.now()

    await _host_returns(reminder)
    assert reminder.delivered == []
    await reminder.poll_after(new_time - reminder.clock.now())
    assert reminder.delivered == [reminder.task.prompt]
    assert [run.scheduled_at for run in reminder.runs()] == [new_time]


async def test_reminder_rescheduled_while_paused_is_due_at_the_new_time(
    store,  # noqa: F811
    monkeypatch,
) -> None:
    reminder = await _waiting_reminder(store, monkeypatch)
    await _host_returns(reminder)
    store.update(reminder.task.id, state="paused")
    store.update(reminder.task.id, rrule="FREQ=DAILY;COUNT=1")
    # Resumed an hour after the new time.
    reminder.clock.advance(reminder.task.created_at + 25 * 60 * _MINUTE - reminder.clock.now())
    store.update(reminder.task.id, state="active")
    await reminder.poll_after(0)

    assert reminder.delivered == [reminder.task.prompt] * 2


async def test_rule_changed_to_a_past_time_is_not_sent(store, monkeypatch) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)
    store.update(reminder.task.id, rrule="FREQ=MINUTELY;COUNT=1")
    await _host_returns(reminder)

    assert (store.get(reminder.task.id).state, reminder.delivered) == ("completed", [])


async def test_past_rule_set_while_paused_is_not_sent(store, monkeypatch) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)
    store.update(reminder.task.id, state="paused")
    store.update(reminder.task.id, rrule="FREQ=MINUTELY;COUNT=1")
    store.update(reminder.task.id, state="active")
    await _host_returns(reminder)

    assert reminder.delivered == []


async def test_one_time_trigger_keeps_polling(store, monkeypatch) -> None:  # noqa: F811
    reminder = _Reminder(store)
    monkeypatch.setattr(sqlalchemy_store, "now_epoch", lambda: int(reminder.clock.now()))
    store.configure_trigger_polling(60)
    reminder.clock.advance(reminder.task.created_at - reminder.clock.now())
    prompt = f"This automation watches {TRIGGER_SERVICE_NAMES[0]} and starts one Omnigent session"
    store.update(reminder.task.id, prompt=prompt, rrule="FREQ=DAILY;COUNT=1")

    async def never_busy(task: ScheduledTask, now: int) -> int | None:
        return None

    reminder.scheduler._busy_until = never_busy
    reminder.hosts.online.add(_HOST_ID)
    for _ in range(4):
        await reminder.poll_after(2 * _MINUTE)

    assert len(reminder.runs()) > 1


async def test_paused_reminder_reports_no_next_run(store, monkeypatch) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)
    paused = store.update(reminder.task.id, state="paused")
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(scheduled_task_dispatch_enabled=True))
    )

    assert _next_run_at(paused, request) is None


async def test_deleted_reminder_is_not_scheduled_again(store, monkeypatch) -> None:  # noqa: F811
    reminder = await _waiting_reminder(store, monkeypatch)

    assert store.update(reminder.task.id, state="deleted").next_run_at is None


def _pause(store: SqlAlchemyScheduledTaskStore, task_id: str) -> None:  # noqa: F811
    store.update(task_id, state="paused")


@pytest.mark.parametrize("edit", [_pause_resume, _change_timezone, _pause])
async def test_edit_does_not_resend_a_delivered_reminder(
    store,  # noqa: F811
    monkeypatch,
    edit,
) -> None:
    reminder = await _waiting_reminder(store, monkeypatch)
    await _host_returns(reminder)
    edit(store, reminder.task.id)
    # Spent: no edit gives it a next run again.
    assert store.get(reminder.task.id).next_run_at is None
    await reminder.poll_after(3 * _MINUTE)

    assert reminder.delivered == [reminder.task.prompt]


async def test_delayed_reminder_is_claimed_once_under_its_due_time(
    store,  # noqa: F811
    monkeypatch,
) -> None:
    reminder = await _waiting_reminder(store, monkeypatch)
    await _host_returns(reminder)
    [run] = reminder.runs()
    assert (run.scheduled_at, run.trigger_key) == (reminder.due, f"schedule:{reminder.due}")

    # Moving the time ahead and back again must not send the same occurrence twice.
    store.update(reminder.task.id, timezone="America/New_York")
    store.update(reminder.task.id, timezone="UTC")
    store.update(reminder.task.id, state="paused")
    store.update(reminder.task.id, state="active")
    await reminder.poll_after(3 * _MINUTE)
    assert reminder.delivered == [reminder.task.prompt]


async def test_failing_host_check_still_sends(store) -> None:  # noqa: F811
    async def failing_check(task: ScheduledTask, now: int) -> int | None:
        raise RuntimeError("the registry is unavailable")

    reminder = _Reminder(store)
    reminder.hosts.online.add(_HOST_ID)
    reminder.scheduler = reminder.new_scheduler(offline_until=failing_check)
    await reminder.poll_after(0)

    assert reminder.delivered == [reminder.task.prompt]


@pytest.mark.parametrize(
    ("host_id", "changes"),
    [(None, {}), (_HOST_ID, {"execution_target": "managed_sandbox"})],
    ids=["session_without_a_host", "sandbox_target"],
)
async def test_send_does_not_wait_without_a_connected_host(store, host_id, changes) -> None:  # noqa: F811
    reminder = _Reminder(store, session_host_id=host_id)
    check = build_offline_until(reminder.deps)

    assert await check(replace(reminder.task, **changes), reminder.due) is None
