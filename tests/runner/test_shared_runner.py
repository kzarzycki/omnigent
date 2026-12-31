"""A runner that several top-level sessions use keeps each one's workspace and leaves in time."""

from __future__ import annotations

import dataclasses
import subprocess
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner import app as app_module
from omnigent.runner import shared_runner as shared_runner_module
from omnigent.runner.app import create_runner_app
from omnigent.runner.native import orchestration
from omnigent.runner.resource_registry import SessionResourceRegistry
from omnigent.runner.shared_runner import (
    SessionDirectories,
    SessionFilesystemRegistries,
    SharedMcpManager,
    session_mcp_manager,
    set_directory_resolver,
)
from tests.runner import test_enforce_sandbox_gate as sandbox_gate


class _Pool:
    def __init__(self, cwd: Path | None) -> None:
        self.cwd = cwd
        self.shut_down = False

    async def shutdown(self) -> None:
        self.shut_down = True


async def test_each_workspace_has_one_mcp_pool_until_its_last_session_leaves() -> None:
    workspaces = {"a": Path("/one"), "b": Path("/one"), "c": Path("/two")}
    manager = SharedMcpManager(_Pool)
    manager.workspace_of = workspaces.get
    one, two = manager.for_session("a"), manager.for_session("c")
    assert session_mcp_manager(manager, "b") is one
    assert (one.cwd, two.cwd) == (Path("/one"), Path("/two"))

    await manager.forget_session("a")
    assert not one.shut_down
    await manager.forget_session("b")
    assert one.shut_down and not two.shut_down
    await manager.forget_session("b")
    assert manager.for_session("a") is not one
    await manager.shutdown()
    assert two.shut_down
    plain = _Pool(None)
    assert session_mcp_manager(plain, "a") is plain


async def test_file_changes_go_to_the_registry_of_their_session() -> None:
    calls: list[tuple[Any, ...]] = []

    class _Registry:
        def __init__(self, name: str) -> None:
            self.name = name

        def forget_original(self, path: str, *, session_id: str) -> None:
            calls.append((self.name, "forget", path, session_id))

        def seed_snapshot(self, path: str, original: str, *, session_id: str) -> None:
            calls.append((self.name, "seed", path, original, session_id))

        def record_change(self, path: str, operation: str, session_id: str) -> None:
            calls.append((self.name, "record", path, operation, session_id))

        async def record_tracked_change(self, *args: Any) -> None:
            calls.append((self.name, "tracked", *args))

    registries = SessionFilesystemRegistries(_Registry)
    registries.forget_original("f", session_id="a")
    registries.seed_snapshot("f", "old", session_id="b")
    registries.record_change("f", "deleted", "a")
    await registries.record_tracked_change("f", "modified", "b", "reader")
    registries.unregister_conversation("a")
    assert calls == [
        ("a", "forget", "f", "a"),
        ("b", "seed", "f", "old", "b"),
        ("a", "record", "f", "deleted", "a"),
        ("b", "tracked", "f", "modified", "b", "reader"),
    ]


def test_a_session_s_environment_is_rooted_in_its_own_workspace(tmp_path: Path) -> None:
    for name in ("runner", "one"):
        (tmp_path / name).mkdir()
    registry = SessionResourceRegistry(runner_workspace=tmp_path / "runner")
    assert registry.compute_default_env_root("a", None) == str(tmp_path / "runner")
    registry.session_workspace_of = {"a": tmp_path / "one"}.get
    assert registry.compute_default_env_root("a", None) == str(tmp_path / "one")
    assert registry.compute_default_env_root("b", None) == str(tmp_path / "runner")
    assert str(registry._create_primary_env("a", None).cwd) == str(tmp_path / "one")


@pytest.fixture(autouse=True)
def no_sessions_from_other_tests(monkeypatch: pytest.MonkeyPatch) -> None:
    """The sessions a runner serves are kept per process, so other tests' would count here."""
    monkeypatch.setattr("omnigent.runner.app._session_agent_ids_ref", {})
    monkeypatch.setattr("omnigent.runner.shared_runner._resolve_directory", None)


class _Processes:
    """The process manager as the runner's idle check reads it: session -> worker released."""

    def __init__(self) -> None:
        self.workers: dict[str, bool] = {}

    def has_session(self, session_id: str) -> bool:
        return session_id in self.workers

    def worker_released(self, session_id: str) -> bool:
        return self.workers.get(session_id, False)

    def __getattr__(self, name: str) -> Callable[..., Any]:
        async def done(*_: Any, **__: Any) -> None:
            return None

        return done


def _runner(
    tmp_path: Path,
    *,
    shared: bool,
    rows: dict[str, dict[str, Any]],
    processes: Any = None,
    spec_resolver: Any = None,
    mcp_manager: Any = None,
) -> SimpleNamespace:
    """A runner app over a server that answers each session's row from *rows*."""

    def answer(request: httpx.Request) -> httpx.Response:
        row = rows.get(request.url.path.removeprefix("/v1/sessions/"))
        return httpx.Response(200, json=row) if row else httpx.Response(404, json={})

    processes = processes or _Processes()
    directory = tmp_path / "runner"
    directory.mkdir()
    server = httpx.AsyncClient(transport=httpx.MockTransport(answer), base_url="http://server")
    app = create_runner_app(
        process_manager=processes,
        spec_resolver=spec_resolver,
        mcp_manager=mcp_manager,
        server_client=server,
        runner_workspace=directory,
        per_session_workspace=False,
        shared_runner=shared,
    )
    client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://runner")
    return SimpleNamespace(
        app=app, client=client, processes=processes, directory=directory, server=server
    )


def _row(session_id: str, **fields: Any) -> dict[str, Any]:
    return {"id": session_id, "created_at": 1, "agent_id": "agent", "labels": {}, **fields}


async def _first_use(runner: SimpleNamespace, session_id: str) -> None:
    """Read the session's row into the runner, as its init does."""
    path = f"/v1/sessions/{session_id}/resources/environments/default/changes"
    await runner.client.get(path)


async def _files(runner: SimpleNamespace, session_id: str) -> set[str]:
    path = f"/v1/sessions/{session_id}/resources/environments/default/filesystem"
    response = await runner.client.get(path)
    assert response.status_code == 200, response.text
    return {Path(entry["path"]).name for entry in response.json()["data"]}


async def test_a_sub_agent_without_a_workspace_works_in_its_parent_s(tmp_path: Path) -> None:
    rows = {}
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
        (tmp_path / name / f"{name}.txt").write_text(name)
        rows[name] = _row(name, workspace=str(tmp_path / name))
    rows["child"] = _row("child", workspace=None, parent_session_id="two")
    runner = _runner(tmp_path, shared=True, rows=rows)
    for session_id in rows:
        await runner.client.get(
            f"/v1/sessions/{session_id}/resources/environments/default/changes"
        )
    assert await _files(runner, "one") == {"one.txt"}
    assert await _files(runner, "two") == {"two.txt"}
    assert await _files(runner, "child") == {"two.txt"}


async def test_a_sub_agent_s_changed_files_are_those_of_its_parent_s_checkout(
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    (checkout / "new.txt").write_text("new")
    rows = {
        "parent": _row("parent", workspace=str(checkout)),
        "child": _row("child", workspace=None, parent_session_id="parent"),
    }
    runner = _runner(tmp_path, shared=True, rows=rows)
    path = "/v1/sessions/child/resources/environments/default/changes"
    response = await runner.client.get(path)
    assert [entry["path"] for entry in response.json()["data"]] == ["new.txt"]


_LAUNCH_CONFIGS = {
    "kiro": orchestration._kiro_native_launch_config,
    "pi": orchestration._pi_native_launch_config,
    "codex": orchestration._codex_native_launch_config,
    "opencode": orchestration._opencode_native_launch_config,
}


@pytest.mark.parametrize("harness", _LAUNCH_CONFIGS)
@pytest.mark.parametrize("shared", [True, False])
async def test_a_native_sub_agent_starts_in_its_parent_s_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, harness: str, shared: bool
) -> None:
    (tmp_path / "repo").mkdir()
    rows = {
        "parent": _row("parent", workspace=str(tmp_path / "repo")),
        "child": _row("child", workspace=None, parent_session_id="parent"),
        "grandchild": _row("grandchild", workspace=None, parent_session_id="child"),
    }
    runner = _runner(tmp_path, shared=shared, rows=rows)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(runner.directory))
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://server")
    launch_config = _LAUNCH_CONFIGS[harness]
    # Its parent's row was never read here, as after a restart.
    config = await launch_config(session_id="grandchild", server_client=runner.server)
    # Alone on its runner, the runner's own workspace is the parent's.
    assert config.workspace == (tmp_path / "repo" if shared else runner.directory)
    own = await launch_config(session_id="parent", server_client=runner.server)
    assert own.workspace == tmp_path / "repo"


class _LaunchedInError(Exception):
    """Ends a launch once its directory is known, before it touches any CLI."""


@pytest.mark.parametrize("terminal", ["claude", "antigravity", "repl"])
async def test_a_sub_agent_s_terminal_opens_in_its_parent_s_workspace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, terminal: str
) -> None:
    (tmp_path / "repo").mkdir()
    rows = {
        "parent": _row("parent", workspace=str(tmp_path / "repo")),
        "child": _row("child", workspace=None, parent_session_id="parent"),
    }
    runner = _runner(tmp_path, shared=True, rows=rows)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(runner.directory))

    def stopping(name: str) -> None:
        resolve = getattr(orchestration, name)

        def stop(workspace: str | None) -> Path:
            raise _LaunchedInError(str(resolve(workspace)))

        monkeypatch.setattr(orchestration, name, stop)

    stopping("_claude_session_workspace")
    stopping("_codex_session_workspace")

    class _Registry:
        async def launch_auxiliary_terminal(self, *_: Any, **launch: Any) -> None:
            raise _LaunchedInError(launch["spec"].os_env.cwd)

        launch_terminal = launch_auxiliary_terminal

    launch = getattr(orchestration, f"_auto_create_{terminal}_terminal")
    with pytest.raises(_LaunchedInError, match=f"^{tmp_path / 'repo'}$"):
        await launch("child", _Registry(), lambda *_: None, server_client=runner.server)


@pytest.mark.parametrize("shared", [True, False])
async def test_a_named_sub_agent_stays_in_its_parent_s_workspace_when_its_agent_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    """Its first turn names an agent revision, which drops what the runner read about it."""
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "repo.txt").write_text("repo")
    rows = {
        "parent": _row("parent", workspace=str(repo)),
        "child": _row(
            "child", workspace=None, parent_session_id="parent", sub_agent_name="helper"
        ),
    }
    turn = sandbox_gate._TurnHarnessClient(
        [
            'data: {"type":"response.created","response":{"id":"r"}}\n\n',
            'data: {"type":"response.completed","response":{"id":"r"}}\n\n',
        ]
    )

    async def spec(agent_id: str, session_id: str | None = None) -> Any:
        parent = sandbox_gate._spec_with_enforce_sandbox(write_paths=["."])
        parent.sub_agents = [dataclasses.replace(parent, name="helper")]
        return parent

    directories: list[Path] = []
    build_env = app_module._build_spawn_env_from_spec

    def spying(*args: Any, **kwargs: Any) -> Any:
        if kwargs.get("session_id") == "child":
            directories.append(kwargs["cwd"])
        return build_env(*args, **kwargs)

    monkeypatch.setattr(app_module, "_build_spawn_env_from_spec", spying)
    runner = _runner(
        tmp_path,
        shared=shared,
        rows=rows,
        processes=sandbox_gate._TurnProcessManager(turn),
        spec_resolver=spec,
    )

    async def launch(**launched: Any) -> None:
        directories.append(Path(launched["spec"].os_env.cwd))
        raise RuntimeError("known now")

    runner.app.state.session_resource_registry.launch_auxiliary_terminal = launch
    for session_id in rows:
        body = {"session_id": session_id, "agent_id": "agent"}
        assert (await runner.client.post("/v1/sessions", json=body)).status_code == 201
    del rows["parent"]  # unreadable from here on
    for revision in ("one", "two"):
        response = await runner.client.post(
            "/v1/sessions/child/events?stream=true",
            json={
                "type": "message",
                "role": "user",
                "agent_id": "agent",
                "agent_revision": revision,
                "content": [{"type": "input_text", "text": "hi"}],
            },
        )
        assert response.status_code == 200
    await runner.client.post("/v1/sessions/child/agent-cache/reset", json={"agent_id": "agent"})
    await runner.client.post(
        "/v1/sessions/child/resources/terminals", json={"terminal": "bash", "session_key": "k"}
    )
    expected = repo if shared else runner.directory
    assert len(directories) >= 3 and set(directories) == {expected}
    assert await _files(runner, "child") == ({"repo.txt"} if shared else set())
    inherited = await shared_runner_module.inherited_workspace("child")
    assert inherited == (str(repo) if shared else None)


async def test_a_session_s_directory_is_read_once_and_never_guessed() -> None:
    rows: dict[str, tuple[str | None, str | None]] = {
        "child": (None, "parent"),
        "loop": (None, "loop"),
        "bare": (None, None),
    }
    reads: list[str] = []

    async def read(session_id: str) -> tuple[str | None, str | None] | None:
        reads.append(session_id)
        return rows.get(session_id)

    directories = SessionDirectories(read)
    for unknown in ("child", "loop", "bare", "gone"):
        with pytest.raises(OmnigentError):
            await directories.resolve(unknown)
        with pytest.raises(OmnigentError):
            directories.known(unknown)
    rows["parent"] = (" /repo ", None)
    reads.clear()
    assert await directories.resolve("child") == directories.known("child") == Path("/repo")
    assert reads == ["parent"]

    directories.stored("parent", "/moved", None)
    assert directories.known("child") == Path("/moved")
    directories.forget("parent")
    assert directories.known("child") == Path("/moved")
    directories.forget("child")
    with pytest.raises(OmnigentError):
        directories.known("child")


async def test_a_native_sub_agent_never_starts_in_the_shared_directory(tmp_path: Path) -> None:
    rows = {"orphan": _row("orphan", workspace=None, parent_session_id="gone")}
    _runner(tmp_path, shared=True, rows=rows)
    with pytest.raises(OmnigentError) as caught:
        await shared_runner_module.inherited_workspace("orphan")
    assert caught.value.code == ErrorCode.WORKSPACE_MISSING
    set_directory_resolver(None)
    assert await shared_runner_module.inherited_workspace("orphan") is None


@pytest.mark.parametrize("shared", [True, False])
async def test_a_runner_leaves_once_nobody_on_it_holds_a_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shared: bool
) -> None:
    if not shared:
        monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", "first")
    rows = {name: _row(name, workspace=str(tmp_path)) for name in ("first", "second")}
    runner = _runner(tmp_path, shared=shared, rows=rows)
    released = runner.app.state.released_by_agents
    # Its first session may still be on its way.
    assert not released()

    for session_id in rows:
        await runner.client.get(
            f"/v1/sessions/{session_id}/resources/environments/default/changes"
        )
    assert runner.app.state.served_session_ids() == set(rows)
    # A session that never ran holds nothing, but an unshared runner waits for its own.
    assert released() is shared

    runner.processes.workers = {"first": True, "second": False}
    assert not released()
    runner.processes.workers["second"] = True
    assert released()

    # The first session leaves for good; only an unshared runner is still its.
    await runner.client.delete("/v1/sessions/first")
    del runner.processes.workers["first"]
    assert released() is shared
    runner.processes.workers["second"] = False
    assert not released()


async def test_a_request_whose_parent_row_cannot_be_read_is_refused(tmp_path: Path) -> None:
    rows = {"orphan": _row("orphan", workspace=None, parent_session_id="gone")}
    runner = _runner(tmp_path, shared=True, rows=rows)
    response = await runner.client.post(
        "/v1/sessions/orphan/background-title",
        json={"prompt": "hi", "agent_id": "agent"},
    )
    assert response.status_code == 410
    assert response.json()["error"]["code"] == ErrorCode.WORKSPACE_MISSING


async def test_a_sub_agent_s_mcp_pool_uses_its_parent_s_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    rows = {
        "parent": _row("parent", workspace=str(repo)),
        "child": _row("child", workspace=None, parent_session_id="parent"),
    }
    manager = SharedMcpManager(_Pool)
    runner = _runner(tmp_path, shared=True, rows=rows, mcp_manager=manager)
    await _first_use(runner, "child")
    assert manager.for_session("child").cwd == repo.resolve()


async def test_a_request_to_a_runner_that_never_saw_the_parent_finds_its_files(
    tmp_path: Path,
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / "repo.txt").write_text("repo")
    rows = {
        "parent": _row("parent", workspace=str(repo)),
        "child": _row("child", workspace=None, parent_session_id="parent"),
    }
    runner = _runner(tmp_path, shared=True, rows=rows)
    assert await _files(runner, "child") == {"repo.txt"}
