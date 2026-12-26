"""REST-only ``sys_*`` tools run on the server for the session's own runner."""

from __future__ import annotations

import json
from collections.abc import Iterator
from typing import Any

import httpx
import pytest

from omnigent.cli_auth import OMNIGENT_SLICE_KEY_HEADER
from omnigent.policies.types import PolicyResult
from omnigent.runner import tool_dispatch
from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.routes import sessions as sessions_mod
from omnigent.server.routes._sessions import orchestration
from omnigent.spec.types import Phase
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import create_test_session

_TOKEN = "binding-token-for-this-runner"


@pytest.fixture()
def runner_requests(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Stand in for the bound runner and record what reaches it."""
    seen: list[str] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content)["params"]["name"])
        return httpx.Response(200, json={"result": {"output": "from runner"}})

    runner = httpx.AsyncClient(transport=httpx.MockTransport(handle), base_url="http://runner")

    async def get_runner_client(*args: Any) -> httpx.AsyncClient:
        return runner

    monkeypatch.setattr(sessions_mod, "_get_runner_client", get_runner_client)
    yield seen


async def _bound_session(client: httpx.AsyncClient, db_uri: str, name: str) -> str:
    session_id = (await create_test_session(client, name=name))["id"]
    store = SqlAlchemyConversationStore(db_uri)
    assert store.set_runner_id(session_id, token_bound_runner_id(_TOKEN))
    return session_id


async def _call(
    client: httpx.AsyncClient,
    session_id: str,
    tool: str,
    arguments: dict[str, Any],
    token: str | None = _TOKEN,
) -> str:
    response = await client.post(
        f"/v1/sessions/{session_id}/mcp",
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": arguments},
        },
        headers={RUNNER_TUNNEL_TOKEN_HEADER: token} if token else {},
    )
    body = response.json()
    assert "result" in body, body
    return body["result"]["content"][0]["text"]


async def test_allowlisted_tool_runs_without_the_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-info")
    nested_headers: list[httpx.Headers] = []
    real_execute = tool_dispatch.execute_tool

    async def execute_tool(**kwargs: Any) -> str:
        nested_headers.append(kwargs["server_client"].headers)
        return await real_execute(**kwargs)

    monkeypatch.setattr(tool_dispatch, "execute_tool", execute_tool)

    output = json.loads(await _call(client, session_id, "sys_session_get_info", {}))

    assert output["session_id"] == session_id, output
    assert runner_requests == []
    # The nested REST calls carry the caller's own credentials.
    assert nested_headers[0][RUNNER_TUNNEL_TOKEN_HEADER] == _TOKEN
    assert nested_headers[0]["host"] == "test"


async def test_no_server_executable_tool_reaches_the_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Named here, so taking a tool off the server's list is a failure, not one case less.
    tools = {
        "sys_ask_user_question",
        "sys_pr_unwatch",
        "sys_pr_watch",
        "sys_pr_watches",
        "sys_read_answer",
        "sys_resolve_question",
        "sys_session_close",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_keep",
        "sys_session_list",
        "sys_session_rename",
        "sys_session_subscribe",
        "sys_session_subscriptions",
        "sys_session_unsubscribe",
    }
    session_id = await _bound_session(client, db_uri, "server-side-all")

    async def execute_tool(**kwargs: Any) -> str:
        return f"server ran {kwargs['tool_name']}"

    monkeypatch.setattr(tool_dispatch, "execute_tool", execute_tool)
    monkeypatch.setattr(tool_dispatch, "_ungranted_tool_reason", lambda *args: None)

    for tool in sorted(tools | orchestration._SERVER_EXECUTABLE_TOOLS):
        assert await _call(client, session_id, tool, {}) == f"server ran {tool}"
    assert runner_requests == []


@pytest.mark.parametrize("token", [None, "another-runner-token"])
async def test_other_callers_keep_using_the_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_requests: list[str],
    token: str | None,
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-caller")

    output = await _call(client, session_id, "sys_session_get_info", {}, token=token)

    assert output == "from runner"
    assert runner_requests == ["sys_session_get_info"]


@pytest.mark.parametrize(
    "tool",
    ["sys_os_shell", "sys_session_send", "sys_session_create", "sys_session_share"],
)
async def test_runner_local_tools_stay_on_the_runner(
    client: httpx.AsyncClient, db_uri: str, runner_requests: list[str], tool: str
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-local")

    assert await _call(client, session_id, tool, {}) == "from runner"
    assert runner_requests == [tool]


async def test_host_sharded_requests_keep_using_the_runner(
    client: httpx.AsyncClient, db_uri: str, runner_requests: list[str]
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-sharded")
    client.headers[OMNIGENT_SLICE_KEY_HEADER] = "host-1"

    assert await _call(client, session_id, "sys_session_get_info", {}) == "from runner"
    assert runner_requests == ["sys_session_get_info"]


async def test_tool_the_spec_does_not_grant_is_left_to_the_runner(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-ungranted")
    monkeypatch.setattr(tool_dispatch, "_ungranted_tool_reason", lambda *args: "not granted")

    assert await _call(client, session_id, "sys_session_get_info", {}) == "from runner"
    assert runner_requests == ["sys_session_get_info"]


async def test_one_conversation_read_and_no_result_evaluation_without_policies(
    client: httpx.AsyncClient,
    db_uri: str,
    runner_requests: list[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = await _bound_session(client, db_uri, "server-side-reads")
    reads: list[str] = []
    # What get_conversation and get_conversation_with_agent both read through.
    real_read = SqlAlchemyConversationStore._read_conversation

    def read_conversation(
        self: SqlAlchemyConversationStore, conversation_id: str, **kwargs: bool
    ) -> Any:
        reads.append(conversation_id)
        return real_read(self, conversation_id, **kwargs)

    phases: list[Phase] = []
    real_evaluate = orchestration._evaluate_policy_with_fresh_engine

    async def evaluate(*args: Any) -> tuple[Any, PolicyResult]:
        phases.append(args[4].phase)
        return await real_evaluate(*args)

    monkeypatch.setattr(SqlAlchemyConversationStore, "_read_conversation", read_conversation)
    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)

    await _call(client, session_id, "sys_os_shell", {})

    assert reads == [session_id]
    assert phases == [Phase.TOOL_CALL]
