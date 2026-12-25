"""What a runner keeps per session when several top-level sessions use it.

Most runner state is already keyed by session. The rest belongs to the one workspace a
runner is started in; a shared runner is started in no session's, so these stand-ins send
each call to the state of the session it is for.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runtime.filesystem_registry import FilesystemRegistry


class SessionDirectories:
    """Where each session of a shared runner works: its own workspace, else its parent's.

    What a session's row says is read once and kept for as long as the session is here,
    so an agent change or a failed read can't move a session that already has a directory.

    :param read_row: A session's stored workspace and its parent, or ``None`` if unreadable.
    """

    def __init__(
        self, read_row: Callable[[str], Awaitable[tuple[str | None, str | None] | None]]
    ) -> None:
        self._read_row = read_row
        self._rows: dict[str, tuple[Path | None, str | None]] = {}

    async def resolve(self, session_id: str) -> Path:
        """The session's directory.

        :raises OmnigentError: If it can't be told. The runner's own directory is no
            answer: it is nobody's, and sessions would meet in it.
        """
        read: set[str] = set()
        while True:
            directory, unread = self._walk(session_id)
            if directory is not None:
                return directory
            if unread is None or unread in read:
                raise self._unknown()
            read.add(unread)
            row = await self._read_row(unread)
            if row is not None:
                self.stored(unread, *row)

    def known(self, session_id: str) -> Path:
        """:meth:`resolve` for a caller that can't wait; its request resolved it already."""
        directory, _ = self._walk(session_id)
        if directory is None:
            raise self._unknown()
        return directory

    def stored(self, session_id: str, workspace: str | None, parent: str | None) -> None:
        """Take what the server says of a session."""
        path = workspace.strip() if workspace else ""
        if path or parent:
            self._rows[session_id] = (
                Path(path).expanduser().resolve() if path else None,
                parent,
            )

    def forget(self, session_id: str) -> None:
        """Drop a session that left. Sub-agents still here keep its directory."""
        row = self._rows.pop(session_id, None)
        if row is not None:
            for child, (directory, parent) in self._rows.items():
                if directory is None and parent == session_id:
                    self._rows[child] = row

    def _walk(self, session_id: str) -> tuple[Path | None, str | None]:
        """The directory, or the first session on the way up whose row is still unread."""
        seen: set[str] = set()
        current: str | None = session_id
        while current is not None and current not in seen:
            if current not in self._rows:
                return None, current
            seen.add(current)
            directory, current = self._rows[current]
            if directory is not None:
                return directory, None
        return None, None

    @staticmethod
    def _unknown() -> OmnigentError:
        return OmnigentError(
            "The session's workspace could not be found.", code=ErrorCode.WORKSPACE_MISSING
        )


class SessionDirectoryMiddleware:
    """Resolves the directory of the session a request is for, for the code that can't wait."""

    def __init__(self, app: ASGIApp, resolve: Callable[[str], Awaitable[Path]]) -> None:
        self.app = app
        self._resolve = resolve

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        parts = scope.get("path", "").split("/")
        if len(parts) > 4 and parts[1:3] == ["v1", "sessions"]:
            # What needs the directory reports it missing; a stop or a delete does not.
            with contextlib.suppress(OmnigentError):
                await self._resolve(parts[3])
        await self.app(scope, receive, send)


# The shared runner's :meth:`SessionDirectories.resolve`; ``None`` in any other runner.
_resolve_directory: Callable[[str], Awaitable[Path]] | None = None


def set_directory_resolver(resolve: Callable[[str], Awaitable[Path]] | None) -> None:
    """Set by the runner app, for launchers that only know their session."""
    global _resolve_directory
    _resolve_directory = resolve


async def inherited_workspace(session_id: str) -> str | None:
    """The directory of a session that has none stored, in a shared runner.

    :returns: ``None`` in a runner that isn't shared, whose own workspace is the answer.
    """
    return None if _resolve_directory is None else str(await _resolve_directory(session_id))


class SharedMcpManager:
    """One MCP pool per workspace, since a stdio server runs in its session's directory."""

    def __init__(self, new_manager: Callable[[Path | None], RunnerMcpManager]) -> None:
        self._new_manager = new_manager
        self._managers: dict[Path | None, RunnerMcpManager] = {}
        self._session_workspaces: dict[str, Path | None] = {}
        # Set by the runner app, which knows each session's workspace.
        self.workspace_of: Callable[[str], Path | None] = lambda _session_id: None

    def for_session(self, session_id: str) -> RunnerMcpManager:
        """The pool of *session_id*'s workspace, held until :meth:`forget_session`."""
        if session_id not in self._session_workspaces:
            self._session_workspaces[session_id] = self.workspace_of(session_id)
        workspace = self._session_workspaces[session_id]
        if workspace not in self._managers:
            self._managers[workspace] = self._new_manager(workspace)
        return self._managers[workspace]

    async def forget_session(self, session_id: str) -> None:
        """Let go of a session's pool, and end its servers when no other session uses it."""
        if session_id not in self._session_workspaces:
            return
        workspace = self._session_workspaces.pop(session_id)
        if workspace not in self._session_workspaces.values():
            await self._managers.pop(workspace).shutdown()

    async def shutdown(self) -> None:
        managers = list(self._managers.values())
        self._managers.clear()
        self._session_workspaces.clear()
        await asyncio.gather(*(manager.shutdown() for manager in managers))


def session_mcp_manager(
    manager: RunnerMcpManager | SharedMcpManager, session_id: str
) -> RunnerMcpManager:
    """The MCP pool that serves *session_id*: its workspace's, in a shared runner."""
    return manager.for_session(session_id) if isinstance(manager, SharedMcpManager) else manager


class SessionFilesystemRegistries:
    """The runner-wide file registry's write methods, each sent to the session's registry."""

    def __init__(self, registry_of: Callable[[str], FilesystemRegistry]) -> None:
        self._registry_of = registry_of

    def forget_original(self, path: str, *, session_id: str) -> None:
        self._registry_of(session_id).forget_original(path, session_id=session_id)

    def seed_snapshot(self, path: str, original: str | None, *, session_id: str) -> None:
        self._registry_of(session_id).seed_snapshot(path, original, session_id=session_id)

    def record_change(self, path: str, operation: str, session_id: str) -> None:
        self._registry_of(session_id).record_change(path, operation, session_id)

    async def record_tracked_change(
        self, path: str, operation: str, session_id: str, *args: Any
    ) -> None:
        await self._registry_of(session_id).record_tracked_change(
            path, operation, session_id, *args
        )

    def unregister_conversation(self, conversation_id: str) -> None:
        """Nothing is left here: the session's own registry goes with the session."""
