"""Scheduled-task changes proposed by an agent, from the tool call to the owner's decision."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runtime import pending_elicitations
from omnigent.server import open_questions, question_answers
from omnigent.server.auth import LEVEL_EDIT, LEVEL_OWNER, LEVEL_READ
from omnigent.server.routes import scheduled_tasks as scheduled_tasks_routes
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.server.integration.test_scheduled_tasks_routes import (
    _build_app,
    _create_body,
    _headers,
    _make_user,
    _register_host,
    _serve,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("frozen_recurrence_clock")]

_CREATE = "sys_scheduled_task_create"
_UPDATE = "sys_scheduled_task_update"
_BATCH = "sys_scheduled_task_propose_batch"
_BOB = "bob@example.com"
_NEW_TASK = {
    "name": "weekly report",
    "prompt": "write the report",
    "rrule": "FREQ=WEEKLY;BYDAY=FR;BYHOUR=9;BYMINUTE=0",
    "agent_id": builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
    "permission_mode": "acceptEdits",
}


class _Server:
    """One running server, and the session whose agent proposes changes on it."""

    def __init__(self, client: httpx.AsyncClient, session_id: str, posted: list[str]) -> None:
        self.client = client
        self.session_id = session_id
        self.posted = posted

    async def call(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any]:
        response = await self.client.post(
            f"/v1/sessions/{self.session_id}/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            },
        )
        assert response.status_code == 200, response.text
        return json.loads(response.json()["result"]["content"][0]["text"])

    async def decide(
        self, question_id: str, choice: str | None = "Approve", **headers: str
    ) -> httpx.Response:
        """Answer the card with *choice*, or dismiss it for ``None``."""
        body: dict[str, Any] = {"action": "decline"}
        if choice is not None:
            question = (await self.card(question_id))["question"]
            body = {"action": "accept", "content": {question: choice}}
        return await self.client.post(
            f"/v1/sessions/{self.session_id}/elicitations/{question_id}/resolve",
            json=body,
            headers=headers,
        )

    async def card(self, question_id: str) -> dict[str, Any]:
        session = (await self.client.get(f"/v1/sessions/{self.session_id}")).json()
        event = next(
            e for e in session["pending_elicitations"] if e["elicitation_id"] == question_id
        )
        return event["params"]["ask_user_question"]["questions"][0]

    async def open_cards(self) -> list[str]:
        session = (await self.client.get(f"/v1/sessions/{self.session_id}")).json()
        return [event["elicitation_id"] for event in session["pending_elicitations"]]

    async def read_answer(self, question_id: str) -> dict[str, Any]:
        path = f"/v1/sessions/{self.session_id}/questions/{question_id}"
        return (await self.client.get(path)).json()

    async def add_task(self, **fields: object) -> dict[str, Any]:
        body = _create_body(permission_mode="acceptEdits", **fields)
        response = await self.client.post("/v1/scheduled-tasks", json=body)
        assert response.status_code == 200, response.text
        return response.json()

    async def task(self, task_id: str) -> dict[str, Any]:
        return (await self.client.get(f"/v1/scheduled-tasks/{task_id}")).json()

    async def tasks(self) -> list[dict[str, Any]]:
        return (await self.client.get("/v1/scheduled-tasks")).json()["scheduled_tasks"]


ServeFactory = Callable[..., Any]


@pytest.fixture()
def serve(
    runtime_init: None,
    mock_llm: object,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> ServeFactory:
    """Start a server on the test's database; a second start keeps only what is stored."""

    async def existing_workspace(**kwargs: object) -> object:
        return kwargs["workspace"]

    monkeypatch.setattr(
        scheduled_tasks_routes, "validate_existing_host_workspace", existing_workspace
    )
    _make_user(db_uri)
    _make_user(db_uri, _BOB)

    def session(mode: str) -> str:
        created = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
            terminal_launch_args=["--permission-mode", mode],
        )
        SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", created.id, LEVEL_OWNER)
        return created.id

    @asynccontextmanager
    async def start(
        *, session_id: str | None = None, mode: str = "bypassPermissions"
    ) -> AsyncIterator[_Server]:
        pending_elicitations.reset_for_tests()
        open_questions.reset_for_tests()
        question_answers.reset_for_tests()
        app = _build_app(db_uri, tmp_path)
        _register_host(app, str(_create_body()["host_id"]), "alice@example.com")
        posted: list[str] = []

        async def post_message(_session_id: str, _user_id: str | None, text: str) -> None:
            posted.append(text)

        # Delivery to a live runner is the question cards' own, covered with them.
        app.state.post_server_message = post_message
        async with _serve(app, mock_llm, tmp_path) as client:  # type: ignore[arg-type]
            client.headers.update(_headers())
            yield _Server(client, session_id or session(mode), posted)

    return start


async def test_an_escalating_update_waits_through_a_restart_until_the_owner_approves(
    serve: ServeFactory,
) -> None:
    async with serve() as first:
        task = await first.add_task()
        proposed = await first.call(
            _UPDATE, {"scheduled_task_id": task["id"], "prompt": "close every issue"}
        )
        assert proposed["status"] == "pending_approval", proposed
        assert proposed["proposal_id"].startswith("proposal_")
        assert (await first.task(task["id"]))["prompt"] == "triage the queue"
        question_id = proposed["question_id"]

    async with serve(session_id=first.session_id) as second:
        card = await second.card(question_id)
        assert "-triage the queue\n+close every issue" in card["question"]
        assert "seconds" not in card["question"]
        waiting = await second.read_answer(question_id)
        assert (waiting["status"], waiting["proposal"]["status"]) == ("waiting", "pending")

        response = await second.decide(question_id)
        assert response.status_code == 202, response.text
        assert (await second.task(task["id"]))["prompt"] == "close every issue"

        answer = await second.read_answer(question_id)
        assert answer["status"] == "answered"
        assert answer["choices"] == {"Scheduled tasks": "Approve"}
        assert answer["proposal"] == {
            "proposal_id": proposed["proposal_id"],
            "status": "applied",
            "items": [
                {
                    "action": "update",
                    "scheduled_task_id": task["id"],
                    "name": "nightly triage",
                    "fields": ["prompt"],
                    "status": "applied",
                }
            ],
        }
        [message] = second.posted
        choice, result = message.splitlines()
        assert choice == f"[answer to {question_id}] Scheduled tasks: Approve"
        assert json.loads(result.removeprefix(f"[answer to {question_id}] ")) == answer["proposal"]
        assert await second.open_cards() == []


async def test_a_create_waits_and_is_saved_as_its_own_request_would_be(
    serve: ServeFactory,
) -> None:
    async with serve() as server:
        proposed = await server.call(_CREATE, {**_NEW_TASK, "project_name": " Reports "})
        assert proposed["status"] == "pending_approval", proposed
        assert await server.tasks() == []
        question = (await server.card(proposed["question_id"]))["question"]
        assert "+write the report" in question
        assert "| permission_mode | - | ` acceptEdits ` |" in question

        assert (await server.decide(proposed["question_id"])).status_code == 202
        [task] = await server.tasks()
        assert {name: task[name] for name in _NEW_TASK} == _NEW_TASK
        projects = (await server.client.get("/v1/projects")).json()["data"]
        assert [(p["id"], p["name"]) for p in projects] == [(task["project_id"], "Reports")]


@pytest.mark.parametrize("choice", ["Decline", "Approve only the first", None])
async def test_any_other_answer_changes_nothing(serve: ServeFactory, choice: str | None) -> None:
    async with serve() as server:
        task = await server.add_task()
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "permission_mode": "bypassPermissions"}
        )
        assert (await server.decide(proposed["question_id"], choice)).status_code == 202
        assert await server.task(task["id"]) == task
        answer = await server.read_answer(proposed["question_id"])
        assert answer["proposal"]["status"] == "declined"
        assert '"status": "declined"' in server.posted[0]


async def test_only_the_owner_on_the_card_can_approve(serve: ServeFactory, db_uri: str) -> None:
    async with serve() as server:
        task = await server.add_task()
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "prompt": "close every issue"}
        )
        question_id = proposed["question_id"]
        SqlAlchemyPermissionStore(db_uri).grant(_BOB, server.session_id, LEVEL_EDIT)
        parent = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
        )
        SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", parent.id, LEVEL_OWNER)

        # A collaborator who may answer the session's other cards.
        assert (await server.decide(question_id, **_headers(_BOB))).status_code == 403
        assert (await server.decide(question_id, None, **_headers(_BOB))).status_code == 403
        # The owner's agent, over each route that takes an answer.
        source = {ORCHESTRATION_SOURCE_HEADER: server.session_id}
        assert (await server.decide(question_id, **source)).status_code in (400, 403)
        event = {
            "type": "approval",
            "data": {
                "elicitation_id": question_id,
                "action": "accept",
                "content": {(await server.card(question_id))["question"]: "Approve"},
            },
        }
        events = f"/v1/sessions/{server.session_id}/events"
        assert (await server.client.post(events, json=event, headers=source)).status_code == 403
        for resolver in (server.session_id, parent.id):
            resolved = await server.client.post(
                f"/v1/sessions/{resolver}/questions/{question_id}/resolve",
                json={
                    "session_id": server.session_id,
                    "action": "answer",
                    "answers": {"Scheduled tasks": "Approve"},
                },
                headers={ORCHESTRATION_SOURCE_HEADER: resolver},
            )
            assert resolved.status_code in (400, 403), resolved.text

        assert await server.task(task["id"]) == task
        assert await server.open_cards() == [question_id]
        # The owner's own approval event applies it; no runner is there to be told.
        delivered = await server.client.post(events, json=event)
        assert "changes are applied" in delivered.json()["error"]["message"], delivered.text
        assert (await server.task(task["id"]))["prompt"] == "close every issue"


async def test_a_parent_session_cannot_approve_its_sub_agents_proposal(
    serve: ServeFactory, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    agent_id = builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME)
    parent = store.create_conversation(agent_id=agent_id)
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", parent.id, LEVEL_OWNER)
    child = store.create_conversation(
        agent_id=agent_id,
        kind="sub_agent",
        title="helper",
        parent_conversation_id=parent.id,
        terminal_launch_args=["--permission-mode", "bypassPermissions"],
    )
    async with serve(session_id=child.id) as server:
        task = await server.add_task()
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "prompt": "close every issue"}
        )
        question_id = proposed["question_id"]
        answered = await server.client.post(
            f"/v1/sessions/{parent.id}/questions/{question_id}/resolve",
            json={
                "session_id": child.id,
                "action": "answer",
                "answers": {"Scheduled tasks": "Approve"},
            },
        )
        assert answered.status_code == 400
        assert "dismiss a scheduled-task proposal" in answered.json()["error"]["message"]
        assert await server.open_cards() == [question_id]
        assert await server.task(task["id"]) == task

        # The owner of the parent is the owner of the sub-agent's proposal.
        assert (await server.decide(question_id)).status_code == 202
        assert (await server.task(task["id"]))["prompt"] == "close every issue"


async def test_a_session_can_withdraw_its_own_proposal(serve: ServeFactory) -> None:
    async with serve() as server:
        task = await server.add_task()
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "prompt": "close every issue"}
        )
        response = await server.client.post(
            f"/v1/sessions/{server.session_id}/questions/{proposed['question_id']}/resolve",
            json={"session_id": server.session_id, "action": "dismiss"},
        )
        assert response.status_code == 202, response.text
        answer = await server.read_answer(proposed["question_id"])
        assert (answer["status"], answer["proposal"]["status"]) == (
            "resolved_by_session",
            "declined",
        )
        assert await server.task(task["id"]) == task


async def test_a_batch_shows_one_card_and_applies_every_change(serve: ServeFactory) -> None:
    async with serve() as server:
        first = await server.add_task(name="first")
        second = await server.add_task(name="second")
        same = await server.add_task(name="same")
        proposed = await server.call(
            _BATCH,
            {
                "updates": [
                    {"scheduled_task_id": first["id"], "timezone": "UTC"},
                    {"scheduled_task_id": second["id"], "prompt": "close every issue"},
                    {"scheduled_task_id": same["id"], "name": "same"},
                ],
                "creates": [_NEW_TASK],
            },
        )
        assert proposed["status"] == "pending_approval", proposed
        assert await server.open_cards() == [proposed["question_id"]]
        question = (await server.card(proposed["question_id"]))["question"]
        assert "| ` first ` | timezone | ` America/Los_Angeles ` | ` UTC ` |" in question
        assert "-triage the queue\n+close every issue" in question
        assert "` weekly report ` (new)" in question
        # The unchanged task and the settings that stay are left out.
        assert "same" not in question
        assert "/repo" not in question

        assert (await server.decide(proposed["question_id"])).status_code == 202
        saved = {task["name"]: task for task in await server.tasks()}
        assert saved["first"]["timezone"] == "UTC"
        assert saved["second"]["prompt"] == "close every issue"
        assert saved["weekly report"]["prompt"] == "write the report"
        answer = await server.read_answer(proposed["question_id"])
        assert [item["status"] for item in answer["proposal"]["items"]] == ["applied"] * 3


async def test_a_batch_of_non_escalating_updates_is_applied_without_a_card(
    serve: ServeFactory,
) -> None:
    async with serve() as server:
        first = await server.add_task(name="first")
        second = await server.add_task(name="second")
        updates = [
            {"scheduled_task_id": first["id"], "model_override": "claude-opus-4-7"},
            {"scheduled_task_id": second["id"], "state": "paused"},
        ]
        result = await server.call(_BATCH, {"updates": updates})
        assert result["status"] == "applied", result
        assert (await server.task(first["id"]))["model_override"] == "claude-opus-4-7"
        assert (await server.task(second["id"]))["state"] == "paused"

        # One escalating change puts the whole batch on the card.
        updates = [
            {"scheduled_task_id": first["id"], "name": "renamed"},
            {"scheduled_task_id": second["id"], "state": "active"},
        ]
        assert (await server.call(_BATCH, {"updates": updates}))["status"] == "pending_approval"
        assert (await server.task(first["id"]))["name"] == "first"


async def test_a_batch_in_an_asking_session_always_waits_for_the_card(
    serve: ServeFactory,
) -> None:
    async with serve(mode="default") as server:
        task = await server.add_task()
        rename = {"scheduled_task_id": task["id"], "name": "renamed"}
        assert (await server.call(_BATCH, {"updates": [rename]}))["status"] == "pending_approval"
        assert await server.task(task["id"]) == task


async def test_a_change_to_any_task_since_the_proposal_applies_none_of_them(
    serve: ServeFactory,
) -> None:
    async with serve() as server:
        first = await server.add_task(name="first")
        second = await server.add_task(name="second")
        proposed = await server.call(
            _BATCH,
            {
                "updates": [
                    {"scheduled_task_id": first["id"], "prompt": "one"},
                    {"scheduled_task_id": second["id"], "prompt": "two"},
                ]
            },
        )
        # Within the same second, so updated_at could not tell.
        edited = await server.client.patch(
            f"/v1/scheduled-tasks/{second['id']}", json={"timezone": "UTC"}
        )
        assert edited.status_code == 200, edited.text
        assert (await server.decide(proposed["question_id"])).status_code == 202
        proposal = (await server.read_answer(proposed["question_id"]))["proposal"]
        assert proposal["status"] == "conflict"
        assert [item["status"] for item in proposal["items"]] == ["not_applied", "conflict"]
        assert (await server.task(first["id"]))["prompt"] == "triage the queue"
        assert (await server.task(second["id"]))["prompt"] == "triage the queue"


async def test_an_edit_racing_the_approval_is_refused_on_the_locked_row(
    serve: ServeFactory, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async with serve() as server:
        task = await server.add_task()
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "prompt": "close every issue"}
        )
        update = SqlAlchemyScheduledTaskStore.update
        raced = False

        def racing_update(self: Any, task_id: str, **fields: Any) -> Any:
            nonlocal raced
            if not raced:
                raced = True
                update(self, task_id, workspace="/elsewhere")
            return update(self, task_id, **fields)

        monkeypatch.setattr(SqlAlchemyScheduledTaskStore, "update", racing_update)
        assert (await server.decide(proposed["question_id"])).status_code == 202
        assert raced
        proposal = (await server.read_answer(proposed["question_id"]))["proposal"]
        assert proposal["status"] == "conflict"
        assert (await server.task(task["id"]))["prompt"] == "triage the queue"


async def test_approval_does_not_let_an_agent_move_a_shared_automation(
    serve: ServeFactory, db_uri: str
) -> None:
    async with serve() as server:
        task = await server.add_task()
        SqlAlchemyPermissionStore(db_uri).grant_for_scheduled_task(_BOB, task["id"], LEVEL_READ)
        proposed = await server.call(
            _UPDATE, {"scheduled_task_id": task["id"], "workspace": "/elsewhere"}
        )
        assert (await server.decide(proposed["question_id"])).status_code == 202
        proposal = (await server.read_answer(proposed["question_id"]))["proposal"]
        assert proposal["status"] == "failed"
        assert "shared automation" in proposal["items"][0]["error"]
        assert (await server.task(task["id"]))["workspace"] == "/repo"


async def test_a_batch_naming_a_task_the_owner_does_not_own_proposes_nothing(
    serve: ServeFactory,
) -> None:
    async with serve() as server:
        mine = await server.add_task()
        host = _create_body()["host_id"]
        assert host is not None
        body = _create_body(execution_target="connected_host", host_id=None, workspace=None)
        body = {name: value for name, value in body.items() if value is not None}
        created = await server.client.post(
            "/v1/scheduled-tasks", json=body, headers=_headers(_BOB)
        )
        assert created.status_code == 200, created.text
        for foreign in (created.json()["id"], "0" * 32):
            result = await server.call(
                _BATCH,
                {
                    "updates": [
                        {"scheduled_task_id": mine["id"], "name": "renamed"},
                        {"scheduled_task_id": foreign, "name": "taken"},
                    ]
                },
            )
            assert "change 2" in result["error"], result
            assert "triage" not in result["error"]
        assert await server.open_cards() == []
        assert await server.task(mine["id"]) == mine


@pytest.mark.parametrize(
    ("arguments", "problem"),
    [
        ({}, "between 1 and"),
        ({"creates": [_NEW_TASK] * 21}, "between 1 and"),
        ({"creates": [{**_NEW_TASK, "rrule": "FREQ=SECONDLY"}]}, "change 1"),
        ({"creates": [{**_NEW_TASK, "source_session_id": "x"}]}, "'source_session_id'"),
        ({"creates": [{**_NEW_TASK, "session_mode": "sometimes"}]}, "session_mode"),
        ({"creates": [{"name": "no prompt"}]}, "Missing review fields"),
    ],
)
async def test_changes_that_could_never_be_applied_are_refused_before_review(
    serve: ServeFactory, arguments: dict[str, Any], problem: str
) -> None:
    async with serve() as server:
        result = await server.call(_BATCH, arguments)
        assert problem in result["error"], result
        assert await server.open_cards() == []


async def test_an_undelivered_decision_is_delivered_again_but_applied_once(
    serve: ServeFactory,
) -> None:
    async with serve() as server:
        proposed = await server.call(_CREATE, _NEW_TASK)
        question_id = proposed["question_id"]
        state = server.client._transport.app.state  # type: ignore[attr-defined]
        deliver = state.post_server_message

        async def offline(*_args: object) -> None:
            raise httpx.ConnectError("runner offline")

        state.post_server_message = offline
        undelivered = await server.decide(question_id)
        assert undelivered.status_code == 500
        assert "changes are applied" in undelivered.json()["error"]["message"]
        assert await server.open_cards() == [question_id]
        assert len(await server.tasks()) == 1

        state.post_server_message = deliver
        # The first decision stands, whatever the second click says.
        assert (await server.decide(question_id, "Decline")).status_code == 202
        assert len(await server.tasks()) == 1
        assert "Scheduled tasks: Approve" in server.posted[0]
        assert '"status": "applied"' in server.posted[0]


async def test_a_crash_while_applying_is_reported_and_never_applied_again(
    serve: ServeFactory, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Crash(BaseException):
        pass

    async def crash(*_args: object, **_kwargs: object) -> None:
        raise Crash

    async with serve() as server:
        question_id = (await server.call(_CREATE, _NEW_TASK))["question_id"]
        with monkeypatch.context() as patch:
            patch.setattr("omnigent.server.scheduled_task_proposals._apply", crash)
            with pytest.raises(BaseException):  # noqa: B017
                await server.decide(question_id)

    async with serve(session_id=server.session_id) as server:
        assert (await server.decide(question_id)).status_code == 202
        proposal = (await server.read_answer(question_id))["proposal"]
        assert proposal["status"] == "failed"
        assert "sys_scheduled_task_list" in proposal["error"]
        assert await server.tasks() == []
