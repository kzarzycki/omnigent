"""What a runner keeps per session when several top-level sessions use it.

Most runner state is already keyed by session. The rest belongs to the one workspace a
runner is started in; a shared runner is started in no session's, so these stand-ins send
each call to the state of the session it is for.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.runner.mcp_manager import RunnerMcpManager
    from omnigent.runtime.filesystem_registry import FilesystemRegistry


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
