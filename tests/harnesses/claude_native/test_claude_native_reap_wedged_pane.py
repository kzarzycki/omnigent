"""A delivery-timeout reap must end a wedged ``claude``, not just its tmux session."""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

import psutil
import pytest

from omnigent.harnesses.claude_native import bridge

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="POSIX signals")

_STUBBORN = (
    "import signal, time\n"
    "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
    "signal.signal(signal.SIGHUP, signal.SIG_IGN)\n"
    "print('up', flush=True)\n"
    "time.sleep(60)\n"
)


def _spawn_stubborn() -> subprocess.Popen[str]:
    proc = subprocess.Popen(
        [sys.executable, "-c", _STUBBORN],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert proc.stdout is not None
    assert proc.stdout.readline().strip() == "up"  # handlers are installed
    return proc


def _stub_tmux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, pane: subprocess.Popen[str]
) -> list[tuple[str, ...]]:
    sock_dir = tmp_path / "private"
    sock_dir.mkdir()
    calls: list[tuple[str, ...]] = []
    monkeypatch.setattr(
        bridge,
        "_wait_for_tmux_info",
        lambda bridge_dir, *, timeout_s: {
            "socket_path": str(sock_dir / "tmux.sock"),
            "tmux_target": "claude:0.0",
        },
    )
    monkeypatch.setattr(
        bridge,
        "_run_tmux",
        lambda socket_path, *args, **kwargs: calls.append(args),
    )
    monkeypatch.setattr(
        bridge,
        "_pane_process_tree",
        lambda socket_path, target: [psutil.Process(pane.pid)],
    )
    return calls


def test_timeout_reap_kills_a_pane_process_that_ignores_sighup(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pane = _spawn_stubborn()
    try:
        calls = _stub_tmux(monkeypatch, tmp_path, pane)
        started = time.monotonic()

        bridge.kill_session(tmp_path, timeout_s=1.0, expected_close=True)

        assert calls and calls[0][0] == "kill-session"
        pane.wait(timeout=5)  # psutil may have reaped it already; either way it is gone
        assert not psutil.pid_exists(pane.pid) or psutil.Process(pane.pid).status() in (
            psutil.STATUS_ZOMBIE,
            psutil.STATUS_DEAD,
        )
        assert time.monotonic() - started < 6  # bounded
    finally:
        if pane.poll() is None:
            pane.kill()
            pane.wait()


def test_plain_stop_leaves_process_handling_to_tmux(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Only a timeout reap escalates; the Stop button's kill is unchanged."""
    pane = _spawn_stubborn()
    try:
        _stub_tmux(monkeypatch, tmp_path, pane)

        bridge.kill_session(tmp_path, timeout_s=1.0)

        assert pane.poll() is None
    finally:
        pane.kill()
        pane.wait()


def test_failed_tmux_kill_does_not_touch_processes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pane = _spawn_stubborn()
    try:
        _stub_tmux(monkeypatch, tmp_path, pane)

        def boom(*_args: object, **_kwargs: object) -> None:
            raise RuntimeError("tmux command failed")

        monkeypatch.setattr(bridge, "_run_tmux", boom)
        with pytest.raises(RuntimeError):
            bridge.kill_session(tmp_path, timeout_s=1.0, expected_close=True)

        assert pane.poll() is None
    finally:
        pane.kill()
        pane.wait()


def test_already_exited_processes_are_ignored() -> None:
    proc = subprocess.Popen([sys.executable, "-c", "pass"])
    ps = psutil.Process(proc.pid)
    proc.wait()
    bridge._terminate_processes([ps, psutil.Process(os.getpid())][:1])  # no raise
