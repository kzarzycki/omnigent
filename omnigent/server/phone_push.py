"""Tell a session's owner on their phone when an agent finished or needs input.

Off unless the ``phone_push`` feature is on and the server config names a Google
service-account key file::

    phone_push:
      google_service_account: /path/to/service-account.json   # mode 0600

The server feeds this module status changes and questions. Which of them become a
notice is decided in :mod:`omnigent.server.phone_push_decisions`; waiting turn ends
live in memory, so one server process decides.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cachetools import LRUCache

from omnigent.db.workspace_context import current_workspace_id, workspace_scope
from omnigent.runtime import pending_elicitations
from omnigent.server.phone_push_decisions import NoticeKind, PushDecisions
from omnigent.server.phone_push_sender import (
    PhonePushSender,
    SendResult,
    load_service_account,
)
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, muted_label_key
from omnigent.util.uuid import InvalidUuidError, normalize_uuid

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.project_store import ProjectStore
    from omnigent.stores.push_device_store import PushDevice, PushDeviceStore

_logger = logging.getLogger(__name__)

CONFIG_KEY = "phone_push"
_TITLES = {
    NoticeKind.FINISHED: "An agent finished",
    NoticeKind.FAILED: "An agent stopped with an error",
    NoticeKind.QUESTION: "An agent needs your input",
}
# Failures that say the machine went away, not that the agent hit an error.
_LOST_ORIGINS = frozenset(
    {"runner_offline_sweep", "runner_disconnected_mid_turn", "host_session_recovery"}
)
_BUSY = ("running", "waiting")

# A session in its workspace; server memory spans workspaces.
_Key = tuple[int, str]


@dataclass(frozen=True)
class _Target:
    owner: str | None
    devices: list[PushDevice]
    background_work_running: bool


class PhonePush:
    """Connects the server's session events to the decisions and the sender."""

    def __init__(
        self,
        sender: PhonePushSender,
        *,
        devices: PushDeviceStore,
        conversations: ConversationStore,
        projects: ProjectStore | None,
        single_user: bool,
        enabled: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        :param sender: Delivers one notice to one phone.
        :param devices: The registered phones.
        :param conversations: Reads a session's owner, mute and place in the tree.
        :param projects: Reads a project's mute; ``None`` without projects.
        :param single_user: Whether every session belongs to the one local user.
        :param enabled: Whether the feature is on right now.
        :param clock: Seconds that only move forward (injected in tests).
        """
        self._sender = sender
        self._devices = devices
        self._conversations = conversations
        self._projects = projects
        self._single_user = single_user
        self._enabled = enabled
        self._clock = clock
        self._loop = asyncio.get_running_loop()
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._owners: LRUCache[_Key, str | None] = LRUCache(4096)
        self._decisions: PushDecisions[_Key] = PushDecisions(
            clock=clock,
            is_running=_is_running,
            has_running_child=_has_running_child,
            has_open_question=_has_open_question,
        )

    def post(self, session_id: str, event: Callable[[PushDecisions[_Key], _Key], None]) -> None:
        """Apply *event* on the server's loop. Callable from any thread; never raises."""
        try:
            if self._enabled():
                key = (current_workspace_id(), _session_key(session_id))
                self._loop.call_soon_threadsafe(self._apply, event, key)
        except Exception as exc:  # noqa: BLE001 - must not fail or delay a turn
            _logger.warning("phone push event not taken (%s)", type(exc).__name__)

    def question_asked(self, session_id: str, question_id: str) -> None:
        """Tell a question that just arrived."""

        def ask(decisions: PushDecisions[_Key], key: _Key) -> None:
            if decisions.question_asked(key, question_id):
                self._start(key, NoticeKind.QUESTION)

        self.post(session_id, ask)

    def session_opened(self, session_id: str, user_id: str | None) -> None:
        """Note that *user_id* opened the session or wrote to it."""

        def opened(decisions: PushDecisions[_Key], key: _Key) -> None:
            if self._owners.get(key, user_id) == user_id:
                decisions.session_opened(key)

        self.post(session_id, opened)

    async def close(self) -> None:
        """Drop what waits and stop what is being sent."""
        if self._timer is not None:
            self._timer.cancel()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def _apply(self, event: Callable[[PushDecisions[_Key], _Key], None], key: _Key) -> None:
        event(self._decisions, key)
        self._set_timer()

    def _set_timer(self) -> None:
        if self._timer is not None:
            self._timer.cancel()
            self._timer = None
        due = self._decisions.next_due()
        if due is not None:
            self._timer = self._loop.call_later(max(due - self._clock(), 0.0), self._tell_due)

    def _tell_due(self) -> None:
        self._timer = None
        for end in self._decisions.take_due():
            self._start(end.session, end.kind, after_background_work=end.after_background_work)
        self._set_timer()

    def _start(self, key: _Key, kind: NoticeKind, *, after_background_work: bool = False) -> None:
        task = self._loop.create_task(
            self._tell(key, kind, after_background_work), name="phone-push"
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _tell(self, key: _Key, kind: NoticeKind, after_background_work: bool) -> None:
        try:
            with workspace_scope(key[0]):
                told = self._enabled() and await self._tell_owner(key, kind, after_background_work)
        except Exception as exc:  # noqa: BLE001 - one notice must not stop the next
            _logger.warning("phone push failed (%s)", type(exc).__name__)
            told = False
        if not told and kind is not NoticeKind.QUESTION:
            self._decisions.not_told(key)

    async def _tell_owner(self, key: _Key, kind: NoticeKind, after_background_work: bool) -> bool:
        if kind is NoticeKind.FINISHED:
            # Before the read, so work that ends during it isn't missed.
            self._decisions.hold_for_background_work(key)
        target = await asyncio.to_thread(self._target, key[1])
        devices = [] if target is None else target.devices
        if kind is NoticeKind.QUESTION:
            wanted = [device for device in devices if device.notify_filter != "off"]
            held = []
        else:
            wanted = [
                device
                for device in devices
                if device.notify_filter == "all"
                and (device.hold_for_background_work or not after_background_work)
            ]
            held = [
                device
                for device in wanted
                if kind is NoticeKind.FINISHED
                and target is not None
                and target.background_work_running
                and device.hold_for_background_work
            ]
            if not held:
                self._decisions.stop_holding(key)
                self._set_timer()
        if target is None or not wanted:
            return False
        self._owners[key] = target.owner
        now = [device for device in wanted if device not in held]
        await asyncio.gather(*(self._send(device, kind, key[1]) for device in now))
        return bool(now)

    async def _send(self, device: PushDevice, kind: NoticeKind, session_id: str) -> None:
        result = await self._sender.send(
            device.platform, device.token, title=_TITLES[kind], session_id=session_id
        )
        if result is SendResult.UNREGISTERED:
            await asyncio.to_thread(self._devices.forget_token, device.token)

    def _target(self, session_id: str) -> _Target | None:
        """Whom to tell about a session, or ``None`` when it is never told about."""
        session = self._conversations.get_conversation(session_id)
        if (
            session is None
            or session.archived
            or session.parent_conversation_id is not None
            or SIDE_CHAT_LABEL_KEY in session.labels
        ):
            return None
        owner = None
        if not self._single_user:
            owner = self._conversations.get_session_owner(
                session.root_conversation_id, owner_only=True
            )
            if owner is None:
                return None
        if session.labels.get(muted_label_key(owner)):
            return None
        if self._projects is not None and session.project_id is not None:
            project = self._projects.get(session.project_id, user_id=owner)
            if project is not None and project.config.get("muted") is True:
                return None
        return _Target(
            owner=owner,
            devices=self._devices.list_for_user(owner),
            background_work_running=session.background_work_running is True,
        )


def _session_key(session_id: str) -> str:
    try:
        return normalize_uuid(session_id) or session_id
    except InvalidUuidError:
        return session_id


def _is_running(key: _Key) -> bool:
    from omnigent.server.routes._sessions.common import _session_status_cache

    with workspace_scope(key[0]):
        return _session_status_cache.get(key[1]) in _BUSY


def _has_running_child(key: _Key) -> bool:
    from omnigent.server import session_live_state

    with workspace_scope(key[0]):
        return session_live_state.has_active_child(key[1])


def _has_open_question(key: _Key) -> bool:
    with workspace_scope(key[0]):
        return pending_elicitations.count_for(key[1]) > 0


def sender_from_config(server_config: Mapping[str, Any]) -> PhonePushSender | None:
    """
    Build the sender the server config asks for.

    A broken section is logged and leaves push off: it must not stop the server.

    :param server_config: The resolved server config mapping.
    :returns: The sender, or ``None`` when unconfigured or misconfigured.
    """
    section = server_config.get(CONFIG_KEY)
    if not section:
        return None
    try:
        if not isinstance(section, Mapping):
            raise ValueError("phone_push must be a mapping")
        path = str(section.get("google_service_account") or "").strip()
        if not path:
            raise ValueError("phone_push.google_service_account is missing")
        return PhonePushSender(load_service_account(Path(path).expanduser()))
    except OSError as exc:
        # A PermissionError's own text; other OS errors name the path.
        reason = str(exc) if exc.errno is None else type(exc).__name__
        _logger.warning("phone push is off: %s", reason)
    except ValueError as exc:
        _logger.warning("phone push is off: %s", exc)
    return None


_push: PhonePush | None = None


def configure(push: PhonePush | None) -> None:
    """Set the process's push, or ``None`` to turn it off."""
    global _push
    _push = push
    if push is not None:
        pending_elicitations.add_elicitation_observer(_observe_question)


def status_changed(
    session_id: str,
    status: str,
    *,
    previous: str | None,
    live: bool,
    failure_origin: str | None,
) -> None:
    """
    Note a session's new status. Never raises.

    :param previous: The status it replaces.
    :param live: Whether the session itself reported it, not a stop or a cleanup.
    :param failure_origin: What published a failure.
    """
    if _push is None:
        return
    if status in _BUSY:
        _push.post(session_id, PushDecisions.turn_started)
    elif not live or failure_origin in _LOST_ORIGINS:
        _push.post(session_id, PushDecisions.turn_dropped)
    elif previous in _BUSY:
        failed = status == "failed"
        _push.post(session_id, lambda decisions, key: decisions.turn_ended(key, failed=failed))
    elif status == "failed":
        _push.post(session_id, PushDecisions.turn_failed_late)


def child_ended(parent_id: str, *, live: bool, failure_origin: str | None) -> None:
    """
    Note that a child session stopped running. Never raises.

    :param live: Whether the child itself ended, not a stop or a cleanup.
    :param failure_origin: What published a failure.
    """
    if _push is not None:
        dropped = not live or failure_origin in _LOST_ORIGINS
        _push.post(parent_id, PushDecisions.turn_dropped if dropped else PushDecisions.child_ended)


def background_work_ended(session_id: str) -> None:
    """Note that a session's background work ended. Never raises."""
    if _push is not None:
        _push.post(session_id, PushDecisions.background_work_ended)


def session_opened(session_id: str, user_id: str | None) -> None:
    """Note that a user opened a session or wrote to it. Never raises."""
    if _push is not None:
        _push.session_opened(session_id, user_id)


def _observe_question(session_id: str, event: dict[str, Any]) -> None:
    question_id = event.get("elicitation_id")
    if (
        _push is not None
        and event.get("type") == "response.elicitation_request"
        and isinstance(question_id, str)
    ):
        _push.question_asked(session_id, question_id)
