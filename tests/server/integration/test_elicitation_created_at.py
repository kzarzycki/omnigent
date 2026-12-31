"""Pending prompts carry the time they were posted, through the API and a restart."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import open_questions, question_answers
from omnigent.server.app import create_app
from omnigent.server.routes._sessions import question_cards
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import sqlalchemy_store as conversation_sqlalchemy_store
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.asyncio

_AGENT_ID = "0" * 31 + "a"
_FIRST = 1_700_000_000
_SECOND = _FIRST + 3600


class _Clock:
    now = _FIRST

    def __call__(self) -> int:
        return self.now


def _forget_process_state() -> None:
    pending_elicitations.reset_for_tests()
    question_answers.reset_for_tests()
    open_questions.reset_for_tests()


@pytest.fixture(autouse=True)
def _clean_state() -> Any:
    _forget_process_state()
    yield
    _forget_process_state()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    fake = _Clock()
    monkeypatch.setattr(question_cards, "now_epoch", fake)
    monkeypatch.setattr(pending_elicitations, "now_epoch", fake)
    return fake


@asynccontextmanager
async def _server(db_uri: str, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
    """A fresh app and stores over the same database, with no in-memory prompts."""
    _forget_process_state()
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
        yield http


def _session(db_uri: str, parent: str | None = None) -> str:
    if parent is None:
        SqlAlchemyAgentStore(db_uri).create(_AGENT_ID, "test-agent", f"{_AGENT_ID}/bundle")
    return (
        SqlAlchemyConversationStore(db_uri)
        .create_conversation(
            agent_id=_AGENT_ID,
            title="child" if parent else "parent",
            parent_conversation_id=parent,
            kind="sub_agent" if parent else "default",
        )
        .id
    )


async def _ask(client: httpx.AsyncClient, session_id: str) -> str:
    response = await client.post(
        f"/v1/sessions/{session_id}/questions",
        json={
            "questions": [{"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}]
        },
    )
    assert response.status_code == 200, response.text
    return response.json()["question_id"]


async def _times(client: httpx.AsyncClient, session_id: str) -> dict[str, int]:
    """Read ``created_at`` per prompt from the batch route, checking the snapshot agrees."""
    batch = await client.post(
        "/v1/sessions/pending-elicitations", json={"session_ids": [session_id]}
    )
    assert batch.status_code == 200, batch.text
    events = batch.json()["pending_elicitations"][session_id]
    times = {event["elicitation_id"]: event["created_at"] for event in events}
    snapshot = await client.get(f"/v1/sessions/{session_id}")
    assert snapshot.status_code == 200, snapshot.text
    body = snapshot.json()
    assert {e["elicitation_id"]: e["created_at"] for e in body["pending_elicitations"]} == times
    for question in body["pending_questions"]:
        assert question["created_at"] == times[question["question_id"]]
    return times


async def test_each_card_keeps_its_own_time_across_a_restart(
    db_uri: str, tmp_path: Path, clock: _Clock
) -> None:
    parent = _session(db_uri)
    child = _session(db_uri, parent)
    async with _server(db_uri, tmp_path) as client:
        first = await _ask(client, child)
        clock.now = _SECOND
        second = await _ask(client, child)
        expected = {first: _FIRST, second: _SECOND}
        assert await _times(client, child) == expected
        # The parent shows copies of the child's cards.
        assert await _times(client, parent) == expected
        one = await client.get(f"/v1/sessions/{child}/elicitations/{first}")
        assert one.json()["created_at"] == _FIRST

    clock.now = _SECOND + 3600
    async with _server(db_uri, tmp_path) as restarted:
        assert pending_elicitations.count_for(child) == 0
        assert await _times(restarted, child) == expected
        assert await _times(restarted, parent) == expected
        # Not the session's own activity time.
        session = SqlAlchemyConversationStore(db_uri).get_conversation(child)
        assert session is not None
        assert session.updated_at not in expected.values()


async def test_a_card_stored_without_a_time_is_not_given_a_made_up_one(
    db_uri: str, tmp_path: Path, clock: _Clock
) -> None:
    session_id = _session(db_uri)
    async with _server(db_uri, tmp_path) as client:
        question_id = await _ask(client, session_id)
    store = SqlAlchemyConversationStore(db_uri)
    session = store.get_conversation(session_id)
    assert session is not None
    card = dict(session.open_questions[question_id])
    del card["created_at"]
    store.add_open_question(session_id, question_id, card)

    async with _server(db_uri, tmp_path) as restarted:
        body = (await restarted.get(f"/v1/sessions/{session_id}")).json()
        assert "created_at" not in body["pending_elicitations"][0]
        assert body["pending_questions"][0]["created_at"] is None


async def test_session_activity_updates_do_not_change_card_created_at_or_order(
    db_uri: str, tmp_path: Path, clock: _Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(conversation_sqlalchemy_store, "now_epoch", clock)
    session_a = _session(db_uri)
    session_b = (
        SqlAlchemyConversationStore(db_uri)
        .create_conversation(agent_id=_AGENT_ID, title="session-b")
        .id
    )
    store = SqlAlchemyConversationStore(db_uri)
    async with _server(db_uri, tmp_path) as client:
        q_a = await _ask(client, session_a)
        q_b = await _ask(client, session_b)
        assert await _times(client, session_a) == {q_a: _FIRST}
        assert await _times(client, session_b) == {q_b: _FIRST}
        before_a = store.get_conversation(session_a)
        before_b = store.get_conversation(session_b)
        assert before_a is not None and before_b is not None
        assert before_a.updated_at == _FIRST
        assert before_b.updated_at == _FIRST

        # Simulate alternating active-session turns bumping updated_at on both sessions.
        clock.now = _SECOND
        store.update_conversation(session_a, title="session-a-turn-1")
        clock.now = _SECOND + 5
        store.update_conversation(session_b, title="session-b-turn-1")

        # Card created_at stays immutable and independent of session updated_at.
        assert await _times(client, session_a) == {q_a: _FIRST}
        assert await _times(client, session_b) == {q_b: _FIRST}
        conv_a = store.get_conversation(session_a)
        conv_b = store.get_conversation(session_b)
        assert conv_a is not None and conv_b is not None
        assert conv_a.updated_at == _SECOND
        assert conv_b.updated_at == _SECOND + 5
