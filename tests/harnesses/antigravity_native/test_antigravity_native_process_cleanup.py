"""Unit tests for pre-relaunch cleanup of stale ``antigravity-native`` processes."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import subprocess
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psutil
import pytest

from omnigent.harnesses.antigravity_native import process_cleanup as cleanup
from omnigent.harnesses.antigravity_native.bridge import agy_gemini_dir, write_tmux_target


class _FakeProcess:
    def __init__(
        self,
        pid: int,
        cmdline: list[str],
        *,
        running: bool = True,
        parent: _FakeProcess | None = None,
        survive_sigterm: bool = False,
    ) -> None:
        self.pid = pid
        self._cmdline = list(cmdline)
        self._running = running
        self._parent = parent
        self.survive_sigterm = survive_sigterm

    def is_running(self) -> bool:
        return self._running

    def status(self) -> str:
        return psutil.STATUS_RUNNING if self._running else psutil.STATUS_DEAD

    def cmdline(self) -> list[str]:
        return list(self._cmdline)

    def parent(self) -> _FakeProcess | None:
        return self._parent


@pytest.fixture
def short_sock_dir() -> Iterator[Path]:
    """Short temp directory so Linux AF_UNIX socket paths stay under 108 bytes under xdist."""
    root = Path(tempfile.mkdtemp(prefix="omnigent-cleanup-"))
    try:
        yield root
    finally:
        shutil.rmtree(root, ignore_errors=True)


def _make_unix_socket(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.bind(str(path))
    finally:
        sock.close()
    return path


def test_reap_kills_recorded_tmux_socket_and_pane_agy(
    tmp_path: Path, short_sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    sock_path = _make_unix_socket(short_sock_dir / "omnigent-terminal-old" / "tmux.sock")
    write_tmux_target(bridge_dir, socket_path=sock_path, tmux_target="main")

    pane_agy = _FakeProcess(41001, ["/usr/bin/agy", f"--gemini_dir={agy_gemini_dir(bridge_dir)}"])
    killed_sockets: list[str] = []
    sent_signals: list[tuple[int, int]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        assert cmd[0] == "tmux" and cmd[1] == "-S" and cmd[3] == "kill-server"
        killed_sockets.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        if pid == pane_agy.pid:
            pane_agy._running = False

    monkeypatch.setattr(cleanup, "_pane_pid", lambda _s, _t: 41000)
    monkeypatch.setattr(cleanup, "_agy_pid_in_pane_subtree", lambda _p: pane_agy.pid)
    monkeypatch.setattr(cleanup, "_list_agy_pids", lambda: [pane_agy.pid])
    monkeypatch.setattr(cleanup.psutil, "Process", lambda pid: pane_agy)
    monkeypatch.setattr(cleanup.subprocess, "run", _fake_run)
    monkeypatch.setattr(cleanup.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(cleanup.os, "killpg", _fake_kill)
    monkeypatch.setattr(cleanup.os, "kill", _fake_kill)

    result = cleanup.reap_stale_antigravity_processes(bridge_dir, grace_s=0.05)

    assert killed_sockets == [str(sock_path)]
    assert result.killed_tmux_sockets == (str(sock_path.resolve()),)
    assert result.terminated_pids == (pane_agy.pid,)
    assert result.force_killed_pids == ()
    assert sent_signals == [(pane_agy.pid, signal.SIGTERM)]


def test_reap_matches_session_flags_and_leaves_unrelated_sessions_alone(
    tmp_path: Path, short_sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge-a"
    other_bridge_dir = tmp_path / "bridge-b"
    bridge_dir.mkdir(mode=0o700)
    other_bridge_dir.mkdir(mode=0o700)

    ancestor_sock = _make_unix_socket(short_sock_dir / "omnigent-terminal-anc" / "tmux.sock")
    tmux_parent = _FakeProcess(50000, ["tmux", "-S", str(ancestor_sock), "new-session"])
    personal_sock = _make_unix_socket(short_sock_dir / "personal.sock")
    user_tmux = _FakeProcess(50001, ["tmux", "-S", str(personal_sock)])

    # Matches by --gemini_dir, --log-file, and --conversation respectively.
    p_gemini = _FakeProcess(
        51001,
        ["/bin/agy", f"--gemini_dir={agy_gemini_dir(bridge_dir)}"],
        parent=tmux_parent,
    )
    p_log = _FakeProcess(
        51002,
        ["/bin/agy", f"--log-file={bridge_dir / 'agy-deadbeef.log'}"],
        parent=user_tmux,
    )
    p_conv = _FakeProcess(
        51003,
        ["/bin/agy", "--conversation", "conv-target-uuid"],
    )
    p_unrelated = _FakeProcess(
        51004,
        [
            "/bin/agy",
            f"--gemini_dir={agy_gemini_dir(other_bridge_dir)}",
            "--conversation",
            "conv-other-uuid",
        ],
    )
    procs = {p.pid: p for p in (p_gemini, p_log, p_conv, p_unrelated)}
    killed_sockets: list[str] = []
    sent_signals: list[tuple[int, int]] = []

    def _fake_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        killed_sockets.append(cmd[2])
        return subprocess.CompletedProcess(cmd, 0, "", "")

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        procs[pid]._running = False

    monkeypatch.setattr(cleanup, "_list_agy_pids", lambda: list(procs))
    monkeypatch.setattr(cleanup.psutil, "Process", lambda pid: procs[pid])
    monkeypatch.setattr(cleanup.subprocess, "run", _fake_run)
    monkeypatch.setattr(cleanup.os, "getpgid", lambda pid: pid + 999)
    monkeypatch.setattr(cleanup.os, "kill", _fake_kill)

    result = cleanup.reap_stale_antigravity_processes(
        bridge_dir,
        conversation_id="conv-target-uuid",
        grace_s=0.05,
    )

    # Only the private omnigent-terminal-* ancestor socket is killed, never personal.sock.
    assert killed_sockets == [str(ancestor_sock)]
    assert set(result.terminated_pids) == {51001, 51002, 51003}
    assert 51004 not in result.terminated_pids
    assert p_unrelated.is_running() is True
    assert all(sig == signal.SIGTERM for _, sig in sent_signals)


def test_reap_escalates_sigterm_survivor_to_sigkill(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    stubborn = _FakeProcess(
        61001,
        ["/bin/agy", f"--gemini_dir={agy_gemini_dir(bridge_dir)}"],
        survive_sigterm=True,
    )
    sent_signals: list[tuple[int, int]] = []

    def _fake_kill(pid: int, sig: int) -> None:
        sent_signals.append((pid, sig))
        if sig == signal.SIGKILL:
            stubborn._running = False

    monkeypatch.setattr(cleanup, "_list_agy_pids", lambda: [stubborn.pid])
    monkeypatch.setattr(cleanup.psutil, "Process", lambda _pid: stubborn)
    monkeypatch.setattr(cleanup.os, "getpgid", lambda pid: pid)
    monkeypatch.setattr(cleanup.os, "killpg", _fake_kill)
    monkeypatch.setattr(cleanup.os, "kill", _fake_kill)

    result = cleanup.reap_stale_antigravity_processes(bridge_dir, grace_s=0.0)

    assert result.terminated_pids == (stubborn.pid,)
    assert result.force_killed_pids == (stubborn.pid,)
    assert sent_signals == [(stubborn.pid, signal.SIGTERM), (stubborn.pid, signal.SIGKILL)]


def test_reap_respects_exclude_socket_symlink_and_own_pgrp_guards(
    tmp_path: Path, short_sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    excluded_sock = _make_unix_socket(short_sock_dir / "omnigent-terminal-live" / "tmux.sock")
    write_tmux_target(bridge_dir, socket_path=excluded_sock, tmux_target="main")

    # Symlinked socket must be rejected even if it points to a real socket.
    real_sock = _make_unix_socket(short_sock_dir / "real.sock")
    symlink_sock = short_sock_dir / "symlink.sock"
    symlink_sock.symlink_to(real_sock)
    assert cleanup._is_owned_unix_socket(symlink_sock) is False

    tmux_live = _FakeProcess(70000, ["tmux", "-S", str(excluded_sock)])
    p_in_excluded = _FakeProcess(
        71001,
        ["/bin/agy", f"--gemini_dir={agy_gemini_dir(bridge_dir)}"],
        parent=tmux_live,
    )
    p_own_pgrp = _FakeProcess(
        71002,
        ["/bin/agy", f"--gemini_dir={agy_gemini_dir(bridge_dir)}"],
    )
    procs = {p_in_excluded.pid: p_in_excluded, p_own_pgrp.pid: p_own_pgrp}
    called = {"tmux": 0, "kill": 0}

    def _unexpected_run(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
        called["tmux"] += 1
        return subprocess.CompletedProcess([], 0, "", "")

    def _unexpected_kill(_pid: int, _sig: int) -> None:
        called["kill"] += 1

    monkeypatch.setattr(cleanup, "_list_agy_pids", lambda: list(procs))
    monkeypatch.setattr(cleanup.psutil, "Process", lambda pid: procs[pid])
    monkeypatch.setattr(cleanup.subprocess, "run", _unexpected_run)
    # Give p_in_excluded its OWN process group so ONLY the exclude_socket_path skip
    # protects it, while p_own_pgrp exercises the own-pgrp guard independently.
    monkeypatch.setattr(
        cleanup.os,
        "getpgid",
        lambda pid: os.getpgrp() if pid == p_own_pgrp.pid else pid,
    )
    monkeypatch.setattr(cleanup.os, "kill", _unexpected_kill)
    monkeypatch.setattr(cleanup.os, "killpg", _unexpected_kill)

    result = cleanup.reap_stale_antigravity_processes(
        bridge_dir,
        exclude_socket_path=excluded_sock,
        grace_s=0.0,
    )

    assert result == cleanup.AntigravityCleanupResult()
    assert called == {"tmux": 0, "kill": 0}


def test_reap_refuses_foreign_uid_unix_socket(
    tmp_path: Path, short_sock_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Sockets owned by a different UID must never be killed."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir(mode=0o700)
    foreign_sock = _make_unix_socket(short_sock_dir / "omnigent-terminal-foreign" / "tmux.sock")
    write_tmux_target(bridge_dir, socket_path=foreign_sock, tmux_target="main")

    # Pretend our euid differs from the socket file's st_uid.
    actual_uid = os.lstat(foreign_sock).st_uid
    monkeypatch.setattr(cleanup.os, "geteuid", lambda: actual_uid + 1)
    assert cleanup._is_owned_unix_socket(foreign_sock) is False

    tmux_calls = 0

    def _unexpected_run(*_a: Any, **_k: Any) -> subprocess.CompletedProcess[str]:
        nonlocal tmux_calls
        tmux_calls += 1
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(cleanup, "_list_agy_pids", list)
    monkeypatch.setattr(cleanup.subprocess, "run", _unexpected_run)

    result = cleanup.reap_stale_antigravity_processes(bridge_dir, grace_s=0.0)
    assert result == cleanup.AntigravityCleanupResult()
    assert tmux_calls == 0
