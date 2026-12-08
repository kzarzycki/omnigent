"""A failed or refused scheduled run reaches its owner's Inbox and supervisor session."""

from __future__ import annotations

import itertools
import time
import uuid
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.account_authority import account_checks_scope
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.failure_inbox import CARD_TOPIC, RunFailureNotifier
from omnigent.server.scheduled.fire import build_on_fire
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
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


class _Sessions:
    """The owner-lookup slice of the conversation store the notifier reads."""

    def __init__(self, sessions: dict[str, tuple[str, dict[str, str]]]) -> None:
        self.sessions = sessions  # id -> (owner, labels)

    def list_conversation_ids_by_label(self, key: str, value: str, **_: Any) -> list[str]:
        return [i for i, (_, labels) in self.sessions.items() if labels.get(key) == value]

    def get_session_owner(self, session_id: str) -> str | None:
        return self.sessions[session_id][0]

    def get_conversation(self, session_id: str) -> Any:
        return SimpleNamespace(id=session_id, archived=False, updated_at=1)


def _cards(inbox: SqlAlchemyInboxItemStore) -> list[Any]:
    items, _ = inbox.list_for_user("alice")
    return [item for item in items if item.topic == CARD_TOPIC]


@pytest.mark.asyncio
@pytest.mark.parametrize("supervisor", [True, False], ids=["cos-session", "no-cos-session"])
async def test_refused_fires_keep_one_card_and_tell_the_supervisor_once(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, supervisor: bool
) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    cos = uuid.uuid4().hex
    sessions = {uuid.uuid4().hex: ("alice", {"omni.role": "worker"})}
    sessions[uuid.uuid4().hex] = ("bob", {"omni.role": "cos"})  # another owner's supervisor
    if supervisor:
        sessions[cos] = ("alice", {"omni.role": "cos"})
    sent: list[tuple[str, str | None, str]] = []
    store.run_finished_listener = RunFailureNotifier(
        inbox,
        store,
        _Sessions(sessions),
        single_user=False,
        send_message=lambda *message: sent.append(message),
    )
    with account_checks_scope(True):
        task = store.create(
            uuid.uuid4().hex, "runner update", "update", "FREQ=HOURLY", "alice", _AGENT_ID, "UTC",
            host_id=_HOST_ID, workspace=None,
        )  # fmt: skip

    async def _home(deps: Any, host_id: str) -> str:
        return "/home/alice"

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _home)
    # Each fire gets a later scheduled_at, as successive firings do.
    ticks = itertools.count(1_800_000_000, 60)
    monkeypatch.setattr(
        fire_mod, "time", SimpleNamespace(time=lambda: next(ticks), monotonic=time.monotonic)
    )
    # Accounts mode, and the host belongs to another registration: every fire is refused.
    host = _FakeHost(_HOST_ID, "alice", account_generation="g-other")
    conversations = _ConversationStore()

    async def _launch(conv: Any, task: Any) -> None:
        pass

    on_fire = build_on_fire(
        _deps(
            store,
            agent_store=FakeAgentStore({_AGENT_ID: _FakeAgent(_AGENT_ID)}),
            conversation_store=conversations,
            host_store=FakeHostStore({_HOST_ID: host}),
            host_registry=FakeHostRegistry(online={_HOST_ID}),
        ),
        launch_dispatch=_launch,
    )

    async def fire() -> None:
        with account_checks_scope(True):
            await on_fire(0, task.id)
            await _drain()

    await fire()
    [card] = _cards(inbox)
    assert card.status == "unread"
    assert card.title == "Automation failing: runner update"
    assert "`host_authority_revoked`" in card.body_md and "in a row: 1." in card.body_md
    expected_sent = 1 if supervisor else 0
    assert [(s[0], s[1]) for s in sent] == [(cos, "alice")] * expected_sent
    if supervisor:
        assert "runner update" in sent[0][2] and "host_authority_revoked" in sent[0][2]

    inbox.update(card.id, "alice", status="read", now=1)
    await fire()
    [again] = _cards(inbox)
    assert again.id == card.id and "in a row: 2." in again.body_md
    assert again.status == "read", "a repeat failure updates the card without reopening it"
    assert len(sent) == expected_sent, "the supervisor hears once per card opening"

    host.account_generation = None  # the registration matches again
    await fire()
    [run] = [r for r in store.list_runs(task.id)[0] if r.status == "running"]
    store.update_run(run.id, status="succeeded", finished_at=run.fired_at or 0)
    [done] = _cards(inbox)
    assert (done.id, done.status) == (card.id, "done")

    host.account_generation = "g-other"
    await fire()
    [reopened] = _cards(inbox)
    assert (reopened.id, reopened.status) == (card.id, "unread")
    assert "in a row: 1." in reopened.body_md
    assert len(sent) == 2 * expected_sent, "a card reopened after success tells it again"


def test_notify_failure_never_fails_the_run(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)

    class _BrokenInbox:
        def get_by_dedupe_key(self, *_: Any) -> None:
            raise RuntimeError("inbox down")

    store.run_finished_listener = RunFailureNotifier(
        _BrokenInbox(),  # type: ignore[arg-type]
        store,
        _Sessions({}),
        single_user=False,
    )
    with account_checks_scope(False):
        task = store.create(
            uuid.uuid4().hex, "nightly", "go", "FREQ=HOURLY", "alice", _AGENT_ID, "UTC",
            host_id=_HOST_ID, workspace="/repo",
        )  # fmt: skip
        run = store.create_run(
            uuid.uuid4().hex, task.id, "failed", 1, error="boom", error_code="launch_failed"
        )
    assert run.status == "failed"
    assert [r.id for r in store.list_runs(task.id)[0]] == [run.id]
