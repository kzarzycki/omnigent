"""When a session is told about: the decisions, and the server events that feed them."""

from __future__ import annotations

import asyncio
import random
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

import pytest
import pytest_asyncio

from omnigent.runtime import pending_elicitations
from omnigent.server import phone_push, session_live_state
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ
from omnigent.server.phone_push_decisions import (
    ON_SCREEN_S,
    SEEN_AFTER_S,
    SETTLE_S,
    NoticeKind,
    PushDecisions,
)
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.stores.conversation_store import SIDE_CHAT_LABEL_KEY, muted_label_key
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
from omnigent.stores.user_settings_store import PhoneNotices, UserSettingsStore
from tests._helpers.polling import poll_until_async

_FINISHED = "An agent finished"
_FAILED = "An agent stopped with an error"
_QUESTION = "An agent needs your input"
_ORIGIN = "https://omnigent.example"


class _World:
    """The decisions with a hand-moved clock and settable session facts."""

    def __init__(self) -> None:
        self.now = 0.0
        self.running: set[str] = set()
        self.running_children: dict[str, int] = {}
        self.open_questions: set[str] = set()
        self.decisions: PushDecisions[str] = PushDecisions(
            clock=lambda: self.now,
            is_running=lambda session: session in self.running,
            has_running_child=lambda session: self.running_children.get(session, 0) > 0,
            has_open_question=lambda session: session in self.open_questions,
        )

    def start(self, session: str) -> None:
        self.running.add(session)
        self.decisions.turn_started(session)

    def end(self, session: str, *, failed: bool = False) -> None:
        self.running.discard(session)
        self.decisions.turn_ended(session, failed=failed)

    def start_child(self, parent: str) -> None:
        self.running_children[parent] = self.running_children.get(parent, 0) + 1

    def end_child(self, parent: str) -> None:
        self.running_children[parent] -= 1
        self.decisions.child_ended(parent)

    def after(self, seconds: float) -> list[tuple[str, NoticeKind]]:
        self.now += seconds
        return [
            (end.session, end.kind)
            for end in self.decisions.take_due()
            if end.kind is NoticeKind.QUESTION or self.decisions.claim(end.session)
        ]


def test_a_turn_end_is_told_once_until_the_owner_opens_the_session() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S - 1) == []
    assert world.after(1) == [("s", NoticeKind.FINISHED)]

    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == []

    world.decisions.session_opened("s")
    world.start("s")
    world.end("s", failed=True)
    assert world.after(SETTLE_S) == [("s", NoticeKind.FAILED)]


def test_resuming_within_the_wait_cancels_it() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    world.after(SETTLE_S - 1)
    world.start("s")
    assert world.after(SETTLE_S) == []


def test_the_last_child_finishing_starts_the_wait() -> None:
    world = _World()
    world.start("lead")
    world.start_child("lead")
    world.start_child("lead")
    world.end("lead")
    assert world.after(SETTLE_S) == []

    world.end_child("lead")
    assert world.after(SETTLE_S) == []
    world.end_child("lead")
    assert world.after(SETTLE_S - 1) == []
    assert world.after(1) == [("lead", NoticeKind.FINISHED)]


def test_a_child_finishing_under_a_running_lead_tells_nothing() -> None:
    world = _World()
    world.start("lead")
    world.start_child("lead")
    world.end_child("lead")
    assert world.after(SETTLE_S) == []


def test_a_question_replaces_a_waiting_turn_end_and_is_told_once() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    assert world.decisions.question_asked("s", "q1")
    assert not world.decisions.question_asked("s", "q1")
    assert world.decisions.question_asked("s", "q2")
    assert world.after(SETTLE_S) == []


def test_a_turn_ending_on_an_open_question_is_not_told_as_finished() -> None:
    world = _World()
    world.start("s")
    world.open_questions.add("s")
    world.decisions.question_asked("s", "q")
    world.end("s")
    assert world.after(SETTLE_S) == []


def test_a_late_failure_changes_what_the_notice_says() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    world.decisions.turn_failed_late("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FAILED)]


def test_background_work_ending_tells_the_phones_that_held_out() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    world.now += SETTLE_S
    world.decisions.take_due()
    world.decisions.hold_for_background_work("s")
    world.decisions.background_work_ended("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]
    world.decisions.background_work_ended("s")
    assert world.after(SETTLE_S) == []


def test_opening_the_session_ends_the_wait_after_background_work() -> None:
    """Otherwise a phone told before the owner looked would be told again."""
    world = _World()
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]
    world.decisions.hold_for_background_work("s")
    world.decisions.background_work_ended("s")
    world.decisions.session_opened("s")
    assert world.after(SETTLE_S) == []


@pytest.mark.parametrize("ends", ["leaves", "goes silent"])
def test_a_turn_end_not_seen_on_the_phones_screen_is_told(ends: str) -> None:
    """A frozen app never says it left, and its connection can stay open."""
    world = _World()
    world.start("s")
    world.end("s")
    world.after(SETTLE_S - 1)
    world.decisions.on_screen("s")
    assert world.after(1) == []
    if ends == "leaves":
        world.decisions.left_screen("s")
        assert world.after(0) == [("s", NoticeKind.FINISHED)]
    else:
        assert world.after(ON_SCREEN_S - 2) == []
        assert world.decisions.next_due() == world.now + 1
        assert world.after(1) == [("s", NoticeKind.FINISHED)]


def test_a_turn_end_seen_on_the_phones_screen_is_not_told() -> None:
    world = _World()
    world.start("s")
    world.decisions.on_screen("s")
    world.end("s")
    world.decisions.on_screen("s")
    assert world.after(SETTLE_S) == []
    assert world.decisions.on_screen("s")
    assert world.after(ON_SCREEN_S) == []

    # It wasn't told, so the next one is.
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]


@pytest.mark.parametrize("answered", [False, True])
def test_a_question_waits_until_the_open_page_must_have_shown_it(answered: bool) -> None:
    world = _World()
    world.start("s")
    world.decisions.on_screen("s")
    world.open_questions.add("s")
    assert not world.decisions.question_asked("s", "q1")
    # Too soon to have been seen: naming the session again only makes it wait longer.
    world.after(SEEN_AFTER_S - 1)
    world.decisions.on_screen("s")
    if answered:
        world.open_questions.clear()
    told = [] if answered else [("s", NoticeKind.QUESTION)]
    assert world.after(ON_SCREEN_S) == told

    world.decisions.on_screen("s")
    world.open_questions.add("s")
    assert not world.decisions.question_asked("s", "q2")
    world.after(SEEN_AFTER_S)
    world.decisions.on_screen("s")
    assert world.after(ON_SCREEN_S) == []


def test_another_session_on_the_screen_changes_nothing() -> None:
    world = _World()
    world.decisions.on_screen("other")
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]
    assert world.decisions.question_asked("s", "q")


def test_a_dropped_notice_leaves_the_session_untold() -> None:
    world = _World()
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]
    world.decisions.not_sent("s")
    world.start("s")
    world.end("s")
    assert world.after(SETTLE_S) == [("s", NoticeKind.FINISHED)]


@pytest.mark.parametrize("seed", range(60))
def test_any_order_of_events_keeps_the_promises(seed: int) -> None:
    """Told at most once until opened; never while busy; every new question told."""
    rng = random.Random(seed)
    world = _World()
    sessions = ["a", "b"]
    told_since_opened: set[str] = set()
    last_busy = dict.fromkeys(sessions, 0.0)
    screen_until = dict.fromkeys(sessions, 0.0)
    asked = 0
    for _ in range(300):
        session = rng.choice(sessions)
        event = rng.choice(
            [
                "start",
                "end",
                "child",
                "child_end",
                "ask",
                "open",
                "screen",
                "leave",
                "tick",
                "tick",
            ]
        )
        if event == "start":
            world.start(session)
        elif event == "end" and session in world.running:
            world.end(session, failed=rng.random() < 0.3)
            last_busy[session] = world.now
        elif event == "child":
            world.start_child(session)
        elif event == "child_end" and world.running_children.get(session):
            world.end_child(session)
            last_busy[session] = world.now
        elif event == "ask":
            asked += 1
            tell = world.decisions.question_asked(session, f"q{asked}")
            assert tell == (world.now >= screen_until[session])
        elif event == "open":
            world.decisions.session_opened(session)
            told_since_opened.discard(session)
        elif event == "screen":
            world.decisions.on_screen(session)
            screen_until[session] = world.now + ON_SCREEN_S
        elif event == "leave":
            world.decisions.left_screen(session)
            screen_until[session] = 0.0
        elif event == "tick":
            for name, _kind in world.after(rng.uniform(0.0, SETTLE_S)):
                assert name not in told_since_opened
                told_since_opened.add(name)
                assert name not in world.running
                assert not world.running_children.get(name)
                assert world.now >= screen_until[name]
                assert world.now - last_busy[name] >= SETTLE_S
    # A quiet end always gets told, whatever came before it.
    for name in sessions:
        world.decisions.left_screen(name)
        world.running_children[name] = 0
        world.decisions.session_opened(name)
        world.start(name)
        world.end(name)
    assert {name for name, _ in world.after(SETTLE_S)} == set(sessions)


class _Phone:
    """Stands in for ntfy: records what it was sent, and what was cleared."""

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str, str]] = []
        self.cleared: list[str] = []
        self.failure: str | None = None

    async def send(self, *, title: str, text: str, link: str, session_id: str) -> str | None:
        self.sent.append((title, text, link, session_id))
        return self.failure

    async def clear(self, session_id: str) -> str | None:
        self.cleared.append(session_id)
        return self.failure


class _Server:
    """Real stores and the real status publish, with a hand-moved clock."""

    def __init__(self, db_uri: str, *, owner: str | None = None) -> None:
        self.now = 0.0
        self.on = True
        self.owner = owner
        self.store = SqlAlchemyConversationStore(db_uri)
        self.projects = SqlAlchemyProjectStore(db_uri)
        self.settings = UserSettingsStore(db_uri)
        self.phone = _Phone()
        self.push = phone_push.PhonePush(
            self.phone,  # type: ignore[arg-type]
            owner=owner,
            settings=self.settings,
            conversations=self.store,
            projects=self.projects,
            enabled=lambda: self.on,
            clock=lambda: self.now,
        )

    def choose(self, **settings: object) -> None:
        wanted = {
            "filter": "all",
            "hold_for_background_work": False,
            "app_origin": _ORIGIN,
            **settings,
        }
        notices = PhoneNotices(**wanted)  # type: ignore[arg-type]
        self.settings.save_phone_notices(notices, user_id=self.owner)
        self.push.settings_changed(notices)

    async def settle(self) -> None:
        """Let queued events, store writes and sends finish."""
        for _ in range(3):
            await asyncio.wrap_future(session_live_state._executor.submit(lambda: None))
            await asyncio.sleep(0)
            await poll_until_async(lambda: not self.push._tasks, timeout_s=5.0)

    async def wait(self, seconds: float = SETTLE_S) -> list[tuple[str, str]]:
        """Move the clock, and return what was sent while it moved."""
        await self.settle()
        before = len(self.phone.sent)
        self.now += seconds
        self.push._tell_due()
        await self.settle()
        return [(title, session_id) for title, _, _, session_id in self.phone.sent[before:]]


def _publish(session_id: str, *statuses: str, **details: str) -> None:
    for status in statuses:
        session_helpers._publish_status(session_id, status, **details)  # type: ignore[arg-type]


@pytest_asyncio.fixture()
async def server(db_uri: str) -> AsyncIterator[_Server]:
    async with _running(_Server(db_uri)) as built:
        built.choose()
        yield built


@asynccontextmanager
async def _running(built: _Server) -> AsyncIterator[_Server]:
    _session_status_cache.clear()
    session_live_state.configure(built.store)
    phone_push.configure(built.push)
    try:
        yield built
    finally:
        await built.settle()
        phone_push.configure(None)
        await built.push.close()
        session_live_state.configure(None)
        _session_status_cache.clear()


@pytest.mark.asyncio
async def test_finished_failed_and_asking_sessions_each_tell_once(server: _Server) -> None:
    finished = server.store.create_conversation(title="a").id
    failed = server.store.create_conversation(title="b").id
    asking = server.store.create_conversation(title="c").id
    _publish(finished, "running", "idle")
    _publish(failed, "running", "failed")
    _publish(asking, "running")
    question = {"type": "response.elicitation_request", "elicitation_id": "q1"}
    pending_elicitations.record_publish(asking, dict(question))
    pending_elicitations.record_publish(asking, dict(question))
    await server.settle()
    assert [(title, sid) for title, _, _, sid in server.phone.sent] == [(_QUESTION, asking)]

    assert sorted(await server.wait()) == sorted([(_FINISHED, finished), (_FAILED, failed)])
    _publish(finished, "running", "idle")
    assert await server.wait() == []
    phone_push.session_opened(finished, None)
    _publish(finished, "running", "idle")
    assert await server.wait() == [(_FINISHED, finished)]


@pytest.mark.asyncio
async def test_a_question_restored_after_a_restart_is_not_told(server: _Server) -> None:
    session = server.store.create_conversation(title="a").id
    pending_elicitations.restore(
        session, {"type": "response.elicitation_request", "elicitation_id": "q1"}
    )
    assert await server.wait() == []


@pytest.mark.asyncio
async def test_a_lead_with_a_running_child_waits_for_it(server: _Server) -> None:
    lead = server.store.create_conversation(title="lead").id
    child = server.store.create_conversation(
        kind="sub_agent", title="worker", parent_conversation_id=lead
    ).id
    _publish(lead, "running")
    _publish(child, "running")
    await server.settle()
    _publish(lead, "idle")
    assert await server.wait() == []

    _publish(child, "idle")
    assert await server.wait() == [(_FINISHED, lead)]


@pytest.mark.asyncio
@pytest.mark.parametrize("origin", ["runner_offline_sweep", "runner_disconnected_mid_turn"])
async def test_a_host_dropping_with_running_sessions_tells_nothing(
    server: _Server, origin: str
) -> None:
    sessions = [server.store.create_conversation(title=f"s{n}").id for n in range(3)]
    child = server.store.create_conversation(
        kind="sub_agent", title="worker", parent_conversation_id=sessions[0]
    ).id
    _publish(child, "running")
    for session in sessions:
        _publish(session, "running")
    await server.settle()
    _publish(sessions[0], "idle")
    for session in [child, *sessions]:
        _publish(session, "failed", failure_origin=origin)
    assert await server.wait() == []


@pytest.mark.asyncio
async def test_a_stopped_session_tells_nothing(server: _Server) -> None:
    session = server.store.create_conversation(title="a").id
    _publish(session, "running")
    session_helpers._publish_status(session, "idle", persist_live_status=False)
    assert await server.wait() == []


def _archive(server: _Server, session: str) -> None:
    server.store.update_conversation(session, archived=True)


def _make_side_chat(server: _Server, session: str) -> None:
    server.store.set_labels(session, {SIDE_CHAT_LABEL_KEY: "1"})


def _mute(server: _Server, session: str) -> None:
    server.store.set_labels(session, {muted_label_key(None): "1"})


def _mute_project(server: _Server, session: str) -> None:
    project = server.projects.create("a" * 32, "Quiet", user_id=None, config={"muted": True})
    server.store.set_conversation_project(session, project.id)


def _turn_phone_off(server: _Server, session: str) -> None:
    server.choose(filter="off")


def _turn_notices_off(server: _Server, session: str) -> None:
    server.settings.save_phone_notices(None, user_id=None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "silence",
    [_archive, _make_side_chat, _mute, _mute_project, _turn_phone_off, _turn_notices_off],
)
async def test_silenced_sessions_tell_nothing(
    server: _Server, silence: Callable[[_Server, str], None]
) -> None:
    session = server.store.create_conversation(title="a").id
    silence(server, session)
    _publish(session, "running")
    pending_elicitations.record_publish(
        session, {"type": "response.elicitation_request", "elicitation_id": "q1"}
    )
    pending_elicitations.resolve(session, "q1")
    _publish(session, "idle")
    assert await server.wait() == []
    assert server.phone.sent == []


@pytest.mark.asyncio
async def test_the_questions_filter_drops_turn_ends_only(server: _Server) -> None:
    server.choose(filter="questions")
    session = server.store.create_conversation(title="a").id
    _publish(session, "running", "idle")
    assert await server.wait() == []
    pending_elicitations.record_publish(
        session, {"type": "response.elicitation_request", "elicitation_id": "q1"}
    )
    await server.settle()
    assert [title for title, _, _, _ in server.phone.sent] == [_QUESTION]


@pytest.mark.asyncio
async def test_an_owner_who_waits_for_background_work_hears_when_it_ends(server: _Server) -> None:
    server.choose(hold_for_background_work=True)
    session = server.store.create_conversation(title="a").id
    server.store.set_background_work_running(session, True)
    _publish(session, "running", "idle")
    assert await server.wait() == []

    session_helpers._set_background_work_running(session, False)
    assert await server.wait() == [(_FINISHED, session)]
    assert await server.wait() == []


@pytest.mark.asyncio
async def test_stopping_or_cleaning_up_a_child_tells_nothing(server: _Server) -> None:
    lead = server.store.create_conversation(title="lead").id
    stopped, never_ran = (
        server.store.create_conversation(
            kind="sub_agent", title=title, parent_conversation_id=lead
        ).id
        for title in ("stopped", "never ran")
    )
    _publish(stopped, "running")
    await server.settle()
    session_helpers._publish_status(stopped, "idle", persist_live_status=False)
    session_helpers._publish_status(never_ran, "idle", persist_live_status=False)
    _publish(never_ran, "failed")
    assert await server.wait() == []


@pytest.mark.asyncio
async def test_a_turn_held_for_background_work_is_told_by_a_later_one(server: _Server) -> None:
    server.choose(hold_for_background_work=True)
    session = server.store.create_conversation(title="a").id
    server.store.set_background_work_running(session, True)
    for _ in range(2):
        _publish(session, "running", "idle")
        assert await server.wait() == []

    _publish(session, "running")
    session_helpers._set_background_work_running(session, False)
    _publish(session, "idle")
    assert await server.wait() == [(_FINISHED, session)]
    assert await server.wait() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("holds", [False, True])
async def test_background_work_that_ends_after_the_turn_was_seen_is_told_only_on_request(
    server: _Server, holds: bool
) -> None:
    server.choose(hold_for_background_work=holds)
    session = server.store.create_conversation(title="a").id
    server.store.set_background_work_running(session, True)
    phone_push.on_screen(session, None, None)
    _publish(session, "running", "idle")
    assert await server.wait() == []
    phone_push.on_screen(session, session, None)
    await server.settle()
    phone_push.on_screen(None, session, None)
    assert server.phone.sent == []

    session_helpers._set_background_work_running(session, False)
    assert await server.wait() == ([(_FINISHED, session)] if holds else [])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("chosen", "scheme"),
    [({}, "omnigent"), ({"link": "app"}, "omnigent"), ({"link": "web"}, "https")],
)
async def test_a_notice_names_the_session_and_links_to_it(
    server: _Server, chosen: dict[str, object], scheme: str
) -> None:
    server.choose(**chosen)
    session = server.store.create_conversation(title="Fix the build").id
    _publish(session, "running", "idle")
    await server.wait()
    assert server.phone.sent == [
        (_FINISHED, "Fix the build", f"{scheme}://omnigent.example/c/{session}", session)
    ]
    assert server.push.record.last_sent_at is not None


@pytest.mark.asyncio
async def test_opening_a_session_clears_its_notice_once(server: _Server) -> None:
    session = server.store.create_conversation(title="a").id
    phone_push.session_opened(session, None)
    _publish(session, "running", "idle")
    await server.wait()
    assert server.phone.cleared == []
    phone_push.session_opened(session, None)
    phone_push.session_opened(session, None)
    await server.settle()
    assert server.phone.cleared == [session]


@pytest.mark.asyncio
async def test_a_dropped_notice_shows_and_the_next_turn_end_is_told(server: _Server) -> None:
    session = server.store.create_conversation(title="a").id
    server.phone.failure = "HTTP 403"
    _publish(session, "running", "idle")
    await server.wait()
    assert (server.push.record.last_sent_at, server.push.record.failure) == (None, "HTTP 403")

    server.phone.failure = None
    _publish(session, "running", "idle")
    assert await server.wait() == [(_FINISHED, session)]
    assert server.push.record.failure is None


@pytest.mark.asyncio
async def test_turning_notices_off_costs_nothing_from_then_on(server: _Server) -> None:
    session = server.store.create_conversation(title="a").id
    server.settings.save_phone_notices(None, user_id=None)
    server.push.settings_changed(None)
    _publish(session, "running", "idle")
    await server.settle()
    assert server.push._timer is None
    server.choose()
    _publish(session, "running", "idle")
    assert await server.wait() == [(_FINISHED, session)]


@pytest.mark.asyncio
async def test_only_the_configured_user_is_told_and_only_they_reset_it(db_uri: str) -> None:
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user in ("alice", "bob"):
        permissions.ensure_user(user)
    async with _running(_Server(db_uri, owner="alice")) as server:
        server.choose()
        session, bobs, unowned = (server.store.create_conversation(title=t).id for t in "abc")
        permissions.grant("alice", session, LEVEL_OWNER)
        permissions.grant("bob", session, LEVEL_READ)
        permissions.grant("bob", bobs, LEVEL_OWNER)
        permissions.grant("alice", bobs, LEVEL_READ)

        # Bob's screen is not Alice's.
        phone_push.on_screen(session, None, "bob")
        for each in (session, bobs, unowned):
            _publish(each, "running", "idle")
        assert await server.wait() == [(_FINISHED, session)]

        phone_push.session_opened(session, "bob")
        _publish(session, "running", "idle")
        assert await server.wait() == []
        phone_push.session_opened(session, "alice")
        _publish(session, "running", "idle")
        assert await server.wait() == [(_FINISHED, session)]


@pytest.mark.parametrize(
    ("origin", "host"),
    [
        ("https://omnigent.example", "omnigent.example"),
        ("https://omnigent.example:8443/", "omnigent.example:8443"),
        ("http://localhost:6767", "localhost:6767"),
        ("http://[::1]:6767", "[::1]:6767"),
        ("http://192.168.1.5:6767", None),
        ("https://localhost", None),
        ("https://user@omnigent.example", None),
        ("https://omnigent.example/base", None),
        ("https://omnigent.example:port", None),
        ("omnigent.example", None),
    ],
)
def test_a_link_is_made_only_for_an_address_the_app_can_open(
    origin: str, host: str | None
) -> None:
    if host is None:
        for link in ("app", "web"):
            with pytest.raises(ValueError, match="can only open links"):
                phone_push.session_link(origin, "abc", link)
    else:
        assert phone_push.session_link(origin, "abc", "app") == f"omnigent://{host}/c/abc"
        page = f"{origin.removesuffix('/')}/c/abc"
        assert phone_push.session_link(origin, "abc", "web") == page
