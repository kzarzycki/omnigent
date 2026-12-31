"""Server side of replacing an adopted runner on an older build once its session is idle."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import dataclass, field
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from omnigent.entities.conversation import Conversation, MessageData, NewConversationItem
from omnigent.host.frames import HostReplaceRunnerFrame
from omnigent.runner.routing import RoutedRunner
from omnigent.runtime import pending_elicitations, set_runner_router
from omnigent.server import stale_runner_replacement
from omnigent.server.routes import terminal_attach
from omnigent.server.routes._sessions import orchestration
from omnigent.server.stale_runner_replacement import (
    _BACKGROUND_PROBE_TIMEOUT_S,
    NO_ROUTE,
    ReplacementDeps,
    replace_stale_runner,
    server_replacement_deps,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

pytestmark = pytest.mark.asyncio

_HOST = "0" * 31 + "1"
_OLD = "runner-old"
_NEW = "runner-new"


@dataclass
class _FakeSessionMachinery:
    """Records launches, stops and resumes; the new runner connects unless told not to."""

    store: SqlAlchemyConversationStore
    new_runner_connects: bool = True
    queued: set[str] = field(default_factory=set)
    launched: list[str] = field(default_factory=list)
    stopped: list[tuple[str, str]] = field(default_factory=list)
    resumed: list[tuple[str, str | None]] = field(default_factory=list)
    on_new_runner_up: list[str] = field(default_factory=list)
    # What the old runner answers about background work; ``None`` is no answer.
    old_runner_background: bool | str | None = False
    background_starts_during_boot: bool = False
    asked_background: list[tuple[str, str | None]] = field(default_factory=list)
    # The old runner reports background work after the check, before the rebind.
    background_reported_before_rebind: bool = False
    told_lost_background_work: list[str] = field(default_factory=list)

    async def launch(self, conv: Conversation) -> tuple[str, str | None]:
        self.launched.append(conv.id)
        if self.background_reported_before_rebind:
            self.store.set_background_work_running(conv.id, True, runner_id=_OLD)
        self.store.replace_runner_id(conv.id, _NEW)
        return _NEW, None

    async def wait_connected(self, runner_id: str, timeout_s: float) -> bool:
        for session_id in self.on_new_runner_up:
            self.store.set_session_live_status(session_id, "running")
        if self.background_starts_during_boot:
            self.old_runner_background = True
        return self.new_runner_connects

    async def stop(self, session_id: str, host_id: str, runner_id: str, reason: str) -> bool:
        self.stopped.append((runner_id, reason))
        return True

    async def resume(self, conv: Conversation) -> None:
        self.resumed.append((conv.id, conv.runner_id))

    async def runner_background_work(self, conv: Conversation) -> bool | str | None:
        self.asked_background.append((conv.id, conv.runner_id))
        return self.old_runner_background

    async def resume_lost_background_work(self, session_id: str) -> bool:
        conv = self.store.get_conversation(session_id)
        if conv is None or conv.background_work_lost_at is None:
            return False
        self.told_lost_background_work.append(session_id)
        return True

    def deps(self) -> ReplacementDeps:
        return ReplacementDeps(
            store=self.store,
            launch=self.launch,
            wait_connected=self.wait_connected,
            is_connected=lambda runner_id: (
                runner_id == _OLD and (_OLD, "superseded") not in self.stopped
            ),
            stop=self.stop,
            resume=self.resume,
            status_of=lambda _session_id: None,
            has_queued_input=lambda session_id: session_id in self.queued,
            has_terminal_attach=terminal_attach.has_write_terminal_attach,
            runner_background_work=self.runner_background_work,
            resume_lost_background_work=self.resume_lost_background_work,
        )


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def machinery(store: SqlAlchemyConversationStore) -> _FakeSessionMachinery:
    return _FakeSessionMachinery(store)


def _bound_session(store: SqlAlchemyConversationStore) -> str:
    return store.create_conversation(host_id=_HOST, workspace="/ws", runner_id=_OLD).id


def _request(session_id: str) -> HostReplaceRunnerFrame:
    return HostReplaceRunnerFrame(
        request_id="req_1",
        runner_id=_OLD,
        session_id=session_id,
        runner_commit="old000000",
        host_commit="new111111",
    )


def _user_message(store: SqlAlchemyConversationStore, session_id: str) -> None:
    store.append(
        session_id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_seed",
                data=MessageData(role="user", content=[{"type": "input_text", "text": "hi"}]),
            )
        ],
    )


def _move_clock_past_owner_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Read the replacement's clock just past the owner-activity window from now."""
    later = time.time() + stale_runner_replacement.OWNER_ACTIVE_WINDOW_S + 60
    monkeypatch.setattr(stale_runner_replacement, "time", SimpleNamespace(time=lambda: later))


async def test_idle_session_resumes_on_a_new_runner_and_the_old_one_stops(
    store: SqlAlchemyConversationStore,
    machinery: _FakeSessionMachinery,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session_id = _bound_session(store)
    _user_message(store, session_id)
    # The owner's last message is older than the window.
    _move_clock_past_owner_window(monkeypatch)
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        host_id=_HOST,
        workspace="/ws",
        runner_id=_OLD,
    )

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("replaced", None)
    assert machinery.stopped == [(_OLD, "superseded")]
    assert machinery.resumed == [(session_id, _NEW)]
    bound = store.get_conversation(session_id)
    assert bound is not None and bound.runner_id == _NEW
    # The history stays on the session; only the runner changed.
    assert [item.type for item in store.list_items(session_id).data] == ["message"]
    moved = store.get_conversation(child.id)
    assert moved is not None and moved.runner_id == _NEW


async def test_running_turn_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    store.set_session_live_status(session_id, "running")

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "turn_running")
    assert machinery.launched == []


async def test_queued_turn_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    machinery.queued.add(session_id)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "turn_queued")
    assert machinery.launched == []


def _prompt(elicitation_id: str) -> dict[str, object]:
    return {
        "type": "response.elicitation_request",
        "elicitation_id": elicitation_id,
        "params": {"ask_user_question": {"questions": [{"question": "Ship it?"}]}},
    }


def _ask_question(store: SqlAlchemyConversationStore, session_id: str) -> None:
    """Open a ``sys_ask_user_question`` card: stored, indexed and counted."""
    store.add_open_question(session_id, "question_1", _prompt("question_1"))
    pending_elicitations.record_publish(session_id, _prompt("question_1"))
    store.set_pending_elicitation_count(session_id, pending_elicitations.count_for(session_id))


async def test_open_question_card_does_not_keep_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    _ask_question(store, session_id)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("replaced", None)
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert conv.runner_id == _NEW
    assert list(conv.open_questions) == ["question_1"]
    assert pending_elicitations.lookup("question_1", conversation_id=session_id) is not None


async def test_stored_question_card_not_yet_restored_does_not_keep_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    """After a server restart the card is in the store and the count, not the index."""
    session_id = _bound_session(store)
    store.add_open_question(session_id, "question_1", _prompt("question_1"))
    store.set_pending_elicitation_count(session_id, 1)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("replaced", None)


async def test_replaced_session_still_takes_the_answer_to_its_open_card(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    _ask_question(store, session_id)
    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())
    assert result.status == "replaced"
    posted: list[str] = []

    async def post_answer(text: str) -> None:
        posted.append(text)

    verdict = {"action": "accept", "content": {"Ship it?": "Yes"}}
    await orchestration._answer_question(session_id, "question_1", verdict, store, post_answer)

    assert posted == ["[answer to question_1] Ship it?: Yes"]
    conv = store.get_conversation(session_id)
    assert conv is not None
    assert conv.open_questions == {}


@pytest.mark.parametrize(
    ("indexed", "stored_count"),
    [
        # An approval parked here, its count not written yet: the card's own count hides it.
        pytest.param(True, 1, id="count_not_written"),
        # A child's approval mirrored by another replica: only the stored count has it.
        pytest.param(False, 2, id="stored_count_only"),
    ],
)
async def test_approval_next_to_a_question_card_keeps_the_runner(
    store: SqlAlchemyConversationStore,
    machinery: _FakeSessionMachinery,
    indexed: bool,
    stored_count: int,
) -> None:
    session_id = _bound_session(store)
    _ask_question(store, session_id)
    if indexed:
        pending_elicitations.record_publish(session_id, _prompt("elicit_1"))
    store.set_pending_elicitation_count(session_id, stored_count)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "pending_elicitation")
    assert machinery.launched == []


async def test_pending_elicitation_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    store.set_pending_elicitation_count(session_id, 1)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "pending_elicitation")
    assert machinery.launched == []


async def test_attached_interactive_terminal_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)

    with terminal_attach._counting_write_attach(session_id, read_only=False):
        result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())
    # A read-only viewer is not driving the session.
    with terminal_attach._counting_write_attach(session_id, read_only=True):
        assert not terminal_attach.has_write_terminal_attach(session_id)

    assert (result.status, result.reason) == ("skipped", "terminal_attached")
    assert machinery.launched == []


async def test_recent_owner_message_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    _user_message(store, session_id)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "owner_active")
    assert machinery.launched == []


async def test_new_runner_that_never_connects_keeps_the_old_one(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    machinery.new_runner_connects = False

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert result.status == "failed"
    assert result.reason == "the new runner did not connect; the old runner was kept"
    assert machinery.stopped == [(_NEW, "replacement_failed")]
    assert machinery.resumed == []
    bound = store.get_conversation(session_id)
    assert bound is not None and bound.runner_id == _OLD


async def test_turn_started_on_the_new_runner_during_boot_finishes_the_swap(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    # The launch already bound the session to the new runner, so this turn runs there.
    machinery.on_new_runner_up.append(session_id)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("replaced", None)
    assert machinery.stopped == [(_OLD, "superseded")]
    # The running turn is left alone rather than resumed over.
    assert machinery.resumed == []
    bound = store.get_conversation(session_id)
    assert bound is not None and bound.runner_id == _NEW and bound.live_status == "running"


async def test_sub_agent_turn_started_during_boot_keeps_the_old_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    child = store.create_conversation(
        kind="sub_agent",
        parent_conversation_id=session_id,
        host_id=_HOST,
        workspace="/ws",
        runner_id=_OLD,
    )
    machinery.on_new_runner_up.append(child.id)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "turn_running")
    assert machinery.stopped == [(_NEW, "replacement_failed")]
    for kept_id in (session_id, child.id):
        kept = store.get_conversation(kept_id)
        assert kept is not None and kept.runner_id == _OLD


async def test_stored_background_work_keeps_the_runner(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    store.set_background_work_running(session_id, True, runner_id=_OLD)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "background_work_running")
    assert machinery.launched == []


async def test_background_work_the_old_runner_reports_keeps_it(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    machinery.old_runner_background = True

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "background_work_running")
    assert machinery.launched == []
    assert machinery.asked_background == [(session_id, _OLD)]


async def test_background_work_reported_during_boot_rolls_back(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    # The server's copy of the flag lags; only the old runner knows yet.
    machinery.background_starts_during_boot = True

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("skipped", "background_work_running")
    assert machinery.stopped == [(_NEW, "replacement_failed")]
    # Both checks asked the old runner, not the newly bound one.
    assert machinery.asked_background == [(session_id, _OLD), (session_id, _OLD)]
    bound = store.get_conversation(session_id)
    assert bound is not None and bound.runner_id == _OLD


async def test_old_runner_that_cannot_answer_counts_as_busy(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    machinery.old_runner_background = None

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert result.status == "failed"
    assert result.reason == "the old runner did not report its background work"
    assert machinery.launched == []
    assert machinery.stopped == []


async def test_runner_without_the_background_route_falls_back_to_the_stored_flag(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    idle_id = _bound_session(store)
    machinery.old_runner_background = NO_ROUTE

    replaced = await replace_stale_runner(_HOST, _request(idle_id), machinery.deps())

    assert (replaced.status, replaced.reason) == ("replaced", None)
    assert machinery.stopped == [(_OLD, "superseded")]

    busy_id = _bound_session(store)
    store.set_background_work_running(busy_id, True, runner_id=_OLD)
    machinery.launched.clear()

    skipped = await replace_stale_runner(_HOST, _request(busy_id), machinery.deps())

    assert (skipped.status, skipped.reason) == ("skipped", "background_work_running")
    assert machinery.launched == []


async def test_swap_that_drops_unreported_background_work_resumes_the_session(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)
    # A runner built before the background-work route can only report through
    # the stored flag, and its report lands after the swap checked it.
    machinery.old_runner_background = NO_ROUTE
    machinery.background_reported_before_rebind = True

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert (result.status, result.reason) == ("replaced", None)
    assert machinery.stopped == [(_OLD, "superseded")]
    swapped = store.get_conversation(session_id)
    assert swapped is not None and swapped.runner_id == _NEW
    # The rebind dropped the flag but kept the loss, and the session is told.
    assert swapped.background_work_running is None
    assert swapped.background_work_lost_at is not None
    assert machinery.told_lost_background_work == [session_id]


async def test_swap_with_no_background_work_tells_the_session_nothing(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery
) -> None:
    session_id = _bound_session(store)

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert result.status == "replaced"
    swapped = store.get_conversation(session_id)
    assert swapped is not None and swapped.background_work_lost_at is None
    assert machinery.told_lost_background_work == []


@pytest.mark.parametrize("earlier_loss", [False, True], ids=["fresh", "earlier_loss_kept"])
async def test_rollback_to_a_connected_old_runner_clears_only_the_loss_its_launch_recorded(
    store: SqlAlchemyConversationStore, machinery: _FakeSessionMachinery, earlier_loss: bool
) -> None:
    session_id = _bound_session(store)
    if earlier_loss:
        # A loss from an earlier runner the session was not yet told about.
        store.set_background_work_running(session_id, True, runner_id=_OLD)
        store.set_background_work_running(
            session_id, False, runner_id=_OLD, unseen_since=2_000, lost_at=1_000
        )
    machinery.old_runner_background = NO_ROUTE
    machinery.background_reported_before_rebind = True
    machinery.new_runner_connects = False

    result = await replace_stale_runner(_HOST, _request(session_id), machinery.deps())

    assert result.status == "failed"
    assert result.reason == "the new runner did not connect; the old runner was kept"
    rolled_back = store.get_conversation(session_id)
    assert rolled_back is not None and rolled_back.runner_id == _OLD
    # The old runner still holds the work its launch's rebind recorded as lost.
    assert rolled_back.background_work_lost_at == (1_000 if earlier_loss else None)
    assert machinery.told_lost_background_work == []


class _MockRunnerRouter:
    """Mock runner router that returns a client with a configurable MockTransport."""

    def __init__(self, transport: httpx.MockTransport) -> None:
        self._transport = transport
        self._client: httpx.AsyncClient | None = None

    def client_for_session_control(
        self, conversation_id: str, *, conversation: Conversation | None = None
    ) -> RoutedRunner:
        if self._client is None:
            self._client = httpx.AsyncClient(
                transport=self._transport,
                base_url="http://runner",
                timeout=httpx.Timeout(_BACKGROUND_PROBE_TIMEOUT_S, read=None),
            )
        return RoutedRunner(runner_id="runner-old", client=self._client)


@pytest.fixture
def runner_router_reset() -> Iterator[None]:
    """Reset the global runner router before and after each test."""
    from omnigent.runtime import _globals

    prior_router = _globals._runner_router
    set_runner_router(None)
    yield
    set_runner_router(prior_router)


@pytest.fixture
def mock_conversation() -> Conversation:
    """Create a minimal conversation for testing."""
    return Conversation(
        id="conv_test_123",
        created_at=time.time(),
        updated_at=time.time(),
        root_conversation_id="conv_test_123",
        agent_id="agent_test_123",
        host_id="host_test_123",
        runner_id="runner-old",
    )


async def _make_background_work_probe(
    store: SqlAlchemyConversationStore,
    transport: httpx.MockTransport,
) -> tuple[Callable[[Conversation], Awaitable[bool | str | None]], MagicMock]:
    """Create the real runner_background_work function with a mock router."""
    mock_app = MagicMock()
    mock_permission_store = MagicMock()
    mock_host_registry = MagicMock()
    mock_tunnel_registry = MagicMock()

    # Set up the mock router
    router = _MockRunnerRouter(transport)
    set_runner_router(router)

    deps = server_replacement_deps(
        app=mock_app,
        store=store,
        permission_store=mock_permission_store,
        host_registry=mock_host_registry,
        tunnel_registry=mock_tunnel_registry,
    )
    return deps.runner_background_work, router


async def test_runner_background_work_404_returns_no_route(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """404 response maps to NO_ROUTE (runner built before the background-work route)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"error": "not found"})

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result == NO_ROUTE


async def test_runner_background_work_500_returns_busy(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """500 response maps to None (treated as busy by the caller)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"error": "internal error"})

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result is None


async def test_runner_background_work_timeout_returns_busy(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """Timeout maps to None (treated as busy by the caller)."""

    async def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.TimeoutException("Request timed out")

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result is None


async def test_runner_background_work_running_true_returns_true(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """{"running": true} maps to True."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"running": True})

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result is True


async def test_runner_background_work_running_false_returns_false(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """{"running": false} maps to False."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"running": False})

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result is False


async def test_runner_background_work_malformed_json_returns_busy(
    store: SqlAlchemyConversationStore,
    runner_router_reset: None,
    mock_conversation: Conversation,
) -> None:
    """Malformed JSON response maps to None (treated as busy by the caller)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not valid json")

    transport = httpx.MockTransport(handler)
    probe, _ = await _make_background_work_probe(store, transport)

    result = await probe(mock_conversation)
    assert result is None
