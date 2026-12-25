"""A family alias stays an alias when it is saved, so the session follows the family."""

from __future__ import annotations

from unittest.mock import patch

import httpx
import pytest

from omnigent.harnesses.claude_native.main import resolve_claude_native_model_selection
from omnigent.models.claude_model_vocabulary import family_alias_for_model
from omnigent.server.routes._sessions import orchestration
from omnigent.server.smart_routing import RoutingResult
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests.server.helpers import FakeCaps, FakeRoutingClient, create_test_agent

pytestmark = pytest.mark.asyncio

ROWS = [
    {"id": "opus", "model": "system.ai.claude-opus-5"},
    {"id": "opus[1m]", "model": "system.ai.claude-opus-5[1m]"},
    {"id": "system.ai.claude-opus-4-8", "model": "system.ai.claude-opus-4-8"},
]


@pytest.mark.parametrize(
    ("model", "alias"),
    [
        ("system.ai.claude-opus-5", "opus"),
        ("databricks-claude-opus-5", "opus"),
        ("system.ai.claude-opus-5[1m]", "opus[1m]"),
        ("system.ai.claude-opus-4-8", None),
        ("system.ai.gpt-5-5", None),
    ],
)
async def test_alias_for_the_model_it_runs(model: str, alias: str | None) -> None:
    assert family_alias_for_model(model, ROWS) == alias


async def _session(client: httpx.AsyncClient, name: str, **fields: str) -> str:
    agent = await create_test_agent(client, name=name)
    response = await client.post(
        "/v1/sessions",
        json={
            "agent_id": agent["id"],
            "labels": {"omnigent.wrapper": "claude-code-native-ui"},
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    return response.json()["id"]


@pytest.mark.parametrize(
    ("routed", "saved"),
    [
        ("system.ai.claude-opus-5", "opus"),
        # Routed to an older version on purpose: no alias runs it, so it stays exact.
        ("system.ai.claude-opus-4-8", "system.ai.claude-opus-4-8"),
    ],
)
async def test_route_turn_saves_the_alias(
    client: httpx.AsyncClient, db_uri: str, routed: str, saved: str
) -> None:
    session_id = await _session(client, "route-alias", cost_control_mode_override="on")
    orchestration._model_options_cache[session_id] = ROWS
    router = FakeRoutingClient(RoutingResult(model=routed, rationale="sized"))
    try:
        with patch("omnigent.runtime._globals._caps", new=FakeCaps(routing_client=router)):
            response = await client.post(
                f"/v1/sessions/{session_id}/hooks/route-turn",
                json={"harness": "claude-native", "prompt": "refactor auth"},
            )
    finally:
        orchestration._model_options_cache.pop(session_id, None)
    assert response.status_code == 200, response.text
    # This turn still runs the exact model the router picked.
    assert response.json()["model"] == routed
    conv = SqlAlchemyConversationStore(db_uri).get_conversation(session_id)
    assert conv is not None and conv.model_override == saved


async def test_create_and_update_save_the_alias_a_launch_uses(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    session_id = await _session(client, "pick-alias", model_override="opus")
    created = store.get_conversation(session_id)
    assert created is not None and created.model_override == "opus"

    response = await client.patch(f"/v1/sessions/{session_id}", json={"model_override": "sonnet"})
    assert response.status_code == 200, response.text
    # What the terminal then reports it runs never replaces the pick.
    report = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_model_change", "data": {"model": "claude-sonnet-5"}},
    )
    assert report.status_code < 300, report.text
    updated = store.get_conversation(session_id)
    assert updated is not None
    assert (updated.model_override, updated.reported_model) == ("sonnet", "claude-sonnet-5")
    assert resolve_claude_native_model_selection(updated.model_override, None) == "sonnet"
