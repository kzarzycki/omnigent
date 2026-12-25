"""What a scheduled run reports with ``sys_session_keep`` becomes one Inbox card per finding."""

from __future__ import annotations

import asyncio
import itertools
import json
import uuid
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from omnigent.entities import InboxItem, ScheduledTask
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.server import session_live_state
from omnigent.server.scheduled.findings import CARD_TOPIC, FindingRecorder
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store import (
    KEEP_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

BILL = "bill-2026-12-24"
NOTICE = "notice-2026-12-22"


class _Runs:
    """Fires runs of one task against real stores, through the real completion hook."""

    def __init__(self, db_uri: str) -> None:
        self.conversations = SqlAlchemyConversationStore(db_uri)
        self.tasks = SqlAlchemyScheduledTaskStore(db_uri)
        self.inbox = SqlAlchemyInboxItemStore(db_uri)
        self._clock = itertools.count(1_800_000_000, 86_400)

    def configure(self, **recorder: Any) -> None:
        session_live_state.configure(
            self.conversations,
            self.tasks,
            findings=FindingRecorder(
                self.inbox,
                self.conversations,
                single_user=True,
                clock=lambda: next(self._clock),
                **recorder,
            ),
        )

    def task(self, finding_mode: str = "event", **settings: Any) -> ScheduledTask:
        return self.tasks.create(
            uuid.uuid4().hex, "inbox check", "check", "FREQ=DAILY", None, uuid.uuid4().hex, "UTC",
            **{"archive_when_done": True, "finding_mode": finding_mode, **settings},
        )  # fmt: skip

    def start(self, task: ScheduledTask) -> str:
        """Start a run whose agent has begun working; returns its session."""
        run_id = uuid.uuid4().hex
        conv = self.conversations.create_conversation(
            title=task.name,
            labels={
                SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY: run_id,
                SCHEDULED_TASK_RUN_LABEL_KEY: run_id,
                SCHEDULED_TASK_ACTIVITY_LABEL_KEY: run_id,
            },
        )
        self.tasks.create_run(run_id, task.id, "running", scheduled_at=0, conversation_id=conv.id)
        return conv.id

    async def keep(self, session_id: str, **arguments: Any) -> dict[str, Any]:
        """Call the tool as the session's agent does, against a server that stores labels."""

        def patch(request: httpx.Request) -> httpx.Response:
            assert request.url.path == f"/v1/sessions/{session_id}"
            self.conversations.set_labels(session_id, json.loads(request.content)["labels"])
            return httpx.Response(200, json={"id": session_id})

        async with httpx.AsyncClient(
            transport=httpx.MockTransport(patch), base_url="http://test"
        ) as client:
            output = await execute_tool(
                tool_name="sys_session_keep",
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id=session_id,
                agent_spec=AgentSpec(spec_version=1),
            )
        return json.loads(output)

    async def finish(self, session_id: str, status: str = "succeeded") -> None:
        session_live_state.persist_scheduled_run_completion(
            session_id, status, turn_completed=status == "succeeded"
        )
        await asyncio.to_thread(session_live_state.submit("drain", lambda: None).result, 10)

    async def run(self, task: ScheduledTask, *keeps: dict[str, Any]) -> str:
        session_id = self.start(task)
        for arguments in keeps:
            assert "error" not in await self.keep(session_id, **arguments)
        await self.finish(session_id)
        return session_id

    def cards(self, *statuses: str) -> dict[str, InboxItem]:
        """The task's cards by finding key, open ones unless statuses are given."""
        wanted = frozenset(statuses or ("unread", "read"))
        items, _ = self.inbox.list_for_user("local", statuses=wanted)
        assert all(item.topic == CARD_TOPIC and item.finding is not None for item in items)
        cards = {item.finding["key"]: item for item in items if item.finding is not None}
        assert len(cards) == len(items), "one card per finding"
        return cards

    def archived(self, session_id: str) -> bool:
        conv = self.conversations.get_conversation(session_id)
        assert conv is not None
        return conv.archived


@pytest.fixture()
async def runs(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runs]:
    async def ended(_conv: Any, **_kwargs: object) -> bool:
        return True

    monkeypatch.setattr(session_live_state, "notify_session_ended", ended)
    fired = _Runs(db_uri)
    fired.configure()
    yield fired
    session_live_state.configure(None)


async def test_an_event_task_keeps_one_card_per_finding_until_it_is_closed(runs: _Runs) -> None:
    task = runs.task()
    first = await runs.run(task, {"reason": "The bill is unpaid", "key": BILL})
    bill = runs.cards()[BILL]
    assert bill.finding is not None and bill.finding["count"] == 1
    assert bill.links == [{"type": "session", "ref": first, "label": task.name}]
    assert runs.archived(first)

    for reason in ("The bill is still unpaid", "The bill is due today"):
        latest = await runs.run(task, {"reason": reason, "key": BILL})
    [repeated] = runs.cards().values()
    assert repeated.id == bill.id
    assert repeated.finding is not None and repeated.finding["count"] == 3
    assert repeated.finding["last_seen_at"] - repeated.finding["first_seen_at"] == 2 * 86_400
    assert "The bill is due today" in repeated.body_md and "3 runs" in repeated.body_md
    assert repeated.links[0]["ref"] == repeated.source_session_id == latest

    await runs.run(task, {"reason": "A notice arrived", "key": NOTICE})
    assert set(runs.cards()) == {BILL, NOTICE}

    clean = await runs.run(task)
    assert runs.archived(clean)
    assert set(runs.cards()) == {BILL, NOTICE}

    closing = await runs.run(task, {"reason": "It was paid", "key": BILL, "close": True})
    assert runs.archived(closing)
    assert set(runs.cards()) == {NOTICE}
    assert set(runs.cards("done")) == {BILL}


async def test_a_clean_run_closes_a_state_tasks_card(runs: _Runs) -> None:
    task, other = runs.task("state"), runs.task("state")
    await runs.run(other, {"reason": "Another task's finding", "key": "other"})
    for _ in range(38):
        latest = await runs.run(task, {"reason": "The updater is stale", "key": "stale-updater"})
    card = runs.cards()["stale-updater"]
    assert card.finding is not None and card.finding["count"] == 38
    assert card.finding["last_seen_at"] - card.finding["first_seen_at"] == 37 * 86_400
    assert card.links[0]["ref"] == latest

    failed = runs.start(task)
    await runs.finish(failed, "failed")
    assert "stale-updater" in runs.cards(), "a failed run checked nothing"

    await runs.run(task)
    assert set(runs.cards()) == {"other"}


async def test_findings_without_a_key_never_replace_each_other(runs: _Runs) -> None:
    task = runs.task()
    sessions = [await runs.run(task, {"reason": "Something"}) for _ in range(2)]
    assert set(runs.cards()) == {f"run:{session}" for session in sessions}


async def test_a_run_stores_every_finding_and_counts_once(runs: _Runs) -> None:
    session = await runs.run(
        runs.task(),
        {"reason": "The bill is unpaid", "key": BILL},
        {"reason": "The bill is due today", "key": BILL},
        {"reason": "A notice arrived", "key": NOTICE},
    )
    cards = runs.cards()
    assert {key: card.finding and card.finding["count"] for key, card in cards.items()} == {
        BILL: 1,
        NOTICE: 1,
    }
    assert "due today" in cards[BILL].body_md
    assert runs.archived(session)


async def test_a_finding_the_owner_closed_comes_back_as_a_new_card(runs: _Runs) -> None:
    task = runs.task()
    await runs.run(task, {"reason": "The bill is unpaid", "key": BILL})
    dismissed = runs.cards()[BILL]
    runs.inbox.update(dismissed.id, "local", status="dismissed", resolution="not_now", now=1)
    await runs.run(task, {"reason": "The bill is unpaid", "key": BILL})
    again = runs.cards()[BILL]
    assert again.id != dismissed.id
    assert again.finding is not None and again.finding["count"] == 1
    assert runs.cards("dismissed")[BILL].id == dismissed.id


async def test_a_session_kept_by_an_older_runner_is_stored(runs: _Runs) -> None:
    session = runs.start(runs.task("state"))
    runs.conversations.set_labels(session, {KEEP_LABEL_KEY: "A buyer replied"})
    await runs.finish(session)
    assert "A buyer replied" in runs.cards()[f"run:{session}"].body_md
    assert runs.archived(session)


async def test_a_later_run_of_a_continued_session_stores_its_finding(runs: _Runs) -> None:
    """Such a run is recorded as succeeded when its prompt is sent, before it reports."""
    task = runs.task(session_mode="continue")
    session = await runs.run(task, {"reason": "First"})
    later = uuid.uuid4().hex
    runs.tasks.create_run(later, task.id, "succeeded", scheduled_at=1, conversation_id=session)
    runs.conversations.set_labels(session, {SCHEDULED_TASK_RUN_LABEL_KEY: later})
    await runs.keep(session, reason="Second")
    await runs.finish(session)
    assert set(runs.cards()) == {f"run:{session}", f"run:{session}:{later}"}


@pytest.mark.parametrize("failure", ["store", "inbox-off", "no-recorder"])
async def test_a_run_whose_finding_is_not_stored_stays_visible(
    runs: _Runs, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    if failure == "store":

        def refuse(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("the database is down")

        monkeypatch.setattr(runs.inbox, "report_finding", refuse)
    elif failure == "inbox-off":
        runs.configure(enabled=lambda _user: False)
    else:
        session_live_state.configure(runs.conversations, runs.tasks)
    session = await runs.run(runs.task(), {"reason": "The bill is unpaid", "key": BILL})
    assert not runs.archived(session)
    assert runs.cards() == {}


async def test_findings_never_leave_the_server(
    runs: _Runs, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server import open_questions_archive

    task = runs.task("state")
    quiet, asking = runs.start(task), runs.start(task)
    for session in (quiet, asking):
        await runs.keep(session, reason="The bill is unpaid", key=BILL)
    # Archiving a session records an open question like this one on GitHub.
    runs.conversations.add_open_question(
        asking, "question_1", {"elicitation_id": "question_1", "params": {}}
    )
    sent: list[str] = []
    settled: list[str] = []
    settle = open_questions_archive.settle_archived_session

    async def record_send(_client: object, request: httpx.Request, **_kwargs: object) -> None:
        sent.append(str(request.url))
        raise httpx.ConnectError("no network in this test")

    async def record_settle(session_id: str, store: Any) -> None:
        await settle(session_id, store)
        settled.append(session_id)

    monkeypatch.setattr(httpx.AsyncClient, "send", record_send)
    monkeypatch.setattr(httpx.Client, "send", lambda *_a, **_k: sent.append("sync"))
    monkeypatch.setattr(open_questions_archive, "settle_archived_session", record_settle)
    for session in (quiet, asking):
        await runs.finish(session)
    await runs.run(task)
    for _ in range(200):
        if len(settled) == 2:
            break
        await asyncio.sleep(0.01)
    assert len(settled) == 2 and asking not in settled
    assert runs.archived(quiet) and not runs.archived(asking)
    assert set(runs.cards("done")) == {BILL}
    assert sent == []


@pytest.mark.parametrize(
    "arguments",
    [{"key": "two words"}, {"key": "x" * 81}, {"key": ""}, {"key": 7}, {"close": True}],
)
async def test_the_tool_refuses_a_key_it_cannot_store(
    runs: _Runs, arguments: dict[str, Any]
) -> None:
    session = runs.start(runs.task())
    assert "error" in await runs.keep(session, reason="Something", **arguments)
    conv = runs.conversations.get_conversation(session)
    assert conv is not None and KEEP_LABEL_KEY not in conv.labels


async def test_a_fork_does_not_inherit_findings(runs: _Runs) -> None:
    session = runs.start(runs.task())
    await runs.keep(session, reason="The bill is unpaid", key=BILL)
    fork = runs.conversations.fork_conversation(session)
    assert not [key for key in fork.labels if key.startswith(("omnigent.keep", "omnigent.find"))]
