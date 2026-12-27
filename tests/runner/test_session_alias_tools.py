"""Unit tests for session role alias validation, tool schemas, and runner dispatch."""

from __future__ import annotations

import json

import httpx
import pytest

from omnigent.runner.session_message import execute_message_tool
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas
from omnigent.server.feature_flags import FEATURES_ENV_VAR
from omnigent.spec.types import AgentSpec
from omnigent.tools.builtins.session_aliases import (
    is_role_alias,
    session_role_aliases_enabled,
    validate_role_alias,
)
from omnigent.tools.manager import ToolManager

_ALIAS_TOOLS = {
    "sys_session_alias_bind",
    "sys_session_alias_unbind",
    "sys_session_alias_resolve",
    "sys_session_alias_list",
    "sys_session_rebind",
}


@pytest.mark.parametrize(
    "alias",
    [
        "role:coordinator",
        "role:project-a-pm",
        "role:project_b_pm",
        "role:a",
        "  role:worker-1  ",
    ],
)
def test_validate_role_alias_accepts_valid_slugs(alias: str) -> None:
    cleaned = validate_role_alias(alias)
    assert cleaned == alias.strip()
    assert is_role_alias(alias)


@pytest.mark.parametrize(
    "bad_alias",
    [
        "",
        "coordinator",
        "role:",
        "role:-leading-dash",
        "role:_leading_underscore",
        "role:UpperCase",
        "role:has space",
        "role:has/slash",
        "role:" + "a" * 65,
        None,
        123,
    ],
)
def test_validate_role_alias_rejects_invalid_values(bad_alias: object) -> None:
    with pytest.raises(ValueError):
        validate_role_alias(bad_alias)


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
def test_native_harnesses_see_role_alias_tools_by_default(spec: AgentSpec | None) -> None:
    names = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}
    assert names >= _ALIAS_TOOLS


def test_every_agent_gets_role_alias_tools_by_default() -> None:
    names = {
        schema["function"]["name"]
        for schema in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    assert names >= _ALIAS_TOOLS


def test_role_alias_tools_omitted_when_feature_flag_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(FEATURES_ENV_VAR, "-session_role_aliases")
    assert not session_role_aliases_enabled()

    manager_names = {
        schema["function"]["name"]
        for schema in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    relay_names = {schema["name"] for schema in build_native_relay_tool_schemas(None)}

    assert manager_names.isdisjoint(_ALIAS_TOOLS)
    assert relay_names.isdisjoint(_ALIAS_TOOLS)


@pytest.mark.asyncio
async def test_execute_message_tool_accepts_role_alias_target() -> None:
    seen_paths: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(202, json={"queued": True, "resolved_session_id": "abc"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        raw = await execute_message_tool(
            {"session_id": "role:coordinator", "message": "status update"},
            client,
            "a" * 32,
        )

    assert json.loads(raw)["queued"] is True
    assert seen_paths == ["/v1/sessions/role:coordinator/events"]


@pytest.mark.asyncio
async def test_execute_message_tool_rejects_invalid_or_disabled_role_alias(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _req: httpx.Response(202, json={"queued": True})),
        base_url="http://server",
    ) as client:
        bad = json.loads(
            await execute_message_tool(
                {"session_id": "role:BAD SLUG", "message": "hello"},
                client,
                "a" * 32,
            )
        )
        assert bad["delivery"] == "refused"
        assert "role:<slug>" in bad["error"]

        monkeypatch.setenv(FEATURES_ENV_VAR, "-session_role_aliases")
        disabled = json.loads(
            await execute_message_tool(
                {"session_id": "role:coordinator", "message": "hello"},
                client,
                "a" * 32,
            )
        )
        assert disabled["delivery"] == "refused"
        assert "disabled" in disabled["error"].lower()


@pytest.mark.asyncio
async def test_execute_tool_sys_session_rebind_forwards_previous_session_id() -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    seen: list[tuple[str, str, dict[str, object]]] = []
    old_id = "1" * 32
    new_id = "2" * 32
    worker_id = "3" * 32

    def handle(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        seen.append((request.method, request.url.path, body))
        return httpx.Response(
            200,
            json={
                "alias": "role:coordinator",
                "old_session_id": body["previous_session_id"],
                "new_session_id": body["new_session_id"],
                "transferred_subscriptions": [worker_id],
                "deduplicated_subscriptions": [],
                "skipped_self_subscriptions": [],
                "superseded": True,
                "updated_at": 1700000000,
            },
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as client:
        raw = await execute_tool(
            tool_name="sys_session_rebind",
            arguments=json.dumps(
                {
                    "alias": "role:coordinator",
                    "new_session_id": new_id,
                    "previous_session_id": old_id,
                }
            ),
            conversation_id=old_id,
            server_client=client,
        )

    assert seen == [
        (
            "POST",
            "/v1/session-aliases/role:coordinator/rebind",
            {"new_session_id": new_id, "previous_session_id": old_id},
        )
    ]
    result = json.loads(raw)
    assert result["old_session_id"] == old_id
    assert result["new_session_id"] == new_id
    assert result["superseded"] is True
    assert result["transferred_subscriptions"] == [worker_id]
