"""A host starts one runner for an opted-in agent and gives it more sessions."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.debug_logging import PRIMARY_SESSION_ID_ENV_VAR
from omnigent.host import connect, shared_runner
from omnigent.host.connect import HostProcess, _RunnerHandle
from omnigent.host.frames import (
    HostHelloFrame,
    HostLaunchRunnerFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity
from omnigent.onboarding.acp_auth import AcpAgentEntry
from omnigent.runner.identity import RUNNER_SHARED_ENV_VAR, RUNNER_WORKSPACE_ENV_VAR

_SESSION = "c" * 32


class _Proc:
    def __init__(self, returncode: int | None = None) -> None:
        self.returncode = returncode
        self.pid = 1

    def poll(self) -> int | None:
        return self.returncode


@pytest.fixture
def host(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HostProcess:
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    host = HostProcess(
        identity=HostIdentity(host_id="host_test_shared", name="test-laptop"),
        server_url="http://localhost:8000",
    )
    monkeypatch.setattr(host, "_current_auth_token", lambda **_: None)
    return host


@pytest.fixture
def spawned(
    host: HostProcess, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> list[SimpleNamespace]:
    """What each runner was started with, in place of a real process."""
    calls: list[SimpleNamespace] = []

    def spawn(env: dict[str, str], slug: str, cwd: Path, *, session_id: str | None) -> Any:
        log = tmp_path / f"runner-{slug}{len(calls)}.log"
        log.write_text("log\n")
        calls.append(SimpleNamespace(env=env, slug=slug, cwd=cwd, session_id=session_id, log=log))
        return _Proc(), log

    async def watch(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(host, "_spawn_runner_proc", spawn)
    monkeypatch.setattr(host, "_watch_runner", watch)
    monkeypatch.setattr(host, "_watch_runner_connect", watch)
    return calls


def _frame(workspace: Path, token: str = "token", **fields: Any) -> HostLaunchRunnerFrame:
    fields.setdefault("shared_agent", "cloud")
    return HostLaunchRunnerFrame(
        request_id="r", binding_token=token, workspace=str(workspace), **fields
    )


def test_the_new_fields_survive_the_wire_and_are_left_out_when_unset(tmp_path: Path) -> None:
    hello = HostHelloFrame(version="0", frame_protocol_version=1, name="h")
    assert "shared_worker_agents" not in encode_host_frame(hello)
    assert decode_host_frame(encode_host_frame(hello)).shared_worker_agents is None
    for agents in ([], ["cloud"]):
        hello.shared_worker_agents = agents
        assert decode_host_frame(encode_host_frame(hello)).shared_worker_agents == agents

    plain = encode_host_frame(_frame(tmp_path, shared_agent=None))
    assert "shared_agent" not in plain and "join_runner_id" not in plain
    joined = decode_host_frame(encode_host_frame(_frame(tmp_path, join_runner_id="runner-1")))
    assert (joined.shared_agent, joined.join_runner_id) == ("cloud", "runner-1")


def test_a_host_advertises_only_the_agents_that_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    entries = [
        AcpAgentEntry(slug="cloud", name="Cloud", command="cloud", shared_worker=True),
        AcpAgentEntry(slug="plain", name="Plain", command="plain"),
    ]
    monkeypatch.setattr(shared_runner, "acp_agents", lambda: entries)
    assert shared_runner.shared_worker_agent_slugs() == ["cloud"]

    def broken() -> list[AcpAgentEntry]:
        raise ValueError("acp agent shared_worker must be a boolean")

    monkeypatch.setattr(shared_runner, "acp_agents", broken)
    assert shared_runner.shared_worker_agent_slugs() == []
    monkeypatch.setattr(shared_runner, "IS_WINDOWS", True)
    assert shared_runner.shared_worker_agent_slugs() is None


async def test_a_shared_runner_starts_with_nothing_of_the_first_session(
    host: HostProcess, spawned: list[SimpleNamespace], tmp_path: Path
) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    configs: list[str] = []
    original = connect._write_runner_session_config

    def record(owner: str, *args: Any) -> Path:
        configs.append(owner)
        return original(owner, *args)

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(connect, "_write_runner_session_config", record)
        result = await host._handle_launch(
            _frame(workspace, session_id=_SESSION, inference_config={"a": 1})
        )

    assert result.status == "launched"
    [call] = spawned
    assert call.cwd == tmp_path / "data" / "shared-runner" and call.cwd.is_dir()
    assert call.env[RUNNER_WORKSPACE_ENV_VAR] == str(call.cwd)
    assert call.env[RUNNER_SHARED_ENV_VAR] == "1"
    assert PRIMARY_SESSION_ID_ENV_VAR not in call.env
    assert (call.slug, call.session_id) == ("shared-cloud-", None)
    assert configs == [result.runner_id]
    assert host._runners[result.runner_id].session_id is None
    # ``debug logs --session`` finds a log by the session id in its name.
    [named] = tmp_path.glob(f"runner-{_SESSION}-*.log")
    assert named.samefile(call.log) and not named.is_symlink()


async def test_an_unshared_runner_starts_as_before(
    host: HostProcess, spawned: list[SimpleNamespace], tmp_path: Path
) -> None:
    await host._handle_launch(_frame(tmp_path, session_id=_SESSION, shared_agent=None))
    [call] = spawned
    assert (call.cwd, call.slug, call.session_id) == (tmp_path, f"{_SESSION}-", _SESSION)
    assert call.env[RUNNER_WORKSPACE_ENV_VAR] == str(tmp_path)
    assert call.env[PRIMARY_SESSION_ID_ENV_VAR] == _SESSION
    assert RUNNER_SHARED_ENV_VAR not in call.env


async def test_a_session_joins_a_live_runner_and_gets_its_missing_workspace_back(
    host: HostProcess,
    spawned: list[SimpleNamespace],
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    first = await host._handle_launch(_frame(tmp_path, session_id="d" * 32))
    missing = tmp_path / "missing"
    for _ in range(2):  # the second join finds the log already named
        joined = await host._handle_launch(
            _frame(missing, "other", session_id=_SESSION, join_runner_id=first.runner_id)
        )
        assert (joined.status, joined.runner_id) == ("launched", first.runner_id)
    assert missing.is_dir()
    assert len(spawned) == 1
    assert len(list(tmp_path.glob(f"runner-{_SESSION}-*.log"))) == 1
    assert "Could not name" not in caplog.text


async def test_a_join_stops_the_runner_the_session_had_before(
    host: HostProcess,
    spawned: list[SimpleNamespace],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stopped: list[str] = []
    monkeypatch.setattr(host, "_spawn_superseded_stop", lambda rid, *_, **__: stopped.append(rid))
    for name in ("shared", "before", "other"):
        host._runners[name] = _RunnerHandle(proc=_Proc(), log_path=tmp_path / f"{name}.log")
    frame = _frame(
        tmp_path,
        session_id=_SESSION,
        join_runner_id="shared",
        superseded_runner_ids=("before", "shared", "gone"),
    )
    assert (await host._handle_launch(frame)).runner_id == "shared"
    assert stopped == ["before"]
    assert set(host._runners) == {"shared", "other"}


@pytest.mark.parametrize("state", ["unknown", "exited", "stopping", "older build"])
async def test_a_runner_that_cannot_take_the_session_is_replaced_by_a_new_one(
    host: HostProcess, spawned: list[SimpleNamespace], tmp_path: Path, state: str
) -> None:
    if state != "unknown":
        host._runners["old"] = _RunnerHandle(
            proc=_Proc(1 if state == "exited" else None),
            log_path=tmp_path / "runner-old.log",
            stop_requested=state == "stopping",
        )
    if state == "older build":
        host._stale_adopted_runner_ids.add("old")
    result = await host._handle_launch(
        _frame(tmp_path, session_id=_SESSION, join_runner_id="old", superseded_runner_ids=())
    )
    assert (result.status, len(spawned)) == ("launched", 1)
    assert result.runner_id != "old" and result.runner_id in host._runners


def test_a_log_that_cannot_be_named_does_not_fail_the_launch(tmp_path: Path) -> None:
    shared_runner.link_session_log(tmp_path / "runner-gone.log", _SESSION)
    assert not list(tmp_path.iterdir())


async def test_a_shared_runner_plans_mcp_secrets_from_the_session_workspace(
    host: HostProcess,
    spawned: list[SimpleNamespace],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = tmp_path / "work"
    workspace.mkdir()
    planned_workspaces: list[Path] = []
    original = connect._plan_mcp_secrets

    def record(base_env: Any, planned_dir: Path, **kwargs: Any) -> Any:
        planned_workspaces.append(planned_dir)
        return original(base_env, planned_dir, **kwargs)

    monkeypatch.setattr(connect, "_plan_mcp_secrets", record)
    result = await host._handle_launch(_frame(workspace, session_id=_SESSION))

    assert result.status == "launched"
    assert planned_workspaces == [workspace]
    assert spawned[0].cwd == tmp_path / "data" / "shared-runner"
