"""Pre-relaunch cleanup for orphaned ``antigravity-native`` processes and tmux servers."""

from __future__ import annotations

import contextlib
import logging
import os
import signal
import stat
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import psutil

from omnigent.harnesses.antigravity_native.bridge import (
    agy_gemini_dir,
    is_placeholder_conversation_id,
    read_tmux_info,
)
from omnigent.harnesses.antigravity_native.rpc import (
    _agy_pid_in_pane_subtree,
    _flag_value,
    _list_agy_pids,
    _pane_pid,
)

_logger = logging.getLogger(__name__)

_TMUX_KILL_TIMEOUT_S = 5.0
_MAX_ANCESTOR_DEPTH = 6
_POLL_STEP_S = 0.05
_PRIVATE_TMUX_DIR_PREFIX = "omnigent-terminal-"


@dataclass(frozen=True)
class AntigravityCleanupResult:
    """Summary of stale tmux servers and ``agy`` processes terminated before relaunch."""

    killed_tmux_sockets: tuple[str, ...] = ()
    terminated_pids: tuple[int, ...] = ()
    force_killed_pids: tuple[int, ...] = ()


def _resolved_str(path: Path | str) -> str:
    try:
        return str(Path(path).resolve())
    except OSError:
        return os.path.abspath(str(path))


def _is_owned_unix_socket(socket_path: Path) -> bool:
    """Return True when *socket_path* is a non-symlink Unix socket owned by our euid."""
    try:
        info = os.lstat(socket_path)
    except OSError:
        return False
    if not stat.S_ISSOCK(info.st_mode):
        return False
    get_euid = getattr(os, "geteuid", None)
    if callable(get_euid) and info.st_uid != get_euid():
        return False
    return True


def _path_is_within(candidate: str, root: Path) -> bool:
    """Return True when *candidate* resolves inside *root*."""
    try:
        resolved_candidate = Path(candidate).resolve()
        resolved_root = root.resolve()
        resolved_candidate.relative_to(resolved_root)
    except (OSError, ValueError):
        return False
    return True


def _agy_cmdline_matches_session(
    args: list[str],
    *,
    bridge_dir: Path,
    expected_gemini_dir: str,
    conversation_id: str | None,
) -> bool:
    """Return True when an ``agy`` command line belongs to this session's launch state."""
    if not args or Path(args[0]).name != "agy":
        return False

    gemini_dir = _flag_value(args, "--gemini_dir")
    if gemini_dir and _resolved_str(gemini_dir) == expected_gemini_dir:
        return True

    log_file = _flag_value(args, "--log-file")
    if log_file and _path_is_within(log_file, bridge_dir):
        return True

    if conversation_id:
        conv_flag = _flag_value(args, "--conversation")
        if conv_flag == conversation_id:
            return True

    return False


def _private_tmux_socket_from_ancestors(process: psutil.Process) -> Path | None:
    """Walk up a matched ``agy`` process's parents to locate an Omnigent private tmux server."""
    current = process
    for _ in range(_MAX_ANCESTOR_DEPTH):
        try:
            parent = current.parent()
        except (psutil.Error, OSError):
            return None
        if parent is None or parent.pid <= 1 or parent.pid == current.pid:
            return None
        try:
            args = parent.cmdline()
        except (psutil.Error, OSError):
            return None
        if args and Path(args[0]).name == "tmux":
            raw_socket = _flag_value(args, "-S")
            if raw_socket:
                candidate = Path(raw_socket)
                if candidate.parent.name.startswith(
                    _PRIVATE_TMUX_DIR_PREFIX
                ) and _is_owned_unix_socket(candidate):
                    return candidate
        current = parent
    return None


def _kill_tmux_server(socket_path: Path) -> bool:
    """Best-effort ``tmux -S <socket_path> kill-server`` on a verified private socket."""
    if not _is_owned_unix_socket(socket_path):
        return False
    try:
        completed = subprocess.run(
            ["tmux", "-S", str(socket_path), "kill-server"],
            capture_output=True,
            text=True,
            timeout=_TMUX_KILL_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        _logger.debug(
            "antigravity-native cleanup: tmux kill-server failed for socket=%s",
            socket_path,
            exc_info=True,
        )
        return False
    return completed.returncode == 0 or not socket_path.exists()


def _send_signal(process: psutil.Process, sig: int) -> bool:
    """Send *sig* to a verified live process (using its own pgrp only when isolated)."""
    try:
        # psutil.Process.is_running() checks both PID and create_time against PID reuse.
        if not process.is_running():
            return False
    except (psutil.Error, OSError):
        return False

    pid = process.pid
    if pid <= 1 or pid == os.getpid():
        return False

    own_pgrp = os.getpgrp() if hasattr(os, "getpgrp") else None
    try:
        pgid = os.getpgid(pid) if hasattr(os, "getpgid") else None
    except OSError:
        pgid = None

    # Never signal our own process group; use killpg only when the victim leads its own.
    if pgid is not None and own_pgrp is not None and pgid == own_pgrp:
        return False

    try:
        if pgid is not None and pgid > 1 and pgid == pid and hasattr(os, "killpg"):
            os.killpg(pgid, sig)
        else:
            os.kill(pid, sig)
    except ProcessLookupError:
        return False
    except OSError:
        _logger.debug(
            "antigravity-native cleanup: failed sending signal %s to pid=%s",
            sig,
            pid,
            exc_info=True,
        )
        return False
    return True


def _process_still_alive(process: psutil.Process) -> bool:
    try:
        return process.is_running() and process.status() != psutil.STATUS_ZOMBIE
    except (psutil.Error, OSError):
        return False


def reap_stale_antigravity_processes(
    bridge_dir: Path,
    *,
    conversation_id: str | None = None,
    exclude_socket_path: Path | None = None,
    grace_s: float = 1.5,
) -> AntigravityCleanupResult:
    """
    Terminate prior ``agy`` processes and private tmux servers for a session before relaunch.

    Must be called BEFORE ``clear_bridge_state(bridge_dir)`` so ``bridge_dir/tmux.json``
    is still readable. Also scans live ``agy`` processes scoped to *bridge_dir* or
    *conversation_id* so orphans are reaped even when ``tmux.json`` was already removed.
    """
    normalized_conversation_id = (
        conversation_id
        if conversation_id and not is_placeholder_conversation_id(conversation_id)
        else None
    )
    excluded_socket = (
        _resolved_str(exclude_socket_path) if exclude_socket_path is not None else None
    )
    expected_gemini_dir = _resolved_str(agy_gemini_dir(bridge_dir))
    own_pid = os.getpid()
    own_pgrp = os.getpgrp() if hasattr(os, "getpgrp") else None

    sockets_to_kill: dict[str, Path] = {}
    victims: dict[int, psutil.Process] = {}

    def _add_socket(candidate: Path) -> None:
        key = _resolved_str(candidate)
        if excluded_socket is not None and key == excluded_socket:
            return
        if _is_owned_unix_socket(candidate):
            sockets_to_kill.setdefault(key, candidate)

    def _add_victim(pid: int, process: psutil.Process | None = None) -> None:
        if pid <= 1 or pid == own_pid or pid in victims:
            return
        try:
            proc = process if process is not None else psutil.Process(pid)
            if not proc.is_running():
                return
            if own_pgrp is not None and hasattr(os, "getpgid"):
                with contextlib.suppress(OSError):
                    if os.getpgid(pid) == own_pgrp:
                        return
        except (psutil.Error, OSError):
            return
        victims[pid] = proc

    # 1. Inspect the session's recorded private tmux pane before clear_bridge_state removes it.
    tmux_info = read_tmux_info(bridge_dir)
    if tmux_info is not None:
        socket_path = Path(tmux_info["socket_path"])
        socket_key = _resolved_str(socket_path)
        if excluded_socket is None or socket_key != excluded_socket:
            if _is_owned_unix_socket(socket_path):
                _add_socket(socket_path)
                pane_pid = _pane_pid(socket_path, tmux_info["tmux_target"])
                if pane_pid is not None:
                    pane_agy_pid = _agy_pid_in_pane_subtree(pane_pid)
                    if pane_agy_pid is not None:
                        _add_victim(pane_agy_pid)

    # 2. Scan live agy processes matching this bridge_dir or conversation_id.
    for pid in _list_agy_pids():
        if pid <= 1 or pid == own_pid:
            continue
        try:
            process = psutil.Process(pid)
            if not process.is_running():
                continue
            args = process.cmdline()
        except (psutil.Error, OSError):
            continue
        if not _agy_cmdline_matches_session(
            args,
            bridge_dir=bridge_dir,
            expected_gemini_dir=expected_gemini_dir,
            conversation_id=normalized_conversation_id,
        ):
            continue
        ancestor_socket = _private_tmux_socket_from_ancestors(process)
        if ancestor_socket is not None:
            if excluded_socket is not None and _resolved_str(ancestor_socket) == excluded_socket:
                # Skip a live process inside an explicitly excluded tmux server.
                continue
            _add_socket(ancestor_socket)
        _add_victim(pid, process)

    if not sockets_to_kill and not victims:
        return AntigravityCleanupResult()

    killed_sockets: list[str] = []
    for key, socket_path in sockets_to_kill.items():
        if _kill_tmux_server(socket_path):
            killed_sockets.append(key)

    terminated_pids: list[int] = []
    alive_after_term: list[psutil.Process] = []
    for pid, process in victims.items():
        if not _process_still_alive(process):
            terminated_pids.append(pid)
            continue
        if _send_signal(process, signal.SIGTERM):
            terminated_pids.append(pid)
            alive_after_term.append(process)

    if alive_after_term and grace_s > 0:
        deadline = time.monotonic() + grace_s
        while alive_after_term and time.monotonic() < deadline:
            alive_after_term = [proc for proc in alive_after_term if _process_still_alive(proc)]
            if not alive_after_term:
                break
            time.sleep(min(_POLL_STEP_S, max(0.0, deadline - time.monotonic())))

    force_killed_pids: list[int] = []
    for process in alive_after_term:
        if not _process_still_alive(process):
            continue
        if _send_signal(process, signal.SIGKILL):
            force_killed_pids.append(process.pid)

    result = AntigravityCleanupResult(
        killed_tmux_sockets=tuple(killed_sockets),
        terminated_pids=tuple(terminated_pids),
        force_killed_pids=tuple(force_killed_pids),
    )
    if result.killed_tmux_sockets or result.terminated_pids or result.force_killed_pids:
        _logger.info(
            "antigravity-native pre-relaunch cleanup: bridge_dir=%s "
            "killed_tmux_sockets=%d terminated_pids=%s force_killed_pids=%s",
            bridge_dir,
            len(result.killed_tmux_sockets),
            list(result.terminated_pids),
            list(result.force_killed_pids),
        )
    return result
