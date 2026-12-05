"""Session attribution via ``SUDO_UID``, process tree, and runner registries.

Kernel process metadata (``SUDO_UID``, ancestor PIDs, start stamps, and POSIX
session leaders) is observed from the OS, while the runner-to-session registry
files (``*.runners`` and ``terminal-roots.json``) are only trusted for grant
scoping (``verified=True``) when the file and every ancestor directory are owned
by a distinct trusted UID (``!= caller_uid``, e.g. ``uid 0`` or a dedicated
runner account) and not writable by ``caller_uid``. When the runner shares a UID
with the agent (``~/.omnigent/daemons/``), attribution is **advisory**
(``verified=False``): useful for Inbox display only, never for authorization.
"""

from __future__ import annotations

import json
import os
import pwd
import stat
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import psutil

TERMINAL_ROOTS_FILENAME = "terminal-roots.json"
_START_STAMP_TOLERANCE_S = 0.05
_MAX_ANCESTOR_HOPS = 64
_MAX_SYMLINK_HOPS = 40
_SUDO_WRAPPER_NAMES = frozenset({"sudo", "omnigent-sudo-gate"})


@dataclass(frozen=True)
class ProcessInfo:
    """Kernel-observed metadata for one process in the ancestor chain."""

    pid: int
    ppid: int
    uid: int
    started_at: float
    name: str
    sid: int | None = None
    # The same start on the other clock (wall-clock when ``started_at`` is boot-relative).
    alt_started_at: float | None = None


@dataclass(frozen=True)
class _RunnerEntry:
    runner_id: str
    pid: int
    started_at: float
    session_id: str
    verified: bool
    live: ProcessInfo


@dataclass(frozen=True)
class CallerAttribution:
    """Omnigent session attributed to an ``omnigent-sudo-gate`` invocation.

    ``verified`` is True only when the backing registry file(s) and their parent
    directories cannot be modified or replaced by ``caller_uid``. When False,
    ``session_id`` is an advisory display hint and must not authorize
    session-scoped grants.
    """

    session_id: str
    runner_id: str
    harness: str | None
    caller_pid: int
    caller_uid: int
    method: str
    verified: bool = False


def _is_trusted_dir_chain(
    directory: Path,
    *,
    caller_uid: int,
    depth: int = 0,
) -> bool:
    if depth > _MAX_SYMLINK_HOPS:
        return False
    raw = os.path.normpath(str(directory))
    if not os.path.isabs(raw):
        return False
    parts = Path(raw).parts
    current = Path(parts[0])
    for index, part in enumerate(parts):
        current = Path(part) if index == 0 else current / part
        try:
            lst = os.lstat(current)
        except OSError:
            return False
        if lst.st_uid == caller_uid:
            return False
        if stat.S_ISLNK(lst.st_mode):
            link_target = os.readlink(current)
            next_path = (
                Path(link_target) if os.path.isabs(link_target) else current.parent / link_target
            )
            if not _is_trusted_dir_chain(next_path, caller_uid=caller_uid, depth=depth + 1):
                return False
            current = Path(os.path.normpath(str(next_path)))
        else:
            if not stat.S_ISDIR(lst.st_mode) or bool(lst.st_mode & 0o022):
                return False
    return True


def is_attribution_file_trusted(path: Path, caller_uid: int) -> bool:
    """Return True only when *path* and every ancestor dir cannot be modified by *caller_uid*.

    A same-UID runner registry under ``~/.omnigent/daemons/`` is owned by
    *caller_uid* (the agent's UID) and always returns False.
    """
    if caller_uid <= 0 or not path.is_absolute():
        return False
    try:
        lst = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(lst.st_mode) or not stat.S_ISREG(lst.st_mode):
        return False
    if lst.st_uid == caller_uid or bool(lst.st_mode & 0o022):
        return False
    return _is_trusted_dir_chain(path.parent, caller_uid=caller_uid)


def _stamp_close(left: float, right: float) -> bool:
    return abs(left - right) <= _START_STAMP_TOLERANCE_S


def _info_matches(info: ProcessInfo, recorded: float) -> bool:
    """Whether *recorded* names *info*'s start on either clock.

    The runner registry stores boot-relative stamps under psutil 7 on Linux and
    wall-clock ones elsewhere, so a recorded stamp is accepted on either clock.
    """
    if _stamp_close(info.started_at, recorded):
        return True
    return info.alt_started_at is not None and _stamp_close(info.alt_started_at, recorded)


def _linux_boot_relative_start(pid: int) -> float | None:
    """Return *pid*'s start in seconds since boot from ``/proc/<pid>/stat`` (Linux only)."""
    try:
        raw = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8")
        # ``comm`` may hold spaces and parentheses: fields resume after the last ``)``.
        fields = raw.rpartition(")")[2].split()
        return int(fields[19]) / os.sysconf("SC_CLK_TCK")
    except (OSError, ValueError, IndexError):
        return None


def _current_boot_id() -> str | None:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text(encoding="utf-8").strip() or None
    except (OSError, UnicodeError):
        return None


def _proc_start_stamp(pid: int) -> float | None:
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        return _linux_boot_relative_start(pid) or float(proc.create_time())
    except (psutil.Error, OSError):
        return None


def _default_process_inspector(pid: int) -> ProcessInfo | None:
    if pid <= 0:
        return None
    try:
        proc = psutil.Process(pid)
        if proc.status() == psutil.STATUS_ZOMBIE:
            return None
        uids = proc.uids()
        wall_started = float(proc.create_time())
        boot_relative = _linux_boot_relative_start(pid)
        started_at = boot_relative if boot_relative is not None else wall_started
        alt_started = wall_started if boot_relative is not None else None
        try:
            sid = os.getsid(pid)
        except OSError:
            sid = None
        return ProcessInfo(
            pid=pid,
            ppid=proc.ppid(),
            uid=int(uids.real),
            started_at=started_at,
            name=proc.name(),
            sid=sid,
            alt_started_at=alt_started,
        )
    except (psutil.Error, OSError):
        return None


def user_data_dir_for_uid(uid: int) -> Path | None:
    """Resolve the Omnigent data directory (``~/.omnigent``) for *uid* from ``/etc/passwd``."""
    try:
        pw = pwd.getpwuid(uid)
    except KeyError:
        return None
    if not pw.pw_dir:
        return None
    return Path(pw.pw_dir) / ".omnigent"


def terminal_roots_path(base_dir: Path | None = None) -> Path:
    """Return the path to the managed-terminal roots file under ``daemons/``."""
    root = base_dir if base_dir is not None else Path.home() / ".omnigent"
    return root / "daemons" / TERMINAL_ROOTS_FILENAME


def record_terminal_root(
    *,
    tmux_pid: int,
    pane_leader_pid: int | None,
    runner_pid: int,
    base_dir: Path | None = None,
    session_id: str | None = None,
    socket_path: str | os.PathLike[str] | None = None,
) -> None:
    """Record a managed ``tmux`` server/pane -> runner mapping for session attribution.

    *session_id* is the Omnigent session the terminal belongs to. A runner started
    before its session exists (e.g. ``omnigent antigravity``: the CLI launches the
    runner, then binds the session) is listed in ``*.runners`` with no session id;
    the terminal knows it at launch, so it is kept here and only consulted for a
    live registered runner (see :func:`_match_terminal_root`). *socket_path* is the
    private ``tmux -S`` socket, kept for audit.
    """
    tmux_started = _proc_start_stamp(tmux_pid)
    runner_started = _proc_start_stamp(runner_pid)
    if tmux_started is None or runner_started is None:
        return
    pane_started = _proc_start_stamp(pane_leader_pid) if pane_leader_pid else None
    path = terminal_roots_path(base_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    entries: dict[str, dict[str, Any]] = {}
    if path.exists():
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                entries = {str(k): v for k, v in raw.items() if isinstance(v, dict)}
        except (OSError, ValueError):
            entries = {}

    boot_id = _current_boot_id()
    entries[str(tmux_pid)] = {
        "tmux_pid": tmux_pid,
        "tmux_started_at": tmux_started,
        "pane_leader_pid": pane_leader_pid,
        "pane_started_at": pane_started,
        "runner_pid": runner_pid,
        "runner_started_at": runner_started,
        "session_id": session_id or None,
        "socket_path": str(socket_path) if socket_path is not None else None,
        "boot_id": boot_id,
        "recorded_at": int(time.time()),
    }
    tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(entries, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def update_terminal_root_session(
    tmux_pid: int, session_id: str, *, base_dir: Path | None = None
) -> None:
    """Point a recorded managed ``tmux`` root at the session that now owns the terminal."""
    path = terminal_roots_path(base_dir)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        entry = raw.get(str(tmux_pid)) if isinstance(raw, dict) else None
        if not isinstance(entry, dict):
            return
        entry["session_id"] = session_id
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError):
        return


def remove_terminal_root(tmux_pid: int, *, base_dir: Path | None = None) -> None:
    """Remove a managed ``tmux`` root entry on terminal shutdown."""
    path = terminal_roots_path(base_dir)
    if not path.exists():
        return
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict) or str(tmux_pid) not in raw:
            return
        raw.pop(str(tmux_pid), None)
        tmp = path.with_name(f"{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(raw, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, path)
    except (OSError, ValueError):
        return


def _load_live_runners(
    daemons_dir: Path,
    *,
    boot_id: str | None,
    inspector: Callable[[int], ProcessInfo | None],
    sudo_uid: int,
    trust_checker: Callable[[Path, int], bool],
) -> dict[int, _RunnerEntry]:
    """Load live runners belonging to *sudo_uid* from ``*.runners`` files.

    Each entry records ``verified=True`` only when the backing file and its
    ancestor directories cannot be modified by ``sudo_uid``.
    """
    runners_by_pid: dict[int, _RunnerEntry] = {}
    if not daemons_dir.is_dir():
        return runners_by_pid

    for path in sorted(daemons_dir.glob("*.runners")):
        file_trusted = trust_checker(path, sudo_uid)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            daemon = raw.get("daemon")
            runners = raw.get("runners")
            if not isinstance(daemon, dict) or not isinstance(runners, dict):
                continue
        except (OSError, ValueError):
            continue
        owner_boot = daemon.get("boot_id")
        if boot_id is not None and owner_boot not in (None, boot_id):
            continue
        for runner_id, entry in runners.items():
            if not isinstance(entry, dict):
                continue
            session_id = entry.get("session_id")
            if session_id is None:
                # Runner launched before its session was bound (agy / native
                # harnesses). Kept: a managed terminal root may name the session.
                session_id = ""
            pid = entry.get("pid")
            started_at = entry.get("started_at")
            if (
                not isinstance(session_id, str)
                or isinstance(pid, bool)
                or not isinstance(pid, int)
                or isinstance(started_at, bool)
                or not isinstance(started_at, (int, float))
            ):
                continue
            proc = inspector(pid)
            if proc is None or proc.uid != sudo_uid:
                continue
            started_float = float(started_at)
            if not _info_matches(proc, started_float):
                continue
            existing = runners_by_pid.get(pid)
            if existing is not None and existing.verified and not file_trusted:
                continue
            runners_by_pid[pid] = _RunnerEntry(
                runner_id=str(runner_id),
                pid=pid,
                started_at=started_float,
                session_id=session_id,
                verified=file_trusted,
                live=proc,
            )
    return runners_by_pid


def _load_terminal_roots(
    daemons_dir: Path,
    *,
    boot_id: str | None,
    sudo_uid: int,
    trust_checker: Callable[[Path, int], bool],
) -> tuple[list[dict[str, Any]], bool]:
    path = daemons_dir / TERMINAL_ROOTS_FILENAME
    if not path.is_file():
        return [], False
    file_trusted = trust_checker(path, sudo_uid)
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return [], False
    if not isinstance(raw, dict):
        return [], False
    results: list[dict[str, Any]] = []
    for entry in raw.values():
        if not isinstance(entry, dict):
            continue
        if boot_id is not None and entry.get("boot_id") not in (None, boot_id):
            continue
        results.append(entry)
    return results, file_trusted


def _match_terminal_root(
    info: ProcessInfo,
    roots: list[dict[str, Any]],
    roots_trusted: bool,
    runners_by_pid: dict[int, _RunnerEntry],
) -> tuple[_RunnerEntry, bool] | None:
    for entry in roots:
        tmux_match = (
            entry.get("tmux_pid") == info.pid
            and isinstance(entry.get("tmux_started_at"), (int, float))
            and _info_matches(info, float(entry["tmux_started_at"]))
        )
        pane_match = (
            entry.get("pane_leader_pid") == info.pid
            and isinstance(entry.get("pane_started_at"), (int, float))
            and _info_matches(info, float(entry["pane_started_at"]))
        )
        if not (tmux_match or pane_match):
            continue
        runner_pid = entry.get("runner_pid")
        runner_started = entry.get("runner_started_at")
        if not isinstance(runner_pid, int) or not isinstance(runner_started, (int, float)):
            continue
        runner = runners_by_pid.get(runner_pid)
        if runner is None or not _info_matches(runner.live, float(runner_started)):
            continue
        root_session = entry.get("session_id")
        if not isinstance(root_session, str) or not root_session:
            root_session = ""
        if runner.session_id and root_session and runner.session_id != root_session:
            continue
        if not runner.session_id:
            if not root_session:
                continue
            # Late-bound runner: the terminal root supplies the session id, so the
            # result is only as trustworthy as both files together.
            runner = replace(runner, session_id=root_session)
        return runner, bool(runner.verified and roots_trusted)
    return None


def attribute_caller(
    sudo_uid: int,
    *,
    start_pid: int | None = None,
    user_data_dir: Path | None = None,
    boot_id: str | None = None,
    process_inspector: Callable[[int], ProcessInfo | None] | None = None,
    trust_checker: Callable[[Path, int], bool] | None = None,
) -> CallerAttribution | None:
    """Resolve the calling Omnigent session from kernel process ancestry and runner state.

    Never reads ``OMNIGENT_SESSION_ID`` or caller-supplied arguments. Walks up
    from ``start_pid`` (default ``os.getppid()``), skips immediate root ``sudo``
    hops, requires ``uid == sudo_uid`` across caller ancestors, checks live
    ``RunnerRegistry`` entries and managed ``tmux`` terminal roots, and finally
    checks the caller's POSIX session leader.

    Sets ``verified=True`` only when every consulted registry file and its parent
    directories are owned by a distinct trusted UID (``!= sudo_uid``) and not
    writable by ``sudo_uid``. Same-UID files under ``~/.omnigent/daemons/`` are
    always returned with ``verified=False`` (advisory hint only).
    """
    inspector = process_inspector or _default_process_inspector
    checker = trust_checker or is_attribution_file_trusted
    resolved_data_dir = (
        user_data_dir if user_data_dir is not None else user_data_dir_for_uid(sudo_uid)
    )
    if resolved_data_dir is None:
        return None
    daemons_dir = resolved_data_dir / "daemons"
    resolved_boot = boot_id if boot_id is not None else _current_boot_id()

    runners_by_pid = _load_live_runners(
        daemons_dir,
        boot_id=resolved_boot,
        inspector=inspector,
        sudo_uid=sudo_uid,
        trust_checker=checker,
    )
    if not runners_by_pid:
        return None
    term_roots, term_roots_trusted = _load_terminal_roots(
        daemons_dir,
        boot_id=resolved_boot,
        sudo_uid=sudo_uid,
        trust_checker=checker,
    )

    current_pid = start_pid if start_pid is not None else os.getppid()
    seen_pids: set[int] = set()
    caller_pid: int | None = None
    in_caller_uid = False
    skipped_sudo_hops = 0

    for _ in range(_MAX_ANCESTOR_HOPS):
        if current_pid <= 1 or current_pid in seen_pids:
            break
        seen_pids.add(current_pid)
        info = inspector(current_pid)
        if info is None:
            break

        if not in_caller_uid:
            if info.uid == 0 and info.name in _SUDO_WRAPPER_NAMES and skipped_sudo_hops < 2:
                skipped_sudo_hops += 1
                current_pid = info.ppid
                continue
            if info.uid != sudo_uid:
                return None
            in_caller_uid = True
            caller_pid = info.pid
        else:
            if info.uid != sudo_uid:
                break

        assert caller_pid is not None
        direct_runner = runners_by_pid.get(info.pid)
        if (
            direct_runner is not None
            and direct_runner.session_id
            and _info_matches(info, direct_runner.started_at)
        ):
            return CallerAttribution(
                session_id=direct_runner.session_id,
                runner_id=direct_runner.runner_id,
                harness=None,
                caller_pid=caller_pid,
                caller_uid=sudo_uid,
                method="direct_ancestor",
                verified=direct_runner.verified,
            )

        tmux_match = _match_terminal_root(info, term_roots, term_roots_trusted, runners_by_pid)
        if tmux_match is not None and tmux_match[0].session_id:
            tmux_runner, tmux_verified = tmux_match
            return CallerAttribution(
                session_id=tmux_runner.session_id,
                runner_id=tmux_runner.runner_id,
                harness=None,
                caller_pid=caller_pid,
                caller_uid=sudo_uid,
                method="managed_tmux",
                verified=tmux_verified,
            )

        current_pid = info.ppid

    # Backgrounded job fallback: intermediate shell exited and reparented child to PID 1,
    # while POSIX session leader (os.getsid) still names the live runner or tmux pane leader.
    if caller_pid is not None:
        caller_info = inspector(caller_pid)
        sid = caller_info.sid if caller_info is not None else None
        if sid is not None and sid > 1:
            sid_info = inspector(sid)
            if sid_info is not None and sid_info.uid == sudo_uid:
                sid_runner = runners_by_pid.get(sid_info.pid)
                if (
                    sid_runner is not None
                    and sid_runner.session_id
                    and _info_matches(sid_info, sid_runner.started_at)
                ):
                    return CallerAttribution(
                        session_id=sid_runner.session_id,
                        runner_id=sid_runner.runner_id,
                        harness=None,
                        caller_pid=caller_pid,
                        caller_uid=sudo_uid,
                        method="session_leader",
                        verified=sid_runner.verified,
                    )
                sid_tmux_match = _match_terminal_root(
                    sid_info,
                    term_roots,
                    term_roots_trusted,
                    runners_by_pid,
                )
                if sid_tmux_match is not None and sid_tmux_match[0].session_id:
                    sid_tmux, sid_tmux_verified = sid_tmux_match
                    return CallerAttribution(
                        session_id=sid_tmux.session_id,
                        runner_id=sid_tmux.runner_id,
                        harness=None,
                        caller_pid=caller_pid,
                        caller_uid=sudo_uid,
                        method="session_leader_tmux",
                        verified=sid_tmux_verified,
                    )

    return None
