"""A scheduled run whose agent never started is hidden, and its task shows as failing."""

from __future__ import annotations

import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from omnigent.entities import ScheduledTask
from omnigent.server import session_live_state
from omnigent.server.scheduled.findings import FindingRecorder
from omnigent.server.scheduled.run_reconciler import (
    STALE_RUN_MAX_AGE_SECONDS,
    force_fail_stale_runs,
)
from omnigent.stores.conversation_store import (
    KEEP_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


class _Stores:
    def __init__(self, db_uri: str) -> None:
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.tasks = SqlAlchemyScheduledTaskStore(db_uri)
        self.inbox = SqlAlchemyInboxItemStore(db_uri)

    def run(
        self, *, session_mode: str = "new", labels: dict[str, str] | None = None
    ) -> tuple[ScheduledTask, str, str]:
        """A running run of a new task, in a session with a worktree; its agent did nothing."""
        task = self.tasks.create(
            uuid.uuid4().hex, "nightly", "check", "FREQ=DAILY", None, uuid.uuid4().hex, "UTC",
            session_mode=session_mode,
        )  # fmt: skip
        run_id = uuid.uuid4().hex
        conv = self.conversations.create_conversation(
            workspace="/repo-worktrees/nightly",
            git_branch="nightly",
            labels={
                SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: run_id,
                SCHEDULED_TASK_RUN_LABEL_KEY: run_id,
                **(labels or {}),
            },
        )
        fired_at = int(time.time()) - STALE_RUN_MAX_AGE_SECONDS
        self.tasks.create_run(
            run_id, task.id, "running",
            scheduled_at=fired_at, fired_at=fired_at, conversation_id=conv.id,
        )  # fmt: skip
        return task, run_id, conv.id

    def archived(self, session_id: str) -> bool:
        conv = self.conversations.get_conversation(session_id)
        assert conv is not None
        return conv.archived


@pytest.fixture()
def stores(db_uri: str) -> Iterator[_Stores]:
    stores = _Stores(db_uri)
    session_live_state.configure(
        stores.conversations,
        stores.tasks,
        findings=FindingRecorder(stores.inbox, stores.conversations, single_user=True),
    )
    # The server sets this at startup, so every path that fails a run reaches it.
    stores.tasks.run_finished_listener = session_live_state.settle_failed_run
    yield stores
    session_live_state.configure(None)


def _turn_fails(stores: _Stores, run_id: str, session_id: str) -> None:
    session_live_state.persist_scheduled_run_completion(
        session_id, "failed", error_code="runner_disconnected", error="dropped"
    )
    session_live_state.submit("drain", lambda: None).result(timeout=10)


def _launch_fails(stores: _Stores, run_id: str, session_id: str) -> None:
    stores.tasks.update_run(run_id, status="failed", finished_at=1, error_code="launch_failed")


def _goes_stale(stores: _Stores, run_id: str, session_id: str) -> None:
    run = stores.tasks.get_run(run_id)
    assert run is not None
    force_fail_stale_runs(stores.tasks, [run])


@pytest.mark.parametrize("fail", [_turn_fails, _launch_fails, _goes_stale])
def test_a_run_that_never_started_is_archived_and_its_task_shows_failed(
    stores: _Stores, monkeypatch: pytest.MonkeyPatch, fail: Any
) -> None:
    from omnigent.server.routes import sessions

    removed: list[object] = []

    async def remove(**kwargs: object) -> None:
        removed.append(kwargs)

    monkeypatch.setattr(sessions, "_remove_session_worktree_best_effort", remove)
    task, run_id, session_id = stores.run()
    before = stores.conversations.get_conversation(session_id)
    fail(stores, run_id, session_id)

    assert stores.archived(session_id)
    assert stores.tasks.list_latest_run_status_for_tasks([task.id]) == {task.id: "failed"}
    saved = stores.tasks.get(task.id)
    assert saved is not None and saved.state == "active"
    # Reversible: the worktree is left alone and the session comes back whole.
    assert removed == []
    restored = stores.conversations.update_conversation(session_id, archived=False)
    assert before is not None and restored is not None and not restored.archived
    assert (restored.workspace, restored.git_branch) == (before.workspace, before.git_branch)


@pytest.mark.parametrize(
    "guard",
    [
        "agent-worked",
        "kept",
        "open-question",
        "pending-prompt",
        "continued-task",
        "owners-session",
    ],
)
def test_a_failed_run_with_something_to_read_stays_visible(stores: _Stores, guard: str) -> None:
    task, run_id, session_id = stores.run(
        session_mode="continue" if guard == "continued-task" else "new"
    )
    conversations = stores.conversations
    if guard == "agent-worked":
        conversations.set_labels(session_id, {SCHEDULED_TASK_ACTIVITY_LABEL_KEY: run_id})
    elif guard == "kept":
        conversations.set_labels(session_id, {KEEP_LABEL_KEY: "read this"})
    elif guard == "open-question":
        conversations.add_open_question(session_id, "question_1", {"elicitation_id": "question_1"})
    elif guard == "pending-prompt":
        conversations.set_pending_elicitation_count(session_id, 1)
    elif guard == "owners-session":
        conversations.delete_label(session_id, SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY)
    _turn_fails(stores, run_id, session_id)
    assert not stores.archived(session_id)
    assert stores.tasks.list_latest_run_status_for_tasks([task.id]) == {task.id: "failed"}


def test_a_failed_run_still_stores_what_it_reported(stores: _Stores) -> None:
    _, run_id, session_id = stores.run(labels={"omnigent.finding.bill": "keep:unpaid"})
    _turn_fails(stores, run_id, session_id)
    [card], _ = stores.inbox.list_for_user("local")
    assert card.finding is not None and card.finding["key"] == "bill"
    conv = stores.conversations.get_conversation(session_id)
    assert conv is not None and "omnigent.finding.bill" not in conv.labels
