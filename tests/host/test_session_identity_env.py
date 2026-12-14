"""Per-session identity env (``OMNIGENT_SESSION_ID`` / ``OMNIGENT_SESSION_URL``).

The runner's own environment names only the *primary* session and the server; each of these
tests starts from that and checks what a child session's real launch/turn path hands its shell.
"""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import click
import pytest

from omnigent.debug_logging import (
    PRIMARY_SESSION_ID_ENV_VAR,
    SESSION_ID_ENV_VAR,
    SESSION_URL_ENV_VAR,
    build_session_identity_env,
)
from omnigent.harnesses.codex_native.shell_identity import (
    read_shell_identity,
    rotate_shell_identity,
    write_shell_identity,
)
from omnigent.host.session_env import is_forwardable_name, requested_session_env
from omnigent.inner import acp_executor as acp
from omnigent.inner.agent_env import clean_agent_env
from omnigent.inner.executor import (
    Executor,
    ExecutorConfig,
    ExecutorEvent,
    Message,
    ToolSpec,
    TurnComplete,
)
from omnigent.inner.terminal import TerminalInstance
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.schemas import CreateResponseRequest

SERVER = "https://omnigent.example.com"
PRIMARY = "a" * 32
CHILD = "b" * 32
CHILD_URL = f"{SERVER}/c/{CHILD}"
PRIMARY_URL = f"{SERVER}/c/{PRIMARY}"
_REPO = Path(__file__).resolve().parents[2]


@pytest.fixture
def runner_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A runner that serves PRIMARY: only the primary id and the server URL are known."""
    for name in (SESSION_ID_ENV_VAR, SESSION_URL_ENV_VAR):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv(PRIMARY_SESSION_ID_ENV_VAR, PRIMARY)
    monkeypatch.setenv("RUNNER_SERVER_URL", SERVER + "/")


@pytest.fixture
def stale_parent_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """The runner process itself inherited the primary's identity pair."""
    monkeypatch.setenv(SESSION_ID_ENV_VAR, PRIMARY)
    monkeypatch.setenv(SESSION_URL_ENV_VAR, PRIMARY_URL)


def test_builds_id_and_canonical_url() -> None:
    assert build_session_identity_env(CHILD, SERVER) == {
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: CHILD_URL,
    }


def test_strips_trailing_slashes_from_server_url() -> None:
    assert build_session_identity_env(CHILD, SERVER + "//")[SESSION_URL_ENV_VAR] == CHILD_URL


@pytest.mark.parametrize("server_url", [None, "", "  "])
def test_without_server_url_only_the_id_is_set(server_url: str | None) -> None:
    assert build_session_identity_env(CHILD, server_url) == {SESSION_ID_ENV_VAR: CHILD}


def test_without_session_id_nothing_is_set() -> None:
    assert build_session_identity_env(None, SERVER) == {}


def test_agent_env_admits_identity_variables_and_drops_other_secrets() -> None:
    source = {
        "PATH": "/usr/bin",
        SESSION_ID_ENV_VAR: CHILD,
        SESSION_URL_ENV_VAR: CHILD_URL,
        "AWS_SECRET_ACCESS_KEY": "nope",  # pragma: allowlist secret
    }
    env = clean_agent_env(source=source)
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == CHILD_URL
    assert "AWS_SECRET_ACCESS_KEY" not in env


async def _pane_env(session_id: str) -> dict[str, str]:
    """Launch a real tmux pane owned by *session_id* and read back the env its shell got."""
    parent = Path(tempfile.mkdtemp(prefix="omni-ident-", dir="/tmp"))
    out = parent / "env.json"
    script = f"import json, os; open({str(out)!r}, 'w').write(json.dumps(dict(os.environ)))"
    instance = TerminalInstance(
        name="native",
        session_key="main",
        socket_path=parent / "tmux.sock",
        private_dir=parent,
        command=sys.executable,
        args=["-c", script],
        keep_alive_after_exit=True,
    )
    instance.lifecycle_trace.transfer_session(session_id)
    try:
        await instance.launch(cwd=parent)
        async with asyncio.timeout(10):
            while not out.exists() or not out.read_text():
                await asyncio.sleep(0.02)
        return json.loads(out.read_text())
    finally:
        await instance.close()
        shutil.rmtree(parent, ignore_errors=True)


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.asyncio
@pytest.mark.parametrize("ambient", [False, True])
async def test_native_terminal_shell_names_the_child_not_the_primary(
    runner_env: None, monkeypatch: pytest.MonkeyPatch, ambient: bool
) -> None:
    """Every native harness's terminal goes through this launch, whatever its own env builder."""
    if ambient:
        monkeypatch.setenv(SESSION_ID_ENV_VAR, PRIMARY)
        monkeypatch.setenv(SESSION_URL_ENV_VAR, PRIMARY_URL)
    env = await _pane_env(CHILD)
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == CHILD_URL
    assert env[PRIMARY_SESSION_ID_ENV_VAR] == PRIMARY


@pytest.mark.skipif(shutil.which("tmux") is None, reason="requires a real tmux binary")
@pytest.mark.asyncio
async def test_native_terminal_without_server_url_drops_the_parents_url(
    runner_env: None, stale_parent_identity: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RUNNER_SERVER_URL")
    env = await _pane_env(CHILD)
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert SESSION_URL_ENV_VAR not in env


@pytest.mark.parametrize("ambient", [False, True])
def test_opencode_server_env_names_the_child(
    runner_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ambient: bool
) -> None:
    from omnigent.harnesses.opencode_native import app_server

    if ambient:
        monkeypatch.setenv(SESSION_ID_ENV_VAR, PRIMARY)
        monkeypatch.setenv(SESSION_URL_ENV_VAR, PRIMARY_URL)
    monkeypatch.setattr(app_server, "find_opencode_cli", lambda _p: "/bin/true")
    server = app_server.OpenCodeNativeServer(
        bridge_dir=tmp_path, workspace=tmp_path, verify_version=False, session_id=CHILD
    )
    env = server.env
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == CHILD_URL


def test_opencode_server_env_without_server_url_has_no_parent_url(
    runner_env: None, stale_parent_identity: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from omnigent.harnesses.opencode_native import app_server

    monkeypatch.delenv("RUNNER_SERVER_URL")
    monkeypatch.setattr(app_server, "find_opencode_cli", lambda _p: "/bin/true")
    server = app_server.OpenCodeNativeServer(
        bridge_dir=tmp_path, workspace=tmp_path, verify_version=False, session_id=CHILD
    )
    env = server.env
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert SESSION_URL_ENV_VAR not in env


def _codex_server(tmp_path: Path, session_id: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    from omnigent.harnesses.codex_native import app_server

    monkeypatch.setattr(app_server, "_find_codex_cli", lambda: "/bin/true")
    return app_server.build_codex_native_server(
        socket_path=tmp_path / "s.sock",
        codex_home=tmp_path / "home",
        cwd=tmp_path,
        model=None,
        profile=None,
        bridge_dir=tmp_path / "bridge",
        session_id=session_id,
        primary_session_id=PRIMARY,
        codex_path="/bin/true",
        reconcile_process_registry=False,
    )


@pytest.mark.parametrize("ambient", [False, True])
def test_codex_server_env_names_the_child_and_keeps_the_primary(
    runner_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, ambient: bool
) -> None:
    if ambient:
        monkeypatch.setenv(SESSION_ID_ENV_VAR, PRIMARY)
        monkeypatch.setenv(SESSION_URL_ENV_VAR, PRIMARY_URL)
    env = _codex_server(tmp_path, CHILD, monkeypatch).env
    assert env[SESSION_ID_ENV_VAR] == CHILD
    assert env[SESSION_URL_ENV_VAR] == CHILD_URL
    assert env[PRIMARY_SESSION_ID_ENV_VAR] == PRIMARY


def test_codex_clear_rotation_moves_the_identity_file_to_the_new_session(
    runner_env: None, tmp_path: Path
) -> None:
    """The launch env is fixed; the identity file the shell reads follows /clear."""
    write_shell_identity(tmp_path, session_id=CHILD, primary_session_id=CHILD)
    assert read_shell_identity(tmp_path) == {
        "session_id": CHILD,
        "primary_session_id": CHILD,
        "session_url": CHILD_URL,
    }
    new = "d" * 32
    rotate_shell_identity(tmp_path, old_session_id=CHILD, new_session_id=new)
    assert read_shell_identity(tmp_path) == {
        "session_id": new,
        "primary_session_id": new,
        "session_url": f"{SERVER}/c/{new}",
    }


def test_codex_identity_file_without_server_url_has_no_url(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("RUNNER_SERVER_URL", raising=False)
    write_shell_identity(tmp_path, session_id=CHILD, primary_session_id=PRIMARY)
    assert read_shell_identity(tmp_path) == {"session_id": CHILD, "primary_session_id": PRIMARY}


class _EnvProbe(Executor):
    """An SDK-style executor that builds its subprocess env the way the real ones do."""

    def __init__(self) -> None:
        self.env: dict[str, str] = {}

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        self.env = clean_agent_env()
        yield TurnComplete(response="ok")

    async def close(self) -> None:
        """Nothing to release."""


def _turn(session_id: str) -> tuple[CreateResponseRequest, TurnContext]:
    ctx = TurnContext(
        response_id="resp_identity",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        session_id=session_id,
    )
    return CreateResponseRequest(model="agent", input="hi"), ctx


@pytest.mark.asyncio
@pytest.mark.parametrize("ambient", [False, True])
async def test_sdk_turn_env_names_the_child(
    runner_env: None, monkeypatch: pytest.MonkeyPatch, ambient: bool
) -> None:
    if ambient:
        monkeypatch.setenv(SESSION_ID_ENV_VAR, PRIMARY)
        monkeypatch.setenv(SESSION_URL_ENV_VAR, PRIMARY_URL)
    probe = _EnvProbe()
    await ExecutorAdapter(executor_factory=lambda: probe).run_turn(*_turn(CHILD))
    assert probe.env[SESSION_ID_ENV_VAR] == CHILD
    assert probe.env[SESSION_URL_ENV_VAR] == CHILD_URL


@pytest.mark.asyncio
async def test_sdk_turn_without_server_url_never_pairs_child_id_with_parent_url(
    runner_env: None, stale_parent_identity: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("RUNNER_SERVER_URL")
    probe = _EnvProbe()
    await ExecutorAdapter(executor_factory=lambda: probe).run_turn(*_turn(CHILD))
    assert probe.env[SESSION_ID_ENV_VAR] == CHILD
    assert SESSION_URL_ENV_VAR not in probe.env


@pytest.mark.asyncio
async def test_acp_subprocess_launch_env_names_the_child(
    runner_env: None, stale_parent_identity: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A real AcpExecutor turn: the env handed to the spawned agent (e.g. claude-cloud's)."""
    seen: dict[str, Any] = {}

    async def fake_spawn(*_args: object, **kwargs: Any) -> None:
        seen.update(kwargs.get("env") or {})
        raise OSError("stop: env captured")

    monkeypatch.setattr(acp.asyncio, "create_subprocess_exec", fake_spawn)
    executor = acp.AcpExecutor(
        acp.AcpAgentConfig(command="stub-agent", name="stub", omnigent_mcp=False)
    )
    with pytest.raises(RuntimeError, match="env captured"):
        await ExecutorAdapter(lambda: executor, session_key="stub").run_turn(*_turn(CHILD))
    assert seen[SESSION_ID_ENV_VAR] == CHILD
    assert seen[SESSION_URL_ENV_VAR] == CHILD_URL


def test_claude_cloud_self_check_passes_inside_an_agent_session() -> None:
    """The adapter's own self-check must not depend on the identity it inherits."""
    script = _REPO / "integrations/claude-cloud-acp/claude_cloud_acp.py"
    env = {k: v for k, v in os.environ.items() if not k.startswith("OMNIGENT_SESSION")}
    env.update({SESSION_ID_ENV_VAR: CHILD, SESSION_URL_ENV_VAR: CHILD_URL})
    result = subprocess.run(
        [sys.executable, str(script), "--self-check"],
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert result.returncode == 0, result.stdout[-800:] + result.stderr[-1500:]


@pytest.mark.parametrize("name", [SESSION_ID_ENV_VAR, SESSION_URL_ENV_VAR])
def test_user_cannot_forward_identity_names(name: str) -> None:
    assert not is_forwardable_name(name)
    with pytest.raises(click.ClickException):
        requested_session_env({"OMNIGENT_SESSION_ENV_PASSTHROUGH": name, name: "spoofed"})
