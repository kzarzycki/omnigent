"""
Server-side proxies for the host git-worktree tunnel frames.

Like ``_workspace_validation._ask_host_stat``: enqueue a
``host.create_worktree`` / ``host.remove_worktree`` frame, register a
future on the host connection, and await the result with a timeout. The
host (not the server) runs git. See designs/SESSION_GIT_WORKTREE.md.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import secrets
from dataclasses import dataclass
from pathlib import PurePosixPath, PureWindowsPath

from cachetools import LRUCache

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.host.frames import (
    CAP_WORKTREE_CREATE_BUDGET,
    HostCreateWorktreeFrame,
    HostListWorktreesFrame,
    HostRemoveWorktreeFrame,
    encode_host_frame,
)
from omnigent.host.git_worktree import WORKTREE_CREATE_BUDGET_S
from omnigent.runtime.usage_metrics import repo_from_workspace
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.stores.conversation_store import ConversationStore

_logger = logging.getLogger(__name__)

# Above the host's own git timeout (120 s) so the host's specific error
# surfaces instead of a generic server-side timeout.
_WORKTREE_TIMEOUT_S: float = 150.0

# A successful create ends within the host's budget plus at most one trailing
# metadata command; outwait that rather than strand a late success.
_WORKTREE_CREATE_TIMEOUT_S: float = WORKTREE_CREATE_BUDGET_S + _WORKTREE_TIMEOUT_S


WORKTREE_ROOT_LABEL_KEY = "omnigent.git.worktree_root_sha256"


#: The ``owner/name`` of the ``origin`` the session's host reported for its workspace.
WORKSPACE_REPO_LABEL_KEY = "omnigent.git.repo"

# The ``owner/name`` last learned from an ``origin``, so a session whose own lookup hasn't
# answered yet is attributed from its first span. Lost on restart, refilled by the next lookup.
_MAX_LEARNED_REPOS = 1024
_workspace_repos: WorkspaceScopedCache[tuple[str, str], str] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=_MAX_LEARNED_REPOS), reset_on_error=True
)
# ``""`` marks a project seen with two repositories.
_project_repos: WorkspaceScopedCache[str, str] = WorkspaceScopedCache(
    lambda: LRUCache(maxsize=_MAX_LEARNED_REPOS), reset_on_error=True
)


def learn_repo(
    *, host_id: str | None, workspace: str | None, project_id: str | None, repo: str
) -> None:
    """
    Remember the repo an ``origin`` named for a host workspace and its project.

    :param repo: ``"owner/name"``; ``""`` when the workspace has no hosted ``origin``, which
        forgets the workspace's earlier answer.
    """
    if workspace:
        if repo:
            _workspace_repos[(host_id or "", workspace)] = repo
        else:
            _workspace_repos.pop((host_id or "", workspace), None)
    if project_id and repo:
        # ponytail: a project with two repos names neither until restart, rather than a wrong one.
        known = _project_repos.get(project_id)
        _project_repos[project_id] = repo if known in (None, repo) else ""


def learned_workspace_repo(host_id: str | None, workspace: str | None) -> str:
    """The repo learned for a host's workspace, or ``""``."""
    return _workspace_repos.get((host_id or "", workspace), "") if workspace else ""


def learned_project_repo(project_id: str) -> str:
    """The one repo learned for a project's sessions, or ``""`` when none or several."""
    return _project_repos.get(project_id, "")


# Held so the loop doesn't collect a lookup before it ends.
# custom-lint: disable-next=workspace-scoped-cache -- set of Task objects
_repo_records: set[asyncio.Task[None]] = set()


def spawn_workspace_repo_record(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    conversation_store: ConversationStore,
    session_id: str,
    workspace: str,
) -> None:
    """
    Record the workspace's repo on the session, in the background and best-effort.

    The server can't read a checkout on a remote host, so it asks the host, which
    telemetry attribution (``omnigent.repo``) then reads off the row.
    """
    task = asyncio.create_task(
        _record_workspace_repo(host_registry, host_conn, conversation_store, session_id, workspace)
    )
    _repo_records.add(task)
    task.add_done_callback(_repo_records.discard)


async def _record_workspace_repo(
    host_registry: HostRegistry,
    host_conn: HostConnection,
    conversation_store: ConversationStore,
    session_id: str,
    workspace: str,
) -> None:
    """Ask the host for *workspace*'s ``origin`` and store its ``owner/name`` when changed."""
    try:
        listed = await list_worktrees_with_metadata_on_host(
            host_registry=host_registry, host_conn=host_conn, repo_path=workspace
        )
        repo = repo_from_workspace(listed.origin_url)
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is not None:
            learn_repo(
                host_id=getattr(conv, "host_id", None),
                workspace=workspace,
                project_id=getattr(conv, "project_id", None),
                repo=repo,
            )
        # An empty answer clears an earlier repo: the session may have moved workspace.
        if conv is None or (conv.labels or {}).get(WORKSPACE_REPO_LABEL_KEY, "") == repo:
            return
        await asyncio.to_thread(
            conversation_store.set_labels, session_id, {WORKSPACE_REPO_LABEL_KEY: repo}
        )
    except Exception:
        _logger.debug("No workspace repo for session %s", session_id, exc_info=True)


def worktree_root_fingerprint(path: str) -> str:
    """Identify a canonical host root within the 256-character label limit.

    :param path: Canonical absolute worktree root returned by the host.
    :returns: Stable digest, normalizing Windows casing and separators.
    """
    if PureWindowsPath(path).is_absolute():
        path = path.replace("\\", "/").lower()
    return hashlib.sha256(path.rstrip("/").encode()).hexdigest()


def recorded_worktree_root(workspace: str, fingerprint: str | None) -> str | None:
    """Recover the recorded root from canonical workspace ancestors.

    :param workspace: Stored canonical session directory on the host.
    :param fingerprint: Recorded root digest, absent for legacy root sessions.
    :returns: Matching root, or None when the directory belongs to another worktree.
    """
    if fingerprint is None:
        return workspace
    path = (
        PureWindowsPath(workspace)
        if PureWindowsPath(workspace).is_absolute()
        else PurePosixPath(workspace)
    )
    return next(
        (
            str(parent)
            for parent in (path, *path.parents)
            if worktree_root_fingerprint(str(parent)) == fingerprint
        ),
        None,
    )


class WorktreeProxyError(Exception):
    """
    Raised when the host reports a worktree operation failure.

    These are typically user-correctable input problems (branch
    already exists, not a git repo, bad base ref), so the route layer
    maps this to ``INVALID_INPUT`` (400).

    :param message: Human-readable error suitable for the API
        response body, e.g.
        ``"worktree creation failed: branch already exists"``.
    """

    def __init__(self, message: str) -> None:
        """
        Initialize with the user-facing error message.

        :param message: Error string surfaced to the API caller.
        """
        super().__init__(message)
        self.message = message


class WorktreeHostUnavailableError(WorktreeProxyError):
    """
    Raised when the host can't be reached for a worktree operation.

    Connection loss or no reply within the timeout — an infrastructure
    condition, not user input. The route layer maps this to
    ``CONFLICT`` (409). Subclasses :class:`WorktreeProxyError` so
    best-effort callers that catch the base type still catch it.
    """


@dataclass
class CreatedWorktree:
    """
    Result of a successful host worktree creation.

    :param worktree_path: Absolute path of the created worktree
        directory on the host, e.g.
        ``"/Users/alice/myrepo-worktrees/feature-login"``. Used for rollback.
    :param branch: The branch checked out in the worktree, e.g.
        ``"feature/login"``.
    :param workspace: Selected directory relocated into the new worktree.
        ``None`` for results from older hosts.
    """

    worktree_path: str
    branch: str
    workspace: str | None = None


async def _await_host_worktree_result(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    pending: dict[str, asyncio.Future[dict[str, object]]],
    request_id: str,
    frame: str,
    op: str,
    timeout: float,
    older_host_hint: bool = True,
) -> dict[str, object]:
    """
    Send a worktree frame and await its matching result over the tunnel.

    Shared plumbing for the create/remove proxies: register a future on
    ``pending`` keyed by ``request_id``, enqueue ``frame``, await the
    reply, and clean up on every path.

    :param host_registry: Registry used to enqueue the outbound frame.
    :param host_conn: Live host connection.
    :param pending: The connection's pending-future map for this op
        (``pending_create_worktrees`` or ``pending_remove_worktrees``).
    :param request_id: Correlation id already embedded in ``frame``.
    :param frame: Encoded host frame to send.
    :param op: Short label for error messages, e.g.
        ``"worktree creation"``.
    :param timeout: Seconds to wait for the host's reply.
    :param older_host_hint: Suggest an outdated host on timeout. ``False``
        when the host already advertised support for this request.
    :returns: The host's result dict (``status`` plus op-specific
        fields).
    :raises WorktreeHostUnavailableError: On connection loss or no
        reply within ``timeout``.
    """
    future: asyncio.Future[dict[str, object]] = asyncio.get_running_loop().create_future()
    pending[request_id] = future
    try:
        try:
            host_registry.send_text(host_conn, frame)
            # The registry fails the future when the tunnel drops, so a dead
            # host surfaces at once instead of waiting out the bound.
            return await asyncio.wait_for(future, timeout=timeout)
        except ConnectionError as exc:
            raise WorktreeHostUnavailableError(
                f"host '{host_conn.host_id}' connection lost during {op}"
            ) from exc
        except TimeoutError as exc:
            hint = (
                " (it may be running an older version that does not support worktrees)"
                if older_host_hint
                else ""
            )
            raise WorktreeHostUnavailableError(
                f"host '{host_conn.host_id}' did not respond to {op} within {timeout:.0f}s{hint}"
            ) from exc
    finally:
        pending.pop(request_id, None)


async def create_worktree_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    repo_path: str,
    branch_name: str,
    base_branch: str | None,
    existing_branch: bool = False,
) -> CreatedWorktree:
    """
    Send a ``host.create_worktree`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to create the worktree on.
    :param repo_path: Absolute path inside the source repo on the
        host — the canonical picked directory, e.g.
        ``"/Users/alice/myrepo"``.
    :param branch_name: New branch to create, e.g. ``"feature/login"``.
    :param base_branch: Optional base ref, e.g. ``"main"``. ``None``
        branches from the repo's current ``HEAD``.
    :param existing_branch: When ``True``, the host checks out the
        pre-existing ``branch_name`` into a fresh worktree (the
        deleted-worktree recreate path) instead of creating a branch.
    :returns: The created worktree's path and branch.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_CREATE_TIMEOUT_S`
        (:data:`_WORKTREE_TIMEOUT_S` for a host that does not advertise
        ``CAP_WORKTREE_CREATE_BUDGET``).
    :raises WorktreeProxyError: If the host reports a worktree failure.
    """
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostCreateWorktreeFrame(
            request_id=request_id,
            repo_path=repo_path,
            branch_name=branch_name,
            base_branch=base_branch,
            existing_branch=existing_branch,
            timeout_s=WORKTREE_CREATE_BUDGET_S,
        )
    )
    # Older hosts ignore timeout_s, and some never answer a create at all.
    budgeted_host = CAP_WORKTREE_CREATE_BUDGET in host_conn.hello.capabilities
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_create_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree creation",
        timeout=_WORKTREE_CREATE_TIMEOUT_S if budgeted_host else _WORKTREE_TIMEOUT_S,
        older_host_hint=not budgeted_host,
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"worktree creation failed: {result.get('error') or 'host reported no detail'}"
        )
    worktree_path = result.get("worktree_path")
    branch = result.get("branch")
    if not isinstance(worktree_path, str) or not isinstance(branch, str):
        raise WorktreeProxyError("host returned an incomplete worktree result")
    workspace = result.get("workspace")
    return CreatedWorktree(
        worktree_path=worktree_path,
        branch=branch,
        workspace=workspace if isinstance(workspace, str) else None,
    )


async def remove_worktree_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    worktree_path: str,
    branch: str | None,
    delete_branch: bool,
) -> None:
    """
    Send a ``host.remove_worktree`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection that owns the worktree.
    :param worktree_path: Absolute path of the worktree to remove on
        the host, e.g. ``"/Users/alice/myrepo-worktrees/feature-login"``.
    :param branch: Branch to delete when ``delete_branch`` is
        ``True``, e.g. ``"feature/login"``. ``None`` skips branch
        deletion.
    :param delete_branch: When ``True``, delete ``branch`` after
        removing the worktree directory.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a removal failure.
    """
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostRemoveWorktreeFrame(
            request_id=request_id,
            worktree_path=worktree_path,
            branch=branch,
            delete_branch=delete_branch,
        )
    )
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_remove_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree removal",
        timeout=_WORKTREE_TIMEOUT_S,
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"worktree removal failed: {result.get('error') or 'host reported no detail'}"
        )


@dataclass
class WorktreeListResult:
    """Result of a host worktree listing, including optional redacted origin URL."""

    worktrees: list[dict[str, object]]
    origin_url: str | None = None


async def list_worktrees_with_metadata_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    repo_path: str,
    for_cleanup: bool = False,
) -> WorktreeListResult:
    """
    Send a ``host.list_worktrees`` frame and return worktrees plus optional ``origin_url``.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to list worktrees on.
    :param repo_path: Absolute path inside the source repo on the host.
    :param for_cleanup: Recover a canonical workspace without following replacement symlinks.
    :returns: :class:`WorktreeListResult` with worktrees (main first) and optional
        redacted ``origin_url``.
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a listing failure.
    """
    request_id = secrets.token_hex(8)
    frame = encode_host_frame(
        HostListWorktreesFrame(
            request_id=request_id,
            repo_path=repo_path,
            for_cleanup=for_cleanup,
        )
    )
    result = await _await_host_worktree_result(
        host_registry=host_registry,
        host_conn=host_conn,
        pending=host_conn.pending_list_worktrees,
        request_id=request_id,
        frame=frame,
        op="worktree listing",
        timeout=_WORKTREE_TIMEOUT_S,
    )
    if result.get("status") != "ok":
        raise WorktreeProxyError(
            f"worktree listing failed: {result.get('error') or 'host reported no detail'}"
        )
    worktrees = result.get("worktrees")
    if not isinstance(worktrees, list):
        raise WorktreeProxyError("host returned an incomplete worktree list")
    raw_origin = result.get("origin_url")
    origin_url = raw_origin if isinstance(raw_origin, str) and raw_origin else None
    return WorktreeListResult(worktrees=worktrees, origin_url=origin_url)


async def list_worktrees_on_host(
    *,
    host_registry: HostRegistry,
    host_conn: HostConnection,
    repo_path: str,
    for_cleanup: bool = False,
) -> list[dict[str, object]]:
    """
    Send a ``host.list_worktrees`` frame and await the result.

    :param host_registry: Server-side registry; used to enqueue the
        outbound frame on the host's send queue.
    :param host_conn: Live host connection to list worktrees on.
    :param repo_path: Absolute path inside the source repo on the
        host — the canonical picked directory, e.g.
        ``"/Users/alice/myrepo"``.
    :param for_cleanup: Recover a canonical workspace without following replacement symlinks.
    :returns: One dict per worktree with keys ``path``, ``branch``,
        ``is_main``, ``detached``, and optional ``updated_at``
        (main first).
    :raises WorktreeHostUnavailableError: If the host connection drops
        or doesn't respond within :data:`_WORKTREE_TIMEOUT_S`.
    :raises WorktreeProxyError: If the host reports a listing failure.
    """
    listed = await list_worktrees_with_metadata_on_host(
        host_registry=host_registry,
        host_conn=host_conn,
        repo_path=repo_path,
        for_cleanup=for_cleanup,
    )
    return listed.worktrees
