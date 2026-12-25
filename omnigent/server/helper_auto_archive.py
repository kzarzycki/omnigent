"""Archive finished helper sessions some time after the session that launched them ended.

A helper is a session another one launched (``omnigent.created_by_session_id``). A
periodic sweep archives it once its parent has been archived or closed for
:data:`STANDALONE_AFTER_S`. The archive is the reversible one: the worktree stays, and
a helper someone unarchives is never archived automatically again.

Every check fails closed. A helper stays when it kept working on its own past that
window, isn't idle, waits on an answer, is marked to keep, or when its workspace has
uncommitted or unpushed work or can't be read.
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Any

from omnigent.db.db_models import normalize_uuid
from omnigent.entities import Conversation
from omnigent.runtime import pending_elicitations
from omnigent.server.machine_access import CLOUD_SESSION_HARNESS
from omnigent.server.session_ended import resolve_ended_harness
from omnigent.server.session_orchestration import find_running_child_sessions
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    AUTO_ARCHIVED_AT_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    FAMILY_PIN_LABEL_PREFIX,
    PINNED_LABEL_KEY,
)
from omnigent.tools.builtins.session_keep import KEEP_LABEL_KEY
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

# A helper still active this long after its parent ended is a session of its own.
STANDALONE_AFTER_S = 30 * 60
SWEEP_INTERVAL_S = 10 * 60.0
_PAGE_SIZE = 200


def _fresh_row(store: ConversationStore, session_id: str) -> Conversation | None:
    """Read the session past this replica's cache, where the store has one."""
    read: Any = store.get_conversation
    try:
        return read(session_id, use_cache=False)
    except TypeError:
        return read(session_id)


def _last_item_at(store: ConversationStore, session_id: str) -> int | None:
    """When the session's newest item was added; ``updated_at`` also moves on a rename."""
    page = store.list_items(session_id, limit=1, order="desc")
    return page.data[0].created_at if page.data else None


def _ended_at(store: ConversationStore, parent: Conversation) -> int | None:
    """When ``parent`` was archived or closed; ``None`` while it hasn't, or if unknown."""
    if parent.archived:
        try:
            return int(parent.labels[ARCHIVED_AT_LABEL_KEY])
        except (KeyError, ValueError):
            pass
    elif not is_session_closed(parent.labels, parent.title):
        return None
    # No recorded time: its last item came before the end, so this only keeps more helpers.
    return _last_item_at(store, parent.id)


def _is_pinned(labels: dict[str, str]) -> bool:
    prefixes = (f"{PINNED_LABEL_KEY}.", FAMILY_PIN_LABEL_PREFIX)
    return any(
        value and (key == PINNED_LABEL_KEY or key.startswith(prefixes))
        for key, value in labels.items()
    )


def keep_reason(store: ConversationStore, helper: Conversation, *, now: float) -> str | None:
    """
    Say why ``helper`` must stay, from what the server knows; ``None`` when it may go.

    :param store: Store holding the helper and its parent.
    :param helper: The helper's fresh row.
    :param now: Current epoch seconds.
    """
    from omnigent.server.routes._sessions.common import _session_status_cache
    from omnigent.server.turn_wedged import _count_pending_and_oldest

    labels = helper.labels
    creator = labels.get(CREATED_BY_SESSION_LABEL_KEY)
    if helper.archived or not creator:
        return "not an unarchived helper"
    if AUTO_ARCHIVED_AT_LABEL_KEY in labels:
        return "someone unarchived it"
    if KEEP_LABEL_KEY in labels:
        return "marked to keep"
    if _is_pinned(labels):
        return "pinned"
    if (
        helper.open_questions
        or helper.pending_elicitation_count
        or pending_elicitations.count_for(helper.id)
    ):
        return "waiting on an answer"
    # A status nobody reported is unknown, not idle.
    if _session_status_cache.get(helper.id, helper.live_status) != "idle":
        return "not idle"
    if helper.background_work_running or helper.blocked_on:
        return "still working"

    parent = _fresh_row(store, normalize_uuid(creator) or creator)
    ended_at = _ended_at(store, parent) if parent is not None else None
    if ended_at is None:
        return "its parent hasn't ended, or when is unknown"
    if now < ended_at + STANDALONE_AFTER_S:
        return "its parent ended recently"
    last_item_at = _last_item_at(store, helper.id)
    if last_item_at is None:
        return "it never ran"
    if max(last_item_at, helper.created_at) > ended_at + STANDALONE_AFTER_S:
        return "it went on without its parent"
    if _count_pending_and_oldest(helper.id, store)[0]:
        return "it has messages waiting"
    if find_running_child_sessions(helper.id, store):
        return "its own helpers are running"
    return None


async def workspace_keep_reason(app_state: Any, helper: Conversation) -> str | None:
    """
    Say why the helper's workspace must stay in view; ``None`` only when it is known saved.

    :param app_state: The server app's state, for its host connections.
    :param helper: The helper's row.
    """
    from omnigent.server.routes._host_filesystem import (
        HostFsError,
        HostFsUnavailableError,
        read_workspace_from_host,
    )

    harness = await asyncio.to_thread(resolve_ended_harness, helper)
    if harness is None or harness == CLOUD_SESSION_HARNESS:
        # A cloud session's files are in its own VM; the host workspace isn't where it worked.
        return "its workspace can't be read from here"
    registry = getattr(app_state, "host_registry", None)
    if registry is None or not helper.host_id or not helper.workspace:
        return "it has no host workspace"
    host = registry.get(helper.host_id)
    if host is None:
        return "its host is offline"
    try:
        state = await read_workspace_from_host(
            host_registry=registry,
            host_conn=host,
            op="saved_state",
            workspace=helper.workspace,
            session_id=helper.id,
            params={},
        )
    except (HostFsError, HostFsUnavailableError) as exc:
        return f"its workspace couldn't be checked ({exc})"
    if state.get("dirty") is not False:
        return "uncommitted changes"
    if state.get("unpushed") is not False:
        return "unpushed commits"
    return None


def _candidate_ids(store: ConversationStore) -> list[str]:
    """Unarchived helpers, read to the end before any of them is archived."""
    found: list[str] = []
    after: str | None = None
    while True:
        page = store.list_conversations(
            limit=_PAGE_SIZE, after=after, kind=None, sort_by="id", include_detail_blobs=False
        )
        found += [conv.id for conv in page.data if CREATED_BY_SESSION_LABEL_KEY in conv.labels]
        if not page.has_more or not page.data:
            return found
        after = page.last_id


async def _archive_if_finished(
    app_state: Any, store: ConversationStore, session_id: str, *, now: float
) -> bool:
    from omnigent.server.routes._sessions.helpers import _prune_session_read_state
    from omnigent.server.routes._sessions.orchestration import _spawn_archive_stop

    def check() -> tuple[Conversation | None, str | None]:
        row = _fresh_row(store, session_id)
        return row, keep_reason(store, row, now=now) if row is not None else "deleted"

    helper, reason = await asyncio.to_thread(check)
    if helper is not None and reason is None:
        reason = await workspace_keep_reason(app_state, helper)
        if reason is None:
            # The workspace check can take seconds; work may have started meanwhile.
            helper, reason = await asyncio.to_thread(check)
    if helper is None or reason is not None:
        _logger.debug("Helper %s stays: %s", session_id, reason, extra={"session_id": session_id})
        return False
    await asyncio.to_thread(
        store.update_conversation_with_changes,
        session_id,
        archived=True,
        label_updates={AUTO_ARCHIVED_AT_LABEL_KEY: str(int(now))},
    )
    _prune_session_read_state(session_id)
    _spawn_archive_stop(
        session_id,
        store,
        getattr(app_state, "runner_router", None),
        getattr(app_state, "host_registry", None),
        delete_worktree=False,
        host_store=getattr(app_state, "host_store", None),
        sandbox_config=getattr(app_state, "sandbox_config", None),
        host_session_recoverer=getattr(app_state, "host_session_recoverer", None),
    )
    _logger.info("Archived finished helper %s", session_id, extra={"session_id": session_id})
    return True


async def sweep_once(
    app_state: Any, store: ConversationStore, *, now: float | None = None
) -> list[str]:
    """
    Archive every helper that may go, and return their ids.

    :param app_state: The server app's state.
    :param store: The conversation store.
    :param now: Current epoch seconds; defaults to the clock.
    """
    moment = time.time() if now is None else now
    archived: list[str] = []
    for session_id in await asyncio.to_thread(_candidate_ids, store):
        try:
            if await _archive_if_finished(app_state, store, session_id, now=moment):
                archived.append(session_id)
        except Exception:
            _logger.warning(
                "Could not check helper %s for archiving; it stays",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )
    return archived


async def run_loop(app_state: Any, store: ConversationStore) -> None:
    """Sweep every :data:`SWEEP_INTERVAL_S` until cancelled."""
    # ponytail: the loop has no workspace context, so it sweeps the default one; a
    # multi-tenant server would need to run it per workspace.
    while True:
        await asyncio.sleep(SWEEP_INTERVAL_S)
        try:
            await sweep_once(app_state, store)
        except Exception:
            _logger.warning("Helper auto-archive sweep failed", exc_info=True)
