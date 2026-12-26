"""Tests for preserving buffered messages across runner restarts."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from omnigent.entities import Conversation
from omnigent.runner import create_runner_app
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.server.buffered_items import (
    buffered_item_ids_from_labels,
    clear_buffered_item_ids,
    is_buffered_forward_response,
    record_buffered_item_id,
)
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.stores.conversation_store import BUFFERED_ITEM_LABEL_PREFIX
from tests._helpers.polling import poll_until_async
from tests.budgets import budget
from tests.runner.conftest import (
    _FakeProcessManager,
    _NativeBlockingHarnessClient,
    _runner_client,
)

AGENT_ID = "ag_buffered_restart"
SESSION_ID = "conv_buffered_restart"


class _MockResp:
    def __init__(self, status_code: int = 200, payload: dict[str, Any] | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}

    def json(self) -> dict[str, Any]:
        return self._payload

    def raise_for_status(self) -> None:
        pass


class _BufferedHistoryServerClient:
    """Minimal server stub returning stored history and recording buffered-item acks."""

    def __init__(self, items: list[dict[str, Any]]) -> None:
        self._items = items
        self.consumed_calls: list[list[str]] = []

    async def get(self, url: str, **kwargs: Any) -> _MockResp:
        params = kwargs.get("params") or {}
        if url.rstrip("/").endswith("/items"):
            data = list(reversed(self._items)) if params.get("order") == "desc" else self._items
            return _MockResp(payload={"object": "list", "data": data, "has_more": False})
        return _MockResp(payload={})

    async def post(self, url: str, **kwargs: Any) -> _MockResp:
        if url.rstrip("/").endswith("/buffered_items/consume"):
            body = kwargs.get("json") or {}
            item_ids = list(body.get("item_ids") or [])
            self.consumed_calls.append(item_ids)
            return _MockResp(payload={"cleared": len(item_ids)})
        return _MockResp(payload={})

    async def patch(self, url: str, **kwargs: Any) -> _MockResp:
        del url, kwargs
        return _MockResp(payload={})


def _build_app(
    server_client: _BufferedHistoryServerClient,
    *,
    harness: str = "kimi",
) -> tuple[Any, _NativeBlockingHarnessClient]:
    spec = AgentSpec(
        spec_version=1,
        name="buffered-restart-test",
        executor=ExecutorSpec(type="omnigent", config={"harness": harness}),
    )
    gate = asyncio.Event()
    gate.set()
    harness_client = _NativeBlockingHarnessClient(gate)

    async def _resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        del agent_id, session_id
        return spec

    app = create_runner_app(
        process_manager=_FakeProcessManager(harness_client),  # type: ignore[arg-type]
        spec_resolver=_resolver,
        server_client=server_client,  # type: ignore[arg-type]
    )
    return app, harness_client


def _init_payload(buffered_item_ids: list[str] | None = None) -> dict[str, Any]:
    labels = {
        f"{BUFFERED_ITEM_LABEL_PREFIX}{item_id}": str(1000 + index)
        for index, item_id in enumerate(buffered_item_ids or [])
    }
    conv = Conversation(
        id=SESSION_ID,
        agent_id=AGENT_ID,
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id=SESSION_ID,
        labels=labels,
    )
    return build_runner_session_init_payload(conv, server_version="0.0.0-test")


@pytest.mark.asyncio
async def test_buffered_message_followed_by_assistant_output_runs_once_after_restart() -> None:
    items = [
        {
            "id": "msg_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "first"}],
        },
        {
            "id": "msg_buffered",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "buffered message"}],
        },
        {
            "id": "asst_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "answer to first"}],
        },
    ]
    server_client = _BufferedHistoryServerClient(items)
    app, harness_client = _build_app(server_client)

    async with _runner_client(app) as client:
        resp = await client.post("/v1/sessions", json=_init_payload(["msg_buffered"]))
        assert resp.status_code == 201, resp.text
        await poll_until_async(
            lambda: len(harness_client.posted_bodies) == 1 and not app.state.active_turns,
            timeout_s=budget(5),
        )

    assert harness_client.turn_latest_texts == ["buffered message"]
    assert server_client.consumed_calls == [["msg_buffered"]]


@pytest.mark.asyncio
async def test_consumed_buffered_message_is_not_run_again_after_restart() -> None:
    items = [
        {
            "id": "msg_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "first"}],
        },
        {
            "id": "msg_buffered",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "already consumed"}],
        },
        {
            "id": "asst_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "done"}],
        },
    ]
    server_client = _BufferedHistoryServerClient(items)
    app, harness_client = _build_app(server_client)

    async with _runner_client(app) as client:
        resp = await client.post("/v1/sessions", json=_init_payload([]))
        assert resp.status_code == 201, resp.text
        await asyncio.sleep(0.05)

    assert harness_client.posted_bodies == []
    assert server_client.consumed_calls == []


@pytest.mark.asyncio
async def test_multiple_buffered_messages_run_once_each_in_order() -> None:
    items = [
        {
            "id": "msg_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "first"}],
        },
        {
            "id": "msg_buf_1",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "buffered one"}],
        },
        {
            "id": "msg_buf_2",
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "buffered two"}],
        },
        {
            "id": "asst_1",
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "reply to first"}],
        },
    ]
    server_client = _BufferedHistoryServerClient(items)
    app, harness_client = _build_app(server_client, harness="kimi")

    async with _runner_client(app) as client:
        resp = await client.post("/v1/sessions", json=_init_payload(["msg_buf_1", "msg_buf_2"]))
        assert resp.status_code == 201, resp.text
        await poll_until_async(
            lambda: len(harness_client.posted_bodies) == 2 and not app.state.active_turns,
            timeout_s=budget(5),
        )

    assert harness_client.turn_latest_texts == ["buffered one", "buffered two"]
    assert server_client.consumed_calls == [["msg_buf_1"], ["msg_buf_2"]]


def test_server_buffered_item_label_helpers_round_trip() -> None:
    class _LabelStore:
        def __init__(self) -> None:
            self.labels: dict[str, str] = {}

        def set_labels(self, conversation_id: str, updates: dict[str, str]) -> None:
            del conversation_id
            self.labels.update(updates)

        def delete_label(self, conversation_id: str, key: str) -> None:
            del conversation_id
            self.labels.pop(key, None)

    store = _LabelStore()
    record_buffered_item_id(store, SESSION_ID, "item_a")  # type: ignore[arg-type]
    record_buffered_item_id(store, SESSION_ID, "item_b")  # type: ignore[arg-type]
    assert buffered_item_ids_from_labels(store.labels) == ["item_a", "item_b"]

    conv = Conversation(
        id=SESSION_ID,
        agent_id=AGENT_ID,
        runner_id="runner_test",
        created_at=0,
        updated_at=0,
        root_conversation_id=SESSION_ID,
        labels=dict(store.labels),
    )
    payload = build_runner_session_init_payload(conv, server_version="0.0.0-test")
    assert payload["session_init"]["buffered_item_ids"] == ["item_a", "item_b"]  # type: ignore[index]

    assert clear_buffered_item_ids(store, SESSION_ID, ["item_a"]) == 1  # type: ignore[arg-type]
    assert buffered_item_ids_from_labels(store.labels) == ["item_b"]

    assert is_buffered_forward_response(_MockResp(202, {"status": "buffered"})) is True
    assert is_buffered_forward_response(_MockResp(202, {"status": "accepted"})) is False
    assert is_buffered_forward_response(_MockResp(200, {"status": "buffered"})) is False
