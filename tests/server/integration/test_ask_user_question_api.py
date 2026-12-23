"""Server integration tests for sys_resolve_question self-dismiss and peer orchestration."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import pending_elicitations
from omnigent.server import open_questions, question_answers
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.feature_flags import FeatureFlags
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.integration.test_managed_startup_inputs import auth_app as auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)
from tests.server.integration.test_sessions_attribution import _bind_runner
from tests.server.integration.test_sessions_harness_override import _stub_late_runner_bind
from tests.server.integration.test_sessions_permissions import _create_session_as

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean_question_state(monkeypatch: pytest.MonkeyPatch, tmp_path) -> Any:
    monkeypatch.setenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", str(tmp_path / "admin-credentials"))
    monkeypatch.setenv("OMNIGENT_FEATURES", "")
    yield
    pending_elicitations.reset_for_tests()
    question_answers.reset_for_tests()
    open_questions.reset_for_tests()


@pytest.fixture
async def peer_sessions(auth_client: httpx.AsyncClient, auth_app, db_uri: str, monkeypatch):
    source = await _create_session_as(auth_client, "", "alice")
    target = await _create_session_as(auth_client, "", "alice")
    headers = {"X-Forwarded-Email": "alice", **_bind_runner(db_uri, source["id"])}
    auth_client.headers.update(headers)
    captured = _stub_late_runner_bind(monkeypatch)
    return source, target, captured


async def _ask(client: httpx.AsyncClient, session_id: str, question: str = "Proceed?") -> str:
    resp = await client.post(
        f"/v1/sessions/{session_id}/questions",
        json={
            "questions": [{"question": question, "options": [{"label": "Yes"}, {"label": "No"}]}]
        },
    )
    assert resp.status_code == 200, resp.text
    return resp.json()["question_id"]


async def _read_answer(
    client: httpx.AsyncClient, session_id: str, question_id: str
) -> dict[str, Any]:
    resp = await client.get(f"/v1/sessions/{session_id}/questions/{question_id}")
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_self_dismiss_succeeds_while_self_answer_is_strictly_refused(
    auth_client: httpx.AsyncClient, peer_sessions
) -> None:
    source, _, _ = peer_sessions
    question_id = await _ask(auth_client, source["id"], "Still needed?")

    # Self-answer must be strictly refused without clearing the card.
    answer_result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": source["id"],
                    "question_id": question_id,
                    "action": "answer",
                    "answers": {"Still needed?": "Yes"},
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert "error" in answer_result
    assert (await _read_answer(auth_client, source["id"], question_id))["status"] == "waiting"

    # Self-dismiss clears the moot card and records resolved_by_session, never answered.
    dismiss_result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": source["id"],
                    "question_id": question_id,
                    "action": "dismiss",
                    "note": "No longer needed",
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert dismiss_result == {"status": "resolved", "question_id": question_id}
    read_back = await _read_answer(auth_client, source["id"], question_id)
    assert read_back["status"] == "resolved_by_session"
    assert read_back["resolved_by"] == source["id"]
    assert read_back["action"] == "cancel"
    assert read_back["note"] == "No longer needed"


@pytest.mark.parametrize("action", ["dismiss", "answer"])
async def test_owned_peer_resolve_succeeds_under_orchestration_with_resolved_by_session(
    auth_client: httpx.AsyncClient, peer_sessions, db_uri: str, action: str
) -> None:
    source, target, _ = peer_sessions
    # Read-only sharing on source still permits orchestration.
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user("viewer")
    permissions.grant("viewer", source["id"], LEVEL_READ)

    question_id = await _ask(auth_client, target["id"], "Deploy?")
    args: dict[str, Any] = {
        "session_id": target["id"],
        "question_id": question_id,
        "action": action,
        "note": "Coordinator decision",
    }
    if action == "answer":
        args["answers"] = {"Deploy?": "Yes"}

    result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(args),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )
    assert result == {"status": "resolved", "question_id": question_id}

    read_back = await _read_answer(auth_client, target["id"], question_id)
    assert read_back["status"] == "resolved_by_session"
    assert read_back["status"] != "answered"
    assert read_back["resolved_by"] == source["id"]
    assert read_back["note"] == "Coordinator decision"
    if action == "answer":
        assert read_back["choices"] == {"Deploy?": "Yes"}


@pytest.mark.parametrize(
    "scenario",
    [
        "edit_shared_caller",
        "cross_owner_target",
        "cross_owner_admin",
        "orchestration_disabled",
        "missing_runner_token",
        "mismatched_source_header",
    ],
)
async def test_peer_resolve_question_refuses_unauthorized_callers(
    auth_client: httpx.AsyncClient, auth_app, peer_sessions, db_uri: str, scenario: str
) -> None:
    source, target, _ = peer_sessions
    permissions = SqlAlchemyPermissionStore(db_uri)

    if scenario == "edit_shared_caller":
        permissions.ensure_user("bob")
        permissions.grant("bob", source["id"], LEVEL_EDIT)
    elif scenario in ("cross_owner_target", "cross_owner_admin"):
        bob_session = await _create_session_as(auth_client, "", "bob")
        permissions.grant("alice", bob_session["id"], LEVEL_EDIT)
        if scenario == "cross_owner_admin":
            permissions.set_admin("alice", True)
        target = bob_session
    elif scenario == "orchestration_disabled":
        auth_app.state.feature_flags = FeatureFlags()
    elif scenario == "missing_runner_token":
        auth_client.headers.pop(RUNNER_TUNNEL_TOKEN_HEADER, None)

    question_id = await _ask(auth_client, target["id"], "Approve?")
    headers = {ORCHESTRATION_SOURCE_HEADER: source["id"]}
    if scenario == "mismatched_source_header":
        other = await _create_session_as(auth_client, "", "alice")
        headers = {ORCHESTRATION_SOURCE_HEADER: other["id"]}
        # Bind runner to other too so require_orchestration_source passes and mismatch check fires.
        from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

        store = SqlAlchemyConversationStore(db_uri)
        store.set_runner_id(other["id"], store.get_conversation(source["id"]).runner_id)

    resp = await auth_client.post(
        f"/v1/sessions/{source['id']}/questions/{question_id}/resolve",
        headers=headers,
        json={"session_id": target["id"], "action": "dismiss"},
    )
    assert resp.status_code in (400, 403), resp.text
    assert (await _read_answer(auth_client, target["id"], question_id))["status"] == "waiting"


async def test_read_answer_reads_an_owned_peer_card_and_refuses_another_users(
    auth_client: httpx.AsyncClient, peer_sessions, db_uri: str
) -> None:
    """A coordinator reads its own user's sibling card; another user's stays hidden."""
    source, target, _ = peer_sessions
    question_id = await _ask(auth_client, target["id"], "Merge?")

    async def read(session_id: str | None, qid: str) -> dict[str, Any]:
        args: dict[str, Any] = {"question_id": qid}
        if session_id is not None:
            args["session_id"] = session_id
        return json.loads(
            await execute_tool(
                tool_name="sys_read_answer",
                arguments=json.dumps(args),
                server_client=auth_client,
                conversation_id=source["id"],
            )
        )

    # Without session_id the card is looked up on the caller, which never asked it.
    assert (await read(None, question_id))["status"] == "unknown"
    assert await read(target["id"], question_id) == {
        "question_id": question_id,
        "status": "waiting",
    }
    assert (await read(target["id"], "question_nope"))["status"] == "unknown"

    # Bob's card, shared with alice at edit level: the fleet read is refused.
    permissions = SqlAlchemyPermissionStore(db_uri)
    bob_session = await _create_session_as(auth_client, "", "bob")
    permissions.grant("alice", bob_session["id"], LEVEL_EDIT)
    bob_question = await _ask(auth_client, bob_session["id"], "Bob's call?")
    refused = await read(bob_session["id"], bob_question)
    assert "403" in refused["error"]
    assert "waiting" not in json.dumps(refused)
    # The asking session's own read, with no source header, is unchanged.
    assert (await _read_answer(auth_client, bob_session["id"], bob_question))["status"] == (
        "waiting"
    )


@pytest.mark.parametrize("key", ["id", "question", "header"])
async def test_resolve_question_matches_answers_by_id_text_or_header(
    auth_client: httpx.AsyncClient, peer_sessions, key: str
) -> None:
    source, target, _ = peer_sessions
    question = {
        "id": "rollout",
        "question": "Which rollout should we use?",
        "header": "Rollout plan",
        "options": [{"label": "Canary (Recommended)"}, {"label": "All at once"}],
    }
    asked = await auth_client.post(
        f"/v1/sessions/{target['id']}/questions", json={"questions": [question]}
    )
    assert asked.status_code == 200, asked.text
    question_id = asked.json()["question_id"]

    result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": target["id"],
                    "question_id": question_id,
                    "action": "answer",
                    "answers": {question[key]: "Canary (Recommended)"},
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )

    assert result == {"status": "resolved", "question_id": question_id}
    read_back = await _read_answer(auth_client, target["id"], question_id)
    assert read_back["choices"] == {"Rollout plan": "Canary (Recommended)"}


@pytest.mark.parametrize("key", ['"Merge #5184"', "'Merge #5184'", "q0", "0", '"q0"'])
async def test_resolve_question_accepts_quoted_and_index_answer_keys(
    auth_client: httpx.AsyncClient, peer_sessions, key: str
) -> None:
    source, target, _ = peer_sessions
    question = {
        "question": "Should we merge it?",
        "header": "Merge #5184",
        "options": [{"label": "Yes (Recommended)"}, {"label": "No"}],
    }
    asked = await auth_client.post(
        f"/v1/sessions/{target['id']}/questions", json={"questions": [question]}
    )
    assert asked.status_code == 200, asked.text
    question_id = asked.json()["question_id"]

    result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": target["id"],
                    "question_id": question_id,
                    "action": "answer",
                    "answers": {key: "Yes (Recommended)"},
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )

    assert result == {"status": "resolved", "question_id": question_id}
    read_back = await _read_answer(auth_client, target["id"], question_id)
    assert read_back["choices"] == {"Merge #5184": "Yes (Recommended)"}


@pytest.mark.parametrize(
    "answers",
    [
        {"Rollout": "Yes"},
        {"Proceed?": "Yes", "Rollout": "Yes"},
        {"q1": "Yes"},
        {'"Rollout"': "Yes"},
        {'"Proceed?': "Yes"},
    ],
)
async def test_resolve_question_refuses_an_unknown_answer_key_and_keeps_the_card(
    auth_client: httpx.AsyncClient, peer_sessions, answers: dict[str, str]
) -> None:
    source, target, _ = peer_sessions
    question_id = await _ask(auth_client, target["id"])

    result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": target["id"],
                    "question_id": question_id,
                    "action": "answer",
                    "answers": answers,
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )

    assert "match no question" in result["error"]
    assert (await _read_answer(auth_client, target["id"], question_id))["status"] == "waiting"


@pytest.mark.parametrize("answers", [{"q0": "Yes", "Proceed?": "No"}, {"q0": "Yes", "0": "No"}])
async def test_resolve_question_refuses_two_keys_for_one_question(
    auth_client: httpx.AsyncClient, peer_sessions, answers: dict[str, str]
) -> None:
    source, target, _ = peer_sessions
    question_id = await _ask(auth_client, target["id"])

    result = json.loads(
        await execute_tool(
            tool_name="sys_resolve_question",
            arguments=json.dumps(
                {
                    "session_id": target["id"],
                    "question_id": question_id,
                    "action": "answer",
                    "answers": answers,
                }
            ),
            server_client=auth_client,
            conversation_id=source["id"],
        )
    )

    assert "another key already answers" in result["error"] or "same question" in result["error"]
    assert (await _read_answer(auth_client, target["id"], question_id))["status"] == "waiting"
