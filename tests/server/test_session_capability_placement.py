"""``required_capabilities`` placement for ``POST /v1/sessions`` and ``sys_session_create``.

The picker's ordering and eligibility rules run against real host rows and a
real host registry; the route and tool tests prove the same rules through the
HTTP create and the tool dispatch. Tags are opaque strings throughout.
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException

from omnigent.host.frames import HostHelloFrame, HostResourcesFrame
from omnigent.server.host_registry import HostRegistry
from omnigent.server.routes._host_capability_placement import resolve_capability_host
from omnigent.stores.host_store import HostStore
from tests.server.helpers import create_test_agent
from tests.server.integration.test_session_host_launch import (
    _connect_host,
    _host_app,
    _serve_one_launch,
)

pytestmark = pytest.mark.asyncio

_MAC = ["os:macos", "tool:xcode"]
_WORKSPACE = "/work/repo"


def _id(n: int) -> str:
    return f"{n:032x}"


class _RunningSessions:
    """A conversation store that only knows which sessions run on which host."""

    def __init__(self) -> None:
        self.by_host: dict[str, int] = {}

    def get_conversation(self, conversation_id: str) -> None:
        return None

    def list_unarchived_host_running_sessions(
        self, host_ids: list[str], *, extra_session_ids: object = ()
    ) -> list[tuple[str, str, str, str | None]]:
        return [
            (f"s{i}-{host_id}", f"s{i}-{host_id}", host_id, "running")
            for host_id in host_ids
            for i in range(self.by_host.get(host_id, 0))
        ]


class _World:
    """Real host rows and registry, with a helper to add hosts of every kind."""

    def __init__(self, db_uri: str) -> None:
        self.store = HostStore(db_uri)
        self.registry = HostRegistry()
        self.sessions = _RunningSessions()

    def add(
        self,
        n: int,
        *,
        owner: str = "local",
        caps: list[str] | None = None,
        placement: str | None = "auto",
        max_load: float | None = None,
        max_running: int | None = None,
        running: int = 0,
        load: float | None = None,
        online: bool = True,
        sandbox: str | None = None,
    ) -> str:
        host_id = _id(n)
        if sandbox is not None:
            self.store.reserve_sandbox_host(
                host_id=host_id, name=f"host-{n}", user_id=owner, provider=sandbox
            )
        self.store.upsert_on_connect(host_id, f"host-{n}", owner)
        self.registry.register(
            host_id,
            AsyncMock(),
            HostHelloFrame(
                version="0.1.0-test",
                frame_protocol_version=1,
                name=f"host-{n}",
                host_capabilities=caps,
                placement=placement,
                max_load=max_load,
                max_running_sessions=max_running,
            ),
            owner=owner,
        )
        self.sessions.by_host[host_id] = running
        if not online:
            # The tunnel stays registered: only the row says offline.
            self.store.set_offline(host_id)
        if load is not None:
            conn = self.registry.get(host_id)
            assert conn is not None
            conn.resources = HostResourcesFrame(
                load_1m=load, cpu_count=8, memory_total_mb=16000, memory_available_mb=8000
            )
        return host_id

    async def pick(
        self,
        required: list[str],
        *,
        host_id: str | None = None,
        user_id: str | None = None,
    ) -> str:
        return await resolve_capability_host(
            required_capabilities=required,
            host_id=host_id,
            user_id=user_id,
            host_store=self.store,
            host_registry=self.registry,
            conversation_store=self.sessions,
        )


@pytest.fixture()
def world(db_uri: str) -> _World:
    return _World(db_uri)


@pytest.fixture()
def app(runtime_init: None, db_uri: str, tmp_path: Path) -> FastAPI:
    """The server with a host store, so hosts connect over the real tunnel."""
    return _host_app(db_uri, tmp_path)


async def _refusal(coro: Any) -> HTTPException:
    with pytest.raises(HTTPException) as caught:
        await coro
    return caught.value


# --- selection ---------------------------------------------------------------


async def test_picks_the_lowest_load_eligible_host(world: _World) -> None:
    world.add(1, caps=_MAC, load=3.0)
    quiet = world.add(2, caps=_MAC, load=0.5)
    world.add(3, caps=_MAC, load=1.5)

    assert await world.pick(["os:macos"]) == quiet


async def test_a_host_without_a_load_report_ranks_after_reporting_hosts(world: _World) -> None:
    world.add(1, caps=_MAC, load=None)
    reporting = world.add(2, caps=_MAC, load=9.0)

    assert await world.pick(["tool:xcode"]) == reporting


async def test_ties_break_on_host_id(world: _World) -> None:
    first = world.add(1, caps=_MAC, load=1.0)
    world.add(2, caps=_MAC, load=1.0)

    assert await world.pick(["os:macos"]) == first


async def test_every_required_tag_must_be_offered(world: _World) -> None:
    world.add(1, caps=["os:macos"], load=0.1)
    both = world.add(2, caps=_MAC, load=5.0)

    assert await world.pick(_MAC) == both


async def test_manual_hosts_are_skipped_when_picking(world: _World) -> None:
    world.add(1, caps=_MAC, placement="manual", load=0.0)
    auto = world.add(2, caps=_MAC, load=7.0)

    assert await world.pick(["os:macos"]) == auto


async def test_a_host_without_a_placement_report_counts_as_auto(world: _World) -> None:
    host = world.add(1, caps=_MAC, placement=None)

    assert await world.pick(["os:macos"]) == host


async def test_offline_hosts_are_skipped(world: _World) -> None:
    world.add(1, caps=_MAC, online=False, load=0.0)
    # A row marked online whose tunnel is gone (another replica) is unusable too.
    world.store.upsert_on_connect(_id(2), "host-2", "local")
    live = world.add(3, caps=_MAC, load=4.0)

    assert await world.pick(["os:macos"]) == live


@pytest.mark.parametrize(("load", "eligible"), [(1.99, True), (2.0, False), (6.0, False)])
async def test_hosts_at_or_above_max_load_are_skipped(
    world: _World, load: float, eligible: bool
) -> None:
    busy = world.add(1, caps=_MAC, max_load=2.0, load=load)
    spare = world.add(2, caps=_MAC, load=9.0)

    assert await world.pick(["os:macos"]) == (busy if eligible else spare)


@pytest.mark.parametrize(("running", "eligible"), [(1, True), (2, False), (5, False)])
async def test_hosts_at_or_above_max_running_sessions_are_skipped(
    world: _World, running: int, eligible: bool
) -> None:
    full = world.add(1, caps=_MAC, max_running=2, running=running, load=0.0)
    spare = world.add(2, caps=_MAC, running=9, load=9.0)

    assert await world.pick(["os:macos"]) == (full if eligible else spare)


async def test_another_users_host_is_never_picked(world: _World) -> None:
    world.add(1, owner="bob", caps=_MAC, load=0.0)
    mine = world.add(2, owner="alice", caps=_MAC, load=8.0)

    assert await world.pick(["os:macos"], user_id="alice") == mine


async def test_server_managed_sandbox_hosts_are_not_picked(world: _World) -> None:
    world.add(1, caps=_MAC, load=0.0, sandbox="modal")
    real = world.add(2, caps=_MAC, load=9.0)

    assert await world.pick(["os:macos"]) == real


@pytest.mark.parametrize("load", [2.0, 3.0])
async def test_a_named_host_at_or_above_max_load_is_refused(world: _World, load: float) -> None:
    host = world.add(1, caps=_MAC, placement="manual", max_load=2.0, load=load)

    refusal = await _refusal(world.pick(_MAC, host_id=host))

    assert refusal.status_code == 422
    assert "max_load" in refusal.detail


@pytest.mark.parametrize("running", [2, 4])
async def test_a_named_host_at_or_above_max_running_sessions_is_refused(
    world: _World, running: int
) -> None:
    host = world.add(1, caps=_MAC, placement="manual", max_running=2, running=running)

    refusal = await _refusal(world.pick(_MAC, host_id=host))

    assert refusal.status_code == 422
    assert "max_running_sessions" in refusal.detail
    assert f"running {running}" in refusal.detail


async def test_a_named_host_below_max_running_sessions_is_accepted(world: _World) -> None:
    host = world.add(1, caps=_MAC, placement="manual", max_running=2, running=1)

    assert await world.pick(_MAC, host_id=host) == host


@pytest.mark.parametrize(("max_load", "load"), [(2.0, 1.5), (None, 50.0), (2.0, None)])
async def test_a_named_host_below_max_load_or_without_one_is_accepted(
    world: _World, max_load: float | None, load: float | None
) -> None:
    host = world.add(1, caps=_MAC, placement="manual", max_load=max_load, load=load)

    assert await world.pick(_MAC, host_id=host) == host


# --- failing closed ------------------------------------------------------------


@pytest.mark.parametrize("why", ["no_hosts", "wrong_tags", "all_manual", "all_busy", "offline"])
async def test_no_eligible_host_is_a_422_naming_the_tags_and_never_falls_back(
    world: _World, why: str
) -> None:
    if why == "wrong_tags":
        world.add(1, caps=["os:linux"], load=0.0)
    elif why == "all_manual":
        world.add(1, caps=_MAC, placement="manual")
    elif why == "all_busy":
        world.add(1, caps=_MAC, max_load=1.0, load=3.0)
    elif why == "offline":
        world.add(1, caps=_MAC, online=False)
    world.add(9, caps=["os:linux"], load=0.0)  # an eligible host for other tags

    refusal = await _refusal(world.pick(["os:macos", "tool:xcode"]))

    assert refusal.status_code == 422
    assert "os:macos, tool:xcode" in refusal.detail


async def test_the_refusal_says_why_a_capable_host_was_passed_over(world: _World) -> None:
    world.add(1, caps=_MAC, placement="manual")

    refusal = await _refusal(world.pick(["os:macos"]))

    assert "manual or at its max_load" in refusal.detail


# --- a named host ----------------------------------------------------------------


async def test_a_named_manual_host_qualifies_when_it_offers_every_tag(world: _World) -> None:
    manual = world.add(1, caps=_MAC, placement="manual")

    assert await world.pick(_MAC, host_id=manual) == manual


async def test_a_named_host_missing_a_tag_is_a_422_naming_what_is_missing(
    world: _World,
) -> None:
    host = world.add(1, caps=["os:linux", "tool:xcode"])

    refusal = await _refusal(world.pick(["os:macos", "os:linux", "tool:xcode"], host_id=host))

    assert refusal.status_code == 422
    assert "lacks required capabilities: os:macos" in refusal.detail
    assert "os:linux" not in refusal.detail.split(":", 1)[1]


async def test_a_named_host_that_reported_nothing_lacks_every_tag(world: _World) -> None:
    host = world.add(1, caps=None)

    refusal = await _refusal(world.pick(["os:macos"], host_id=host))

    assert refusal.status_code == 422


async def test_a_named_host_of_another_user_is_refused_before_its_tags_are_read(
    world: _World,
) -> None:
    theirs = world.add(1, owner="bob", caps=_MAC)

    refusal = await _refusal(world.pick(["tool:nothing"], host_id=theirs, user_id="alice"))

    assert refusal.status_code == 403
    assert "tool:nothing" not in str(refusal.detail)


# --- the create route ----------------------------------------------------------


async def test_rest_create_picks_a_host_and_launches_there(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    capable = _id(10)
    other = _id(11)
    comm = await _connect_host(app, capable, name="mac", host_capabilities=_MAC)
    _tunnel = await _connect_host(app, other, name="linux", host_capabilities=["os:linux"])
    agent = await create_test_agent(client)

    responder = asyncio.create_task(_serve_one_launch(comm, launch_status="launched"))
    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "workspace": _WORKSPACE,
            "required_capabilities": ["tool:xcode", "os:macos", "os:macos"],
        },
    )
    launch = await responder

    assert resp.status_code == 201, resp.text
    assert resp.json()["host_id"] == capable
    assert launch.workspace == _WORKSPACE


async def test_rest_create_with_a_workspace_still_authorizes_the_picked_host(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    """A relative workspace fails the same validation a named host's would."""
    _tunnel = await _connect_host(app, _id(10), host_capabilities=_MAC)
    agent = await create_test_agent(client)

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "workspace": "relative/path",
            "required_capabilities": ["os:macos"],
        },
    )

    assert resp.status_code == 400, resp.text
    assert "absolute" in resp.text


async def test_rest_create_with_no_eligible_host_is_422_and_makes_no_session(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    _tunnel = await _connect_host(app, _id(10), host_capabilities=["os:linux"])
    agent = await create_test_agent(client)
    before = len((await client.get("/v1/sessions")).json()["data"])

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "workspace": _WORKSPACE,
            "required_capabilities": ["os:macos"],
        },
    )

    assert resp.status_code == 422, resp.text
    assert "os:macos" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before


async def test_rest_create_names_a_manual_host_that_offers_every_tag(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    manual = _id(10)
    comm = await _connect_host(app, manual, host_capabilities=_MAC)
    app.state.host_registry._host_placement[manual] = _manual()
    agent = await create_test_agent(client)

    picked = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "workspace": _WORKSPACE, "required_capabilities": _MAC},
    )
    assert picked.status_code == 422, picked.text

    responder = asyncio.create_task(_serve_one_launch(comm, launch_status="launched"))
    named = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": manual,
            "workspace": _WORKSPACE,
            "required_capabilities": _MAC,
        },
    )
    await responder

    assert named.status_code == 201, named.text
    assert named.json()["host_id"] == manual


async def test_rest_create_naming_a_host_that_lacks_a_tag_is_422(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    host = _id(10)
    _tunnel = await _connect_host(app, host, host_capabilities=["os:linux"])
    agent = await create_test_agent(client)

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": host,
            "workspace": _WORKSPACE,
            "required_capabilities": ["os:linux", "tool:xcode"],
        },
    )

    assert resp.status_code == 422, resp.text
    assert "lacks required capabilities: tool:xcode" in resp.text
    assert "os:linux" not in resp.text.split("capabilities:", 1)[1]


@pytest.mark.parametrize(
    "tags", [["MacOS"], ["os:macos", "no-namespace"], ["os:"], [1], "os:macos"]
)
async def test_rest_create_rejects_malformed_tags(
    client: httpx.AsyncClient, app: FastAPI, tags: Any
) -> None:
    _tunnel = await _connect_host(app, _id(10), host_capabilities=_MAC)  # eligible host
    agent = await create_test_agent(client)

    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "workspace": _WORKSPACE, "required_capabilities": tags},
    )

    assert resp.status_code == 422, resp.text
    detail = resp.json()["detail"]
    assert any("required_capabilities" in str(item.get("loc")) for item in detail), detail
    if isinstance(tags, list) and all(isinstance(tag, str) for tag in tags):
        assert any("lowercase namespaced tags" in item["msg"] for item in detail), detail


async def test_rest_create_rejects_capabilities_for_a_managed_sandbox(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    _tunnel = await _connect_host(app, _id(10), host_capabilities=["os:linux"])
    agent = await create_test_agent(client)

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_type": "managed",
            "required_capabilities": ["os:linux"],
        },
    )

    assert resp.status_code == 422, resp.text
    assert "not host_type=managed" in resp.text


async def test_git_with_capabilities_needs_no_host_id_but_git_alone_does(
    client: httpx.AsyncClient,
) -> None:
    from omnigent.server.schemas import SessionCreateRequest

    git = {"branch_name": "feature/x"}
    accepted = SessionCreateRequest.model_validate(
        {
            "agent_id": "ag",
            "workspace": _WORKSPACE,
            "git": git,
            "required_capabilities": ["os:macos"],
        }
    )
    assert accepted.git is not None

    agent = await create_test_agent(client)
    resp = await client.post(
        "/v1/sessions", json={"agent_id": agent["id"], "workspace": _WORKSPACE, "git": git}
    )
    assert resp.status_code == 422, resp.text
    assert "git worktree creation requires host_id" in resp.text


async def test_rest_create_without_capabilities_is_unchanged(
    client: httpx.AsyncClient,
) -> None:
    agent = await create_test_agent(client)

    for tags in (None, []):
        body: dict[str, Any] = {"agent_id": agent["id"]}
        if tags is not None:
            body["required_capabilities"] = tags
        resp = await client.post("/v1/sessions", json=body)
        assert resp.status_code == 201, resp.text
        assert resp.json()["host_id"] is None


def _manual() -> Any:
    from omnigent.host_capabilities import HostPlacement

    return HostPlacement("manual", None)


# --- sys_session_create ----------------------------------------------------------


def _tool_server(
    captured: dict[str, Any], *, caller_harness_agent: str | None = None
) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path == "/v1/sessions":
            captured.update(json.loads(request.content))
            return httpx.Response(
                201,
                json={"id": "conv_child", "agent_id": "ag_x", "agent_name": "w", "status": "idle"},
            )
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(
                200, json={"agent_id": caller_harness_agent or "ag_cloud", "workspace": "/bridge"}
            )
        if path == "/v1/agents/ag_x":
            return httpx.Response(200, json={"id": "ag_x", "harness": "claude"})
        return httpx.Response(404, json={"error": path})

    return httpx.MockTransport(handler)


async def _create_via_tool(
    arguments: dict[str, Any], *, effective_harness: str | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    from omnigent.runner.tool_dispatch import execute_tool

    captured: dict[str, Any] = {}
    async with httpx.AsyncClient(transport=_tool_server(captured), base_url="http://s") as client:
        output = await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id="conv_caller",
            effective_harness=effective_harness,
        )
    return json.loads(output), captured


async def test_tool_sends_required_capabilities_with_the_workspace() -> None:
    info, sent = await _create_via_tool(
        {"agent_id": "ag_x", "required_capabilities": _MAC, "workspace": _WORKSPACE}
    )

    assert "error" not in info, info
    assert sent["required_capabilities"] == _MAC
    assert sent["workspace"] == _WORKSPACE
    assert sent["parent_session_id"] == "conv_caller"
    assert "host_id" not in sent


async def test_a_cloud_caller_places_by_capability_instead_of_on_the_bridge_host() -> None:
    refused, _ = await _create_via_tool({"agent_id": "ag_x"}, effective_harness="acp:claude-cloud")
    placed, sent = await _create_via_tool(
        {"agent_id": "ag_x", "workspace": _WORKSPACE, "required_capabilities": ["os:macos"]},
        effective_harness="acp:claude-cloud",
    )

    assert "bridge host" in refused["error"]
    assert "error" not in placed, placed
    assert sent["required_capabilities"] == ["os:macos"]
    assert sent["workspace"] == _WORKSPACE  # the caller's, not the bridge workspace


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"required_capabilities": ["os:macos"]}, "requires workspace"),
        ({"required_capabilities": [], "workspace": "/w"}, "non-empty list"),
        ({"required_capabilities": ["Bad Tag"], "workspace": "/w"}, "namespaced tags"),
        ({"required_capabilities": "os:macos", "workspace": "/w"}, "non-empty list"),
        (
            {"required_capabilities": ["os:macos"], "placement": "same_host"},
            "placement='child' or 'host'",
        ),
        (
            {"required_capabilities": ["os:macos"], "workspace": "/w", "host_id": "h"},
            "require placement='host'",
        ),
    ],
)
async def test_tool_refuses_a_bad_capability_request_before_any_create(
    arguments: dict[str, Any], message: str
) -> None:
    info, sent = await _create_via_tool({"agent_id": "ag_x", **arguments})

    assert message in info["error"]
    assert sent == {}


async def test_tool_refuses_capabilities_for_an_uploaded_agent(tmp_path: Path) -> None:
    info, sent = await _create_via_tool(
        {"config_path": "agent.yaml", "required_capabilities": ["os:macos"], "workspace": "/w"}
    )

    assert "requires agent_id" in info["error"]
    assert sent == {}


# --- refusals leave no stored session ---------------------------------------------


@pytest.mark.parametrize("named", [True, False])
async def test_an_orchestration_only_host_refuses_before_a_session_is_stored(
    client: httpx.AsyncClient, app: FastAPI, named: bool
) -> None:
    from omnigent.server.orchestration_hosts import OrchestrationHosts

    host = _id(10)
    _tunnel = await _connect_host(app, host, host_capabilities=_MAC)
    app.state.orchestration_hosts = OrchestrationHosts(frozenset({host}), frozenset())
    agent = await create_test_agent(client)
    before = len((await client.get("/v1/sessions")).json()["data"])
    body: dict[str, Any] = {
        "agent_id": agent["id"],
        "workspace": _WORKSPACE,
        "required_capabilities": ["os:macos"],
    }
    if named:
        body["host_id"] = host

    resp = await client.post("/v1/sessions", json=body)

    assert resp.status_code == 403, resp.text
    assert "orchestration-only" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before


async def test_rest_create_naming_a_host_at_its_max_load_is_422_and_stores_nothing(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    from omnigent.host.frames import HostResourcesFrame
    from omnigent.host_capabilities import HostPlacement

    host = _id(10)
    _tunnel = await _connect_host(app, host, host_capabilities=_MAC)
    app.state.host_registry._host_placement[host] = HostPlacement("manual", 2.0)
    app.state.host_registry.get(host).resources = HostResourcesFrame(
        load_1m=3.0, cpu_count=8, memory_total_mb=1, memory_available_mb=1
    )
    agent = await create_test_agent(client)
    before = len((await client.get("/v1/sessions")).json()["data"])

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": host,
            "workspace": _WORKSPACE,
            "required_capabilities": _MAC,
        },
    )

    assert resp.status_code == 422, resp.text
    assert "max_load" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before


# --- the published tool against the real route -------------------------------------


async def test_the_published_tool_schema_names_required_capabilities() -> None:
    from omnigent.tools.builtins.spawn import SysSessionCreateTool

    properties = SysSessionCreateTool().get_schema()["function"]["parameters"]["properties"]

    assert properties["required_capabilities"]["type"] == "array"
    assert properties["required_capabilities"]["items"] == {"type": "string"}


async def _caller_session(client: httpx.AsyncClient, agent_id: str) -> str:
    resp = await client.post("/v1/sessions", json={"agent_id": agent_id})
    assert resp.status_code == 201, resp.text
    return str(resp.json()["id"])


@pytest.mark.parametrize("effective_harness", [None, "acp:claude-cloud"], ids=["host", "cloud"])
async def test_the_tool_places_a_child_through_the_real_route(
    client: httpx.AsyncClient, app: FastAPI, effective_harness: str | None
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    capable = _id(10)
    comm = await _connect_host(app, capable, name="mac", host_capabilities=_MAC)
    _other = await _connect_host(app, _id(11), name="linux", host_capabilities=["os:linux"])
    agent = await create_test_agent(client)
    caller = await _caller_session(client, agent["id"])

    responder = asyncio.create_task(_serve_one_launch(comm, launch_status="launched"))
    output = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {
                    "agent_id": agent["id"],
                    "workspace": _WORKSPACE,
                    "required_capabilities": ["os:macos"],
                }
            ),
            server_client=client,
            conversation_id=caller,
            effective_harness=effective_harness,
        )
    )
    launch = await responder

    assert "error" not in output, output
    assert launch.workspace == _WORKSPACE
    child = (await client.get(f"/v1/sessions/{output['conversation_id']}")).json()
    assert child["host_id"] == capable
    assert child["parent_session_id"] == caller


@pytest.mark.parametrize("effective_harness", [None, "acp:claude-cloud"], ids=["host", "cloud"])
async def test_the_tool_error_names_every_unmatched_tag(
    client: httpx.AsyncClient, app: FastAPI, effective_harness: str | None
) -> None:
    from omnigent.runner.tool_dispatch import execute_tool

    _tunnel = await _connect_host(app, _id(10), host_capabilities=["os:linux"])
    agent = await create_test_agent(client)
    caller = await _caller_session(client, agent["id"])
    tags = [f"tool:tag{n:02d}" for n in range(25)]

    output = json.loads(
        await execute_tool(
            tool_name="sys_session_create",
            arguments=json.dumps(
                {"agent_id": agent["id"], "workspace": _WORKSPACE, "required_capabilities": tags}
            ),
            server_client=client,
            conversation_id=caller,
            effective_harness=effective_harness,
        )
    )

    assert output["error"] == "sys_session_create returned 422"
    assert all(tag in output["detail"] for tag in tags), output["detail"]


async def test_rest_create_naming_an_offline_host_is_422_and_stores_nothing(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    host = _id(10)
    _tunnel = await _connect_host(app, host, host_capabilities=_MAC)  # tunnel stays registered
    app.state.host_store.set_offline(host)
    agent = await create_test_agent(client)
    before = len((await client.get("/v1/sessions")).json()["data"])

    resp = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "host_id": host,
            "workspace": _WORKSPACE,
            "required_capabilities": _MAC,
        },
    )

    assert resp.status_code == 422, resp.text
    assert "offline" in resp.text
    assert "os:macos, tool:xcode" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before


def _set_load(app: FastAPI, host_id: str, load: float) -> None:
    app.state.host_registry.get(host_id).resources = HostResourcesFrame(
        load_1m=load, cpu_count=8, memory_total_mb=1, memory_available_mb=1
    )


async def test_automatic_placement_skips_a_host_the_agent_may_not_run_on(
    client: httpx.AsyncClient, app: FastAPI
) -> None:
    from omnigent.server.orchestration_hosts import OrchestrationHosts

    restricted, open_host = _id(10), _id(11)
    _restricted_tunnel = await _connect_host(app, restricted, name="a", host_capabilities=_MAC)
    comm = await _connect_host(app, open_host, name="b", host_capabilities=_MAC)
    _set_load(app, restricted, 1.0)
    _set_load(app, open_host, 2.0)
    app.state.orchestration_hosts = OrchestrationHosts(frozenset({restricted}), frozenset())
    agent = await create_test_agent(client)

    responder = asyncio.create_task(_serve_one_launch(comm, launch_status="launched"))
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "workspace": _WORKSPACE, "required_capabilities": _MAC},
    )
    await responder

    assert resp.status_code == 201, resp.text
    assert resp.json()["host_id"] == open_host


@pytest.mark.parametrize("named", [False, True], ids=["automatic", "named"])
async def test_a_restricted_host_alone_refuses_with_403_and_stores_nothing(
    client: httpx.AsyncClient, app: FastAPI, named: bool
) -> None:
    from omnigent.server.orchestration_hosts import OrchestrationHosts

    restricted, open_host = _id(10), _id(11)
    _tunnel = await _connect_host(app, restricted, name="a", host_capabilities=_MAC)
    _other = await _connect_host(app, open_host, name="b", host_capabilities=["os:linux"])
    app.state.orchestration_hosts = OrchestrationHosts(frozenset({restricted}), frozenset())
    agent = await create_test_agent(client)
    before = len((await client.get("/v1/sessions")).json()["data"])
    body: dict[str, Any] = {
        "agent_id": agent["id"],
        "workspace": _WORKSPACE,
        "required_capabilities": _MAC,
    }
    if named:
        body["host_id"] = restricted

    resp = await client.post("/v1/sessions", json=body)

    assert resp.status_code == 403, resp.text
    assert "orchestration-only" in resp.text
    assert len((await client.get("/v1/sessions")).json()["data"]) == before
