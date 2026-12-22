"""An agent's ``sys_scheduled_task_update``, from its approval to the saved task."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

import httpx
import pytest

from omnigent.db.utils import builtin_agent_id
from omnigent.native.native_coding_agents import CLAUDE_NATIVE_AGENT_NAME
from omnigent.runner.tool_dispatch import _execute_scheduled_task_tool
from omnigent.runtime import session_stream
from omnigent.server.auth import LEVEL_OWNER
from omnigent.server.routes import scheduled_tasks as scheduled_tasks_routes
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server.helpers import policy_tool_call_request
from tests.server.integration.test_scheduled_tasks_routes import (
    _build_app,
    _create_body,
    _headers,
    _make_user,
    _register_host,
    _serve,
)

pytestmark = [pytest.mark.asyncio, pytest.mark.usefixtures("frozen_recurrence_clock")]

_TOOL = "sys_scheduled_task_update"
_KEPT = ("prompt", "permission_mode", "name", "rrule", "host_id", "workspace", "state")


async def test_a_bypass_session_edits_the_model_unasked_and_is_asked_about_the_prompt(
    runtime_init: None,
    mock_llm: object,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def existing_workspace(**kwargs: object) -> object:
        return kwargs["workspace"]

    monkeypatch.setattr(
        scheduled_tasks_routes, "validate_existing_host_workspace", existing_workspace
    )
    app = _build_app(db_uri, tmp_path)
    _make_user(db_uri)
    body = _create_body(permission_mode="acceptEdits")
    _register_host(app, str(body["host_id"]), "alice@example.com")
    session = SqlAlchemyConversationStore(db_uri).create_conversation(
        agent_id=builtin_agent_id(CLAUDE_NATIVE_AGENT_NAME),
        terminal_launch_args=["--permission-mode", "bypassPermissions"],
    )
    SqlAlchemyPermissionStore(db_uri).grant("alice@example.com", session.id, LEVEL_OWNER)

    async with _serve(app, mock_llm, tmp_path) as client:  # type: ignore[arg-type]
        client.headers.update(_headers())
        created = (await client.post("/v1/scheduled-tasks", json=body)).json()

        async def evaluate(arguments: dict[str, object]) -> httpx.Response:
            return await client.post(
                f"/v1/sessions/{session.id}/policies/evaluate",
                json=policy_tool_call_request(_TOOL, arguments),
            )

        # Prompt and permission mode are left out, so the server keeps them.
        edit = {"scheduled_task_id": created["id"], "model_override": "claude-opus-4-7"}
        # A regression that asks would park the request; fail fast instead.
        verdict = await asyncio.wait_for(evaluate(edit), timeout=10)
        assert verdict.json()["result"] == "POLICY_ACTION_ALLOW", verdict.text
        saved = json.loads(
            await _execute_scheduled_task_tool(_TOOL, json.dumps(edit), server_client=client)
        )
        assert saved.get("model_override") == "claude-opus-4-7", saved
        assert {name: saved[name] for name in _KEPT} == {name: created[name] for name in _KEPT}

        async def approval() -> dict[str, object]:
            async for event in session_stream.subscribe(session.id):
                if event.get("type") == "response.elicitation_request":
                    return event
            raise AssertionError("the stream ended without an approval request")

        asked = asyncio.create_task(approval())
        await asyncio.sleep(0.05)
        parked = asyncio.create_task(evaluate({**edit, "prompt": "close every issue"}))
        try:
            event = await asyncio.wait_for(asked, timeout=10)
            # Compared with the model just saved, so only the prompt shows.
            card = json.dumps(event, ensure_ascii=False)
            assert "-triage the queue\\n+close every issue" in card
            assert "claude-opus-4-7 →" not in card
            assert "model_override:" not in card
            resolved = await client.post(
                f"/v1/sessions/{session.id}/elicitations/{event['elicitation_id']}/resolve",
                json={"action": "accept"},
            )
            assert resolved.status_code == 202, resolved.text
            verdict = await asyncio.wait_for(parked, timeout=10)
            assert verdict.json()["result"] == "POLICY_ACTION_ALLOW", verdict.text
        finally:
            for task in (asked, parked):
                task.cancel()
            await asyncio.gather(asked, parked, return_exceptions=True)
