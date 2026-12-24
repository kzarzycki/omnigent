"""Spans around session creation and a native message post."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

from tests._helpers.spans import (
    assert_no_text,
    child_names,
    install_span_exporter,
    spans_named,
)
from tests.server.helpers import create_test_agent

_PROMPT = "rotate the deploy key: marker-only prompt"


@pytest.mark.parametrize("runner_status", [202, 400], ids=["accepted", "rejected"])
async def test_session_create_and_native_message_span_trees(
    client: httpx.AsyncClient,
    app: Any,
    monkeypatch: pytest.MonkeyPatch,
    runner_status: int,
) -> None:
    from omnigent.runtime import pending_inputs
    from omnigent.server.routes import sessions as sessions_module

    pending_inputs.reset_for_tests()

    def _runner(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/events"):
            return httpx.Response(runner_status, json={})
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_runner), base_url="http://runner"
    ) as runner:
        monkeypatch.setattr(sessions_module, "_get_runner_client", AsyncMock(return_value=runner))
        monkeypatch.setattr(
            "omnigent.server.routes._sessions.orchestration._get_runner_client",
            AsyncMock(return_value=runner),
        )
        agent = await create_test_agent(
            client,
            name="claude-native-ui",
            executor={"type": "omnigent", "config": {"harness": "claude-native"}},
        )
        exporter = install_span_exporter(monkeypatch)
        created = await client.post(
            "/v1/sessions",
            json={
                "agent_id": agent["id"],
                "labels": {
                    "omnigent.ui": "terminal",
                    "omnigent.wrapper": "claude-code-native-ui",
                },
            },
        )
        assert created.status_code == 201, created.text
        session_id = created.json()["id"]
        try:
            await client.post(
                f"/v1/sessions/{session_id}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": _PROMPT}],
                    },
                },
            )
        finally:
            for pending in pending_inputs.snapshot_for(session_id):
                pending_inputs.resolve(session_id, pending["pending_id"])

    (create,) = spans_named(exporter, "api.session_create")
    assert (create.attributes or {})["session.id"] == session_id
    assert (create.attributes or {})["omnigent.outcome"] == "ok"

    (posted,) = spans_named(exporter, "api.message_post")
    assert (posted.attributes or {})["session.id"] == session_id
    assert (posted.attributes or {})["omnigent.harness"] == "claude-native"
    children = child_names(exporter, posted)
    assert {"api.db_read", "api.terminal_init", "tunnel.dispatch"} <= set(children)
    assert children.index("api.db_read") < children.index("tunnel.dispatch")
    (dispatch,) = spans_named(exporter, "tunnel.dispatch")
    expected = "ok" if runner_status == 202 else "rejected"
    assert (dispatch.attributes or {})["omnigent.outcome"] == expected
    assert_no_text(exporter, [_PROMPT])
