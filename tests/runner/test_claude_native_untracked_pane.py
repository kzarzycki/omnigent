"""A claude-native relaunch never runs a second Claude beside a live untracked pane.

Regression tests for a runner that resumed a session with a new
``claude --resume`` while the session's first Claude process still ran in a pane
the runner no longer tracked. They run a real tmux pane and skip without tmux.
"""

from __future__ import annotations

import contextlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import psutil
import pytest

from omnigent.entities.session_resources import SessionResourceView
from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native.bridge import bridge_dir_for_bridge_id, write_tmux_target
from omnigent.runner.app import _auto_create_claude_terminal
from omnigent.runner.native.orchestration import _stop_untracked_live_claude_pane
from omnigent.runner.resource_registry import SessionResourceRegistry

pytestmark = pytest.mark.skipif(
    sys.platform == "win32" or shutil.which("tmux") is None,
    reason="needs POSIX signals and tmux",
)

# Stands in for a running ``claude``: it ignores the hangup ``kill-session`` sends.
_PANE_PROGRAM = (
    "import signal, time; signal.signal(signal.SIGHUP, signal.SIG_IGN); time.sleep(300)"
)
_TARGET = "claude:0.0"


@contextlib.contextmanager
def _live_pane() -> Iterator[tuple[Path, psutil.Process]]:
    """Run a pane on a private tmux socket; yield its socket and pane process."""
    # A short base keeps the socket path under the unix socket length limit.
    private_dir = Path(tempfile.mkdtemp(prefix="omn-pane-"))
    socket_path = private_dir / "tmux.sock"
    tmux = ["tmux", "-S", str(socket_path)]
    subprocess.run(
        [
            *tmux,
            "new-session",
            "-d",
            "-s",
            "claude",
            sys.executable,
            "-c",
            _PANE_PROGRAM,
        ],
        check=True,
    )
    subprocess.run([*tmux, "set-option", "-g", "remain-on-exit", "on"], check=True)
    pane_pid = int(
        subprocess.run(
            [*tmux, "display-message", "-p", "-t", _TARGET, "#{pane_pid}"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
    )
    process = psutil.Process(pane_pid)
    try:
        yield socket_path, process
    finally:
        subprocess.run([*tmux, "kill-server"], check=False, capture_output=True)
        with contextlib.suppress(psutil.Error):
            process.kill()
        shutil.rmtree(private_dir, ignore_errors=True)


def _wait_gone(process: psutil.Process, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if not process.is_running() or process.status() == psutil.STATUS_ZOMBIE:
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def bridge_root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(claude_native_bridge, "_TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", tmp_path / "root")
    return tmp_path / "root"


class _LaunchRecordingRegistry(SessionResourceRegistry):
    """Records each Claude launch and whether the old pane still ran at that moment."""

    terminal_registry = None

    def __init__(self, old_pane: psutil.Process | None) -> None:
        super().__init__()
        self.old_pane = old_pane
        self.launches: list[dict[str, Any]] = []

    async def launch_required_terminal(
        self,
        *,
        session_id: str,
        terminal_name: str,
        session_key: str,
        spec: Any,
        resource_role: str | None = None,
        parent_os_env: Any = None,
        prepare_terminal: Any = None,
    ) -> SessionResourceView:
        del terminal_name, session_key, resource_role, parent_os_env, prepare_terminal
        old_alive = (
            self.old_pane is not None
            and self.old_pane.is_running()
            and self.old_pane.status() != psutil.STATUS_ZOMBIE
        )
        self.launches.append({"spec": spec, "old_pane_alive": old_alive})
        return SessionResourceView(
            id="terminal_claude_main",
            type="terminal",
            session_id=session_id,
            name="claude:main",
            metadata={"terminal_name": "claude", "session_key": "main", "running": True},
        )


async def _no_op_forwarder(**kwargs: Any) -> None:
    del kwargs


async def _relaunch(
    session_id: str,
    registry: SessionResourceRegistry,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run the runner's Claude auto-create for *session_id* with a stub ``claude``."""
    monkeypatch.setenv("RUNNER_SERVER_URL", "http://127.0.0.1:8000")
    config_home = tmp_path / "config-home"
    config_home.mkdir(exist_ok=True)
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(config_home))
    workspace = tmp_path / "workspace"
    workspace.mkdir(exist_ok=True)
    monkeypatch.setenv("OMNIGENT_RUNNER_WORKSPACE", str(workspace))
    stub_claude = tmp_path / "claude"
    stub_claude.write_text("#!/bin/sh\necho ok\n", encoding="utf-8")
    stub_claude.chmod(0o755)
    monkeypatch.setenv("OMNIGENT_CLAUDE_PATH", str(stub_claude))
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.forwarder.supervise_forwarder",
        _no_op_forwarder,
    )
    client = httpx.AsyncClient(
        base_url="http://test-server",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json={"labels": {}})),
    )
    try:
        await _auto_create_claude_terminal(
            session_id,
            registry,
            lambda _sid, _evt: None,
            server_client=client,
        )
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_relaunch_stops_live_untracked_pane_before_launching(
    bridge_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume while the session's recorded pane still runs Claude stops it first."""
    del bridge_root
    session_id = "conv_dup_resume"
    with _live_pane() as (socket_path, old_pane):
        write_tmux_target(
            bridge_dir_for_bridge_id(session_id), socket_path=socket_path, tmux_target=_TARGET
        )
        registry = _LaunchRecordingRegistry(old_pane)

        await _relaunch(session_id, registry, tmp_path, monkeypatch)

        assert len(registry.launches) == 1
        assert registry.launches[0]["old_pane_alive"] is False
        assert _wait_gone(old_pane)
        # The kill is recorded as Omnigent's own, so the old pane's runner reads
        # its exit as a stop rather than a crash.
        assert (socket_path.parent / claude_native_bridge._OMNIGENT_KILL_FILE).exists()


@pytest.mark.asyncio
async def test_relaunch_after_pane_exited_launches_normally(
    bridge_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A resume after the recorded Claude exited launches once and stops nothing."""
    del bridge_root
    session_id = "conv_normal_resume"
    with _live_pane() as (socket_path, old_pane):
        old_pane.send_signal(signal.SIGKILL)
        assert _wait_gone(old_pane)
        write_tmux_target(
            bridge_dir_for_bridge_id(session_id), socket_path=socket_path, tmux_target=_TARGET
        )
        registry = _LaunchRecordingRegistry(None)

        await _relaunch(session_id, registry, tmp_path, monkeypatch)

        assert len(registry.launches) == 1
        assert not (socket_path.parent / claude_native_bridge._OMNIGENT_KILL_FILE).exists()


@pytest.mark.asyncio
async def test_relaunch_with_no_recorded_pane_launches_normally(
    bridge_root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A first launch, with no ``tmux.json``, launches once."""
    del bridge_root
    registry = _LaunchRecordingRegistry(None)

    await _relaunch("conv_first_launch", registry, tmp_path, monkeypatch)

    assert len(registry.launches) == 1


@pytest.mark.asyncio
async def test_pane_this_runner_tracks_is_left_to_the_registry(bridge_root: Path) -> None:
    """The registry replaces its own panes; the guard only stops untracked ones."""
    del bridge_root
    session_id = "conv_tracked"
    with _live_pane() as (socket_path, old_pane):
        bridge_dir = bridge_dir_for_bridge_id(session_id)
        write_tmux_target(bridge_dir, socket_path=socket_path, tmux_target=_TARGET)
        tracked = SimpleNamespace(instance=SimpleNamespace(socket_path=socket_path))
        registry = SimpleNamespace(
            terminal_registry=SimpleNamespace(list_for_conversation=lambda _sid: [tracked])
        )

        stopped = await _stop_untracked_live_claude_pane(
            bridge_dir, session_id=session_id, resource_registry=registry
        )

        assert stopped is False
        assert old_pane.is_running()


@pytest.mark.asyncio
async def test_pane_of_another_active_session_is_left_alone(bridge_root: Path) -> None:
    """A bridge dir another session is active in belongs to a transfer, not this launch."""
    del bridge_root
    session_id = "conv_old"
    with _live_pane() as (socket_path, old_pane):
        bridge_dir = claude_native_bridge.prepare_bridge_dir(
            "conv_rotated", bridge_id=session_id, workspace=Path.cwd()
        )
        write_tmux_target(bridge_dir, socket_path=socket_path, tmux_target=_TARGET)
        registry = SimpleNamespace(terminal_registry=None)

        stopped = await _stop_untracked_live_claude_pane(
            bridge_dir, session_id=session_id, resource_registry=registry
        )

        assert stopped is False
        assert old_pane.is_running()
