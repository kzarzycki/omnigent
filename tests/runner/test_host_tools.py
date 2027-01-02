"""Tests for read-only host MCP tools (list, inspect workspace, read file)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from omnigent.host.frames import (
    CAP_HOST_LIST_SEARCH,
    CAP_TEXT_FILE_RANGES,
    HostHelloFrame,
)
from omnigent.host.text_file import MAX_TEXT_FILE_BYTES
from omnigent.runner.tool_dispatch import execute_tool, should_dispatch_locally
from omnigent.server.host_registry import HostRegistry
from omnigent.server.orchestration_hosts import OrchestrationHosts
from omnigent.server.routes.hosts import create_hosts_router
from omnigent.server.scripted_host_policy import HostRule, ScriptedHostPolicy
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.tools.manager import ToolManager

_HOST_ID = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"
_SESSION_ID = "11223344556677881122334455667788"


def _mock_client(handler: Any) -> AsyncClient:
    return AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")


async def _call(
    tool_name: str,
    args: dict[str, Any],
    *,
    server_client: AsyncClient | None = None,
) -> dict[str, Any]:
    raw = await execute_tool(
        tool_name=tool_name,
        arguments=json.dumps(args),
        server_client=server_client,
    )
    return json.loads(raw)


def test_host_tools_always_registered_and_locally_dispatched() -> None:
    """All five host tools register on a minimal spec and dispatch locally."""
    spec = AgentSpec(spec_version=1)
    names = {
        s["function"]["name"]
        for s in ToolManager(spec, os_env_schema_only=True).get_tool_schemas()
    }
    for tool_name in (
        "sys_host_list",
        "sys_host_inspect_workspace",
        "sys_host_read_file",
        "sys_host_list_dir",
        "sys_host_search_files",
    ):
        assert tool_name in names
        assert should_dispatch_locally(tool_name)


# ── sys_host_list ────────────────────────────────────────


@pytest.mark.asyncio
async def test_sys_host_list_projects_fields_and_filters_status() -> None:
    """sys_host_list returns all expected fields and honors status=online|offline|all."""
    sample_hosts = [
        {
            "host_id": "h1",
            "name": "online-box",
            "owner": "alice@example.com",
            "status": "online",
            "sandbox_provider": None,
            "home_dir": "/home/alice",
            "configured_harnesses": {"claude-native": True},
            "capabilities": ["os:linux"],
            "version": "0.9.0",
            "commit": "abc123456",  # pragma: allowlist secret
            "resources": {"load_1m": 1.2, "cpu_count": 8, "memory_total_mb": 16384},
            "running_sessions_count": 2,
            "orchestration_only": True,
            "orchestration_allowed_agents": ["lead"],
            "placement_policy": {"configured": True, "allowed_agents": ["@cloud-bridge"]},
            "extra_internal_field": "dropped",
        },
        {
            "host_id": "h2",
            "name": "offline-box",
            "owner": "alice@example.com",
            "status": "offline",
            "sandbox_provider": None,
            "home_dir": None,
            "configured_harnesses": None,
            "capabilities": None,
            "version": None,
            "commit": None,
            "resources": None,
            "running_sessions_count": 0,
            "orchestration_only": False,
            "orchestration_allowed_agents": [],
            "placement_policy": {"configured": True, "allowed_agents": ["*"]},
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/hosts"
        return httpx.Response(200, json={"hosts": sample_hosts})

    async with _mock_client(handler) as client:
        all_out = await _call("sys_host_list", {}, server_client=client)
        online_out = await _call("sys_host_list", {"status": "online"}, server_client=client)
        offline_out = await _call("sys_host_list", {"status": "offline"}, server_client=client)
        invalid_out = await _call("sys_host_list", {"status": "bogus"}, server_client=client)

    assert [h["host_id"] for h in all_out["hosts"]] == ["h1", "h2"]
    assert "extra_internal_field" not in all_out["hosts"][0]
    assert all_out["hosts"][0]["home_dir"] == "/home/alice"
    assert all_out["hosts"][0]["running_sessions_count"] == 2
    assert all_out["hosts"][0]["orchestration_only"] is True
    assert all_out["hosts"][0]["orchestration_allowed_agents"] == ["lead"]
    assert all_out["hosts"][0]["placement_policy"] == {
        "configured": True,
        "allowed_agents": ["@cloud-bridge"],
    }
    assert [h["host_id"] for h in online_out["hosts"]] == ["h1"]
    assert [h["host_id"] for h in offline_out["hosts"]] == ["h2"]
    assert invalid_out["error"] == "invalid_arguments"


# ── sys_host_inspect_workspace ───────────────────────────


@pytest.mark.asyncio
async def test_sys_host_inspect_workspace_git_worktree_and_main() -> None:
    """sys_host_inspect_workspace classifies main checkout and linked worktrees accurately."""
    worktrees = [
        {"path": "/home/alice/repo", "branch": "main", "is_main": True, "detached": False},
        {
            "path": "/home/alice/repo/tmp/wt-feature",
            "branch": "feat/cool",
            "is_main": False,
            "detached": False,
        },
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        if "/filesystem/" in request.url.path:
            assert request.url.params.get("limit") == "1"
            return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})
        if request.url.path.endswith("/worktrees"):
            return httpx.Response(
                200,
                json={
                    "object": "list",
                    "data": worktrees,
                    "origin_url": "https://github.com/example/repo.git",
                },
            )
        return httpx.Response(404, json={"detail": "unexpected"})

    async with _mock_client(handler) as client:
        wt_out = await _call(
            "sys_host_inspect_workspace",
            {"host_id": _HOST_ID, "path": "/home/alice/repo/tmp/wt-feature"},
            server_client=client,
        )
        main_out = await _call(
            "sys_host_inspect_workspace",
            {"host_id": _HOST_ID, "path": "/home/alice/repo"},
            server_client=client,
        )

    assert wt_out == {
        "host_id": _HOST_ID,
        "path": "/home/alice/repo/tmp/wt-feature",
        "exists": True,
        "is_dir": True,
        "is_git_repo": True,
        "main_checkout": "/home/alice/repo",
        "git_branch": "feat/cool",
        "git_origin_url": "https://github.com/example/repo.git",
        "worktrees": worktrees,
    }
    assert main_out["git_branch"] == "main"
    assert main_out["main_checkout"] == "/home/alice/repo"


@pytest.mark.asyncio
async def test_sys_host_inspect_workspace_non_git_missing_file_and_errors() -> None:
    """Covers non-git dir, missing path, file-not-dir, offline host, unknown host, unowned host."""

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if "unknown-host" in path:
            return httpx.Response(404, json={"detail": "host not found"})
        if "unowned-host" in path:
            return httpx.Response(403, json={"detail": "not your host"})
        if "offline-host" in path:
            return httpx.Response(409, json={"detail": "host is offline"})
        if "missing-dir" in path:
            return httpx.Response(404, json={"detail": "path does not exist"})
        if "regular-file.txt" in path:
            return httpx.Response(404, json={"detail": "path is not a directory"})
        if "plain-dir" in path and "/filesystem/" in path:
            return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})
        if path.endswith("/worktrees"):
            return httpx.Response(400, json={"detail": "not a git repository"})
        return httpx.Response(500, json={"detail": "unexpected"})

    async with _mock_client(handler) as client:
        non_git = await _call(
            "sys_host_inspect_workspace",
            {"host_id": _HOST_ID, "path": "/tmp/plain-dir"},
            server_client=client,
        )
        missing = await _call(
            "sys_host_inspect_workspace",
            {"host_id": _HOST_ID, "path": "/tmp/missing-dir"},
            server_client=client,
        )
        file_not_dir = await _call(
            "sys_host_inspect_workspace",
            {"host_id": _HOST_ID, "path": "/tmp/regular-file.txt"},
            server_client=client,
        )
        offline = await _call(
            "sys_host_inspect_workspace",
            {"host_id": "offline-host", "path": "/tmp/x"},
            server_client=client,
        )
        unknown = await _call(
            "sys_host_inspect_workspace",
            {"host_id": "unknown-host", "path": "/tmp/x"},
            server_client=client,
        )
        unowned = await _call(
            "sys_host_inspect_workspace",
            {"host_id": "unowned-host", "path": "/tmp/x"},
            server_client=client,
        )

    assert non_git == {
        "host_id": _HOST_ID,
        "path": "/tmp/plain-dir",
        "exists": True,
        "is_dir": True,
        "is_git_repo": False,
        "main_checkout": None,
        "git_branch": None,
        "git_origin_url": None,
        "worktrees": [],
    }
    assert missing["exists"] is False and missing["is_dir"] is False
    assert file_not_dir["exists"] is True and file_not_dir["is_dir"] is False
    assert offline["error"] == "host_offline"
    assert unknown["error"] == "host_not_found"
    assert unowned["error"] == "access_denied"


# ── sys_host_read_file ───────────────────────────────────


@pytest.mark.asyncio
async def test_sys_host_read_file_mutual_exclusion_and_credential_guard() -> None:
    """Passing both or neither of host_id/session_id is rejected; credentials are refused."""
    called = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, json={})

    async with _mock_client(handler) as client:
        both = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "session_id": _SESSION_ID, "path": "/tmp/a.txt"},
            server_client=client,
        )
        neither = await _call(
            "sys_host_read_file",
            {"path": "/tmp/a.txt"},
            server_client=client,
        )
        cred_host = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/.ssh/id_rsa"},
            server_client=client,
        )
        cred_session = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": ".env.local"},
            server_client=client,
        )

    assert not called
    assert both["error"] == "invalid_arguments"
    assert neither["error"] == "invalid_arguments"
    assert cred_host["error"] == "forbidden_path" and cred_host["status"] == 403
    assert cred_session["error"] == "forbidden_path" and cred_session["status"] == 403


@pytest.mark.asyncio
async def test_sys_host_read_file_host_mode_ranges_and_errors() -> None:
    """Host mode forwards offset/limit, returns next_offset/mtime_ns, and maps 403/503."""
    seen: list[tuple[str, dict[str, str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append((request.url.path, dict(request.url.params)))
        if "forbidden.txt" in request.url.path:
            return httpx.Response(403, json={"detail": "credential files cannot be read"})
        if "unowned-host" in request.url.path:
            return httpx.Response(403, json={"detail": "not your host"})
        if "offline-host" in request.url.path:
            return httpx.Response(503, json={"detail": "host is offline"})
        return httpx.Response(
            200,
            json={
                "object": "file",
                "path": "/home/alice/notes.txt",
                "size": 100,
                "offset": 10,
                "length": 20,
                "next_offset": 30,
                "mtime_ns": 1700000000000000000,
                "content": "01234567890123456789",
            },
        )

    async with _mock_client(handler) as client:
        ranged = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/notes.txt", "offset": 10, "limit": 20},
            server_client=client,
        )
        server_cred = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/forbidden.txt"},
            server_client=client,
        )
        unowned = await _call(
            "sys_host_read_file",
            {"host_id": "unowned-host", "path": "/home/alice/notes.txt"},
            server_client=client,
        )
        offline = await _call(
            "sys_host_read_file",
            {"host_id": "offline-host", "path": "/home/alice/notes.txt"},
            server_client=client,
        )
        bad_range = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/notes.txt", "offset": -1},
            server_client=client,
        )

    assert seen[0] == (
        f"/v1/hosts/{_HOST_ID}/files/home/alice/notes.txt",
        {"offset": "10", "limit": "20"},
    )
    assert ranged["next_offset"] == 30
    assert ranged["mtime_ns"] == 1700000000000000000
    assert ranged["content"] == "01234567890123456789"
    assert server_cred["error"] == "forbidden_path" and server_cred["status"] == 403
    assert unowned["error"] == "access_denied" and unowned["status"] == 403
    assert offline["error"] == "host_offline" and offline["status"] == 503
    assert bad_range["error"] == "invalid_range" and bad_range["status"] == 400


@pytest.mark.asyncio
async def test_sys_host_read_file_session_mode_ranges_utf8_and_access_checks() -> None:
    """Session mode proxies session filesystem route, enforces ranges, UTF-8, and 403."""
    seen_urls: list[tuple[str, dict[str, str]]] = []
    large_text = "a" * (MAX_TEXT_FILE_BYTES + 10)
    utf8_text = "hi 👋 world"

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append((request.url.path, dict(request.url.params)))
        if request.url.path.endswith("/denied.txt"):
            return httpx.Response(403, json={"detail": "forbidden"})
        if request.url.path.endswith("/secret-link"):
            return httpx.Response(
                200,
                json={
                    "object": "session.environment.filesystem.file_content",
                    "path": "/home/alice/.env",
                    "encoding": "utf-8",
                    "content": "SECRET=1",
                },
            )
        if request.url.path.endswith("/big.log"):
            return httpx.Response(
                200,
                json={
                    "object": "session.environment.filesystem.file_content",
                    "path": "big.log",
                    "encoding": "utf-8",
                    "content": large_text,
                    "truncated": False,
                },
            )
        if request.url.path.endswith("/dir"):
            return httpx.Response(200, json={"object": "list", "data": [], "has_more": False})
        if request.url.path.endswith("/bin.dat"):
            return httpx.Response(
                200,
                json={
                    "object": "session.environment.filesystem.file_content",
                    "path": "bin.dat",
                    "encoding": "base64",
                    "content": "AAAA",
                },
            )
        return httpx.Response(
            200,
            json={
                "object": "session.environment.filesystem.file_content",
                "path": "notes.txt",
                "encoding": "utf-8",
                "content": utf8_text,
                "truncated": False,
            },
        )

    async with _mock_client(handler) as client:
        whole = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "notes.txt"},
            server_client=client,
        )
        # "hi " is 3 bytes, "👋" is 4 bytes; limit=5 stops before splitting "👋".
        part1 = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "notes.txt", "offset": 0, "limit": 5},
            server_client=client,
        )
        part2 = await _call(
            "sys_host_read_file",
            {
                "session_id": _SESSION_ID,
                "path": "notes.txt",
                "offset": part1["next_offset"],
                "limit": 64,
            },
            server_client=client,
        )
        mid_char = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "notes.txt", "offset": 4, "limit": 10},
            server_client=client,
        )
        abs_req = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "/tmp/notes.txt"},
            server_client=client,
        )
        too_large = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "big.log"},
            server_client=client,
        )
        denied = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "denied.txt"},
            server_client=client,
        )
        cred_resolved = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "secret-link"},
            server_client=client,
        )
        is_dir = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "dir"},
            server_client=client,
        )
        binary = await _call(
            "sys_host_read_file",
            {"session_id": _SESSION_ID, "path": "bin.dat"},
            server_client=client,
        )

    assert whole == {
        "object": "file",
        "path": "notes.txt",
        "size": len(utf8_text.encode("utf-8")),
        "content": utf8_text,
    }
    assert part1["content"] == "hi "
    assert part1["next_offset"] == 3
    assert part1["mtime_ns"] is None
    assert part2["content"] == "👋 world"
    assert part2["next_offset"] is None
    assert mid_char["error"] == "not_utf8" and mid_char["status"] == 400
    assert abs_req["object"] == "file"
    # Absolute path in session mode passes base=host so server enforces LEVEL_OWNER.
    assert any(
        path.endswith("/filesystem/tmp/notes.txt") and params == {"base": "host"}
        for path, params in seen_urls
    )
    assert too_large["error"] == "too_large" and too_large["status"] == 413
    assert denied["error"] == "access_denied" and denied["status"] == 403
    assert cred_resolved["error"] == "forbidden_path" and cred_resolved["status"] == 403
    assert is_dir["error"] == "is_a_directory" and is_dir["status"] == 400
    assert binary["error"] == "not_utf8" and binary["status"] == 400


class _HeaderAuth:
    """Minimal header-backed auth stub for owner-scoping checks."""

    def get_user_id(self, request: object) -> str | None:
        headers = getattr(request, "headers", {})
        return headers.get("x-test-user")


@pytest.mark.asyncio
async def test_sys_host_list_and_read_file_end_to_end_against_real_hosts_router(
    db_uri: str,
) -> None:
    """End-to-end check wiring execute_tool against the real FastAPI hosts router."""
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    auth: Any = _HeaderAuth()

    app = FastAPI()
    app.state.orchestration_hosts = OrchestrationHosts(
        hosts=frozenset({_HOST_ID}),
        allowed_agents=frozenset({"coord"}),
    )
    app.state.scripted_host_policy = ScriptedHostPolicy(
        rules=(HostRule(host=_HOST_ID, agents=frozenset({"*"})),)
    )
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=perm_store,
        ),
        prefix="/v1",
    )

    host_store.upsert_on_connect(_HOST_ID, "real-box", "alice@example.com")
    registry.register(
        _HOST_ID,
        type("FakeWS", (), {})(),
        HostHelloFrame(
            version="0.9.0",
            frame_protocol_version=1,
            name="real-box",
            home_dir="/home/alice",
            capabilities=[CAP_TEXT_FILE_RANGES],
            host_capabilities=["os:linux", "tool:xcode"],
            placement="manual",
            max_load=6,
        ),
        owner="alice@example.com",
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": "alice@example.com"},
    ) as alice_client:
        listed = await _call("sys_host_list", {}, server_client=alice_client)
        cred_refused = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/.env"},
            server_client=alice_client,
        )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": "bob@example.com"},
    ) as bob_client:
        bob_hosts = await _call("sys_host_list", {}, server_client=bob_client)
        bob_read = await _call(
            "sys_host_read_file",
            {"host_id": _HOST_ID, "path": "/home/alice/readme.md"},
            server_client=bob_client,
        )

    assert len(listed["hosts"]) == 1
    assert listed["hosts"][0]["home_dir"] == "/home/alice"
    assert listed["hosts"][0]["orchestration_only"] is True
    assert listed["hosts"][0]["capabilities"] == ["os:linux", "tool:xcode"]
    assert listed["hosts"][0]["placement"] == "manual"
    assert listed["hosts"][0]["max_load"] == 6
    assert listed["hosts"][0]["placement_policy"] == {
        "configured": True,
        "allowed_agents": ["*"],
    }
    assert cred_refused["error"] == "forbidden_path" and cred_refused["status"] == 403
    assert bob_hosts["hosts"] == []
    assert bob_read["error"] == "access_denied" and bob_read["status"] == 403


# ── sys_host_list_dir & sys_host_search_files ────────────


@pytest.mark.asyncio
async def test_sys_host_list_dir_and_search_files_validation() -> None:
    """Runner handlers reject missing server client, traversal, .ssh, and bad params."""
    no_client_list = await _call("sys_host_list_dir", {"host_id": _HOST_ID, "path": "/tmp"})
    assert "requires server access" in no_client_list["error"]

    no_client_search = await _call(
        "sys_host_search_files", {"host_id": _HOST_ID, "path": "/tmp", "glob": "*.py"}
    )
    assert "requires server access" in no_client_search["error"]

    def never_called(request: httpx.Request) -> httpx.Response:
        raise AssertionError(f"unexpected HTTP call: {request.url}")

    async with _mock_client(never_called) as client:
        trav = await _call(
            "sys_host_list_dir",
            {"host_id": _HOST_ID, "path": "/home/alice/../etc"},
            server_client=client,
        )
        assert trav["error"] == "invalid_path" and trav["status"] == 400

        ssh = await _call(
            "sys_host_list_dir",
            {"host_id": _HOST_ID, "path": "/home/alice/.ssh"},
            server_client=client,
        )
        assert ssh["error"] == "forbidden_path" and ssh["status"] == 403

        no_filter = await _call(
            "sys_host_search_files",
            {"host_id": _HOST_ID, "path": "/home/alice"},
            server_client=client,
        )
        assert no_filter["error"] == "invalid_arguments" and no_filter["status"] == 400

        bad_regex = await _call(
            "sys_host_search_files",
            {"host_id": _HOST_ID, "path": "/home/alice", "pattern": "[bad", "regex": True},
            server_client=client,
        )
        assert bad_regex["error"] == "invalid_pattern" and bad_regex["status"] == 400


@pytest.mark.asyncio
async def test_sys_host_list_dir_and_search_files_end_to_end(tmp_path: Any) -> None:
    """End-to-end MCP tool -> FastAPI hosts router -> host tunnel -> host daemon fs ops."""
    from pathlib import Path

    from omnigent.host.connect import HostProcess
    from omnigent.host.frames import HostFsRequestFrame, decode_host_frame

    class _HeaderAuth:
        def get_user_id(self, request: Any) -> str | None:
            return request.headers.get("X-Test-User")

    workspace = Path(tmp_path) / "repo"
    workspace.mkdir()
    (workspace / "notes.md").write_text("alpha\nFIND_ME_42\n", encoding="utf-8")
    (workspace / ".secret").write_text("hidden\n", encoding="utf-8")

    db_uri = f"sqlite:///{tmp_path / 'e2e_list_search.db'}"
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    auth: Any = _HeaderAuth()

    app = FastAPI()
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=auth,
            permission_store=perm_store,
        ),
        prefix="/v1",
    )

    daemon = HostProcess.__new__(HostProcess)

    class _FakeWS:
        async def send_text(self, data: str) -> None:
            return None

        async def receive_text(self) -> str:
            return ""

        async def close(self, code: int = 1000, reason: str = "") -> None:
            return None

    host_store.upsert_on_connect(_HOST_ID, "workstation-1", "alice@example.com")
    conn = registry.register(
        _HOST_ID,
        _FakeWS(),
        HostHelloFrame(
            version="0.9.0",
            frame_protocol_version=1,
            name="workstation-1",
            home_dir=str(tmp_path),
            capabilities=[CAP_HOST_LIST_SEARCH],
        ),
        owner="alice@example.com",
    )

    def _dispatch_frame(target_conn: Any, raw_frame: str) -> None:
        frame = decode_host_frame(raw_frame)
        if isinstance(frame, HostFsRequestFrame):
            result = daemon._handle_fs_request(frame)
            fut = target_conn.pending_fs_requests.get(frame.request_id)
            if fut is not None and not fut.done():
                fut.set_result(
                    {
                        "status": result.status,
                        "payload": result.payload,
                        "error_status": result.error_status,
                        "error_code": result.error_code,
                        "error": result.error,
                    }
                )

    registry.send_text = _dispatch_frame  # type: ignore[method-assign]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": "alice@example.com"},
    ) as alice_client:
        # Works by host_id.
        listed = await _call(
            "sys_host_list_dir",
            {"host_id": _HOST_ID, "path": str(workspace)},
            server_client=alice_client,
        )
        assert listed["object"] == "dir_listing"
        assert [e["name"] for e in listed["entries"]] == ["notes.md"]
        assert listed["truncated"] is False

        # Works by unique host name too.
        searched = await _call(
            "sys_host_search_files",
            {
                "host_id": "workstation-1",
                "path": str(workspace),
                "pattern": r"FIND_ME_\d+",
                "regex": True,
            },
            server_client=alice_client,
        )
        assert searched["object"] == "search_results"
        assert [(m["path"], m["line"]) for m in searched["matches"]] == [("notes.md", 2)]
        assert searched["truncated"] is False

        # Tail-first search finds entries past max_bytes on large append-only files.
        large_log = workspace / "append.log"
        large_log.write_text(
            ("older filler line\n" * 100) + "FINAL_TAIL_TOKEN\n", encoding="utf-8"
        )
        tail_searched = await _call(
            "sys_host_search_files",
            {
                "host_id": "workstation-1",
                "path": str(workspace),
                "glob": "append.log",
                "pattern": "FINAL_TAIL_TOKEN",
                "max_bytes": 128,
                "from_end": True,
            },
            server_client=alice_client,
        )
        assert tail_searched["object"] == "search_results"
        assert [m["snippet"] for m in tail_searched["matches"]] == ["FINAL_TAIL_TOKEN"]
        assert tail_searched["truncated"] is True
        assert tail_searched["truncated_reason"] == "max_bytes"

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": "bob@example.com"},
    ) as bob_client:
        denied = await _call(
            "sys_host_list_dir",
            {"host_id": _HOST_ID, "path": str(workspace)},
            server_client=bob_client,
        )
        assert denied["error"] == "access_denied" and denied["status"] == 403

    # Older host without CAP_HOST_LIST_SEARCH returns 409 host_upgrade_required.
    conn.hello.capabilities = []
    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"X-Test-User": "alice@example.com"},
    ) as alice_client:
        upgrade = await _call(
            "sys_host_list_dir",
            {"host_id": _HOST_ID, "path": str(workspace)},
            server_client=alice_client,
        )
        assert upgrade["error"] == "host_upgrade_required" and upgrade["status"] == 409


@pytest.mark.asyncio
async def test_sys_host_list_dir_single_user_resolves_local_host_by_name(tmp_path: Any) -> None:
    """In single-user mode (auth_provider=None), host names resolve under the 'local' owner."""
    db_uri = f"sqlite:///{tmp_path / 'single_user_hosts.db'}"
    registry = HostRegistry()
    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)

    app = FastAPI()
    app.include_router(
        create_hosts_router(
            registry,
            host_store,
            conv_store,
            auth_provider=None,
            permission_store=perm_store,
        ),
        prefix="/v1",
    )

    # Register an offline host owned by the reserved "local" user.
    host_store.upsert_on_connect(_HOST_ID, "local-box", "local")

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        res = await _call(
            "sys_host_list_dir",
            {"host_id": "local-box", "path": str(tmp_path)},
            server_client=client,
        )
        missing = await _call(
            "sys_host_list_dir",
            {"host_id": "no-such-box", "path": str(tmp_path)},
            server_client=client,
        )

    assert res["error"] == "host_offline" and res["status"] == 503
    assert missing["error"] == "host_not_found" and missing["status"] == 404
