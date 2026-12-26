"""Server side of an idle outdated host's automatic update."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnigent.entities.conversation import Conversation
from omnigent.host.frames import (
    CAP_SELF_UPDATE,
    HostHelloFrame,
    HostUpdateFrame,
    decode_host_frame,
)
from omnigent.server.host_auto_update import RETRY_AFTER_S, auto_update_host
from omnigent.server.host_registry import HostConnection, HostRegistry
from omnigent.server.stale_runner_replacement import NO_ROUTE, ReplacementDeps
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

pytestmark = pytest.mark.asyncio

_HOST = "0" * 31 + "1"
_RUNNER = "runner-1"
_TARGET = "c25ddceb8000000000000000000000000000000f"  # pragma: allowlist secret
_OLD_COMMIT = "1a2b3c4d5"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _deploy_target(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_DEPLOY_COMMIT", _TARGET)
    monkeypatch.delenv("OMNIGENT_MIN_HOST_VERSION", raising=False)


@pytest.fixture
def store(db_uri: str) -> SqlAlchemyConversationStore:
    return SqlAlchemyConversationStore(db_uri)


@pytest.fixture
def registry() -> HostRegistry:
    return HostRegistry()


def _connect(
    registry: HostRegistry, *, commit: str = _OLD_COMMIT, capabilities: list[str] | None = None
) -> HostConnection:
    return registry.register(
        _HOST,
        MagicMock(),
        HostHelloFrame(
            version="0.24.0",
            frame_protocol_version=1,
            name="laptop",
            commit=commit,
            capabilities=[CAP_SELF_UPDATE] if capabilities is None else capabilities,
        ),
        owner=None,
    )


def _deps(store: SqlAlchemyConversationStore, **overrides: Any) -> ReplacementDeps:
    """Idle session state; the parts only a runner replacement calls stay unused."""
    fields: dict[str, Any] = {
        "store": store,
        "launch": AsyncMock(),
        "wait_connected": AsyncMock(),
        "is_connected": MagicMock(),
        "stop": AsyncMock(),
        "resume": AsyncMock(),
        "status_of": lambda _session_id: None,
        "has_queued_input": lambda _session_id: False,
        "has_terminal_attach": lambda _session_id: False,
        "runner_background_work": AsyncMock(return_value=False),
    }
    return ReplacementDeps(**{**fields, **overrides})


def _session(store: SqlAlchemyConversationStore, runner_id: str = _RUNNER) -> str:
    return store.create_conversation(host_id=_HOST, workspace="/ws", runner_id=runner_id).id


def _sent_update(conn: HostConnection) -> HostUpdateFrame | None:
    if conn.outbound_queue.empty():
        return None
    queued = conn.outbound_queue.get_nowait()
    assert queued is not None
    frame = decode_host_frame(queued.data)
    assert isinstance(frame, HostUpdateFrame)
    return frame


@pytest.mark.parametrize("background_work", [False, NO_ROUTE], ids=["none", "older-runner"])
async def test_idle_outdated_host_is_told_to_update_and_shows_it(
    store: SqlAlchemyConversationStore, registry: HostRegistry, background_work: bool | str
) -> None:
    conn = _connect(registry)
    session_id = _session(store)
    # An answered-later question card or a recent message is not a running turn.
    store.add_open_question(session_id, "question_1", {"type": "response.elicitation_request"})
    deps = _deps(store, runner_background_work=AsyncMock(return_value=background_work))

    assert await auto_update_host(registry, _HOST, [_RUNNER], deps) is None

    frame = _sent_update(conn)
    progress = registry.update_progress(_HOST)
    assert frame is not None and frame.target == _TARGET
    assert progress is not None
    assert (progress["state"], progress["request_id"]) == ("updating", frame.request_id)


def _running(store: SqlAlchemyConversationStore, session_id: str) -> dict[str, Any]:
    store.set_session_live_status(session_id, "running")
    return {}


def _just_started(_store: SqlAlchemyConversationStore, session_id: str) -> dict[str, Any]:
    return {"status_of": {session_id: "running"}.get}


def _stored_background_work(store: SqlAlchemyConversationStore, session_id: str) -> dict[str, Any]:
    store.set_background_work_running(session_id, True, runner_id="runner-2")
    return {}


def _reported_background_work(_store: object, _session_id: str) -> dict[str, Any]:
    return {"runner_background_work": AsyncMock(return_value=True)}


def _silent_runner(_store: object, _session_id: str) -> dict[str, Any]:
    return {"runner_background_work": AsyncMock(return_value=None)}


def _queued(_store: object, session_id: str) -> dict[str, Any]:
    return {"has_queued_input": lambda queued_id: queued_id == session_id}


def _permission_prompt(store: SqlAlchemyConversationStore, session_id: str) -> dict[str, Any]:
    store.set_pending_elicitation_count(session_id, 1)
    return {}


def _open_terminal(_store: object, session_id: str) -> dict[str, Any]:
    return {"has_terminal_attach": lambda attached_id: attached_id == session_id}


@pytest.mark.parametrize(
    ("make_busy", "reason"),
    [
        (_running, "turn_running"),
        (_just_started, "turn_running"),
        (_stored_background_work, "background_work_running"),
        (_reported_background_work, "background_work_running"),
        (_silent_runner, "the old runner did not report its background work"),
        (_queued, "turn_queued"),
        (_permission_prompt, "pending_elicitation"),
        (_open_terminal, "terminal_attached"),
    ],
)
async def test_host_with_one_busy_session_waits(
    store: SqlAlchemyConversationStore,
    registry: HostRegistry,
    make_busy: Callable[[SqlAlchemyConversationStore, str], dict[str, Any]],
    reason: str,
) -> None:
    conn = _connect(registry)
    _session(store)
    # The busy session is on the second runner: every runner is looked at.
    deps = _deps(store, **make_busy(store, _session(store, "runner-2")))

    assert await auto_update_host(registry, _HOST, [_RUNNER, "runner-2"], deps) == reason

    assert _sent_update(conn) is None
    assert registry.update_progress(_HOST) is None
    if make_busy not in (_reported_background_work, _silent_runner):
        # What the server knows already spares the runners a question at every check.
        deps.runner_background_work.assert_not_awaited()  # type: ignore[attr-defined]


async def test_turn_started_while_the_runners_answer_stops_the_update(
    store: SqlAlchemyConversationStore, registry: HostRegistry
) -> None:
    conn = _connect(registry)
    session_id = _session(store)

    async def turn_starts_meanwhile(_conv: Conversation) -> bool:
        store.set_session_live_status(session_id, "running")
        return False

    deps = _deps(store, runner_background_work=turn_starts_meanwhile)

    assert await auto_update_host(registry, _HOST, [_RUNNER], deps) == "turn_running"
    assert _sent_update(conn) is None


async def test_click_or_reconnect_while_the_runners_answer_starts_no_second_update(
    store: SqlAlchemyConversationStore, registry: HostRegistry
) -> None:
    conn = _connect(registry)
    _session(store)
    clicked = {"state": "updating", "target": _TARGET[:9], "request_id": "r1", "at": time.time()}

    async def clicked_meanwhile(_conv: Conversation) -> bool:
        registry.record_update_progress(_HOST, clicked)
        return False

    deps = _deps(store, runner_background_work=clicked_meanwhile)
    assert await auto_update_host(registry, _HOST, [_RUNNER], deps) == "already_updating"
    assert registry.update_progress(_HOST) == clicked
    registry.clear_update_progress(_HOST)

    async def reconnects_meanwhile(_conv: Conversation) -> bool:
        _connect(registry)
        return False

    deps = _deps(store, runner_background_work=reconnects_meanwhile)
    assert await auto_update_host(registry, _HOST, [_RUNNER], deps) == "host_offline"
    assert registry.update_progress(_HOST) is None
    assert conn is not registry.get(_HOST)


async def test_host_that_needs_no_update_or_cannot_run_one_is_left_alone(
    store: SqlAlchemyConversationStore, registry: HostRegistry
) -> None:
    deps = _deps(store)
    assert await auto_update_host(registry, _HOST, [], deps) == "host_offline"

    current = _connect(registry, commit=_TARGET[:9])
    assert await auto_update_host(registry, _HOST, [], deps) == "up_to_date"
    assert _sent_update(current) is None

    without_updater = _connect(registry, capabilities=[])
    assert await auto_update_host(registry, _HOST, [], deps) == "no_updater"
    assert _sent_update(without_updater) is None


@pytest.mark.parametrize("state", ["failed", "finished"])
async def test_update_that_did_not_land_is_retried_only_after_a_pause(
    store: SqlAlchemyConversationStore, registry: HostRegistry, state: str
) -> None:
    conn = _connect(registry)
    ended = {"state": state, "target": _TARGET[:9], "request_id": "r1"}
    registry.record_update_progress(_HOST, {**ended, "at": time.time() - RETRY_AFTER_S + 60})

    assert await auto_update_host(registry, _HOST, [], _deps(store)) == "tried_recently"
    assert _sent_update(conn) is None

    registry.record_update_progress(_HOST, {**ended, "at": time.time() - RETRY_AFTER_S - 1})
    assert await auto_update_host(registry, _HOST, [], _deps(store)) is None
    assert _sent_update(conn) is not None


async def test_new_target_is_tried_without_the_pause(
    store: SqlAlchemyConversationStore, registry: HostRegistry
) -> None:
    conn = _connect(registry)
    registry.record_update_progress(
        _HOST,
        {"state": "failed", "target": "0ldtarget", "request_id": "r1", "at": time.time()},
    )

    assert await auto_update_host(registry, _HOST, [], _deps(store)) is None
    assert _sent_update(conn) is not None


async def test_restart_that_missed_the_target_does_not_loop(
    store: SqlAlchemyConversationStore, registry: HostRegistry
) -> None:
    """A host whose updater restarted it on the old build is not restarted at every check."""
    registry.record_update_progress(
        _HOST,
        {
            "state": "updating",
            "target": _TARGET[:9],
            "request_id": "r1",
            "at": time.time() - 5,
        },
    )
    conn = _connect(registry)

    assert await auto_update_host(registry, _HOST, [], _deps(store)) == "tried_recently"

    assert _sent_update(conn) is None
    progress = registry.update_progress(_HOST)
    assert progress is not None and progress["state"] == "failed"


async def test_connection_lost_at_the_start_keeps_no_progress(
    store: SqlAlchemyConversationStore, registry: HostRegistry, monkeypatch: pytest.MonkeyPatch
) -> None:
    _connect(registry)
    monkeypatch.setattr(registry, "send_text", MagicMock(side_effect=ConnectionError))

    assert await auto_update_host(registry, _HOST, [], _deps(store)) == "host_offline"
    assert registry.update_progress(_HOST) is None
