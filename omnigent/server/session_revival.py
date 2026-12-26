"""Relaunch a host-bound session whose runner died while the server holds work for it.

Two callers: a sub-agent's result or loss notice for a parent with no reachable
runner, and a top-level session whose runner died mid-turn. Both take the
``retry_session`` ladder (relaunch on the session's host, then session init),
single-flight per session. The relaunched runner's init recovers the rest: it
re-queues undelivered sub-agent results and wakes the parent.

Whether the session continues an interrupted turn is decided once, from current
state, as its runner session init is posted (:func:`take_resume`): it does when
its runner was recorded dying mid-turn (:func:`note_interrupted`, before the
failure is published) and no person has cancelled that turn or sent a message
since (:func:`supersede`). Every init path (this relaunch, the runner
connect hook, a person's retry) asks the same question, so their order doesn't
matter.

Bounds, so a session that can't come back never loops: one attempt per dead
runner, at most :data:`MAX_REVIVES_PER_HOUR` per session, and never for an
archived, deleted or unhosted session. A deliberate stop or an archive vetoes
the launch itself (:func:`check_launch`), however late it lands.

The server configures this module in its lifespan; until then :func:`revive`
refuses.
"""

from __future__ import annotations

import asyncio
import contextlib
import contextvars
import logging
import os
import time
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.entities import Conversation
from omnigent.server.session_orchestration import find_running_child_sessions
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import (
    FAMILY_PIN_LABEL_PREFIX,
    INTENTIONALLY_STOPPED_LABEL_KEY,
    PINNED_LABEL_KEY,
)
from omnigent.stores.permission_store import PermissionStore
from omnigent.tools.builtins.session_keep import KEEP_LABEL_KEY
from omnigent.util.session_lifecycle import is_session_closed

_logger = logging.getLogger(__name__)

MAX_REVIVES_PER_HOUR = 3
# Names the session's runner that exited because it was idle: nothing crashed.
IDLE_EXIT_LABEL_KEY = "omnigent.runner_idle_exit"
DEFAULT_COORDINATOR_REVIVE_DELAY_S = 2.0
_HOST_COORDINATOR_PAGE_SIZE = 100
_TRUTHY_LABEL_VALUES = frozenset({"true", "1", "yes"})
_KEEP_ALIVE_LABEL_KEYS = (KEEP_LABEL_KEY, "omni.keep_alive", "omnigent.keep_alive")


@dataclass(eq=False)
class _Resume:
    """One interrupted turn being resumed by an init in flight."""

    runner_id: str


_app: Any = None
_store: ConversationStore | None = None
_permissions: PermissionStore | None = None
# The session an automatic relaunch is launching, for the launch-boundary veto.
_reviving: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "omnigent_session_revival", default=None
)
# custom-lint: disable-next=workspace-scoped-cache -- task objects
_tasks: dict[str, asyncio.Task[None]] = {}
# custom-lint: disable-next=workspace-scoped-cache -- task objects keyed by unique host ids
_host_revival_tasks: dict[str, asyncio.Task[None]] = {}
# ponytail: per-process memory; a server restart forgets attempts and interrupted
# turns. Persist on the session row if restarts ever turn into a revive loop.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session/runner ids
_tried_runners: set[tuple[str, str]] = set()
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_attempts: dict[str, list[float]] = {}
# Session → the runner that died while its turn was running.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_interrupted: dict[str, str] = {}
# Session → the resume an init is posting now; identity tells a superseded one apart.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_taken: dict[str, _Resume] = {}
# ponytail: grows by one pair per runner death; persist on the row to bound it.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_noted: set[tuple[str, str]] = set()


# Sessions whose refused message is being sent again to a new runner.
# custom-lint: disable-next=workspace-scoped-cache -- keys are globally unique session ids
_resending: Counter[str] = Counter()


class RevivalWithdrawn(Exception):
    """The session was stopped or archived before its automatic relaunch launched."""


def configure(
    app: Any, store: ConversationStore | None, permissions: PermissionStore | None = None
) -> None:
    """Bind the server app and stores; ``configure(None, None)`` turns revival off."""
    global _app, _store, _permissions
    _app, _store, _permissions = app, store, permissions
    for task in list(_host_revival_tasks.values()):
        if not task.done():
            task.cancel()
    _host_revival_tasks.clear()
    _tasks.clear()
    _tried_runners.clear()
    _attempts.clear()
    _interrupted.clear()
    _taken.clear()
    _noted.clear()
    _resending.clear()


def is_resending(session_id: str) -> bool:
    """Whether a message for *session_id* is being sent again after an idle exit."""
    return _resending[session_id] > 0


@contextlib.asynccontextmanager
async def relaunched_after_idle_exit(
    conv: Conversation, store: ConversationStore
) -> AsyncIterator[tuple[httpx.AsyncClient, Conversation] | None]:
    """
    A new runner for a session whose last one exited idle before taking a message.

    The caller sends the message inside the block. Until then the new runner's
    init starts no recovery turn, which would run the saved message a second time.

    :param conv: The session row the message was for.
    :param store: Conversation store.
    :returns: The new runner's client and the rebound row, or ``None`` if none
        can be started.
    """
    from omnigent.runtime import get_runner_router
    from omnigent.server.routes.sessions import _ensure_runner_relay_ready
    from omnigent.server.session_ended import wake_runner

    if _app is None:
        yield None
        return
    _resending[conv.id] += 1
    try:
        woken = await wake_runner(
            conv,
            app_state=_app.state,
            runner_router=get_runner_router(),
            conversation_store=store,
        )
        if woken is not None:
            client, conv = woken
            await _ensure_runner_relay_ready(
                conv.id, conv.runner_id, client, store, conversation=conv
            )
        yield woken
    finally:
        _resending[conv.id] -= 1
        if not _resending[conv.id]:
            del _resending[conv.id]


def _coordinator_revive_delay_s() -> float:
    """Seconds to wait after host reconnect before sweeping coordinators to revive."""
    raw = os.environ.get("OMNIGENT_COORDINATOR_REVIVE_DELAY_S")
    if raw is None or not raw.strip():
        return DEFAULT_COORDINATOR_REVIVE_DELAY_S
    try:
        return max(0.0, float(raw))
    except ValueError:
        return DEFAULT_COORDINATOR_REVIVE_DELAY_S


def _is_truthy_label(value: str | None) -> bool:
    return isinstance(value, str) and value.strip().lower() in _TRUTHY_LABEL_VALUES


async def record_idle_exit(runner_id: str) -> None:
    """Save on each session of *runner_id* that the runner exited idle, across restarts."""
    store = _store
    if store is None:
        return

    def mark() -> None:
        for conv in store.list_conversations_by_runner_id(runner_id):
            store.set_labels(conv.id, {IDLE_EXIT_LABEL_KEY: runner_id})

    try:
        await asyncio.to_thread(mark)
    except Exception:
        _logger.warning("Could not record the idle exit of runner %s", runner_id, exc_info=True)


def _exited_idle(runner_id: str | None, labels: Mapping[str, str] | None) -> bool:
    """Whether *runner_id* exited idle and nobody has stopped the session since."""
    labels = labels or {}
    return (
        runner_id is not None
        and labels.get(IDLE_EXIT_LABEL_KEY) == runner_id
        and not _is_truthy_label(labels.get(INTENTIONALLY_STOPPED_LABEL_KEY))
    )


def is_auto_revive_coordinator(conv: Conversation, store: ConversationStore) -> str | None:
    """
    Return the coordinator auto-revival reason for *conv*, or ``None`` if ineligible.

    Eligible sessions are unarchived, unclosed, host- and runner-bound, not
    intentionally stopped, and marked pinned, keep-alive, owning active
    descendants, or holding active subscriptions.
    """
    if (
        conv.archived
        or is_session_closed(conv.labels, conv.title, conversation_id=conv.id)
        or not conv.host_id
        or not conv.runner_id
        or _stopped(conv.id, conv.runner_id, labels=conv.labels)
        # It held nothing when it left, so nothing is waiting for it to come back.
        or _exited_idle(conv.runner_id, conv.labels)
    ):
        return None
    labels = conv.labels or {}
    for key, value in labels.items():
        if not value:
            continue
        if key == PINNED_LABEL_KEY or key.startswith(
            (f"{PINNED_LABEL_KEY}.", FAMILY_PIN_LABEL_PREFIX)
        ):
            return "pinned"
    if any(_is_truthy_label(labels.get(key)) for key in _KEEP_ALIVE_LABEL_KEYS):
        return "keep_alive"
    if find_running_child_sessions(conv.id, store):
        return "active_children"
    if store.list_session_subscriptions(conv.id, limit=1):
        return "active_subscriptions"
    return None


def mark_session_intentionally_stopped(
    session_id: str,
    runner_id: str | None = None,
    store: ConversationStore | None = None,
) -> None:
    """Record an intentional stop in memory and durably so restarts do not auto-revive it."""
    from omnigent.server.routes._sessions.common import _intentional_stop_sessions

    if runner_id is not None:
        _intentional_stop_sessions[session_id] = runner_id
    target_store = store or _store
    if target_store is not None:
        try:
            target_store.set_labels(session_id, {INTENTIONALLY_STOPPED_LABEL_KEY: "true"})
        except Exception:
            _logger.warning(
                "Could not persist intentional-stop label for session %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )


def clear_session_intentionally_stopped(
    session_id: str,
    store: ConversationStore | None = None,
) -> None:
    """Clear intentional-stop markers when a session is resumed or messaged."""
    from omnigent.server.routes._sessions.common import _intentional_stop_sessions

    _intentional_stop_sessions.pop(session_id, None)
    target_store = store or _store
    if target_store is not None:
        try:
            target_store.delete_label(session_id, INTENTIONALLY_STOPPED_LABEL_KEY)
        except Exception:
            _logger.warning(
                "Could not clear intentional-stop label for session %s",
                session_id,
                exc_info=True,
                extra={"session_id": session_id},
            )


def is_session_intentionally_stopped(
    session_id: str,
    runner_id: str | None = None,
    *,
    labels: Mapping[str, str] | None = None,
) -> bool:
    """Whether *session_id* was stopped on purpose (in memory or persisted)."""
    from omnigent.server.routes._sessions.common import _intentional_stop_sessions

    if runner_id is not None and _intentional_stop_sessions.get(session_id) == runner_id:
        return True
    return labels is not None and _is_truthy_label(labels.get(INTENTIONALLY_STOPPED_LABEL_KEY))


def _stopped(
    session_id: str,
    runner_id: str | None,
    *,
    labels: Mapping[str, str] | None = None,
) -> bool:
    """Whether *runner_id* went away because someone stopped *session_id* on purpose."""
    return is_session_intentionally_stopped(session_id, runner_id, labels=labels)


def note_interrupted(session_id: str, runner_id: str | None) -> None:
    """Record that *runner_id* died while *session_id*'s turn was running."""
    if runner_id and (session_id, runner_id) not in _noted:
        # One record per dead runner: a second sighting must not resume twice.
        _noted.add((session_id, runner_id))
        _interrupted[session_id] = runner_id


def supersede(session_id: str) -> None:
    """A person's message replaces the interrupted turn: forget it, taken or not."""
    _interrupted.pop(session_id, None)
    _taken.pop(session_id, None)


def take_resume(conv: Conversation) -> _Resume | None:
    """
    Take the interrupted turn the init being posted now should continue.

    A sub-agent's continuation belongs to its parent's recovery, and a turn a
    person cancelled is not continued; both drop the record.

    :param conv: The session being initialized.
    :returns: A token for :func:`settle_resume` when the init should resume, else ``None``.
    """
    from omnigent.server.routes._sessions.common import _interrupt_fenced_sessions

    runner_id = _interrupted.pop(conv.id, None)
    if runner_id is None or conv.parent_conversation_id is not None:
        return None
    if conv.id in _interrupt_fenced_sessions:
        return None
    _taken[conv.id] = token = _Resume(runner_id)
    return token


def settle_resume(session_id: str, token: _Resume, *, delivered: bool) -> None:
    """
    Finish a taken resume; an undelivered one waits for the session's next init.

    Nothing is put back once a message superseded it (:func:`supersede`) or a
    person cancelled the turn.
    """
    from omnigent.server.routes._sessions.common import _interrupt_fenced_sessions

    if _taken.get(session_id) is not token:
        return
    del _taken[session_id]
    if not delivered and session_id not in _interrupt_fenced_sessions:
        _interrupted.setdefault(session_id, token.runner_id)


async def check_launch(
    session_id: str, runner_ids: tuple[str | None, ...], store: ConversationStore
) -> None:
    """
    Veto an automatic relaunch's host launch for a session stopped or archived since.

    Called right before the launch frame is sent; a launch a person asked for
    isn't vetoed. A read too slow to trust withdraws the relaunch; the session's
    next message launches it.

    :param session_id: The session being launched.
    :param runner_ids: The runners a stop may name: the one replaced and its successor.
    :param store: Store to re-read the row from.
    :raises RevivalWithdrawn: The relaunch must not launch.
    """
    from omnigent.server.routes import sessions as _facade

    if _reviving.get() != session_id:
        return
    # Well inside the archive undo grace: an archive that commits during the read
    # either is seen, or its deferred stop fires after this frame and reaps it.
    bound = min(2.0, _facade._ARCHIVE_STOP_UNDO_GRACE_S / 4)
    try:
        row = await asyncio.wait_for(
            asyncio.to_thread(store.get_conversation, session_id), timeout=bound
        )
    except TimeoutError:
        _logger.warning(
            "Not relaunching session %s: its row didn't read back within %.1fs",
            session_id,
            bound,
            extra={"session_id": session_id},
        )
        raise RevivalWithdrawn(session_id) from None
    if (
        row is None
        or row.archived
        or any(
            _stopped(session_id, r, labels=row.labels) and not _exited_idle(r, row.labels)
            for r in runner_ids
        )
    ):
        raise RevivalWithdrawn(session_id)


def revive(conv: Conversation, *, why: str) -> bool:
    """
    Start, or join, a relaunch of *conv*'s runner.

    :param conv: The session row, as last read; its ``runner_id`` is the dead runner.
    :param why: What the relaunch is for, for the log, e.g. ``"sub-agent conv_x lost"``.
    :returns: ``True`` while a relaunch is running for it; ``False`` when it won't be revived.
    """
    if _app is None or _store is None or conv.archived or not conv.host_id or not conv.runner_id:
        return False
    cause = (conv.id, conv.runner_id)
    # An idle exit is marked stopped so it settles quietly, but it may be woken, and
    # waking it is not a crash relaunch.
    idle_exit = _exited_idle(conv.runner_id, conv.labels)
    if not idle_exit and _stopped(*cause, labels=conv.labels):
        return False
    if conv.id in _tasks:
        return True
    if cause in _tried_runners:
        return False
    now = time.monotonic()
    recent = [t for t in _attempts.get(conv.id, []) if now - t < 3600]
    if not idle_exit:
        if len(recent) >= MAX_REVIVES_PER_HOUR:
            _attempts[conv.id] = recent
            return False
        _attempts[conv.id] = [*recent, now]
    _tried_runners.add(cause)
    _logger.info(
        "Relaunching session %s's runner: %s", conv.id, why, extra={"session_id": conv.id}
    )
    task = asyncio.get_running_loop().create_task(_relaunch(conv.id), name=f"revive:{conv.id}")
    _tasks[conv.id] = task
    task.add_done_callback(lambda _done: _tasks.pop(conv.id, None))
    return True


async def revive_host_coordinators(
    host_id: str,
    *,
    delay_s: float | None = None,
) -> list[str]:
    """
    Revive offline coordinator sessions bound to *host_id* after a settle delay.

    The delay lets already-alive adopted runners finish reconnecting their
    tunnels before scanning, avoiding duplicate launches.
    """
    from omnigent.runtime import get_runner_router

    if _app is None or _store is None or not host_id:
        return []
    wait_s = _coordinator_revive_delay_s() if delay_s is None else max(0.0, float(delay_s))
    if wait_s > 0:
        await asyncio.sleep(wait_s)
    store = _store
    if _app is None or store is None:
        return []

    runner_router = get_runner_router()
    revived: list[str] = []
    after: str | None = None

    while True:
        batch_ids = await asyncio.to_thread(
            store.list_host_conversation_ids,
            host_id,
            after=after,
            limit=_HOST_COORDINATOR_PAGE_SIZE,
            include_archived=False,
        )
        if not batch_ids:
            break
        convs_by_id = await asyncio.to_thread(store.get_conversations, batch_ids)
        for cid in batch_ids:
            conv = convs_by_id.get(cid)
            if conv is None or not conv.runner_id:
                continue
            if runner_router is not None and runner_router.runner_is_online(conv.runner_id):
                continue
            reason = await asyncio.to_thread(is_auto_revive_coordinator, conv, store)
            if reason is None:
                continue
            if revive(conv, why=f"post-restart coordinator auto-revival ({reason})"):
                revived.append(conv.id)
        if len(batch_ids) < _HOST_COORDINATOR_PAGE_SIZE:
            break
        next_after = batch_ids[-1]
        if after is not None and next_after <= after:
            break
        after = next_after

    return revived


def schedule_host_coordinator_revival(
    host_id: str,
    *,
    delay_s: float | None = None,
) -> asyncio.Task[None] | None:
    """Schedule a single-flight coordinator auto-revival sweep for *host_id*."""
    if _app is None or _store is None or not host_id:
        return None
    existing = _host_revival_tasks.get(host_id)
    if existing is not None and not existing.done():
        return existing

    async def _run() -> None:
        try:
            await revive_host_coordinators(host_id, delay_s=delay_s)
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning(
                "Could not sweep coordinators for host %s",
                host_id,
                exc_info=True,
                extra={"host_id": host_id},
            )

    task = asyncio.get_running_loop().create_task(
        _run(), name=f"revive-host-coordinators:{host_id}"
    )
    _host_revival_tasks[host_id] = task
    task.add_done_callback(
        lambda done: (
            _host_revival_tasks.pop(host_id, None)
            if _host_revival_tasks.get(host_id) is done
            else None
        )
    )
    return task


async def _relaunch(session_id: str) -> None:
    from starlette.datastructures import Headers

    from omnigent.runtime import get_runner_router
    from omnigent.server.routes._auth_helpers import get_session_owner_id
    from omnigent.server.routes.sessions.routes_events import (
        _retry_session_single_flight,
        _ServerEventContext,
    )

    assert _store is not None
    _reviving.set(session_id)
    try:
        conv = await asyncio.to_thread(_store.get_conversation, session_id)
        # The relaunch acts for the session's owner, so side-chat access checks apply.
        owner = await asyncio.to_thread(get_session_owner_id, session_id, _permissions)
        await _retry_session_single_flight(
            request=_ServerEventContext(_app, Headers(), owner),  # type: ignore[arg-type]
            session_id=session_id,
            conversation=conv,
            conversation_store=_store,
            runner_router=get_runner_router(),
            user_id=owner,
            permission_store=_permissions,
        )
    except RevivalWithdrawn:
        _logger.info(
            "Not relaunching session %s: it was stopped or archived",
            session_id,
            extra={"session_id": session_id},
        )
    except Exception:
        _logger.warning(
            "Could not relaunch session %s's runner",
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
