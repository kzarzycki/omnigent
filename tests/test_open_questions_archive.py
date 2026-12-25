"""Ask metadata on question cards, and open cards when their session is archived."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runner.tool_dispatch import _ask_user_question_via_rest, execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import open_questions, open_questions_archive, question_answers
from omnigent.server.app import create_app
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions import orchestration
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import MAX_OPEN_QUESTIONS
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

pytestmark = pytest.mark.asyncio

_AGENT_ID = "0" * 31 + "a"


class _GitHub:
    """Fake GitHub issues API: ``issues`` by number, recorded comments and labels."""

    def __init__(self) -> None:
        self.issues: dict[int, dict[str, Any]] = {}
        self.comments: dict[int, list[str]] = {}
        self.labels: dict[int, list[str]] = {}
        self.fail_writes = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        assert parts[:4] == ["repos", "acme", "widgets", "issues"], request.url.path
        number = int(parts[4])
        if request.method == "GET":
            issue = self.issues.get(number)
            return httpx.Response(200, json=issue) if issue else httpx.Response(404)
        if self.fail_writes:
            return httpx.Response(403)
        body = json.loads(request.content)
        if parts[5] == "comments":
            self.comments.setdefault(number, []).append(body["body"])
        else:
            self.labels.setdefault(number, []).extend(body["labels"])
        return httpx.Response(201, json={})


@pytest.fixture(autouse=True)
def _clean_question_state() -> Any:
    yield
    pending_elicitations.reset_for_tests()
    question_answers.reset_for_tests()
    open_questions.reset_for_tests()
    open_questions_archive.configure(None)


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    SqlAlchemyAgentStore(db_uri).create(_AGENT_ID, "test-agent", f"{_AGENT_ID}/bundle")
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
async def client(db_uri: str, tmp_path: Path) -> AsyncIterator[httpx.AsyncClient]:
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


@pytest.fixture
def github(client: httpx.AsyncClient) -> _GitHub:
    # After the app: create_app configures the module too.
    fake = _GitHub()
    open_questions_archive.configure(None, transport=httpx.MockTransport(fake.handle))
    return fake


def _session(
    store: SqlAlchemyConversationStore,
    parent: str | None = None,
    labels: dict[str, str] | None = None,
) -> str:
    conversation = store.create_conversation(
        agent_id=_AGENT_ID,
        title=f"s-{parent}" if parent else "s",
        parent_conversation_id=parent,
        kind="sub_agent" if parent else "default",
    )
    if labels:
        store.set_labels(conversation.id, labels)
    return conversation.id


async def _ask(
    client: httpx.AsyncClient, session_id: str, ask: dict[str, str] | None = None
) -> str:
    body: dict[str, Any] = {
        "questions": [{"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}]
    }
    if ask is not None:
        body["ask"] = ask
    response = await client.post(f"/v1/sessions/{session_id}/questions", json=body)
    assert response.status_code == 200, response.text
    return response.json()["question_id"]


async def _archive(store: SqlAlchemyConversationStore, session_id: str) -> None:
    """Archive and run the deferred archive teardown now."""
    store.update_conversation(session_id, archived=True)
    await orchestration._archive_stop(session_id, store, None, None)


async def _snapshot(client: httpx.AsyncClient, session_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


async def _assert_dismissed(
    client: httpx.AsyncClient, store: Any, session_id: str, question_id: str
) -> None:
    assert store.get_conversation(session_id).open_questions == {}
    assert pending_elicitations.count_for(session_id) == 0
    response = await client.get(f"/v1/sessions/{session_id}/questions/{question_id}")
    answer = response.json()
    assert (answer["status"], answer["note"]) == ("resolved_by_session", "session_archived")
    assert answer["action"] == "cancel"


def _assert_held_by(store: Any, session_id: str, question_id: str) -> None:
    card = store.get_conversation(session_id).open_questions[question_id]
    assert "target_session_id" not in card["params"]
    assert pending_elicitations.count_for(session_id) == 1


async def test_ask_metadata_round_trips_and_is_absent_when_omitted(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore
) -> None:
    session, plain = _session(store), _session(store)
    ask = {"kind": "approval", "blocked_ref": "acme/widgets#7", "done_check": "gh pr view 7"}
    question_id = await _ask(client, session, ask)
    await _ask(client, plain)

    stored = store.get_conversation(session).open_questions[question_id]
    assert stored["params"]["ask_user_question"]["ask"] == {**ask, "urgency": "normal"}
    snapshot = await _snapshot(client, session)
    assert snapshot["pending_questions"][0]["ask"] == {**ask, "urgency": "normal"}
    assert len(snapshot["pending_elicitations"]) == 1
    assert pending_elicitations.count_for(session) == 1
    assert "ask" not in (await _snapshot(client, plain))["pending_questions"][0]


@pytest.mark.parametrize(
    "ask",
    [
        "approval",
        {"kind": "chore"},
        {"urgency": "now"},
        {"blocked_ref": ""},
        {"blocked_ref": "x" * 201},
        {"owner": "me"},
    ],
)
async def test_malformed_ask_metadata_is_refused(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, ask: Any
) -> None:
    session = _session(store)
    response = await client.post(
        f"/v1/sessions/{session}/questions",
        json={
            "questions": [{"question": "Q?", "options": [{"label": "a"}, {"label": "b"}]}],
            "ask": ask,
        },
    )
    assert response.status_code == 400, response.text
    assert store.get_conversation(session).open_questions == {}


@pytest.mark.parametrize("ask", [None, {"kind": "decision", "urgency": "urgent"}])
async def test_the_runner_forwards_ask_only_when_given(ask: dict[str, str] | None) -> None:
    sent: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(json.loads(request.content))
        return httpx.Response(200, json={"question_id": "question_1", "status": "waiting"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://test"
    ) as server:
        args: dict[str, Any] = {"questions": []} if ask is None else {"questions": [], "ask": ask}
        await _ask_user_question_via_rest(args, "conv_1", server)

    assert sent == [args]


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        ({"blocked_ref": "acme/app#42"}, {"blocked_ref": "acme/app#42", "urgency": "normal"}),
        (
            {
                "blocked_ref": "acme/app#42",
                "ask": {"kind": "approval", "blocked_ref": "session", "urgency": "urgent"},
            },
            {"kind": "approval", "blocked_ref": "acme/app#42", "urgency": "urgent"},
        ),
        (
            {"ask": {"blocked_ref": "session"}},
            {"blocked_ref": "session", "urgency": "normal"},
        ),
        (
            {"blocked_ref": " ", "ask": {"kind": "decision"}},
            {"kind": "decision", "urgency": "normal"},
        ),
        ({"blocked_ref": ""}, None),
        ({}, None),
    ],
    ids=["set", "wins-over-ask", "ask-only", "blank-keeps-ask", "empty", "omitted"],
)
async def test_the_tools_blocked_ref_is_stored_and_returned(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    args: dict[str, Any],
    expected: dict[str, str] | None,
) -> None:
    session = _session(store)
    questions = [{"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}]
    output = await execute_tool(
        tool_name="sys_ask_user_question",
        arguments=json.dumps({"questions": questions, **args}),
        server_client=client,
        conversation_id=session,
        agent_spec=AgentSpec(spec_version=1),
    )
    question_id = json.loads(output)["question_id"]

    stored = store.get_conversation(session).open_questions[question_id]
    snapshot = await _snapshot(client, session)
    elicitation = snapshot["pending_elicitations"][0]["params"]["ask_user_question"]
    assert stored["params"]["ask_user_question"].get("ask") == expected
    assert elicitation.get("ask") == expected
    assert snapshot["pending_questions"][0].get("ask") == expected


@pytest.mark.parametrize(
    "extra", [{"blocked_ref": 42}, {"blocked_ref": "acme/app#42", "ask": "x"}]
)
async def test_the_tool_reports_a_malformed_blocked_ref_or_ask(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, extra: dict[str, Any]
) -> None:
    session = _session(store)
    questions = [{"question": "Ship it?", "options": [{"label": "Yes"}, {"label": "No"}]}]
    output = await _ask_user_question_via_rest({"questions": questions, **extra}, session, client)
    assert "returned 400" in json.loads(output)["error"]
    assert store.get_conversation(session).open_questions == {}


async def test_a_childs_card_moves_to_its_live_parent_and_is_answered_there(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub
) -> None:
    root = _session(store)
    parent = _session(store, root)
    child = _session(store, parent)
    question_id = await _ask(client, child, {"kind": "decision"})

    await _archive(store, child)

    _assert_held_by(store, parent, question_id)
    assert store.get_conversation(child).open_questions == {}
    assert pending_elicitations.count_for(child) == 0
    mirror = store.get_conversation(root).open_questions[question_id]
    assert mirror["params"]["target_session_id"] == parent
    snapshot = await _snapshot(client, parent)
    assert [q["question_id"] for q in snapshot["pending_questions"]] == [question_id]
    assert snapshot["pending_questions"][0]["ask"]["kind"] == "decision"

    sent: list[str] = []

    async def post(text: str) -> None:
        sent.append(text)

    await orchestration._answer_question(
        parent, question_id, {"action": "accept", "content": {"Ship it?": "Yes"}}, store, post
    )
    assert f"Asked by archived session {child}: Ship it?" in sent[0]
    assert "Ship it?: Yes" in sent[0]
    assert store.get_conversation(root).open_questions == {}


@pytest.mark.parametrize(
    "labels",
    [{"omni.role": "pm", "omni.repos": "gadgets,widgets"}, {"omni.role": "cos"}],
    ids=["repo-manager", "chief-of-staff"],
)
async def test_a_card_with_no_live_parent_moves_to_the_coordinator(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    github: _GitHub,
    labels: dict[str, str],
) -> None:
    github.issues[7] = {"state": "open"}
    _session(store, labels={"omni.role": "pm", "omni.repos": "other"})
    coordinator = _session(store, labels=labels)
    parent = _session(store)
    child = _session(store, parent)
    question_id = await _ask(client, child, {"blocked_ref": "acme/widgets#7"})
    store.update_conversation(parent, archived=True)

    await _archive(store, child)

    _assert_held_by(store, coordinator, question_id)
    assert store.get_conversation(parent).open_questions == {}
    assert github.comments == {}


async def test_a_full_coordinator_passes_the_card_on(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub
) -> None:
    coordinator = _session(store, labels={"omni.role": "cos"})
    manager = _session(store, labels={"omni.role": "pm", "omni.repos": "widgets"})
    for _ in range(MAX_OPEN_QUESTIONS):
        await _ask(client, manager)
    github.issues[7] = {"state": "open"}
    session = _session(store)
    question_id = await _ask(client, session, {"blocked_ref": "acme/widgets#7"})

    await _archive(store, session)

    _assert_held_by(store, coordinator, question_id)


async def test_an_orphaned_card_is_recorded_on_its_open_issue_then_dismissed(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub
) -> None:
    github.issues[7] = {"state": "open"}
    session = _session(store)
    question_id = await _ask(client, session, {"blocked_ref": "acme/widgets#7"})

    await _archive(store, session)

    assert github.labels == {7: ["loop:hold"]}
    [comment] = github.comments[7]
    assert "Ship it? [Yes / No]" in comment and session in comment
    await _assert_dismissed(client, store, session, question_id)


async def test_an_orphaned_card_on_a_pr_is_recorded_on_the_pr_and_its_issue(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub
) -> None:
    github.issues[9] = {"state": "open", "pull_request": {}, "body": "Closes #7, fixes #8"}
    github.issues[7] = {"state": "open"}
    github.issues[8] = {"state": "closed"}
    session = _session(store)
    question_id = await _ask(client, session, {"blocked_ref": "acme/widgets#9"})

    await _archive(store, session)

    assert github.labels == {9: ["loop:hold"], 7: ["loop:hold"]}
    assert set(github.comments) == {9, 7}
    await _assert_dismissed(client, store, session, question_id)


@pytest.mark.parametrize("why", ["write-fails", "unreadable", "ticket-id", "not-admin"])
async def test_a_card_that_cannot_be_recorded_stays(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub, why: str
) -> None:
    if why != "unreadable":
        github.issues[7] = {"state": "open"}
    github.fail_writes = why == "write-fails"
    if why == "not-admin":

        class _NoAdmins:
            def is_admin(self, user_id: str) -> bool:
                return False

        open_questions_archive.configure(
            _NoAdmins(),  # type: ignore[arg-type]
            transport=httpx.MockTransport(github.handle),
        )
    session = _session(store)
    ref = "TICKET-12" if why == "ticket-id" else "acme/widgets#7"
    question_id = await _ask(client, session, {"blocked_ref": ref})

    await _archive(store, session)

    assert question_id in store.get_conversation(session).open_questions
    assert github.comments == {} and github.labels == {}


@pytest.mark.parametrize("ref", ["acme/widgets#7", "session", None])
async def test_a_settled_or_session_local_card_is_dismissed(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    github: _GitHub,
    ref: str | None,
) -> None:
    github.issues[7] = {"state": "closed"}
    if ref is not None:
        _session(store, labels={"omni.role": "cos"})
    parent = _session(store)
    # With no blocked_ref, a card is only session-local when nothing can take it.
    session = _session(store, parent if ref is not None else None)
    question_id = await _ask(client, session, {"blocked_ref": ref} if ref else None)

    await _archive(store, session)

    await _assert_dismissed(client, store, session, question_id)
    assert store.get_conversation(parent).open_questions == {}
    assert github.comments == {}


async def test_archiving_over_the_api_settles_cards_after_the_undo_grace(
    client: httpx.AsyncClient,
    store: SqlAlchemyConversationStore,
    github: _GitHub,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sessions_routes, "_ARCHIVE_STOP_UNDO_GRACE_S", 0)
    session = _session(store)
    await _ask(client, session)

    response = await client.patch(f"/v1/sessions/{session}", json={"archived": True})
    assert response.status_code == 200, response.text

    async with asyncio.timeout(10):
        while store.get_conversation(session).open_questions:
            await asyncio.sleep(0.05)


async def test_an_undone_archive_leaves_the_card(
    client: httpx.AsyncClient, store: SqlAlchemyConversationStore, github: _GitHub
) -> None:
    session = _session(store)
    question_id = await _ask(client, session)

    await orchestration._archive_stop(session, store, None, None)

    assert question_id in store.get_conversation(session).open_questions
