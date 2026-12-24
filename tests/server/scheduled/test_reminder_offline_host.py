"""A one-time message into a session waits for the session's offline host.

The store and the persistent scheduler are real; dispatch and the host registry are fakes.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from omnigent.entities import ScheduledTask, ScheduledTaskRun
from omnigent.server.routes._sessions.orchestration import HOST_OFFLINE_HOLD_S
from omnigent.server.scheduled.dispatch_scheduler import PersistentTaskScheduler
from omnigent.server.scheduled.fire import ClaimedRunExecutor, build_offline_until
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


class _Reminder:
    """A due one-time task, its scheduler, and the host it waits for."""

    def __init__(self, store: SqlAlchemyScheduledTaskStore) -> None:  # noqa: F811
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
            id=_CONV_ID, agent_id=self.task.agent_id, host_id=_HOST_ID, workspace="/repo"
        )
        self.deps = replace(
            _deps(store, conversation_store=_ExistingConversationStore(conversation)),
            host_registry=self.hosts,
            agent_store=FakeAgentStore({self.task.agent_id: _FakeAgent(self.task.agent_id)}),
        )
        self.scheduler = self.new_scheduler()

    def new_scheduler(self) -> PersistentTaskScheduler:
        async def dispatch(conv: Any, task: ScheduledTask) -> None:
            if self.hosts.get(_HOST_ID) is None:
                raise RuntimeError("no runner can be reached or woken")
            self.delivered.append(task.prompt)

        executor = ClaimedRunExecutor(self.deps, launch_dispatch=dispatch)
        return PersistentTaskScheduler(
            self.store,
            executor.fire,
            executor.recover,
            offline_until=build_offline_until(self.deps),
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
