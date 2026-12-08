"""A failed or refused scheduled run reaches its owner's Inbox and supervisor session."""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.db.account_authority import account_checks_scope
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER
from omnigent.server.proactive_agent import PROACTIVE_AGENT_IDS
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.failure_inbox import (
    CARD_TOPIC,
    RunFailureNotifier,
    threadsafe_sender,
)
from omnigent.server.scheduled.fire import build_on_fire
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests._helpers.polling import poll_until_async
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


def _session(
    conversations: SqlAlchemyConversationStore,
    permissions: SqlAlchemyPermissionStore,
    grants: dict[str, int],
    *,
    role: str = "cos",
    archived: bool = False,
    session_id: str | None = None,
) -> str:
    """A real session labelled ``omni.role=<role>`` with these grants."""
    conv = conversations.create_conversation(
        conversation_id=session_id, labels={"omni.role": role}
    )
    for user, level in grants.items():
        permissions.ensure_user(user)
        permissions.grant(user, conv.id, level)
    if archived:
        conversations.update_conversation(conv.id, archived=True)
    return conv.id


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
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    _session(conversations, permissions, {"alice": LEVEL_OWNER}, role="worker")
    cos = None
    if supervisor:
        cos = _session(conversations, permissions, {"alice": LEVEL_OWNER})
    _session(conversations, permissions, {"alice": LEVEL_OWNER}, archived=True)
    # Another owner's supervisor, shared with alice: attribution is not ownership.
    _session(conversations, permissions, {"bob": LEVEL_OWNER, "alice": LEVEL_EDIT})
    _session(conversations, permissions, {"alice": LEVEL_EDIT})  # shared, no owner grant
    sent: list[tuple[str, str | None, str]] = []
    store.run_finished_listener = RunFailureNotifier(
        inbox,
        store,
        conversations,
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
        SqlAlchemyConversationStore(db_uri),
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


def _create_task(store: SqlAlchemyScheduledTaskStore, **kwargs: Any) -> Any:
    kwargs.setdefault("user_id", "alice")
    kwargs.setdefault("agent_id", _AGENT_ID)
    with account_checks_scope(False):
        return store.create(
            uuid.uuid4().hex, "nightly", "go", "FREQ=HOURLY", kwargs.pop("user_id"),
            kwargs.pop("agent_id"), "UTC", host_id=_HOST_ID, workspace="/repo", **kwargs,
        )  # fmt: skip


@pytest.mark.parametrize("write", ["create_run", "update_run", "transition_starting_run"])
def test_every_terminal_run_write_reaches_the_listener(db_uri: str, write: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    store.configure_dispatch(True)
    seen: list[tuple[str, str]] = []
    task = _create_task(store)
    with account_checks_scope(False):
        if write == "transition_starting_run":
            task = store.get(task.id)
            assert task is not None and task.next_run_at is not None
            started = store.claim_scheduled_run(
                task, now=task.next_run_at, next_run_at=None, host_id=None, lease_seconds=60
            )
            assert started is not None
        elif write == "update_run":
            started = store.create_run(uuid.uuid4().hex, task.id, "running", 1, fired_at=1)
        store.run_finished_listener = lambda run: seen.append((run.id, run.status))
        if write == "create_run":
            run = store.create_run(uuid.uuid4().hex, task.id, "failed", 1, error_code="x")
        elif write == "update_run":
            run = store.update_run(started.id, status="failed", finished_at=2, error_code="x")
        else:
            run = store.transition_starting_run(
                started, now=lambda: started.scheduled_at, status="failed", error_code="x"
            )
    assert run is not None
    assert seen == [(run.id, "failed")]


@pytest.mark.parametrize(
    ("user_id", "single_user", "agent_id", "card_user"),
    [
        (None, True, _AGENT_ID, "local"),
        (None, False, _AGENT_ID, None),
        ("alice", False, next(iter(PROACTIVE_AGENT_IDS)), None),
    ],
    ids=["single-user", "no-owner", "hidden-proactive-task"],
)
def test_card_owner(
    db_uri: str, user_id: str | None, single_user: bool, agent_id: str, card_user: str | None
) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    store.run_finished_listener = RunFailureNotifier(
        inbox, store, SqlAlchemyConversationStore(db_uri), single_user=single_user
    )
    task = _create_task(store, user_id=user_id, agent_id=agent_id)
    with account_checks_scope(False):
        store.create_run(uuid.uuid4().hex, task.id, "failed", 1, error_code="launch_failed")
    cards = {
        user: [i for i in inbox.list_for_user(user)[0] if i.topic == CARD_TOPIC]
        for user in ("alice", "local")
    }
    assert {user for user, items in cards.items() if items} == ({card_user} - {None})


def test_card_opened_by_another_replica_is_updated_not_duplicated(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    _session(conversations, SqlAlchemyPermissionStore(db_uri), {"alice": LEVEL_OWNER})
    sent: list[Any] = []
    notifier = RunFailureNotifier(
        inbox,
        store,
        conversations,
        single_user=False,
        send_message=lambda *message: sent.append(message),
    )
    task = _create_task(store)
    store.run_finished_listener = notifier
    with account_checks_scope(False):
        store.create_run(uuid.uuid4().hex, task.id, "failed", 1, error_code="first")
    misses = iter([None])
    real_lookup = inbox.get_by_dedupe_key
    # This replica's first lookup misses the card the other one just posted.
    inbox.get_by_dedupe_key = lambda *a: next(misses, None) or real_lookup(*a)  # type: ignore[method-assign]
    with account_checks_scope(False):
        store.create_run(uuid.uuid4().hex, task.id, "failed", 2, error_code="second")
    [card] = [i for i in inbox.list_for_user("alice")[0] if i.topic == CARD_TOPIC]
    assert "`second`" in card.body_md
    assert len(sent) == 1, "only the replica that opened the card tells the supervisor"


@pytest.mark.asyncio
async def test_threadsafe_sender_posts_from_a_worker_thread(caplog: Any) -> None:
    posted: list[tuple[str, str | None, str]] = []
    done = asyncio.Event()

    async def post(session_id: str, user_id: str | None, text: str) -> None:
        posted.append((session_id, user_id, text))
        done.set()
        if text == "fail":
            raise RuntimeError("runner gone")

    send = threadsafe_sender(post, asyncio.get_running_loop())
    await asyncio.to_thread(send, "s1", "alice", "hello")
    await asyncio.wait_for(done.wait(), 5)
    assert posted == [("s1", "alice", "hello")]
    done.clear()
    await asyncio.to_thread(send, "s1", "alice", "fail")
    await poll_until_async(lambda: "could not message supervisor session s1" in caplog.text)


def test_a_listener_error_never_fails_the_run_write(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    task = _create_task(store)

    def broken(_run: Any) -> None:
        raise RuntimeError("listener down")

    store.run_finished_listener = broken
    with account_checks_scope(False):
        run = store.create_run(uuid.uuid4().hex, task.id, "failed", 1, error_code="x")
    assert store.get_run(run.id) == run


def test_card_of_a_run_with_a_session_links_it(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    store.run_finished_listener = RunFailureNotifier(
        inbox, store, SqlAlchemyConversationStore(db_uri), single_user=False
    )
    task = _create_task(store)
    session_id = uuid.uuid4().hex
    with account_checks_scope(False):
        store.create_run(
            uuid.uuid4().hex, task.id, "failed", 1, conversation_id=session_id, error_code="x"
        )
    [card] = [i for i in inbox.list_for_user("alice")[0] if i.topic == CARD_TOPIC]
    assert card.source_session_id == session_id
    assert [(link["type"], link["ref"]) for link in card.links] == [("session", session_id)]


def test_concurrent_failures_reopen_a_closed_card_once(db_uri: str) -> None:
    """Two failures that both read the done card tell the supervisor once, not twice."""
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    _session(conversations, SqlAlchemyPermissionStore(db_uri), {"alice": LEVEL_OWNER})
    sent: list[Any] = []
    notifier = RunFailureNotifier(
        inbox, store, conversations, single_user=False, send_message=lambda *m: sent.append(m)
    )
    task = _create_task(store)
    with account_checks_scope(False):
        for status, at in (("failed", 1), ("succeeded", 2)):
            notifier(store.create_run(uuid.uuid4().hex, task.id, status, at, error_code="x"))
        runs = [
            store.create_run(uuid.uuid4().hex, task.id, "failed", at, error_code="offline")
            for at in (3, 4)
        ]
    assert len(sent) == 1 and _cards(inbox)[0].status == "done"
    both_read = threading.Barrier(2)
    lookup = inbox.get_by_dedupe_key

    def read_then_wait(*args: Any) -> Any:
        item = lookup(*args)
        both_read.wait(timeout=10)
        return item

    inbox.get_by_dedupe_key = read_then_wait  # type: ignore[method-assign]

    def notify(run: Any) -> None:
        with account_checks_scope(False):
            notifier(run)

    with ThreadPoolExecutor(2) as pool:
        list(pool.map(notify, runs))
    assert len(sent) == 2, "the reopening is told once"
    assert _cards(inbox)[0].status == "unread"


def test_card_and_message_show_the_error_redacted_and_bounded(db_uri: str) -> None:
    store = SqlAlchemyScheduledTaskStore(db_uri)
    inbox = SqlAlchemyInboxItemStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    _session(conversations, SqlAlchemyPermissionStore(db_uri), {"alice": LEVEL_OWNER})
    sent: list[Any] = []
    store.run_finished_listener = RunFailureNotifier(
        inbox, store, conversations, single_user=False, send_message=lambda *m: sent.append(m)
    )
    task = _create_task(store)
    token = "ghp_" + "a1B2" * 8
    error = (
        f"host owned by someone@example.com refused; Authorization: Bearer {token} "
        f"clone https://someone:hunter2@git.example.com/repo {'x' * 600}"
    )
    with account_checks_scope(False):
        store.create_run(uuid.uuid4().hex, task.id, "failed", 1, error=error, error_code="boom")
    [card] = _cards(inbox)
    [(_, _, message)] = sent
    for shown in (card.body_md, message):
        assert token not in shown and "hunter2" not in shown and "[REDACTED]" in shown
        assert "x" * 300 not in shown, "the error is cut to a short bound"
    detail = card.body_md.split("`boom`: ", 1)[1].split("\n", 1)[0]
    assert len(detail) <= 300 and detail.endswith("…")
    # The fixed code comes first; no email masker exists, and the card is the owner's own.
    assert card.body_md.index("`boom`") < card.body_md.index("someone@example.com")
