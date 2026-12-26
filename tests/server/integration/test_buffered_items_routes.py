"""Server-side buffered-item recording and consume-route tests."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner.identity import RUNNER_TUNNEL_TOKEN_HEADER, token_bound_runner_id
from omnigent.server.buffered_items import buffered_item_ids_from_labels, record_buffered_item_id
from omnigent.stores.conversation_store import BUFFERED_ITEM_LABEL_PREFIX
from tests.server.helpers import create_test_agent


def _stub_runner_with_responses(
    monkeypatch: pytest.MonkeyPatch,
    responses: list[tuple[int, dict[str, Any]]],
    forwarded: list[dict[str, Any]],
) -> httpx.AsyncClient:
    """Answer forwarded runner /events calls sequentially from ``responses``."""
    queue = list(responses)

    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/events"):
            forwarded.append(json.loads(request.content))
            status, payload = queue.pop(0) if queue else (202, {"status": "accepted"})
            return httpx.Response(status, json=payload)
        return httpx.Response(201, json={"status": "ok"})

    fake_runner = httpx.AsyncClient(
        transport=httpx.MockTransport(handle),
        base_url="http://runner",
    )

    async def get_runner_client(*_: Any, **__: Any) -> httpx.AsyncClient:
        return fake_runner

    monkeypatch.setattr("omnigent.server.routes.sessions._get_runner_client", get_runner_client)
    return fake_runner


@pytest.mark.asyncio
async def test_forward_event_records_buffered_item_label_on_202_buffered(
    app: FastAPI,
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Server persists omnigent.buffered_item.<id> only when runner answers 202 buffered."""
    forwarded: list[dict[str, Any]] = []
    fake_runner = _stub_runner_with_responses(
        monkeypatch,
        [
            (202, {"status": "buffered", "detail": "active turn will process it"}),
            (202, {"status": "accepted"}),
        ],
        forwarded,
    )
    try:
        agent = await create_test_agent(client)
        create = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
        assert create.status_code == 201, create.text
        session_id = create.json()["id"]

        buffered_resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "buffered message"}],
                },
            },
        )
        assert buffered_resp.status_code == 202, buffered_resp.text

        accepted_resp = await client.post(
            f"/v1/sessions/{session_id}/events",
            json={
                "type": "message",
                "data": {
                    "role": "user",
                    "content": [{"type": "input_text", "text": "accepted message"}],
                },
            },
        )
        assert accepted_resp.status_code == 202, accepted_resp.text
    finally:
        await fake_runner.aclose()

    assert len(forwarded) == 2
    buffered_item_id = forwarded[0]["persisted_item_id"]
    accepted_item_id = forwarded[1]["persisted_item_id"]

    conv = app.state.conversation_store.get_conversation(session_id)
    assert conv is not None
    assert buffered_item_ids_from_labels(conv.labels) == [buffered_item_id]
    assert f"{BUFFERED_ITEM_LABEL_PREFIX}{buffered_item_id}" in conv.labels
    assert f"{BUFFERED_ITEM_LABEL_PREFIX}{accepted_item_id}" not in conv.labels


@pytest.mark.asyncio
async def test_consume_buffered_items_route_authz_validation_and_clearing(
    app: FastAPI,
    client: httpx.AsyncClient,
) -> None:
    """Enforce bound runner authz, payload validation, and clearing on buffered_items/consume."""
    agent = await create_test_agent(client)
    create = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert create.status_code == 201, create.text
    session_id = create.json()["id"]

    bound_token = "bound-runner-token-test"
    wrong_token = "other-runner-token-test"
    bound_runner_id = token_bound_runner_id(bound_token)

    store = app.state.conversation_store
    assert store.set_runner_id(session_id, bound_runner_id)
    record_buffered_item_id(store, session_id, "item_a")
    record_buffered_item_id(store, session_id, "item_b")

    url = f"/v1/sessions/{session_id}/buffered_items/consume"

    # Missing runner auth header -> 403, labels untouched.
    no_auth = await client.post(url, json={"item_ids": ["item_a"]})
    assert no_auth.status_code == 403, no_auth.text
    assert buffered_item_ids_from_labels(store.get_conversation(session_id).labels) == [
        "item_a",
        "item_b",
    ]

    # Wrong / unbound runner token -> 403, labels untouched.
    wrong_auth = await client.post(
        url,
        json={"item_ids": ["item_a"]},
        headers={RUNNER_TUNNEL_TOKEN_HEADER: wrong_token},
    )
    assert wrong_auth.status_code == 403, wrong_auth.text
    assert buffered_item_ids_from_labels(store.get_conversation(session_id).labels) == [
        "item_a",
        "item_b",
    ]

    # Malformed JSON -> 422 (not 500), labels untouched.
    malformed = await client.post(
        url,
        content=b"{not valid json",
        headers={
            "Content-Type": "application/json",
            RUNNER_TUNNEL_TOKEN_HEADER: bound_token,
        },
    )
    assert malformed.status_code in (400, 422), malformed.text
    assert buffered_item_ids_from_labels(store.get_conversation(session_id).labels) == [
        "item_a",
        "item_b",
    ]

    # Invalid payload shape -> 422, labels untouched.
    invalid_payload = await client.post(
        url,
        json={"item_ids": "not-a-list"},
        headers={RUNNER_TUNNEL_TOKEN_HEADER: bound_token},
    )
    assert invalid_payload.status_code in (400, 422), invalid_payload.text
    assert buffered_item_ids_from_labels(store.get_conversation(session_id).labels) == [
        "item_a",
        "item_b",
    ]

    # Bound runner with valid payload -> 200 and clears only the requested item.
    ok = await client.post(
        url,
        json={"item_ids": ["item_a"]},
        headers={RUNNER_TUNNEL_TOKEN_HEADER: bound_token},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json() == {"cleared": 1}
    assert buffered_item_ids_from_labels(store.get_conversation(session_id).labels) == ["item_b"]
