"""``external_session_usage`` publishes the compaction window, and sizes Gemini's window."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server import server_config
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import (
    _LAST_CONTEXT_TOKENS_LABEL_KEY,
    _LAST_CONTEXT_WINDOW_LABEL_KEY,
)
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

_AGENT_ID = "0123456789abcdef0123456789abcdef"


@pytest.fixture
def published(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    from omnigent.server.routes import sessions as sessions_facade

    class _Recorder:
        def publish(self, _sid: str, event: dict[str, Any]) -> None:
            events.append(event)

    # Orchestration reaches ``session_stream`` through the facade at call time.
    monkeypatch.setattr(sessions_facade, "session_stream", _Recorder())
    monkeypatch.delenv("OMNIGENT_AUTOCOMPACT_TOKENS", raising=False)
    monkeypatch.delenv("OMNIGENT_COMPACTION_WINDOW_RATIO", raising=False)
    monkeypatch.setattr(server_config, "load_server_config", dict)
    server_config._cached_compaction_settings.cache_clear()
    yield events
    server_config._cached_compaction_settings.cache_clear()


async def _post(store: SqlAlchemyConversationStore, conv_id: str, data: dict[str, Any]) -> None:
    body = SessionEventInput(type="external_session_usage", data=data)
    await orchestration._persist_external_session_usage(conv_id, body, store)


@pytest.mark.asyncio
async def test_claude_style_window_report_publishes_compaction_window(
    db_uri: str, published: list[dict[str, Any]]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="c", agent_id=_AGENT_ID)
    await _post(store, conv.id, {"context_tokens": 640_000, "context_window": 1_000_000})
    (event,) = published
    assert event["context_tokens"] == 640_000
    assert event["context_window"] == 1_000_000
    assert event["compaction_window"] == 800_000


@pytest.mark.asyncio
async def test_gemini_fill_without_a_window_gets_one_from_the_model(
    db_uri: str, published: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("omnigent.llms.context_window.find_model_context_window", lambda _m: None)
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="g", agent_id=_AGENT_ID)
    await _post(store, conv.id, {"context_tokens": 50_000, "model": "Gemini 3.1 Pro (High)"})
    (event,) = published
    assert event["context_window"] == 1_000_000
    assert event["compaction_window"] == 800_000
    labels = store.get_conversation(conv.id).labels
    assert labels[_LAST_CONTEXT_TOKENS_LABEL_KEY] == "50000"
    assert labels[_LAST_CONTEXT_WINDOW_LABEL_KEY] == "1000000"


@pytest.mark.asyncio
async def test_a_known_window_is_not_replaced_by_the_model_fallback(
    db_uri: str, published: list[dict[str, Any]]
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="k", agent_id=_AGENT_ID)
    store.set_labels(conv.id, {_LAST_CONTEXT_WINDOW_LABEL_KEY: "200000"})
    await _post(store, conv.id, {"context_tokens": 10, "model": "gemini-3-pro"})
    (event,) = published
    assert "context_window" not in event  # tokens-only update leaves the cached window alone
    assert "compaction_window" not in event


@pytest.mark.asyncio
async def test_configured_ratio_and_cap_reach_the_event(
    db_uri: str, published: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="r", agent_id=_AGENT_ID)
    monkeypatch.setenv("OMNIGENT_COMPACTION_WINDOW_RATIO", "0.5")
    server_config._cached_compaction_settings.cache_clear()
    await _post(store, conv.id, {"context_tokens": 1, "context_window": 400_000})
    assert published[-1]["compaction_window"] == 200_000
    monkeypatch.setenv("OMNIGENT_AUTOCOMPACT_TOKENS", "120000")
    server_config._cached_compaction_settings.cache_clear()
    await _post(store, conv.id, {"context_tokens": 2, "context_window": 400_000})
    assert published[-1]["compaction_window"] == 120_000


@pytest.mark.asyncio
async def test_relay_session_usage_publishes_compaction_window(
    db_uri: str, published: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """An in-process harness turn (claude-sdk, openai-agents, pi) ships both windows."""
    monkeypatch.setattr(
        "omnigent.llms.context_window.get_model_context_window", lambda _m: 200_000
    )
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.create_conversation(title="relay", agent_id=_AGENT_ID)
    await orchestration._publish_relay_session_usage(
        conv.id,
        store,
        resp_usage={"context_tokens": 5_000, "model": "m1"},
        update_context_labels=True,
    )
    (event,) = [e for e in published if e.get("type") == "session.usage"]
    assert event["context_tokens"] == 5_000
    assert event["context_window"] == 200_000
    assert event["compaction_window"] == 160_000


def test_session_snapshot_carries_compaction_window(published: list[dict[str, Any]]) -> None:
    """A reconnecting client seeds the ring from the snapshot, so it carries both windows."""
    from omnigent.stores.conversation_store import Conversation

    conv = Conversation(
        id="s",
        root_conversation_id="s",
        parent_conversation_id=None,
        agent_id="a",
        created_at=0,
        updated_at=0,
    )
    with_window = orchestration._build_session_response(
        conv, [], "idle", context_window=1_000_000, last_total_tokens=1
    )
    assert with_window.context_window == 1_000_000
    assert with_window.compaction_window == 800_000
    unknown = orchestration._build_session_response(conv, [], "idle")
    assert unknown.context_window is None
    assert unknown.compaction_window is None
