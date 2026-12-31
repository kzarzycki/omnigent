"""Tell a session's owner on their phone when an agent finished or needs input.

Off unless the ``phone_push`` feature is on, the owner turned it on in the app, and the
server config names a topic on a self-hosted ntfy server::

    phone_push:
      ntfy_topic_url: https://ntfy.example/omnigent
      ntfy_publish_url: http://127.0.0.1:2586  # optional: local address the server posts to
      ntfy_token_file: /path/to/ntfy-token     # mode 0600
      user: alice@example.com                  # only on a server with accounts

The server feeds this module status changes and questions. Which of them become a
notice is decided in :mod:`omnigent.server.phone_push_decisions`; waiting notices
live in memory, so one server process decides.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from omnigent.db.workspace_context import current_workspace_id, workspace_scope
from omnigent.runtime import pending_elicitations
from omnigent.server.phone_push_decisions import NoticeKind, PushDecisions
from omnigent.server.phone_push_sender import PhonePushSender, load_topic
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, muted_label_key
from omnigent.util.uuid import InvalidUuidError, normalize_uuid

if TYPE_CHECKING:
    from omnigent.entities.conversation import Conversation
    from omnigent.stores.conversation_store import ConversationStore
    from omnigent.stores.project_store import ProjectStore
    from omnigent.stores.user_settings_store import PhoneLink, PhoneNotices, UserSettingsStore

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
_LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")

# A session in its workspace; server memory spans workspaces.
_Key = tuple[int, str]


@dataclass(frozen=True)
class _Target:
    settings: PhoneNotices
    text: str
    background_work_running: bool


@dataclass(frozen=True)
class SendRecord:
    """What became of the latest notices, for the owner to see."""

    last_sent_at: int | None = None
    # When and why the newest notice was dropped; cleared by the next one that arrives.
    failed_at: int | None = None
    failure: str | None = None


def session_link(origin: str, session_id: str, link: PhoneLink) -> str:
    """
    The link that opens a session on the phone.

    :param origin: The address the phone reaches this server at.
    :param link: Whether it opens in the Omnigent app or in the browser.
    :raises ValueError: For an address the app's links can't express: they name a host and
        port only, and the app reads them as https, except on the phone itself.
    """
    parts = urlsplit(origin)
    try:
        port = parts.port
    except ValueError:
        port = -1
    scheme = "http" if parts.hostname in _LOCAL_HOSTS else "https"
    if (
        not parts.hostname
        or port == -1
        or parts.scheme != scheme
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError(f"notices can only open links to a server at {scheme}://host")
    return f"{scheme if link == 'web' else 'omnigent'}://{parts.netloc}/c/{session_id}"


class PhonePush:
    """Connects the server's session events to the decisions and the sender."""

    def __init__(
        self,
        sender: PhonePushSender,
        *,
        owner: str | None,
        settings: UserSettingsStore,
        conversations: ConversationStore,
        projects: ProjectStore | None,
        enabled: Callable[[], bool],
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        """
        :param sender: Posts one notice.
        :param owner: The user told about their sessions; ``None`` is single-user mode.
        :param settings: Reads whether and what the owner wants to hear.
        :param conversations: Reads a session's owner, mute and place in the tree.
        :param projects: Reads a project's mute; ``None`` without projects.
        :param enabled: Whether the feature is on right now.
        :param clock: Seconds that only move forward (injected in tests).
        """
        self.sender = sender
        self.record = SendRecord()
        self._owner = owner
        self._settings = settings
        self._conversations = conversations
        self._projects = projects
        self._enabled = enabled
        self._clock = clock
        self._loop = asyncio.get_running_loop()
        self._timer: asyncio.TimerHandle | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        # Workspaces where the owner is known to want nothing, so events there cost nothing.
        self._off: set[int] = set()
        self._decisions: PushDecisions[_Key] = PushDecisions(
            clock=clock,
            is_running=_is_running,
            has_running_child=_has_running_child,
            has_open_question=_has_open_question,
        )

    def offered_to(self, user_id: str | None) -> bool:
        """Whether *user_id* is the one this server can notify."""
        return self._enabled() and (self._owner is None or user_id == self._owner)

    def settings_changed(self, notices: PhoneNotices | None) -> None:
        """Note the owner's stored settings; call with their workspace current."""
        workspace = current_workspace_id()
        if notices is None:
            self._off.add(workspace)
        else:
            self._off.discard(workspace)

    def post(self, session_id: str, event: Callable[[PushDecisions[_Key], _Key], None]) -> None:
        """Apply *event* on the server's loop. Callable from any thread; never raises."""
        try:
            workspace = current_workspace_id()
            if self._enabled() and workspace not in self._off:
                key = (workspace, _session_key(session_id))
                self._loop.call_soon_threadsafe(self._apply, event, key)
        except Exception as exc:  # noqa: BLE001 - must not fail or delay a turn
            _logger.warning("phone push event not taken (%s)", type(exc).__name__)

    def question_asked(self, session_id: str, question_id: str) -> None:
        """Tell a question that just arrived."""

        def ask(decisions: PushDecisions[_Key], key: _Key) -> None:
            if decisions.question_asked(key, question_id):
                self._start(self._tell(key, NoticeKind.QUESTION), key)

        self.post(session_id, ask)

    def session_opened(self, session_id: str, user_id: str | None) -> None:
        """Note that *user_id* opened the session or wrote to it."""

        def opened(decisions: PushDecisions[_Key], key: _Key) -> None:
            if decisions.session_opened(key):
                self._start(self._clear(key), key)

        if self._owner is None or user_id == self._owner:
            self.post(session_id, opened)

    def on_screen(self, session_id: str | None, previous: str | None, user_id: str | None) -> None:
        """Note which session a phone of *user_id* shows, and which it showed before."""

        def shown(decisions: PushDecisions[_Key], key: _Key) -> None:
            if decisions.on_screen(key):
                self._start(self._tell(key, NoticeKind.FINISHED, seen=True), key)

        if self._owner is not None and user_id != self._owner:
            return
        if previous is not None and previous != session_id:
            self.post(previous, PushDecisions.left_screen)
        if session_id is not None:
            self.post(session_id, shown)

    async def close(self) -> None:
        """Drop what waits and stop what is being sent."""
        if self._timer is not None:
            self._timer.cancel()
        tasks = list(self._tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def send_test(self, session_id: str, origin: str, link: PhoneLink) -> str | None:
        """Send a notice now; returns why it was dropped, or ``None`` once accepted."""
        return self._recorded(
            await self.sender.send(
                title="Omnigent can reach this phone",
                text="Tap to open one of your sessions.",
                link=session_link(origin, session_id, link),
                session_id="omnigent-test",
            )
        )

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
        for notice in self._decisions.take_due():
            self._start(self._tell(notice.session, notice.kind), notice.session)
        self._set_timer()

    def _start(self, work: Coroutine[Any, Any, None], key: _Key) -> None:
        async def run() -> None:
            try:
                with workspace_scope(key[0]):
                    await work
            except Exception as exc:  # noqa: BLE001 - one notice must not stop the next
                _logger.warning("phone push failed (%s)", type(exc).__name__)

        task = self._loop.create_task(run(), name="phone-push")
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _tell(self, key: _Key, kind: NoticeKind, *, seen: bool = False) -> None:
        """
        Send one notice, if the owner wants it.

        :param seen: The owner saw the turn end, so only the end of its background work is
            still worth telling.
        """
        if not self._enabled():
            return
        if kind is NoticeKind.FINISHED:
            # Before the read, so work that ends during it isn't missed.
            self._decisions.hold_for_background_work(key)
        target = await asyncio.to_thread(self._target, key[1])
        held = (
            kind is NoticeKind.FINISHED
            and target is not None
            and target.settings.hold_for_background_work
            and target.background_work_running
        )
        if kind is not NoticeKind.QUESTION and not held:
            self._decisions.stop_holding(key)
            self._set_timer()
        if target is None or held or seen:
            return
        wanted = ("all", "questions") if kind is NoticeKind.QUESTION else ("all",)
        if target.settings.filter not in wanted:
            return
        if kind is not NoticeKind.QUESTION and not self._decisions.claim(key):
            return
        self._decisions.sending(key)
        failure = self._recorded(
            await self.sender.send(
                title=_TITLES[kind],
                text=target.text,
                link=session_link(target.settings.app_origin, key[1], target.settings.link),
                session_id=key[1],
            )
        )
        if failure is not None:
            self._decisions.not_sent(key)

    async def _clear(self, key: _Key) -> None:
        await self.sender.clear(key[1])

    def _recorded(self, failure: str | None) -> str | None:
        now = int(time.time())
        self.record = (
            SendRecord(last_sent_at=now)
            if failure is None
            else SendRecord(self.record.last_sent_at, now, failure)
        )
        return failure

    def _target(self, session_id: str) -> _Target | None:
        """What to tell about a session, or ``None`` when it is never told about."""
        settings = self._settings.get_phone_notices(user_id=self._owner)
        self.settings_changed(settings)
        session = self._conversations.get_conversation(session_id)
        if (
            settings is None
            or session is None
            or session.archived
            or session.parent_conversation_id is not None
            or SIDE_CHAT_LABEL_KEY in session.labels
            or not self.owns(session)
            or session.labels.get(muted_label_key(self._owner))
        ):
            return None
        if self._projects is not None and session.project_id is not None:
            project = self._projects.get(session.project_id, user_id=self._owner)
            if project is not None and project.config.get("muted") is True:
                return None
        return _Target(
            settings=settings,
            text=session.title or "Tap to open it.",
            background_work_running=session.background_work_running is True,
        )

    def owns(self, session: Conversation) -> bool:
        """Whether the session is the notified user's own."""
        return self._owner is None or self._owner == self._conversations.get_session_owner(
            session.root_conversation_id, owner_only=True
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


def sender_from_config(
    server_config: Mapping[str, Any], *, single_user: bool
) -> tuple[PhonePushSender, str | None] | None:
    """
    Build the sender the server config asks for, and name whom it tells.

    A broken section is logged and leaves push off: it must not stop the server.

    :param server_config: The resolved server config mapping.
    :param single_user: Whether every session belongs to the one local user.
    :returns: The sender and its user (``None`` in single-user mode), or ``None`` when
        unconfigured or misconfigured.
    """
    section = server_config.get(CONFIG_KEY)
    if not section:
        return None
    try:
        if not isinstance(section, Mapping):
            raise ValueError("phone_push must be a mapping")
        url, publish_url, token_file, user = (
            str(section.get(name) or "").strip()
            for name in ("ntfy_topic_url", "ntfy_publish_url", "ntfy_token_file", "user")
        )
        if not url or not token_file:
            raise ValueError("phone_push needs ntfy_topic_url and ntfy_token_file")
        if not single_user and not user:
            raise ValueError("phone_push.user must name whom to notify on a server with accounts")
        topic = load_topic(url, Path(token_file).expanduser(), publish_url=publish_url or None)
        return PhonePushSender(topic), None if single_user else user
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


def on_screen(session_id: str | None, previous: str | None, user_id: str | None) -> None:
    """Note which session a phone of *user_id* shows now, and before. Never raises."""
    if _push is not None:
        _push.on_screen(session_id, previous, user_id)


def current() -> PhonePush | None:
    """The process's push, or ``None`` when it isn't set up."""
    return _push


def _observe_question(session_id: str, event: dict[str, Any]) -> None:
    question_id = event.get("elicitation_id")
    if (
        _push is not None
        and event.get("type") == "response.elicitation_request"
        and isinstance(question_id, str)
    ):
        _push.question_asked(session_id, question_id)
