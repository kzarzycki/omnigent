"""Runner dispatch and wire contract tests for sys_session_message."""

from __future__ import annotations

import json
from uuid import uuid4

import httpx
import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.spec.types import AgentSpec
from omnigent.util import http_retry


def test_session_message_schema_exposes_unarchive_option() -> None:
    schemas = build_native_relay_tool_schemas(AgentSpec(spec_version=1))
    schema = next(s for s in schemas if s["name"] == "sys_session_message")
    props = schema["parameters"]["properties"]
    assert schema["parameters"]["required"] == ["session_id", "message"]
    assert schema["parameters"]["additionalProperties"] is False
    assert props["unarchive"]["type"] == "boolean"
    assert props["unarchive"]["default"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("unarchive", [None, False, True])
async def test_session_message_forwards_unarchive_only_when_true(
    unarchive: bool | None,
) -> None:
    requests: list[httpx.Request] = []
    target_id = uuid4().hex
    source_id = uuid4().hex

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            202,
            json={
                "queued": True,
                "item_id": "item_1",
                "pending_elicitations_count": 1,
                "queued_behind_prompt": False,
            },
        )

    args: dict[str, object] = {"session_id": target_id, "message": "Check build"}
    if unarchive is not None:
        args["unarchive"] = unarchive

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps(args),
                server_client=client,
                conversation_id=source_id,
            )
        )

    assert result == {
        "queued": True,
        "item_id": "item_1",
        "pending_elicitations_count": 1,
        "queued_behind_prompt": False,
    }
    assert len(requests) == 1
    assert requests[0].headers[ORCHESTRATION_SOURCE_HEADER] == source_id
    body = json.loads(requests[0].content)
    assert body["type"] == "session_message"
    if unarchive is True:
        assert body["data"]["unarchive"] is True
    else:
        assert "unarchive" not in body["data"]


@pytest.mark.asyncio
async def test_session_message_rejects_non_boolean_unarchive_before_http() -> None:
    def unexpected(_request: httpx.Request) -> httpx.Response:
        pytest.fail("Invalid unarchive argument must not reach server")

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(unexpected), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps(
                    {"session_id": uuid4().hex, "message": "Hi", "unarchive": "true"}
                ),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )

    assert "unarchive" in result["error"]
    assert result["delivery"] == "refused"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status_code", "code", "message"),
    [
        (
            503,
            "host_offline",
            "The host for this session is offline.",
        ),
    ],
)
async def test_session_message_surfaces_structured_refusal_codes(
    monkeypatch: pytest.MonkeyPatch, status_code: int, code: str, message: str
) -> None:
    """A refusal that outlasts the retries keeps its code and message."""
    clock = [0.0]

    async def advance(seconds: float) -> None:
        clock[0] += seconds

    monkeypatch.setattr(http_retry, "_clock", lambda: clock[0])
    monkeypatch.setattr(http_retry, "_sleep", advance)

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"error": {"code": code, "message": message}})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": uuid4().hex, "message": "Ping"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )

    assert result["error_code"] == code
    assert result["delivery"] == "refused"
    assert message in result["error"]


@pytest.mark.asyncio
async def test_session_message_keeps_generic_503_as_unconfirmed_delivery() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            503,
            json={"error": {"code": "runner_unavailable", "message": "No runner bound"}},
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        result = json.loads(
            await execute_tool(
                tool_name="sys_session_message",
                arguments=json.dumps({"session_id": uuid4().hex, "message": "Ping"}),
                server_client=client,
                conversation_id=uuid4().hex,
            )
        )

    assert result == {
        "error": "Delivery could not be confirmed; do not automatically resend",
        "delivery": "unconfirmed",
    }
