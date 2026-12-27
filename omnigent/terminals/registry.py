"""Per-AP-process registry of conversation-scoped tmux terminals.

Replaces the legacy OSC 633 / pexpect ``TerminalManagerRegistry``
documented in ``designs/PERSISTENT_TERMINAL_RESEARCH.md``. The legacy
class kept ``dict[conv_id, TerminalManager]`` where ``TerminalManager``
owned ``Shell`` (pexpect-based) instances keyed by ``shell_name``.

Per ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.2, this rewrite swaps to:

- One terminal abstraction (``inner.terminal.TerminalInstance``) for
  the whole project — tmux-based.
- Three-level keying: ``(conversation_id, terminal_name, session_key)``.
  Multiple session keys per terminal name allow independent tmux
  sessions of the same configured terminal (e.g. ``bash:s1`` and
  ``bash:s2`` running in parallel).
- No idle reaper: terminals are explicit-launch only and the LLM is
  expected to ``sys_terminal_close`` when done. Omnigent shutdown still
  closes everything; per-conversation cleanup runs from the workflow's
  finally block.

The registry is constructed once at Omnigent startup
(``omnigent.runtime._globals.init``) and accessed via
``omnigent.runtime.get_terminal_registry()`` from tools and the
workflow.

**Locking.** A ``threading.Lock`` (not ``asyncio.Lock``) protects the
map. Tool invocations run on background threads via
``asyncio.to_thread`` (see ``runtime/workflow.py:1787``); each thread
spins up its own ``asyncio.run`` loop to drive the registry's async
methods. An ``asyncio.Lock`` would be bound to whichever loop created
it and would silently fail to synchronize concurrent invocations from
different threads. The threading lock is held only for short map
mutations (no tmux I/O underneath); slow tmux subprocess calls happen
outside the lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import json
import logging
import os
import shutil
import stat
import tempfile
import threading
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Literal
from urllib.parse import quote

from omnigent.debug_logging import StageTimings, debug_event
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.inner.claude_model_access import ClaudeModelAccess
from omnigent.inner.datamodel import OSEnvSpec, TerminalEnvSpec
from omnigent.inner.os_env import OSEnvironment
from omnigent.inner.sandbox import _default_sandbox_for_platform
from omnigent.inner.terminal import (
    _TERMINAL_DIR_PREFIX,
    DURABLE_TERMINAL_MARKER,
    TerminalInstance,
    _terminals_tmp_root,
    build_terminal_os_env_spec,
    create_terminal_instance,
    probe_tmux_server_live_session,
    sdk_default_sandbox_applies,
)
from omnigent.native import owner_claim

logger = logging.getLogger(__name__)

# Per-instance close timeout. Bounds the cleanup window so a wedged
# tmux session can't block Omnigent shutdown or workflow finalization
# indefinitely. 5s mirrors the legacy ``_RELEASE_GRACE_S`` in
# ``runtime/harnesses/process_manager.py`` — long enough for a
# well-behaved tmux to flush and exit, short enough that cleanup
# doesn't stall.
_CLOSE_TIMEOUT_S = 5.0


def conversation_link_for_id(
    conversation_id: str,
    *,
    base_url: str | None = None,
) -> str:
    """
    Build the web UI link for a conversation.

    :param conversation_id: Conversation/session id, e.g.
        ``"conv_abc123"``.
    :param base_url: Optional Omnigent server base URL, e.g.
        ``"http://127.0.0.1:6767"``. When provided, the returned
        link is absolute.
    :returns: Web UI link, e.g. ``"/c/conv_abc123"`` or
        ``"http://127.0.0.1:6767/c/conv_abc123"``.
    """
    if base_url is None or not base_url.strip():
        return f"/c/{quote(conversation_id, safe='')}"
    # Delegate to the shared builder so workspace-hosted servers get the
    # API→UI mount swap (``/api/2.0/omnigent`` → ``/omnigent``) and the
    # ``?o=<org>`` selector — keeping the terminal status-bar link in
    # lockstep with the CLI's ``Web UI:`` link instead of pointing at the
    # JSON API mount.
    from omnigent.conversation_browser import conversation_url

    return conversation_url(base_url.strip(), conversation_id)


@dataclass(frozen=True)
class TerminalListEntry:
    """One entry returned by :meth:`TerminalRegistry.list_for_conversation`.

    :param terminal_name: The terminal's spec name, e.g. ``"bash"``.
    :param session_key: The per-launch session key, e.g. ``"s1"``.
    :param instance: The live :class:`TerminalInstance`. Callers can
        read ``.running``, ``.command``, ``.socket_path``, etc., or
        invoke ``send`` / ``read`` directly when wrapping in tools.
    """

    terminal_name: str
    session_key: str
    instance: TerminalInstance


class TerminalExitedDuringLaunch(RuntimeError):
    """Retain a dead launch's captured evidence after its private server is closed."""

    def __init__(self, instance: TerminalInstance) -> None:
        self.instance = instance
        super().__init__(
            f"terminal {instance.name}:{instance.session_key} exited before it became available "
            f"(exit status {instance.last_exit_status()})"
        )


@dataclass(frozen=True)
class _UnregisteredCleanup:
    """How closing a never-registered instance ended."""

    outcome: str
    error_type: str | None
    caller_cancelled: bool


async def _close_unregistered_instance(instance: TerminalInstance) -> _UnregisteredCleanup:
    """Close an instance that never reached the registry, within two ``_CLOSE_TIMEOUT_S`` windows.

    Keeps closing while the caller is being cancelled, so the tmux server and
    private directory are not orphaned; ``caller_cancelled`` reports that cancellation.
    The first window covers the close itself, the second the grace after cancelling it.
    """
    close_task = asyncio.ensure_future(instance.close())
    current = asyncio.current_task()
    cancel_requests = current.cancelling() if current is not None else 0
    caller_cancelled = False
    timed_out = False
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _CLOSE_TIMEOUT_S
    while not close_task.done():
        try:
            await asyncio.wait_for(asyncio.shield(close_task), timeout=deadline - loop.time())
        except TimeoutError:
            if close_task.done() or timed_out:
                break
            # Cancel the close as ``asyncio.wait_for`` would, but wait only one more window for it.
            timed_out = True
            close_task.cancel()
            deadline = loop.time() + _CLOSE_TIMEOUT_S
        except asyncio.CancelledError:
            if current is not None and current.cancelling() > cancel_requests:
                cancel_requests = current.cancelling()
                caller_cancelled = True
            # Otherwise ``close()`` itself ended cancelled and the loop exits.
        except Exception:  # noqa: BLE001 — the failure is read back from the task below
            break
    if not close_task.done():
        # A loop that closed with a pending close never runs its done callbacks.
        _ABANDONED_CLOSES.difference_update(
            {task for task in _ABANDONED_CLOSES if task.get_loop().is_closed()}
        )
        _ABANDONED_CLOSES.add(close_task)
        close_task.add_done_callback(_ABANDONED_CLOSES.discard)
        close_task.add_done_callback(partial(_log_abandoned_close, instance.diagnostic_id))
        return _UnregisteredCleanup("timed_out", "TimeoutError", caller_cancelled)
    if close_task.cancelled():
        if timed_out:
            return _UnregisteredCleanup("timed_out", "TimeoutError", caller_cancelled)
        return _UnregisteredCleanup("cancelled", "CancelledError", caller_cancelled)
    cleanup_exc = close_task.exception()
    if cleanup_exc is not None:
        return _UnregisteredCleanup("error", type(cleanup_exc).__name__, caller_cancelled)
    return _UnregisteredCleanup("closed", None, caller_cancelled)


# Closes that outlived their grace window; the event loop only holds tasks weakly.
_ABANDONED_CLOSES: set[asyncio.Future[None]] = set()


def _log_abandoned_close(instance_id: str, task: asyncio.Future[None]) -> None:
    if not task.cancelled() and task.exception() is not None:
        logger.warning(
            "Abandoned terminal close for instance %s finished with %s",
            instance_id,
            type(task.exception()).__name__,
        )


class TerminalRegistry:
    """The single registry of per-conversation tmux terminal instances.

    All public methods take ``conversation_id`` as the first
    positional argument. State is keyed on the (conversation_id,
    terminal_name, session_key) tuple so distinct conversations can't
    see each other's terminals and the same terminal name can spawn
    multiple sessions in parallel.

    :class:`TerminalInstance` itself maintains a per-instance lock for
    serializing its own tmux ops; the registry lock is purely for
    map-level consistency.
    """

    def __init__(
        self,
        *,
        conversation_link_base_url: str | None = None,
        state_dir: Path | None = None,
    ) -> None:
        """
        Construct an empty registry.

        :param conversation_link_base_url: Optional Omnigent server base URL
            for terminal status links, e.g. ``"http://127.0.0.1:6767"``.
            ``None`` keeps links relative.
        :param state_dir: Optional directory for persisting durable
            ``agent_accessible`` terminal metadata across runner restarts.
        """
        self._conversation_link_base_url = conversation_link_base_url
        self._state_dir = state_dir
        self._rehydrated_conversations: set[str] = set()
        # Concurrency fences for durable rehydration vs cleanup/close/shutdown.
        self._closing_conversations: dict[str, int] = {}
        self._closing_keys: dict[tuple[str, str, str], int] = {}
        self._closing_durable_keys: dict[tuple[str, str, str], int] = {}
        self._conversation_generations: dict[str, int] = {}
        self._key_generations: dict[tuple[str, str, str], int] = {}
        self._unresolved_keys: set[tuple[str, str, str]] = set()
        self._unresolved_conversations: set[str] = set()
        self._shutdown_in_progress: int = 0
        self._shutdown_generation: int = 0
        # Serializes durable manifest file reads/writes/unlinks without holding
        # ``_lock`` across filesystem I/O. Lock order: ``_manifest_lock`` -> ``_lock``.
        self._manifest_lock = threading.Lock()
        # Two-level dict: conversation_id -> (name, key) -> instance.
        # Per-conversation maps make ``cleanup_conversation`` cheap
        # (one pop) and ``list_for_conversation`` direct.
        self._by_conversation: dict[str, dict[tuple[str, str], TerminalInstance]] = {}
        # Per-instance locks keyed by the full (conv_id, name, session_key)
        # triple. Created at launch, removed at close /
        # cleanup_conversation. Sender / reader / closer tools acquire
        # this around the ``asyncio.run(instance.X())`` call to serialize
        # tmux subprocess invocations on the same instance — without it,
        # two concurrent ``sys_terminal_send`` calls can interleave their
        # per-keystroke tmux commands (a ``send(text=X, keys="Enter")``
        # decomposes to ~2 subprocess calls with a 50ms ``asyncio.sleep``
        # between them — plenty of room for another send to slip in).
        # See ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §9.1.
        self._instance_locks: dict[tuple[str, str, str], threading.Lock] = {}
        # Threading lock — see module docstring for the rationale.
        # Protects both ``_by_conversation`` and ``_instance_locks``.
        self._lock = threading.Lock()
        self.environment_resolver: Callable[[str, OSEnvSpec], OSEnvironment] | None = None
        self.model_access_resolver: (
            Callable[[str, Path], Awaitable[ClaudeModelAccess | None]] | None
        ) = None

    def _conversation_state_dir(self, conversation_id: str) -> Path:
        assert self._state_dir is not None
        digest = hashlib.sha256(conversation_id.encode()).hexdigest()[:32]
        return self._state_dir / digest

    def _manifest_path(self, conversation_id: str, terminal_name: str, session_key: str) -> Path:
        digest = hashlib.sha256(f"{terminal_name}\0{session_key}".encode()).hexdigest()[:32]
        return self._conversation_state_dir(conversation_id) / f"{digest}.json"

    @staticmethod
    def _write_json_atomic(path: Path, payload: dict[str, object]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=".tmp_", suffix=".json")
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(payload, handle)
            os.replace(tmp_path, path)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise

    @staticmethod
    def _durable_payload(
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
    ) -> dict[str, object]:
        return {
            "version": 1,
            "conversation_id": conversation_id,
            "terminal_name": terminal_name,
            "session_key": session_key,
            "socket_path": str(instance.socket_path),
            "private_dir": str(instance.private_dir),
            "command": instance.command,
            "args": list(instance.args),
            "launch_cwd": instance.launch_cwd,
            "scrollback": instance.scrollback,
            "tmux_allow_passthrough": instance.tmux_allow_passthrough,
            "agent_accessible": True,
        }

    def _persist_durable_terminal(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
    ) -> bool:
        if self._state_dir is None or not instance.agent_accessible:
            instance.durable_persisted = False
            return False
        if not instance.private_dir.is_dir():
            instance.durable_persisted = False
            return False
        payload = self._durable_payload(conversation_id, terminal_name, session_key, instance)
        manifest_path = self._manifest_path(conversation_id, terminal_name, session_key)
        marker_path = instance.private_dir / DURABLE_TERMINAL_MARKER
        with self._manifest_lock:
            with self._lock:
                slot = self._by_conversation.get(conversation_id)
                if slot is None or slot.get((terminal_name, session_key)) is not instance:
                    instance.durable_persisted = False
                    return False
            try:
                self._write_json_atomic(marker_path, payload)
            except OSError:
                instance.durable_persisted = False
                logger.warning(
                    "Failed to persist durable terminal marker for %s:%s in conv %s",
                    terminal_name,
                    session_key,
                    conversation_id,
                    exc_info=True,
                )
                return False
            try:
                self._write_json_atomic(manifest_path, payload)
            except OSError:
                with contextlib.suppress(OSError):
                    marker_path.unlink(missing_ok=True)
                instance.durable_persisted = False
                logger.warning(
                    "Failed to persist durable terminal manifest for %s:%s in conv %s",
                    terminal_name,
                    session_key,
                    conversation_id,
                    exc_info=True,
                )
                return False
        instance.durable_persisted = True
        return True

    @staticmethod
    def _read_manifest_file(
        manifest_file: Path,
    ) -> tuple[Literal["ok", "missing", "invalid", "indeterminate"], object]:
        """Safely lstat, open without following symlinks, and decode a manifest file."""
        try:
            st = os.lstat(manifest_file)
        except (FileNotFoundError, NotADirectoryError):
            return ("missing", None)
        except OSError:
            return ("indeterminate", None)
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
            return ("invalid", None)
        if hasattr(os, "getuid") and st.st_uid != os.getuid():
            return ("invalid", None)
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
        try:
            fd = os.open(manifest_file, flags)
        except (FileNotFoundError, NotADirectoryError):
            return ("missing", None)
        except OSError as exc:
            if exc.errno == errno.ELOOP:
                return ("invalid", None)
            return ("indeterminate", None)
        try:
            fst = os.fstat(fd)
            if not stat.S_ISREG(fst.st_mode):
                return ("invalid", None)
            if hasattr(os, "getuid") and fst.st_uid != os.getuid():
                return ("invalid", None)
            with os.fdopen(fd, "r", encoding="utf-8") as handle:
                fd = -1
                raw = json.load(handle)
        except ValueError:
            return ("invalid", None)
        except OSError:
            return ("indeterminate", None)
        finally:
            if fd >= 0:
                with contextlib.suppress(OSError):
                    os.close(fd)
        return ("ok", raw)

    def _remove_durable_manifest(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        *,
        expected_private_dir: Path | None = None,
        manifest_path: Path | None = None,
    ) -> None:
        if self._state_dir is None:
            return
        manifest = (
            manifest_path
            if manifest_path is not None
            else self._manifest_path(conversation_id, terminal_name, session_key)
        )
        with self._manifest_lock:
            if expected_private_dir is not None:
                status, raw = self._read_manifest_file(manifest)
                if status == "missing":
                    with contextlib.suppress(OSError):
                        manifest.parent.rmdir()
                    return
                if status == "indeterminate":
                    return
                if (
                    status == "ok"
                    and isinstance(raw, dict)
                    and raw.get("private_dir") != str(expected_private_dir)
                ):
                    return
            with contextlib.suppress(OSError):
                manifest.unlink(missing_ok=True)
            with contextlib.suppress(OSError):
                manifest.parent.rmdir()

    def _remove_invalid_manifest_file(
        self,
        conversation_id: str,
        manifest_file: Path,
        *,
        expected_private_dir: str | None = None,
    ) -> bool:
        """Unlink *manifest_file* under ``_manifest_lock`` only if it is still invalid."""
        with self._manifest_lock:
            status, raw = self._read_manifest_file(manifest_file)
            if status == "missing":
                with contextlib.suppress(OSError):
                    manifest_file.parent.rmdir()
                return True
            if status == "indeterminate":
                return False
            if status == "ok":
                if (
                    expected_private_dir is not None
                    and isinstance(raw, dict)
                    and raw.get("private_dir") != expected_private_dir
                ):
                    return False
                verdict, _private_dir, _socket_path = self._validate_durable_manifest(
                    conversation_id, raw
                )
                if verdict != "invalid":
                    return False
            try:
                manifest_file.unlink(missing_ok=True)
            except OSError:
                return False
            with contextlib.suppress(OSError):
                manifest_file.parent.rmdir()
            return True

    def _is_key_blocked_for_write_locked(
        self, conversation_id: str, terminal_name: str, session_key: str
    ) -> bool:
        if self._state_dir is None:
            return False
        lock_key = (conversation_id, terminal_name, session_key)
        return (
            conversation_id in self._unresolved_conversations
            or lock_key in self._unresolved_keys
            or self._closing_durable_keys.get(lock_key, 0) > 0
        )

    def _is_key_blocked_for_write(
        self, conversation_id: str, terminal_name: str, session_key: str
    ) -> bool:
        if self._state_dir is None:
            return False
        with self._lock:
            return self._is_key_blocked_for_write_locked(
                conversation_id, terminal_name, session_key
            )

    @staticmethod
    def _validate_durable_manifest(
        conversation_id: str,
        raw: object,
    ) -> tuple[Literal["valid", "invalid", "indeterminate"], Path | None, Path | None]:
        """Validate manifest fields, private dir safety, and matching marker file."""
        if not isinstance(raw, dict) or raw.get("version") != 1:
            return ("invalid", None, None)
        if raw.get("conversation_id") != conversation_id:
            return ("invalid", None, None)
        terminal_name = raw.get("terminal_name")
        session_key = raw.get("session_key")
        socket_raw = raw.get("socket_path")
        private_raw = raw.get("private_dir")
        if not (
            isinstance(terminal_name, str)
            and terminal_name
            and isinstance(session_key, str)
            and session_key
            and isinstance(socket_raw, str)
            and socket_raw
            and isinstance(private_raw, str)
            and private_raw
        ):
            return ("invalid", None, None)
        private_dir = Path(private_raw)
        socket_path = Path(socket_raw)
        if not private_dir.is_absolute() or not socket_path.is_absolute():
            return ("invalid", None, None)
        if not private_dir.name.startswith(_TERMINAL_DIR_PREFIX):
            return ("invalid", None, None)
        if socket_path.parent != private_dir or socket_path.name != "tmux.sock":
            return ("invalid", None, None)
        try:
            private_st = os.lstat(private_dir)
        except (FileNotFoundError, NotADirectoryError):
            return ("invalid", None, None)
        except OSError:
            return ("indeterminate", None, None)
        if stat.S_ISLNK(private_st.st_mode) or not stat.S_ISDIR(private_st.st_mode):
            return ("invalid", None, None)
        if hasattr(os, "getuid") and private_st.st_uid != os.getuid():
            return ("invalid", None, None)
        try:
            expected_root = _terminals_tmp_root().resolve()
            resolved_private = private_dir.resolve()
        except OSError:
            return ("indeterminate", None, None)
        if resolved_private.parent != expected_root or resolved_private.name != private_dir.name:
            return ("invalid", None, None)
        try:
            socket_st = os.lstat(socket_path)
        except (FileNotFoundError, NotADirectoryError):
            pass
        except OSError:
            return ("indeterminate", None, None)
        else:
            if stat.S_ISLNK(socket_st.st_mode):
                return ("invalid", None, None)

        marker_path = private_dir / DURABLE_TERMINAL_MARKER
        try:
            marker_st = os.lstat(marker_path)
        except (FileNotFoundError, NotADirectoryError):
            return ("invalid", None, None)
        except OSError:
            return ("indeterminate", None, None)
        if stat.S_ISLNK(marker_st.st_mode) or not stat.S_ISREG(marker_st.st_mode):
            return ("invalid", None, None)
        if hasattr(os, "getuid") and marker_st.st_uid != os.getuid():
            return ("invalid", None, None)
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
        except (ValueError, FileNotFoundError, NotADirectoryError):
            return ("invalid", None, None)
        except OSError:
            return ("indeterminate", None, None)
        if (
            not isinstance(marker, dict)
            or marker.get("version") != 1
            or marker.get("conversation_id") != conversation_id
            or marker.get("terminal_name") != terminal_name
            or marker.get("session_key") != session_key
            or marker.get("socket_path") != socket_raw
            or marker.get("private_dir") != private_raw
        ):
            return ("invalid", None, None)
        return ("valid", private_dir, socket_path)

    def _cleanup_dead_adopted_instance(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
    ) -> bool:
        """Remove a dead re-adopted terminal if it still occupies its registry slot."""
        if not instance.adopted:
            return False
        if probe_tmux_server_live_session(instance.socket_path) != "dead":
            return False
        key = (terminal_name, session_key)
        lock_key = (conversation_id, terminal_name, session_key)
        with self._lock:
            slot = self._by_conversation.get(conversation_id)
            if slot is None or slot.get(key) is not instance:
                return True
            slot.pop(key, None)
            if not slot:
                self._by_conversation.pop(conversation_id, None)
            self._instance_locks.pop(lock_key, None)
            self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
            self._closing_keys[lock_key] = self._closing_keys.get(lock_key, 0) + 1
        try:
            instance.running = False
            self._remove_durable_manifest(
                conversation_id,
                terminal_name,
                session_key,
                expected_private_dir=instance.private_dir,
            )
            shutil.rmtree(instance.private_dir, ignore_errors=True)
        finally:
            with self._lock:
                self._unresolved_keys.discard(lock_key)
                remaining = self._closing_keys.get(lock_key, 0) - 1
                if remaining > 0:
                    self._closing_keys[lock_key] = remaining
                else:
                    self._closing_keys.pop(lock_key, None)
                self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
        return True

    def _rehydrate_conversation(self, conversation_id: str) -> None:
        """Re-adopt live durable terminals for *conversation_id* from disk."""
        if self._state_dir is None:
            return
        with self._lock:
            if (
                self._shutdown_in_progress > 0
                or self._closing_conversations.get(conversation_id, 0) > 0
                or conversation_id in self._rehydrated_conversations
            ):
                return
            conv_gen = self._conversation_generations.get(conversation_id, 0)
            shutdown_gen = self._shutdown_generation
            existing_keys = set(self._by_conversation.get(conversation_id, ()))
            closing_keys = {
                (name, key)
                for (cid, name, key), count in self._closing_keys.items()
                if cid == conversation_id and count > 0
            }
            key_gens = {
                (name, key): gen
                for (cid, name, key), gen in self._key_generations.items()
                if cid == conversation_id
            }
        conv_dir = self._conversation_state_dir(conversation_id)
        adopted: list[tuple[tuple[str, str], TerminalInstance]] = []
        had_indeterminate = False
        had_unscoped_indeterminate = False
        resolved_keys: set[tuple[str, str]] = set()
        indeterminate_keys: set[tuple[str, str]] = set()
        try:
            with os.scandir(conv_dir) as entries:
                manifest_files = sorted(
                    (Path(entry.path) for entry in entries if entry.name.endswith(".json")),
                    key=lambda path: path.name,
                )
        except (FileNotFoundError, NotADirectoryError):
            manifest_files = []
        except OSError:
            with self._lock:
                if (
                    self._shutdown_in_progress == 0
                    and self._shutdown_generation == shutdown_gen
                    and self._closing_conversations.get(conversation_id, 0) == 0
                    and self._conversation_generations.get(conversation_id, 0) == conv_gen
                    and conversation_id not in self._rehydrated_conversations
                ):
                    self._unresolved_conversations.add(conversation_id)
            return
        for manifest_file in manifest_files:
            read_status, raw = self._read_manifest_file(manifest_file)
            if read_status == "missing":
                continue
            if read_status == "invalid":
                self._remove_invalid_manifest_file(conversation_id, manifest_file)
                continue
            if read_status == "indeterminate":
                had_indeterminate = True
                had_unscoped_indeterminate = True
                continue
            raw_name = raw.get("terminal_name") if isinstance(raw, dict) else None
            raw_key = raw.get("session_key") if isinstance(raw, dict) else None
            raw_key_pair = (
                (raw_name, raw_key)
                if isinstance(raw_name, str) and raw_name and isinstance(raw_key, str) and raw_key
                else None
            )
            if raw_key_pair is not None and (
                raw_key_pair in existing_keys or raw_key_pair in closing_keys
            ):
                continue
            verdict, private_dir, socket_path = self._validate_durable_manifest(
                conversation_id, raw
            )
            if verdict == "invalid":
                raw_private = raw.get("private_dir") if isinstance(raw, dict) else None
                retired = self._remove_invalid_manifest_file(
                    conversation_id,
                    manifest_file,
                    expected_private_dir=raw_private if isinstance(raw_private, str) else None,
                )
                if retired and raw_key_pair is not None:
                    resolved_keys.add(raw_key_pair)
                continue
            if not isinstance(raw, dict) or raw_key_pair is None:
                had_indeterminate = True
                had_unscoped_indeterminate = True
                continue
            terminal_name, session_key = raw_key_pair
            key_pair = raw_key_pair
            if verdict == "indeterminate" or private_dir is None or socket_path is None:
                had_indeterminate = True
                indeterminate_keys.add(key_pair)
                continue
            probe = probe_tmux_server_live_session(socket_path)
            if probe == "dead":
                self._remove_durable_manifest(
                    conversation_id,
                    terminal_name,
                    session_key,
                    expected_private_dir=private_dir,
                )
                if manifest_file != self._manifest_path(
                    conversation_id, terminal_name, session_key
                ):
                    self._remove_durable_manifest(
                        conversation_id,
                        terminal_name,
                        session_key,
                        expected_private_dir=private_dir,
                        manifest_path=manifest_file,
                    )
                resolved_keys.add(key_pair)
                continue
            if probe == "indeterminate":
                had_indeterminate = True
                indeterminate_keys.add(key_pair)
                continue
            with contextlib.suppress(OSError):
                owner_claim.write_owner_claim(private_dir)
            command = raw.get("command")
            raw_args = raw.get("args")
            launch_cwd = raw.get("launch_cwd")
            scrollback = raw.get("scrollback")
            allow_passthrough = raw.get("tmux_allow_passthrough")
            instance = TerminalInstance(
                name=terminal_name,
                session_key=session_key,
                socket_path=socket_path,
                private_dir=private_dir,
                command=command if isinstance(command, str) else "bash",
                args=(
                    [item for item in raw_args if isinstance(item, str)]
                    if isinstance(raw_args, list)
                    else []
                ),
                conversation_link=self.conversation_link_for_id(conversation_id),
                scrollback=scrollback if isinstance(scrollback, int) else 10000,
                tmux_allow_passthrough=bool(allow_passthrough),
                agent_accessible=True,
                durable_persisted=True,
                adopted=True,
                running=True,
                launch_cwd=launch_cwd if isinstance(launch_cwd, str) else None,
            )
            instance.lifecycle_trace.transfer_session(conversation_id)
            adopted.append((key_pair, instance))
            resolved_keys.add(key_pair)
        with contextlib.suppress(OSError):
            conv_dir.rmdir()
        with self._lock:
            if (
                self._shutdown_in_progress > 0
                or self._shutdown_generation != shutdown_gen
                or self._closing_conversations.get(conversation_id, 0) > 0
                or self._conversation_generations.get(conversation_id, 0) != conv_gen
                or conversation_id in self._rehydrated_conversations
            ):
                return
            if had_unscoped_indeterminate:
                self._unresolved_conversations.add(conversation_id)
            else:
                self._unresolved_conversations.discard(conversation_id)
            current_slot = self._by_conversation.get(conversation_id, {})
            for name, key in resolved_keys:
                lock_key = (conversation_id, name, key)
                if self._closing_keys.get(lock_key, 0) == 0 and self._key_generations.get(
                    lock_key, 0
                ) == key_gens.get((name, key), 0):
                    self._unresolved_keys.discard(lock_key)
            for name, key in indeterminate_keys:
                lock_key = (conversation_id, name, key)
                if (
                    (name, key) in current_slot
                    or self._closing_keys.get(lock_key, 0) > 0
                    or self._key_generations.get(lock_key, 0) != key_gens.get((name, key), 0)
                ):
                    continue
                self._unresolved_keys.add(lock_key)
            if adopted:
                slot = self._by_conversation.setdefault(conversation_id, {})
                for (name, key), instance in adopted:
                    lock_key = (conversation_id, name, key)
                    if self._closing_keys.get(lock_key, 0) > 0 or self._key_generations.get(
                        lock_key, 0
                    ) != key_gens.get((name, key), 0):
                        continue
                    if (name, key) not in slot:
                        slot[(name, key)] = instance
                        self._instance_locks.setdefault(lock_key, threading.Lock())
                        self._key_generations[lock_key] = (
                            self._key_generations.get(lock_key, 0) + 1
                        )
            any_closing_now = any(
                cid == conversation_id and count > 0
                for (cid, _name, _key), count in self._closing_keys.items()
            )
            if not had_indeterminate and not closing_keys and not any_closing_now:
                self._unresolved_keys = {
                    entry
                    for entry in self._unresolved_keys
                    if entry[0] != conversation_id
                    or self._key_generations.get(entry, 0) != key_gens.get((entry[1], entry[2]), 0)
                }
                self._rehydrated_conversations.add(conversation_id)

    def conversation_link_for_id(self, conversation_id: str) -> str:
        """
        Build a status-bar conversation link using this registry's base URL.

        :param conversation_id: Conversation/session id, e.g.
            ``"conv_abc123"``.
        :returns: Web UI link, e.g. ``"/c/conv_abc123"`` or
            ``"http://127.0.0.1:6767/c/conv_abc123"``.
        """
        return conversation_link_for_id(
            conversation_id,
            base_url=self._conversation_link_base_url,
        )

    async def launch(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        spec: TerminalEnvSpec,
        *,
        parent_os_env: OSEnvSpec | None = None,
        cwd_override: str | None = None,
        sandbox_override: str | None = None,
        program_status_app: str | None = None,
        prepare_terminal: Callable[[TerminalInstance], Awaitable[None]] | None = None,
        model_access_factory: Callable[[], ClaudeModelAccess | None] | None = None,
        agent_accessible: bool = False,
    ) -> TerminalInstance:
        """Launch a terminal session, or return the existing one.

        If the (conversation_id, terminal_name, session_key) triple
        already maps to a running instance, that instance is returned
        without spawning a new tmux session — matches the legacy
        Session ``_terminal_launch`` "already_running" semantics. The
        caller (the ``sys_terminal_launch`` tool) reports the result
        with the correct status by inspecting whether a new instance
        was created.

        :param program_status_app: Opt-in runtime PTY relay application identity.
        :param prepare_terminal: Framework preparation after filesystem creation,
            once per new instance, before its process starts.
        :param conversation_id: The owning conversation id, e.g.
            ``"conv_abc123"``.
        :param terminal_name: The terminal's spec name from
            ``AgentSpec.terminals``, e.g. ``"bash"``.
        :param session_key: The per-launch session key, e.g.
            ``"s1"``. Free-form; different keys give independent
            tmux sessions of the same terminal.
        :param spec: The :class:`TerminalEnvSpec` for *terminal_name*.
            Caller looks this up from ``AgentSpec.terminals`` before
            calling.
        :param parent_os_env: The agent's primary
            :class:`OSEnvSpec`. Used by
            :func:`inner.terminal.create_terminal_instance` to
            resolve the terminal's effective os_env when the
            terminal spec doesn't declare one of its own.
        :param cwd_override: Optional cwd override, already vetted
            by the caller against the terminal spec's
            ``allow_cwd_override`` flag.
        :param sandbox_override: Optional sandbox override, already
            vetted against ``allow_sandbox_override``.
        :param agent_accessible: Whether a new instance is reachable through the
            model-facing ``sys_terminal_*`` tools (see
            :attr:`TerminalInstance.agent_accessible`). Launch sites that do not
            opt in stay hidden from the agent.
        :returns: The (possibly newly created) :class:`TerminalInstance`.
        :raises RuntimeError: If tmux isn't on PATH or the launch
            fails. Inner code surfaces a clear error; the caller
            tool wraps in a JSON error envelope.
        """
        self._rehydrate_conversation(conversation_id)
        key = (terminal_name, session_key)
        with self._lock:
            existing = self._by_conversation.get(conversation_id, {}).get(key)
            blocked = existing is None and self._is_key_blocked_for_write_locked(
                conversation_id, terminal_name, session_key
            )
        if blocked:
            raise RuntimeError(
                f"Terminal {terminal_name!r}:{session_key!r} for conversation "
                f"{conversation_id!r} has an unresolved durable session; retry later"
            )
        if existing is not None and existing.running:
            if await existing.is_alive():
                return existing
            await self.close(conversation_id, terminal_name, session_key, expected=existing)
        elif existing is not None:
            await self.close(conversation_id, terminal_name, session_key, expected=existing)
        if existing is not None and self._is_key_blocked_for_write(
            conversation_id, terminal_name, session_key
        ):
            raise RuntimeError(
                f"Terminal {terminal_name!r}:{session_key!r} for conversation "
                f"{conversation_id!r} has an unresolved durable session; retry later"
            )

        # Lock-free section: ``create_terminal_instance`` and
        # ``launch`` may take real time (tmux spawn). Holding the
        # registry lock across them would serialize all conversations'
        # terminal spawns globally. Instead we re-check after the
        # spawn completes.
        timings = StageTimings()
        environment_spec = build_terminal_os_env_spec(
            spec,
            parent_os_env_spec=parent_os_env,
            cwd_override=cwd_override,
            sandbox_override=sandbox_override,
        )
        model_access = None
        if environment_spec.sandbox is None or environment_spec.sandbox.type != "none":
            if self.model_access_resolver is not None:
                model_access = await self.model_access_resolver(
                    conversation_id, Path(environment_spec.cwd or ".").resolve(strict=False)
                )
            elif model_access_factory is not None:
                model_access = await asyncio.to_thread(model_access_factory)
        if sdk_default_sandbox_applies(
            environment_spec, sdk_model_access=model_access is not None
        ):
            environment_spec.sandbox = _default_sandbox_for_platform()
            spec = replace(spec, os_env=environment_spec)
            # The effective environment already contains the cwd override.
            cwd_override = None
        timings.mark("model_access")
        parent_environment = None
        if environment_spec.sandbox is not None and any(
            p.copy_on_write for p in environment_spec.sandbox.write_path_specs
        ):
            if self.environment_resolver is None:
                raise RuntimeError("copy_on_write terminals require a session resource registry")
            environment_task = asyncio.create_task(
                asyncio.to_thread(
                    self.environment_resolver,
                    conversation_id,
                    parent_os_env or environment_spec,
                )
            )
            try:
                parent_environment = await asyncio.shield(environment_task)
            except BaseException:
                with contextlib.suppress(BaseException):
                    await await_cleanup_task(environment_task)
                raise
        timings.mark("environment")
        shared_environment_args = (
            {"parent_environment": parent_environment} if parent_environment else {}
        )
        build_task = asyncio.create_task(
            asyncio.to_thread(
                create_terminal_instance,
                terminal_name,
                session_key,
                spec,
                parent_os_env_spec=parent_os_env,
                **shared_environment_args,
                cwd_override=cwd_override,
                sandbox_override=sandbox_override,
                conversation_link=self.conversation_link_for_id(conversation_id),
                model_access=model_access,
            )
        )
        try:
            created = await asyncio.shield(build_task)
        except BaseException:
            with contextlib.suppress(BaseException):
                await await_cleanup_task(build_task)
            if build_task.done() and not build_task.cancelled() and build_task.exception() is None:
                await _close_unregistered_instance(build_task.result().instance)
            raise
        timings.mark("create")
        stage = "terminal_model_access"
        try:
            created.instance.program_status_app = program_status_app
            created.instance.agent_accessible = agent_accessible
            created.instance.lifecycle_trace.transfer_session(conversation_id)
            policy = created.instance.sandbox_policy
            if policy is not None and policy.active:
                created.instance.model_access = model_access
                if created.instance.model_access is not None:
                    try:
                        protection_task = asyncio.create_task(
                            asyncio.to_thread(
                                created.instance.model_access.protect_sources, policy, created.cwd
                            )
                        )
                        try:
                            created.instance.sandbox_policy = await asyncio.shield(protection_task)
                        except BaseException:
                            with contextlib.suppress(BaseException):
                                await await_cleanup_task(protection_task)
                            raise
                    except ValueError as exc:
                        raise RuntimeError(f"terminal model access rejected: {exc}") from exc
            timings.mark("protect_sources")
            if prepare_terminal is not None:
                stage = "terminal_prepare"
                await prepare_terminal(created.instance)
                timings.mark("prepare")
            stage = "terminal_spawn"
            await created.instance.launch(cwd=created.cwd)
            timings.mark("spawn")
            stage = "terminal_liveness"
            if not await created.instance.is_alive():
                created.instance.lifecycle_trace.note_exit()
                raise TerminalExitedDuringLaunch(created.instance)
            timings.mark("liveness")
        except (Exception, asyncio.CancelledError) as exc:
            # Until registration, no shutdown sweep can discover this instance.
            cleanup = await _close_unregistered_instance(created.instance)
            cancelled = isinstance(exc, asyncio.CancelledError)
            logger.log(
                logging.INFO if cancelled and cleanup.outcome == "closed" else logging.WARNING,
                "Terminal launch failed during %s; cleanup=%s",
                stage,
                cleanup.outcome,
                extra=debug_event(
                    "terminal_launch_failed",
                    session_id=conversation_id,
                    terminal_name=terminal_name,
                    terminal_key=session_key,
                    terminal_instance_id=created.instance.diagnostic_id,
                    terminal_launch_id=created.instance.lifecycle_trace.launch_id,
                    launch_stage=stage,
                    launch_outcome="cancelled" if cancelled else "error",
                    exception_type=type(exc).__name__,
                    native_launch_os_errno=exc.errno if isinstance(exc, OSError) else None,
                    launch_cleanup_outcome=cleanup.outcome,
                    cleanup_error_type=cleanup.error_type,
                    cancelled_during_cleanup=cleanup.caller_cancelled,
                ),
            )
            if cleanup.caller_cancelled and not cancelled:
                # The caller cancelled us while cleanup ran; cancellation wins.
                raise asyncio.CancelledError() from exc
            raise

        # Stage split of this launch, to find which step a slow one spends its time in.
        logger.info(
            "Terminal launched",
            extra=debug_event(
                "terminal_launched",
                session_id=conversation_id,
                terminal_name=terminal_name,
                terminal_key=session_key,
                terminal_instance_id=created.instance.diagnostic_id,
                tmux_exec_ms=created.instance.tmux_exec_ms,
                **timings.attributes(),
            ),
        )
        with self._lock:
            blocked = self._is_key_blocked_for_write_locked(
                conversation_id, terminal_name, session_key
            )
            slot = self._by_conversation.get(conversation_id)
            # Re-check: another concurrent launch for the same key may
            # have raced ours. Take the second-arrival policy: close
            # ours and return the racer's. Avoids two live tmux
            # sessions for the same key.
            racer = slot.get(key) if slot is not None else None
            if racer is not None and racer.running:
                # Close ours outside the lock; racer wins.
                instance_to_close: TerminalInstance | None = created.instance
                winning_instance: TerminalInstance | None = racer
            elif blocked:
                instance_to_close = created.instance
                winning_instance = None
            else:
                self._by_conversation.setdefault(conversation_id, {})[key] = created.instance
                instance_to_close = None
                winning_instance = created.instance
                # Allocate a per-instance lock alongside the
                # registration. Tools fetch it via
                # :meth:`get_instance_lock` to serialize concurrent
                # tmux ops on this instance.
                lock_key = (conversation_id, terminal_name, session_key)
                self._instance_locks[lock_key] = threading.Lock()
                self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1

        if winning_instance is None:
            if instance_to_close is not None:
                await _close_unregistered_instance(instance_to_close)
            raise RuntimeError(
                f"Terminal {terminal_name!r}:{session_key!r} for conversation "
                f"{conversation_id!r} has an unresolved durable session; retry later"
            )

        if instance_to_close is None and winning_instance.agent_accessible:
            self._persist_durable_terminal(
                conversation_id, terminal_name, session_key, winning_instance
            )
        if instance_to_close is not None:
            try:
                await asyncio.wait_for(instance_to_close.close(), timeout=_CLOSE_TIMEOUT_S)
            except TimeoutError:
                logger.warning(
                    "Race-loser terminal close timed out for %s:%s in conv %s",
                    terminal_name,
                    session_key,
                    conversation_id,
                )
        return winning_instance

    def get_instance_lock(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> threading.Lock | None:
        """Return the per-instance lock for a registered terminal.

        Used by the ``sys_terminal_send`` / ``read`` / ``close``
        tools to serialize tmux subprocess invocations against the
        same instance. The lock exists from registration (in
        :meth:`launch`) until the instance is closed (in
        :meth:`close` or :meth:`cleanup_conversation`).

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :returns: A :class:`threading.Lock` to acquire around
            per-instance ops, or ``None`` if the instance was
            never registered (or has been closed). Callers should
            handle ``None`` by surfacing a "not running" error to
            the LLM rather than skipping the lock — the
            instance-not-found path means the operation can't
            proceed at all.
        """
        self._rehydrate_conversation(conversation_id)
        with self._lock:
            instance = self._by_conversation.get(conversation_id, {}).get(
                (terminal_name, session_key)
            )
        if instance is not None and self._cleanup_dead_adopted_instance(
            conversation_id, terminal_name, session_key, instance
        ):
            return None
        with self._lock:
            return self._instance_locks.get((conversation_id, terminal_name, session_key))

    def publish_if_registered(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        instance: TerminalInstance,
        publish: Callable[[], None],
    ) -> bool:
        """Run *publish* only while *instance* still occupies its key.

        The check and the call share the registry lock, so a :meth:`launch`
        that registers a successor or a :meth:`close` that retires *instance*
        cannot interleave between them: a retired pane never advertises over
        its replacement. *publish* must stay brief (a small file write); tmux
        subprocess calls do not belong here.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :param instance: The instance the caller observed at that key.
        :param publish: Zero-argument callable that performs the publication.
        :returns: ``True`` when *publish* ran, ``False`` when the key is now
            held by another instance or by none.
        """
        with self._lock:
            slot = self._by_conversation.get(conversation_id, {})
            if slot.get((terminal_name, session_key)) is not instance:
                return False
            publish()
            return True

    def get(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> TerminalInstance | None:
        """Look up a registered instance.

        Sync because it doesn't touch tmux — just reads the map.
        Returns ``None`` if no instance was ever launched for this
        triple, or if it was already closed.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key from launch.
        :returns: The :class:`TerminalInstance` or ``None``.
        """
        self._rehydrate_conversation(conversation_id)
        with self._lock:
            instance = self._by_conversation.get(conversation_id, {}).get(
                (terminal_name, session_key)
            )
        if instance is not None and self._cleanup_dead_adopted_instance(
            conversation_id, terminal_name, session_key, instance
        ):
            return None
        return instance

    def list_for_conversation(
        self,
        conversation_id: str,
    ) -> list[TerminalListEntry]:
        """Return all terminals owned by *conversation_id*.

        Snapshot semantics — the list reflects state at call time.
        Sync because it just reads the map. The caller (the
        ``sys_terminal_list`` tool) can inspect each
        ``TerminalListEntry.instance.running`` to filter alive vs
        defunct.

        :param conversation_id: Owning conversation id.
        :returns: List of :class:`TerminalListEntry`. Empty list when
            the conversation has no terminals.
        """
        self._rehydrate_conversation(conversation_id)
        with self._lock:
            slot = dict(self._by_conversation.get(conversation_id, {}))
        entries: list[TerminalListEntry] = []
        for (name, key), instance in slot.items():
            if self._cleanup_dead_adopted_instance(conversation_id, name, key, instance):
                continue
            entries.append(
                TerminalListEntry(
                    terminal_name=name,
                    session_key=key,
                    instance=instance,
                )
            )
        return entries

    def socket_paths(self) -> list[Path]:
        """The tmux socket of every registered terminal, of any kind (no tmux I/O)."""
        with self._lock:
            return [
                instance.socket_path
                for slot in self._by_conversation.values()
                for instance in slot.values()
            ]

    def registered_keys(self) -> list[tuple[str, str, str]]:
        """Snapshot of ``(conversation_id, terminal_name, session_key)`` for all terminals."""
        with self._lock:
            return [
                (conversation_id, terminal_name, session_key)
                for conversation_id, slot in self._by_conversation.items()
                for terminal_name, session_key in slot
            ]

    def native_panes(self) -> list[tuple[str, str, Path]]:
        """Return live native-harness CLI panes as ``(conversation_id, name, socket_path)``.

        A "native pane" is a terminal whose name is a native harness short name
        (``claude`` / ``codex`` / ``cursor`` / ...) with session key ``"main"``.
        This is a cheap NAME pre-filter for the native idle reaper
        (:mod:`omnigent.terminals.pane_reaper`); the reaper's wiring additionally
        confirms the resource ROLE is a native harness before reaping, so a user
        terminal that merely shares the name is never reclaimed. Snapshot
        semantics; sync (map read only, no tmux I/O).

        :returns: ``(conversation_id, terminal_name, tmux_socket_path)`` per live
            name-matching native pane.
        """
        from omnigent.terminals.pane_reaper import NATIVE_PANE_TERMINAL_NAMES

        out: list[tuple[str, str, Path]] = []
        with self._lock:
            for conv_id, slot in self._by_conversation.items():
                for (name, key), instance in slot.items():
                    if key == "main" and name in NATIVE_PANE_TERMINAL_NAMES:
                        out.append((conv_id, name, instance.socket_path))
        return out

    def transfer(
        self,
        source_conversation_id: str,
        target_conversation_id: str,
        terminal_name: str,
        session_key: str,
    ) -> bool:
        """Move one terminal registry entry without closing tmux.

        This is used by native Claude ``/clear`` rotation: the Claude
        process and tmux pane keep running, but the Omnigent session that owns
        the terminal resource changes. No tmux I/O occurs in this method.

        :param source_conversation_id: Current owning conversation id,
            e.g. ``"conv_old"``.
        :param target_conversation_id: New owning conversation id,
            e.g. ``"conv_new"``.
        :param terminal_name: Terminal spec name, e.g. ``"claude"``.
        :param session_key: Terminal session key, e.g. ``"main"``.
        :returns: ``True`` when an entry was moved, ``False`` when the
            source entry did not exist.
        :raises RuntimeError: If the target conversation already has an
            entry with the same terminal name and session key.
        """
        self._rehydrate_conversation(source_conversation_id)
        self._rehydrate_conversation(target_conversation_id)
        key = (terminal_name, session_key)
        source_lock_key = (source_conversation_id, terminal_name, session_key)
        target_lock_key = (target_conversation_id, terminal_name, session_key)
        with self._lock:
            source_slot = self._by_conversation.get(source_conversation_id)
            if source_slot is None:
                return False
            instance = source_slot.get(key)
            if instance is None:
                return False
            target_slot = self._by_conversation.get(target_conversation_id)
            if target_slot is not None and key in target_slot:
                raise RuntimeError(
                    f"Terminal {terminal_name!r}:{session_key!r} already exists for "
                    f"conversation {target_conversation_id!r}"
                )
            if self._is_key_blocked_for_write_locked(
                target_conversation_id, terminal_name, session_key
            ):
                logger.warning(
                    "Refusing transfer of %s:%s from conv %s to %s: "
                    "destination unresolved or closing",
                    terminal_name,
                    session_key,
                    source_conversation_id,
                    target_conversation_id,
                )
                return False
            needs_persist = (
                self._state_dir is not None
                and instance.agent_accessible
                and instance.durable_persisted
            )

        # Write destination manifest and updated marker BEFORE moving or unlinking
        # the source manifest so a write failure leaves the source intact.
        source_payload: dict[str, object] | None = None
        if needs_persist:
            target_payload = self._durable_payload(
                target_conversation_id, terminal_name, session_key, instance
            )
            source_payload = self._durable_payload(
                source_conversation_id, terminal_name, session_key, instance
            )
            target_manifest = self._manifest_path(
                target_conversation_id, terminal_name, session_key
            )
            marker_path = instance.private_dir / DURABLE_TERMINAL_MARKER
            with self._manifest_lock:
                with self._lock:
                    source_slot = self._by_conversation.get(source_conversation_id)
                    if source_slot is None or source_slot.get(key) is not instance:
                        return False
                    target_slot = self._by_conversation.get(target_conversation_id)
                    if target_slot is not None and key in target_slot:
                        raise RuntimeError(
                            f"Terminal {terminal_name!r}:{session_key!r} already exists for "
                            f"conversation {target_conversation_id!r}"
                        )
                    if self._is_key_blocked_for_write_locked(
                        target_conversation_id, terminal_name, session_key
                    ):
                        logger.warning(
                            "Refusing transfer of %s:%s from conv %s to %s: "
                            "destination unresolved or closing",
                            terminal_name,
                            session_key,
                            source_conversation_id,
                            target_conversation_id,
                        )
                        return False
                try:
                    self._write_json_atomic(target_manifest, target_payload)
                except OSError:
                    logger.warning(
                        "Failed to write destination durable manifest for transfer of %s:%s "
                        "from conv %s to %s",
                        terminal_name,
                        session_key,
                        source_conversation_id,
                        target_conversation_id,
                        exc_info=True,
                    )
                    return False
                try:
                    self._write_json_atomic(marker_path, target_payload)
                except OSError:
                    with contextlib.suppress(OSError):
                        target_manifest.unlink(missing_ok=True)
                    with contextlib.suppress(OSError):
                        target_manifest.parent.rmdir()
                    logger.warning(
                        "Failed to update durable marker for transfer of %s:%s from conv %s to %s",
                        terminal_name,
                        session_key,
                        source_conversation_id,
                        target_conversation_id,
                        exc_info=True,
                    )
                    return False

        moved = False
        conflict = False
        with self._lock:
            source_slot = self._by_conversation.get(source_conversation_id)
            target_blocked = self._is_key_blocked_for_write_locked(
                target_conversation_id, terminal_name, session_key
            )
            if not target_blocked and source_slot is not None and source_slot.get(key) is instance:
                target_slot = self._by_conversation.setdefault(target_conversation_id, {})
                if key in target_slot:
                    conflict = True
                else:
                    source_slot.pop(key)
                    if not source_slot:
                        self._by_conversation.pop(source_conversation_id, None)
                    target_slot[key] = instance
                    instance.lifecycle_trace.transfer_session(target_conversation_id)
                    instance.refresh_attribution_session(target_conversation_id)

                    lock = self._instance_locks.pop(source_lock_key, None)
                    self._instance_locks[target_lock_key] = lock or threading.Lock()
                    self._key_generations[source_lock_key] = (
                        self._key_generations.get(source_lock_key, 0) + 1
                    )
                    self._key_generations[target_lock_key] = (
                        self._key_generations.get(target_lock_key, 0) + 1
                    )
                    moved = True

        if not moved:
            if needs_persist and source_payload is not None:
                self._remove_durable_manifest(
                    target_conversation_id,
                    terminal_name,
                    session_key,
                    expected_private_dir=instance.private_dir,
                )
                with self._manifest_lock, contextlib.suppress(OSError):
                    self._write_json_atomic(
                        instance.private_dir / DURABLE_TERMINAL_MARKER, source_payload
                    )
            if conflict:
                raise RuntimeError(
                    f"Terminal {terminal_name!r}:{session_key!r} already exists for "
                    f"conversation {target_conversation_id!r}"
                )
            return False

        if needs_persist:
            self._remove_durable_manifest(
                source_conversation_id,
                terminal_name,
                session_key,
                expected_private_dir=instance.private_dir,
            )
        return True

    async def close(
        self,
        conversation_id: str,
        terminal_name: str,
        session_key: str,
        *,
        expected: TerminalInstance | None = None,
    ) -> bool:
        """Close one terminal and remove it from the registry.

        Idempotent: closing a non-existent or already-closed terminal
        returns ``False`` without raising. This matches the
        ``sys_terminal_close`` tool's contract — the LLM may close
        the same terminal twice without seeing an error.

        :param conversation_id: Owning conversation id.
        :param terminal_name: Terminal spec name.
        :param session_key: Session key.
        :param expected: When given, close only if this exact instance
            still occupies the key. A caller that wants to retract the
            instance IT published must pass it: the key can have been
            reassigned to a successor in the meantime, and closing by key
            alone would terminate that successor instead. Compared under
            the registry lock, so no other writer can swap the instance
            between the check and the removal.
        :returns: ``True`` if a live instance was closed, ``False``
            if no live instance was found (already-closed or
            never-launched), or if *expected* no longer occupies the key.
        """
        self._rehydrate_conversation(conversation_id)
        key = (terminal_name, session_key)
        lock_key = (conversation_id, terminal_name, session_key)
        with self._lock:
            slot = self._by_conversation.get(conversation_id)
            if slot is None:
                return False
            if expected is not None and slot.get(key) is not expected:
                return False
            instance = slot.pop(key, None)
            if instance is None:
                return False
            if not slot:
                # Drop the empty per-conversation dict so memory
                # doesn't grow with stale conversation ids.
                self._by_conversation.pop(conversation_id, None)
            # Drop the per-instance lock too so subsequent
            # ``get_instance_lock`` calls return ``None`` for this
            # closed instance (callers surface a "not running"
            # error to the LLM).
            self._instance_locks.pop(lock_key, None)
            self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
            self._closing_keys[lock_key] = self._closing_keys.get(lock_key, 0) + 1
            has_durable_manifest = (
                self._state_dir is not None
                and instance.agent_accessible
                and instance.durable_persisted
            )
            if has_durable_manifest:
                self._closing_durable_keys[lock_key] = (
                    self._closing_durable_keys.get(lock_key, 0) + 1
                )
        close_confirmed = False
        try:
            closed_ok = False
            try:
                await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
                closed_ok = True
            except TimeoutError:
                logger.warning(
                    "Terminal close timed out for %s:%s in conv %s",
                    terminal_name,
                    session_key,
                    conversation_id,
                )
            if closed_ok or probe_tmux_server_live_session(instance.socket_path) == "dead":
                close_confirmed = True
                self._remove_durable_manifest(
                    conversation_id,
                    terminal_name,
                    session_key,
                    expected_private_dir=instance.private_dir,
                )
                if not closed_ok and has_durable_manifest:
                    shutil.rmtree(instance.private_dir, ignore_errors=True)
        finally:
            with self._lock:
                current_slot = self._by_conversation.get(conversation_id)
                has_successor = current_slot is not None and key in current_slot
                if close_confirmed:
                    self._unresolved_keys.discard(lock_key)
                elif has_durable_manifest and not has_successor:
                    # Manifest was retained on disk; force discovery retry and block overwrite.
                    self._unresolved_keys.add(lock_key)
                    self._rehydrated_conversations.discard(conversation_id)
                    self._conversation_generations[conversation_id] = (
                        self._conversation_generations.get(conversation_id, 0) + 1
                    )
                if has_durable_manifest:
                    remaining_durable = self._closing_durable_keys.get(lock_key, 0) - 1
                    if remaining_durable > 0:
                        self._closing_durable_keys[lock_key] = remaining_durable
                    else:
                        self._closing_durable_keys.pop(lock_key, None)
                remaining = self._closing_keys.get(lock_key, 0) - 1
                if remaining > 0:
                    self._closing_keys[lock_key] = remaining
                else:
                    self._closing_keys.pop(lock_key, None)
                self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
        return True

    async def cleanup_conversation(self, conversation_id: str) -> None:
        """Close every terminal owned by *conversation_id*.

        Called from the workflow's ``finally:`` block at workflow
        exit (any of completed / failed / cancelled). Idempotent:
        no-op when the conversation has no terminals.

        Per ``designs/OMNIGENT_TERMINAL_BRIDGE.md`` §4.4, this is **not**
        checkpointed: tmux kills are idempotent external side
        effects, the workflow doesn't read from terminals after
        exit, and step wrappers exist to checkpoint results the
        workflow consumes — not for fire-and-forget cleanup.

        Each ``instance.close()`` is bounded by ``_CLOSE_TIMEOUT_S``
        via ``asyncio.wait_for`` so a wedged tmux session can't stall
        cleanup. Timeouts and exceptions are logged and swallowed; the
        rest of the cleanup proceeds.

        :param conversation_id: The conversation being torn down.
        """
        self._rehydrate_conversation(conversation_id)
        reserved_durable_keys: list[tuple[str, str, str]] = []
        with self._lock:
            self._closing_conversations[conversation_id] = (
                self._closing_conversations.get(conversation_id, 0) + 1
            )
            self._conversation_generations[conversation_id] = (
                self._conversation_generations.get(conversation_id, 0) + 1
            )
            slot = self._by_conversation.pop(conversation_id, None)
            self._rehydrated_conversations.discard(conversation_id)
            # Drop every per-instance lock owned by this conversation.
            # Iterate over `slot` (the just-popped per-conv map) for the
            # canonical (name, key) pairs.
            if slot:
                for (name, sess), inst in slot.items():
                    lock_key = (conversation_id, name, sess)
                    self._instance_locks.pop(lock_key, None)
                    self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
                    if (
                        self._state_dir is not None
                        and inst.agent_accessible
                        and inst.durable_persisted
                    ):
                        self._closing_durable_keys[lock_key] = (
                            self._closing_durable_keys.get(lock_key, 0) + 1
                        )
                        reserved_durable_keys.append(lock_key)
        confirmed_keys: set[tuple[str, str, str]] = set()
        try:
            if slot:
                for (name, key), instance in slot.items():
                    lock_key = (conversation_id, name, key)
                    has_durable_manifest = (
                        self._state_dir is not None
                        and instance.agent_accessible
                        and instance.durable_persisted
                    )
                    closed_ok = False
                    try:
                        await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
                        closed_ok = True
                    except TimeoutError:
                        logger.warning(
                            "cleanup_conversation: close timed out for %s:%s in conv %s",
                            name,
                            key,
                            conversation_id,
                        )
                    except Exception:
                        # We're in a workflow finally block; raising here would
                        # mask the original workflow result. Log and move on.
                        logger.exception(
                            "cleanup_conversation: close failed for %s:%s in conv %s",
                            name,
                            key,
                            conversation_id,
                        )
                    if closed_ok or probe_tmux_server_live_session(instance.socket_path) == "dead":
                        confirmed_keys.add(lock_key)
                        self._remove_durable_manifest(
                            conversation_id,
                            name,
                            key,
                            expected_private_dir=instance.private_dir,
                        )
                        if not closed_ok and has_durable_manifest:
                            shutil.rmtree(instance.private_dir, ignore_errors=True)
            # Retain any unresolved manifests on disk so a subsequent cleanup
            # retry can close their live shells; only remove the dir when empty.
            if self._state_dir is not None:
                with contextlib.suppress(OSError):
                    self._conversation_state_dir(conversation_id).rmdir()
        finally:
            with self._lock:
                current_slot = self._by_conversation.get(conversation_id, {})
                for lock_key in confirmed_keys:
                    self._unresolved_keys.discard(lock_key)
                for lock_key in reserved_durable_keys:
                    if (
                        lock_key not in confirmed_keys
                        and (lock_key[1], lock_key[2]) not in current_slot
                    ):
                        self._unresolved_keys.add(lock_key)
                    remaining_durable = self._closing_durable_keys.get(lock_key, 0) - 1
                    if remaining_durable > 0:
                        self._closing_durable_keys[lock_key] = remaining_durable
                    else:
                        self._closing_durable_keys.pop(lock_key, None)
                    self._key_generations[lock_key] = self._key_generations.get(lock_key, 0) + 1
                remaining = self._closing_conversations.get(conversation_id, 0) - 1
                if remaining > 0:
                    self._closing_conversations[conversation_id] = remaining
                else:
                    self._closing_conversations.pop(conversation_id, None)

    async def shutdown(self, *, preserve_durable: bool = False) -> None:
        """Tear down registered terminals across all conversations.

        Called from the server/runner lifespan shutdown handler.
        When *preserve_durable* is ``True`` and ``state_dir`` is configured,
        ``agent_accessible`` terminals are detached cleanly instead of killed
        so a successor runner can re-adopt their live tmux servers.
        """
        with self._lock:
            self._shutdown_in_progress += 1
            self._shutdown_generation += 1
            slots = list(self._by_conversation.items())
            self._by_conversation.clear()
            # AP-shutdown clears all instance locks too — every
            # conversation's terminals are being torn down.
            self._instance_locks.clear()
            self._rehydrated_conversations.clear()
            self._unresolved_keys.clear()
            self._unresolved_conversations.clear()
        try:
            for conversation_id, slot in slots:
                for (name, key), instance in slot.items():
                    keep_alive = (
                        preserve_durable
                        and self._state_dir is not None
                        and instance.agent_accessible
                        and instance.durable_persisted
                    )
                    if keep_alive:
                        try:
                            await asyncio.wait_for(instance.detach(), timeout=_CLOSE_TIMEOUT_S)
                        except TimeoutError:
                            logger.warning(
                                "shutdown: detach timed out for %s:%s in conv %s",
                                name,
                                key,
                                conversation_id,
                            )
                        except Exception:
                            logger.exception(
                                "shutdown: detach failed for %s:%s in conv %s",
                                name,
                                key,
                                conversation_id,
                            )
                        continue
                    closed_ok = False
                    try:
                        await asyncio.wait_for(instance.close(), timeout=_CLOSE_TIMEOUT_S)
                        closed_ok = True
                    except TimeoutError:
                        logger.warning(
                            "shutdown: close timed out for %s:%s in conv %s",
                            name,
                            key,
                            conversation_id,
                        )
                    except Exception:
                        logger.exception(
                            "shutdown: close failed for %s:%s in conv %s",
                            name,
                            key,
                            conversation_id,
                        )
                    if closed_ok or probe_tmux_server_live_session(instance.socket_path) == "dead":
                        self._remove_durable_manifest(
                            conversation_id,
                            name,
                            key,
                            expected_private_dir=instance.private_dir,
                        )
        finally:
            with self._lock:
                self._shutdown_in_progress -= 1

    def active_conversation_ids(self) -> list[str]:
        """Return ids of conversations with at least one registered terminal.

        Used by tests. Snapshot semantics — the list reflects state
        at call time.

        :returns: List of conversation ids currently in the registry.
        """
        with self._lock:
            return list(self._by_conversation.keys())
