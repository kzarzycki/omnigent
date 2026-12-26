"""Runner schema, spec-gate, and dispatch tests for sys_session_stop & resolve_elicitation."""

from __future__ import annotations

import json
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

from omnigent.errors import OmnigentError
from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import (
    _NATIVE_RELAY_BUILTIN_TOOLS,
    build_native_relay_tool_schemas,
    execute_tool,
)
from omnigent.spec.parser import parse as parse_agent_spec
from omnigent.spec.types import AgentSpec
from omnigent.tools.manager import ToolManager


def test_session_control_tools_in_native_relay_registry() -> None:
    assert "sys_session_stop" in _NATIVE_RELAY_BUILTIN_TOOLS
    assert "sys_session_resolve_elicitation" in _NATIVE_RELAY_BUILTIN_TOOLS


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
def test_session_stop_advertised_while_resolve_elicitation_stays_off_by_default(
    spec: AgentSpec | None,
) -> None:
    relay_names = {s["name"] for s in build_native_relay_tool_schemas(spec)}
    assert "sys_session_stop" in relay_names
    assert "sys_session_resolve_elicitation" not in relay_names
    if spec is not None:
        assert spec.agent_elicitation_resolution is False
        mgr_names = {s["function"]["name"] for s in ToolManager(spec).get_tool_schemas()}
        assert "sys_session_stop" in mgr_names
        assert "sys_session_resolve_elicitation" not in mgr_names


def test_agent_elicitation_resolution_opt_in_registers_tool_and_parses_yaml(
    tmp_path: Path,
) -> None:
    spec = AgentSpec(spec_version=1, agent_elicitation_resolution=True)
    mgr_schemas = {s["function"]["name"]: s for s in ToolManager(spec).get_tool_schemas()}
    assert "sys_session_resolve_elicitation" in mgr_schemas
    params = mgr_schemas["sys_session_resolve_elicitation"]["function"]["parameters"]
    assert params["required"] == ["session_id", "elicitation_id", "action"]
    assert params["properties"]["action"]["enum"] == ["accept", "decline", "cancel"]
    assert params["additionalProperties"] is False

    relay_names = {s["name"] for s in build_native_relay_tool_schemas(spec)}
    assert "sys_session_resolve_elicitation" in relay_names

    # YAML parsing: default false, explicit true, and invalid non-boolean rejected.
    default_dir = tmp_path / "default"
    default_dir.mkdir()
    (default_dir / "config.yaml").write_text("spec_version: 1\nname: plain\n", encoding="utf-8")
    assert parse_agent_spec(default_dir).agent_elicitation_resolution is False

    opt_in_dir = tmp_path / "opt-in"
    opt_in_dir.mkdir()
    (opt_in_dir / "config.yaml").write_text(
        "spec_version: 1\nname: coord\nagent_elicitation_resolution: true\n",
        encoding="utf-8",
    )
    assert parse_agent_spec(opt_in_dir).agent_elicitation_resolution is True

    bad_dir = tmp_path / "bad"
    bad_dir.mkdir()
    (bad_dir / "config.yaml").write_text(
        "spec_version: 1\nname: bad\nagent_elicitation_resolution: 'yes'\n",
        encoding="utf-8",
    )
    with pytest.raises(OmnigentError, match="agent_elicitation_resolution"):
        parse_agent_spec(bad_dir)


@pytest.mark.asyncio
async def test_session_stop_interrupt_and_stop_modes() -> None:
    requests: list[tuple[str, dict[str, object], str | None]] = []
    source_id = uuid4().hex
    target_id = uuid4().hex

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(
            (
                request.url.path,
                json.loads(request.content),
                request.headers.get(ORCHESTRATION_SOURCE_HEADER),
            )
        )
        return httpx.Response(202, json={"queued": False, "delivered": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        interrupted = json.loads(
            await execute_tool(
                tool_name="sys_session_stop",
                arguments=json.dumps({"session_id": target_id}),
                server_client=client,
                conversation_id=source_id,
            )
        )
        stopped = json.loads(
            await execute_tool(
                tool_name="sys_session_stop",
                arguments=json.dumps({"session_id": target_id, "mode": "stop"}),
                server_client=client,
                conversation_id=source_id,
            )
        )

    assert interrupted == {
        "session_id": target_id,
        "mode": "interrupt",
        "stopped": True,
        "status": "interrupted",
    }
    assert stopped == {
        "session_id": target_id,
        "mode": "stop",
        "stopped": True,
        "status": "stopped",
    }
    assert requests == [
        (f"/v1/sessions/{target_id}/events", {"type": "interrupt", "data": {}}, source_id),
        (f"/v1/sessions/{target_id}/events", {"type": "stop_session", "data": {}}, source_id),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "interrupt_response",
    [
        httpx.Response(202, json={"queued": False, "delivered": False}),
        httpx.Response(
            503,
            json={"error": {"code": "runner_unavailable", "message": "No runner"}},
        ),
    ],
    ids=["delivered-false", "503-runner-unavailable"],
)
async def test_session_stop_runnerless_interrupt_falls_back_to_stop_session(
    interrupt_response: httpx.Response,
) -> None:
    posted_types: list[str] = []
    source_id = uuid4().hex
    target_id = uuid4().hex

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        posted_types.append(body["type"])
        if body["type"] == "interrupt":
            return interrupt_response
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_stop",
                arguments=json.dumps({"session_id": target_id, "mode": "interrupt"}),
                server_client=client,
                conversation_id=source_id,
            )
        )

    assert posted_types == ["interrupt", "stop_session"]
    assert result == {
        "session_id": target_id,
        "mode": "stop",
        "stopped": True,
        "status": "stopped",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("arguments", "expected"),
    [
        ({"session_id": "not-a-uuid"}, "valid session_id"),
        ({"session_id": uuid4().hex, "mode": "kill"}, "mode must be"),
    ],
)
async def test_session_stop_validates_inputs_before_http(
    arguments: dict[str, object], expected: str
) -> None:
    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid stop request must not reach server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_stop",
                arguments=json.dumps(arguments),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )

    assert expected in result["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "agent_spec",
    [
        None,
        AgentSpec(spec_version=1),
        AgentSpec(spec_version=1, agent_elicitation_resolution=False),
    ],
    ids=["no-spec", "default-spec", "explicit-false"],
)
async def test_resolve_elicitation_fails_closed_without_spec_opt_in(
    agent_spec: AgentSpec | None,
) -> None:
    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Unadvertised resolve_elicitation call must fail closed before HTTP")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_resolve_elicitation",
                arguments=json.dumps(
                    {
                        "session_id": uuid4().hex,
                        "elicitation_id": "elicit_123",
                        "action": "accept",
                    }
                ),
                server_client=client,
                conversation_id=uuid4().hex,
                agent_spec=agent_spec,
            )
        )

    assert "not enabled" in result["error"]


@pytest.mark.asyncio
async def test_resolve_elicitation_dispatches_when_opted_in() -> None:
    requests: list[httpx.Request] = []
    source_id = uuid4().hex
    target_id = uuid4().hex

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(202, json={"queued": False})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_resolve_elicitation",
                arguments=json.dumps(
                    {
                        "session_id": target_id,
                        "elicitation_id": "elicit_abc",
                        "action": "accept",
                        "content": {"approve": True},
                    }
                ),
                server_client=client,
                conversation_id=source_id,
                agent_spec=AgentSpec(spec_version=1, agent_elicitation_resolution=True),
            )
        )

    assert result == {
        "session_id": target_id,
        "elicitation_id": "elicit_abc",
        "action": "accept",
        "resolved": True,
    }
    assert len(requests) == 1
    assert requests[0].url.path == f"/v1/sessions/{source_id}/elicitations/elicit_abc/resolve"
    assert requests[0].headers[ORCHESTRATION_SOURCE_HEADER] == source_id
    assert json.loads(requests[0].content) == {
        "session_id": target_id,
        "action": "accept",
        "content": {"approve": True},
    }


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("make_args", "expected"),
    [
        (
            lambda src, tgt: {
                "session_id": tgt,
                "elicitation_id": "question_deadbeef",
                "action": "accept",
            },
            "question_*",
        ),
        (
            lambda src, _tgt: {
                "session_id": src,
                "elicitation_id": "elicit_self",
                "action": "accept",
            },
            "own elicitation",
        ),
        (
            lambda _src, tgt: {
                "session_id": tgt,
                "elicitation_id": "elicit_1",
                "action": "approve",
            },
            "action must be",
        ),
        (
            lambda _src, tgt: {
                "session_id": tgt,
                "elicitation_id": "elicit_1",
                "action": "accept",
                "content": "bad",
            },
            "content must be an object",
        ),
    ],
)
async def test_resolve_elicitation_refuses_invalid_or_disallowed_targets_before_http(
    make_args, expected: str
) -> None:
    source_id = uuid4().hex
    target_id = uuid4().hex

    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Refused resolve_elicitation call must not reach server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_resolve_elicitation",
                arguments=json.dumps(make_args(source_id, target_id)),
                server_client=client,
                conversation_id=source_id,
                agent_spec=AgentSpec(spec_version=1, agent_elicitation_resolution=True),
            )
        )

    assert expected in result["error"]


@pytest.mark.asyncio
async def test_session_move_stops_releases_and_launches_with_agent_and_model() -> None:
    source_id = uuid4().hex
    target_id = uuid4().hex
    seen: list[tuple[str, str, dict[str, object] | None, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        seen.append(
            (
                request.method,
                request.url.path,
                body,
                request.headers.get(ORCHESTRATION_SOURCE_HEADER),
            )
        )
        if request.method == "GET" and request.url.path == f"/v1/sessions/{target_id}":
            return httpx.Response(
                200,
                json={
                    "id": target_id,
                    "host_id": "host_old",
                    "workspace": "/repo",
                    "runner_id": "runner_old",
                    "agent_id": "ag_cloud",
                },
            )
        if request.method == "POST" and request.url.path == f"/v1/sessions/{target_id}/events":
            return httpx.Response(200, json={"delivered": True})
        if request.method == "PATCH" and request.url.path == f"/v1/sessions/{target_id}":
            return httpx.Response(200, json={"id": target_id, "runner_id": None})
        if request.method == "POST" and request.url.path == "/v1/hosts/host_new/runners":
            return httpx.Response(
                200,
                json={
                    "runner_id": "runner_new",
                    "status": "launching",
                    "agent_id": "ag_native",
                },
            )
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_move",
                arguments=json.dumps(
                    {
                        "session_id": target_id,
                        "host_id": "host_new",
                        "agent_id": "ag_native",
                        "model": "claude-opus-4-7",
                    }
                ),
                server_client=client,
                conversation_id=source_id,
                agent_spec=AgentSpec(spec_version=1),
            )
        )

    assert result == {
        "session_id": target_id,
        "from_host_id": "host_old",
        "to_host_id": "host_new",
        "from_agent_id": "ag_cloud",
        "to_agent_id": "ag_native",
        "workspace": "/repo",
        "runner_id": "runner_new",
        "status": "launching",
    }
    assert [(m, p) for m, p, _, _ in seen] == [
        ("GET", f"/v1/sessions/{target_id}"),
        ("POST", f"/v1/sessions/{target_id}/events"),
        ("PATCH", f"/v1/sessions/{target_id}"),
        ("POST", "/v1/hosts/host_new/runners"),
    ]
    assert seen[-1][2] == {
        "session_id": target_id,
        "workspace": "/repo",
        "agent_id": "ag_native",
        "model": "claude-opus-4-7",
    }
    assert all(hdr == source_id for _, _, _, hdr in seen)


@pytest.mark.asyncio
async def test_session_move_refuses_self_move_and_empty_args() -> None:
    source_id = uuid4().hex
    target_id = uuid4().hex

    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Refused sys_session_move call must not reach server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        self_result = json.loads(
            await execute_tool(
                tool_name="sys_session_move",
                arguments=json.dumps({"session_id": source_id, "agent_id": "ag_native"}),
                server_client=client,
                conversation_id=source_id,
                agent_spec=AgentSpec(spec_version=1),
            )
        )
        empty_result = json.loads(
            await execute_tool(
                tool_name="sys_session_move",
                arguments=json.dumps({"session_id": target_id}),
                server_client=client,
                conversation_id=source_id,
                agent_spec=AgentSpec(spec_version=1),
            )
        )

    assert "cannot move itself" in self_result["error"]
    assert "requires at least one" in empty_result["error"]
