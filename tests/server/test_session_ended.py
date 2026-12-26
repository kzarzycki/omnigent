"""An archived ACP session tells its runner it ended; a cancel does not."""

from __future__ import annotations

import asyncio
import logging
import uuid
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.server import session_ended, session_live_state
from omnigent.server.routes import sessions as sessions_facade
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

pytestmark = [pytest.mark.asyncio, pytest.mark.filterwarnings("ignore")]

CONV = SimpleNamespace(id="s" * 32)


class _Runner:
    def __init__(self, status_code: int = 204) -> None:
        self.posts: list[tuple[str, dict[str, Any]]] = []
        self.status_code = status_code

    async def post(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
        self.posts.append((url, json))
        return httpx.Response(self.status_code)


@pytest.fixture
def runner(monkeypatch: pytest.MonkeyPatch) -> _Runner:
    fake = _Runner()

    async def client(*_args: object, **_kwargs: object) -> _Runner:
        return fake

    monkeypatch.setattr(sessions_facade, "_get_runner_client", client)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    return fake


async def test_an_acp_session_end_is_posted_to_its_runner(runner: _Runner) -> None:
    assert await session_ended.notify_session_ended(CONV) is True  # type: ignore[arg-type]
    assert runner.posts == [(f"/v1/sessions/{CONV.id}/events", {"type": "session_ended"})]


async def test_another_harness_is_not_told(runner: _Runner, monkeypatch) -> None:
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "claude-sdk")
    assert await session_ended.notify_session_ended(CONV) is False  # type: ignore[arg-type]
    assert runner.posts == []


async def test_no_runner_is_logged_and_not_raised(monkeypatch, caplog) -> None:
    async def gone(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", gone)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp")
    with caplog.at_level(logging.WARNING):
        assert await session_ended.notify_session_ended(CONV) is False  # type: ignore[arg-type]
    assert "no runner to tell" in caplog.text


async def test_an_unresolvable_harness_is_logged_and_not_told(runner, monkeypatch, caplog) -> None:
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: None)
    with caplog.at_level(logging.WARNING):
        assert await session_ended.notify_session_ended(CONV) is False  # type: ignore[arg-type]
    assert "harness could not be resolved" in caplog.text
    assert runner.posts == []


@pytest.mark.parametrize("failure", ["status", "transport"])
async def test_a_failed_notice_is_logged_and_not_raised(runner, caplog, failure) -> None:
    if failure == "status":
        runner.status_code = 503
    else:

        async def broken(*_args: object, **_kwargs: object) -> httpx.Response:
            raise httpx.ConnectError("down")

        runner.post = broken  # type: ignore[method-assign]
    with caplog.at_level(logging.WARNING):
        assert await session_ended.notify_session_ended(CONV) is False  # type: ignore[arg-type]
    assert caplog.records


async def test_the_archive_teardown_tells_the_runner_after_stopping_the_turn(
    db_uri: str, monkeypatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(workspace="/workspace")
    conversations.update_conversation(conv.id, archived=True)
    calls: list[str] = []

    async def stop_turn(*_args: object, **_kwargs: object) -> list[str]:
        calls.append("stop-turn")
        return []

    async def ended(told: Any, **_kwargs: object) -> bool:
        calls.append(f"ended:{told.id}")
        return True

    monkeypatch.setattr(sessions_facade, "_best_effort_stop", stop_turn)
    monkeypatch.setattr(orchestration, "notify_session_ended", ended)
    await orchestration._archive_stop(conv.id, conversations, None, None)
    assert calls == ["stop-turn", f"ended:{conv.id}"]


async def test_a_scheduled_run_archived_when_done_tells_the_runner(
    db_uri: str, monkeypatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        scheduled_task_id=uuid.uuid4().hex,
        name="check",
        prompt="p",
        rrule="FREQ=HOURLY",
        user_id=None,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        archive_when_done=True,
    )
    conv = conversations.create_conversation(title="check")
    tasks.create_run(uuid.uuid4().hex, task.id, "running", scheduled_at=0, conversation_id=conv.id)
    told: list[str] = []

    async def ended(archived: Any, **_kwargs: object) -> bool:
        told.append(archived.id)
        return True

    monkeypatch.setattr(session_live_state, "notify_session_ended", ended)
    session_live_state.configure(conversations, tasks)
    try:
        session_live_state.persist_scheduled_run_completion(conv.id, "succeeded")
        await asyncio.to_thread(session_live_state.submit("drain", lambda: None).result, 10)
        await asyncio.sleep(0.05)
    finally:
        session_live_state.configure(None)
    assert told == [conv.id]


def test_a_scheduled_run_archived_with_no_server_loop_is_logged(db_uri: str, caplog) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    task = tasks.create(
        scheduled_task_id=uuid.uuid4().hex,
        name="check",
        prompt="p",
        rrule="FREQ=HOURLY",
        user_id=None,
        agent_id=uuid.uuid4().hex,
        timezone="UTC",
        archive_when_done=True,
    )
    conv = conversations.create_conversation(title="check")
    tasks.create_run(uuid.uuid4().hex, task.id, "running", scheduled_at=0, conversation_id=conv.id)
    session_live_state.configure(conversations, tasks)
    try:
        with caplog.at_level(logging.WARNING):
            session_live_state.persist_scheduled_run_completion(conv.id, "succeeded")
            session_live_state.submit("drain", lambda: None).result(10)
    finally:
        session_live_state.configure(None)
    assert "no server loop to tell its runner" in caplog.text
    assert conversations.get_conversation(conv.id).archived


async def test_stop_remote_session_or_raise_fails_naming_cloud_session_when_runner_offline(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities.conversation import MessageData, NewConversationItem
    from omnigent.errors import OmnigentError

    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(workspace="/workspace")
    conversations.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    agent="claude-cloud",
                    content=[
                        {
                            "type": "output_text",
                            "text": "cloud session: https://claude.ai/code/session_01RemoteOffline99\n\nhello",
                        }
                    ],
                ),
            )
        ],
    )

    async def gone(*_args: object, **_kwargs: object) -> None:
        return None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", gone)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    with pytest.raises(OmnigentError) as exc_info:
        await session_ended.stop_remote_session_or_raise(conv, conversation_store=conversations)
    assert "session_01RemoteOffline99" in str(exc_info.value)
    assert "https://claude.ai/code/session_01RemoteOffline99" in str(exc_info.value)
    assert "offline" in str(exc_info.value)


async def test_stop_remote_session_or_raise_fails_naming_cloud_session_on_api_error(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.entities.conversation import MessageData, NewConversationItem
    from omnigent.errors import OmnigentError

    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(workspace="/workspace")
    conversations.append(
        conv.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    agent="claude-cloud",
                    content=[
                        {
                            "type": "output_text",
                            "text": "cloud session: https://claude.ai/code/session_01ApiError500\n\nhello",
                        }
                    ],
                ),
            )
        ],
    )

    class _FailingRunner:
        async def post(self, url: str, *, json: dict[str, Any], timeout: float) -> httpx.Response:
            return httpx.Response(502, json={"detail": "HTTP 500 from sessions API"})

    async def client(*_args: object, **_kwargs: object) -> _FailingRunner:
        return _FailingRunner()

    monkeypatch.setattr(sessions_facade, "_get_runner_client", client)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    with pytest.raises(OmnigentError) as exc_info:
        await session_ended.stop_remote_session_or_raise(conv, conversation_store=conversations)
    assert "session_01ApiError500" in str(exc_info.value)
    assert "HTTP 500 from sessions API" in str(exc_info.value)


def _create_cloud_child_with_parent(
    db_uri: str,
    conversations: SqlAlchemyConversationStore,
    *,
    parent_archived: bool = False,
    child_text: str = "cloud session: https://claude.ai/code/cse_01ChildCloud99\n\nhello",
) -> tuple[Any, Any, str]:
    from omnigent.entities.conversation import MessageData, NewConversationItem
    from omnigent.stores.host_store import HostStore

    host_id = uuid.uuid4().hex
    HostStore(db_uri).upsert_on_connect(host_id=host_id, user_id="test-user", name="ancestor")
    parent = conversations.create_conversation(
        workspace="/workspace",
        host_id=host_id,
        runner_id=uuid.uuid4().hex,
    )
    if parent_archived:
        parent = conversations.update_conversation(parent.id, archived=True)
    child = conversations.create_conversation(
        parent_conversation_id=parent.id,
        kind="sub_agent",
        runner_id=parent.runner_id,
    )
    conversations.append(
        child.id,
        [
            NewConversationItem(
                type="message",
                status="completed",
                response_id="resp_1",
                data=MessageData(
                    role="assistant",
                    agent="claude-cloud",
                    content=[{"type": "output_text", "text": child_text}],
                ),
            )
        ],
    )
    return parent, child, host_id


@pytest.mark.parametrize("parent_archived", [False, True])
async def test_child_cloud_session_wakes_ancestor_host_runner_and_stops(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, parent_archived: bool
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    parent, child, host_id = _create_cloud_child_with_parent(
        db_uri, conversations, parent_archived=parent_archived
    )
    assert child.host_id is None

    fake = _Runner()
    woke_sessions: list[str] = []
    initialized_sessions: list[str] = []

    async def gone(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_ensure_runner_connected(
        *, session_id: str, conv: Any, **_kwargs: object
    ) -> tuple[_Runner | None, Any]:
        woke_sessions.append(session_id)
        if conv.host_id == host_id:
            return fake, conv
        return None, conv

    async def fake_init(
        session_id: str, conv: Any, client: Any, *_args: object, **_kwargs: object
    ) -> bool:
        initialized_sessions.append(session_id)
        assert conv.id == child.id
        assert client is fake
        return True

    monkeypatch.setattr(sessions_facade, "_get_runner_client", gone)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    monkeypatch.setattr(sessions_facade, "ensure_runner_connected", fake_ensure_runner_connected)
    monkeypatch.setattr(sessions_facade, "_ensure_runner_session_initialized", fake_init)

    delivered = await session_ended.stop_remote_session_or_raise(
        child,
        conversation_store=conversations,
        app_state=SimpleNamespace(runner_session_initializer=None),
    )

    assert delivered is True
    assert woke_sessions == [parent.id]
    assert initialized_sessions == [child.id]
    assert fake.posts == [
        (
            f"/v1/sessions/{child.id}/events",
            {
                "type": "session_ended",
                "remote_session_id": "cse_01ChildCloud99",
                "require_stop": True,
            },
        )
    ]


async def test_sub_agent_without_cloud_session_archives_with_no_runner(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    _, child, _ = _create_cloud_child_with_parent(
        db_uri,
        conversations,
        child_text="Finished checking files inside the parent cloud session.",
    )
    wake_called = False

    async def gone(*_args: object, **_kwargs: object) -> None:
        return None

    async def fake_ensure_runner_connected(**_kwargs: object) -> tuple[None, Any]:
        nonlocal wake_called
        wake_called = True
        return None, None

    monkeypatch.setattr(sessions_facade, "_get_runner_client", gone)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    monkeypatch.setattr(sessions_facade, "ensure_runner_connected", fake_ensure_runner_connected)

    delivered = await session_ended.stop_remote_session_or_raise(
        child,
        conversation_store=conversations,
        app_state=SimpleNamespace(runner_session_initializer=None),
    )

    assert delivered is False
    assert wake_called is False


async def test_child_cloud_session_fails_when_ancestor_host_is_offline(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    conversations = SqlAlchemyConversationStore(db_uri)
    parent, child, _ = _create_cloud_child_with_parent(db_uri, conversations)
    woke_sessions: list[str] = []

    async def gone(*_args: object, **_kwargs: object) -> None:
        return None

    async def offline_ensure_runner_connected(
        *, session_id: str, conv: Any, **_kwargs: object
    ) -> tuple[None, Any]:
        woke_sessions.append(session_id)
        return None, conv

    monkeypatch.setattr(sessions_facade, "_get_runner_client", gone)
    monkeypatch.setattr(sessions_facade, "_resolve_harness", lambda *a, **k: "acp:claude-cloud")
    monkeypatch.setattr(
        sessions_facade, "ensure_runner_connected", offline_ensure_runner_connected
    )

    with pytest.raises(OmnigentError) as exc_info:
        await session_ended.stop_remote_session_or_raise(
            child,
            conversation_store=conversations,
            app_state=SimpleNamespace(runner_session_initializer=None),
        )

    assert woke_sessions == [parent.id]
    assert exc_info.value.code == ErrorCode.RUNNER_UNAVAILABLE
    assert "cse_01ChildCloud99" in str(exc_info.value)
    assert "bridge runner is offline; the remote session may still be running" in str(
        exc_info.value
    )
