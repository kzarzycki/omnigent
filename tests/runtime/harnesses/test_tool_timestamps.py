"""Tests for consistent tool-call start and completion timestamps across harnesses."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.testclient import TestClient
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, NumberDataPoint
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from omnigent.entities.conversation import FunctionCallData, FunctionCallOutputData
from omnigent.harnesses.antigravity_native.steps import map_step_to_events
from omnigent.harnesses.claude_native.bridge import (
    _assistant_transcript_items_from_entry,
    _user_transcript_items_from_entry,
)
from omnigent.harnesses.claude_native.forwarder import _external_conversation_item_event
from omnigent.harnesses.codex_native.forwarder import (
    _CodexForwarderState,
    _post_tool_call_item,
    _post_tool_item,
)
from omnigent.inner.acp_executor import AcpAgentConfig, AcpExecutor
from omnigent.inner.executor import ToolCallComplete, ToolCallRequest, ToolCallStatus
from omnigent.runtime import activity_metrics, telemetry
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter
from omnigent.runtime.harnesses._scaffold import TurnContext
from omnigent.server.routes._sessions.helpers import (
    _extract_persistent_item_from_sse,
    _parse_external_conversation_item,
)
from omnigent.server.routes._sessions.orchestration import _observe_burn_rate_tool_call
from omnigent.server.routes.sessions.routes_events import register_events_routes
from omnigent.server.routes.sessions.routes_items import register_items_routes
from omnigent.server.schemas import SessionEventInput
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _load_claude_cloud_acp() -> Any:
    script = (
        Path(__file__).resolve().parents[3] / "integrations/claude-cloud-acp/claude_cloud_acp.py"
    )
    spec = importlib.util.spec_from_file_location("claude_cloud_acp_test_mod", script)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def test_function_call_entities_omit_none_timestamps_and_serialize_when_set() -> None:
    call_without = FunctionCallData(agent="a", name="Bash", arguments="{}", call_id="c1")
    assert "started_at" not in call_without.model_dump(by_alias=True)

    out_without = FunctionCallOutputData(call_id="c1", output="ok")
    dumped_out = out_without.model_dump(by_alias=True)
    assert "started_at" not in dumped_out and "completed_at" not in dumped_out

    call_with = FunctionCallData(
        agent="a", name="Bash", arguments="{}", call_id="c2", started_at=1000.25
    )
    assert call_with.model_dump(by_alias=True)["started_at"] == 1000.25

    out_with = FunctionCallOutputData(
        call_id="c2", output="ok", started_at=1000.25, completed_at=1004.75
    )
    dumped = out_with.model_dump(by_alias=True)
    assert dumped["started_at"] == 1000.25
    assert dumped["completed_at"] == 1004.75


def test_executor_adapter_attaches_tool_start_and_completion_timestamps() -> None:
    adapter = ExecutorAdapter(executor_factory=lambda: AsyncMock())
    ctx = TurnContext(
        response_id="resp_1",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        session_id="sess_1",
    )

    adapter._translate_event(
        ToolCallRequest(
            name="Bash",
            args={"command": "echo hi"},
            metadata={"call_id": "call_obs_1", "internally_executed": True},
            started_at=1700000000.5,
        ),
        ctx,
    )
    adapter._translate_event(
        ToolCallComplete(
            name="Bash",
            status=ToolCallStatus.SUCCESS,
            result="hi",
            metadata={"call_id": "call_obs_1"},
            completed_at=1700000003.75,
        ),
        ctx,
    )

    emitted: list[dict[str, Any]] = []
    while not ctx._event_queue.empty():
        evt = ctx._event_queue.get_nowait()
        if hasattr(evt, "item"):
            emitted.append(evt.item)

    assert len(emitted) == 3
    assert emitted[0]["type"] == "function_call"
    assert emitted[0]["status"] == "in_progress"
    assert emitted[0]["started_at"] == 1700000000.5

    assert emitted[1]["type"] == "function_call"
    assert emitted[1]["status"] == "completed"
    assert emitted[1]["started_at"] == 1700000000.5

    assert emitted[2]["type"] == "function_call_output"
    assert emitted[2]["started_at"] == 1700000000.5
    assert emitted[2]["completed_at"] == 1700000003.75


@pytest.mark.asyncio
async def test_scaffold_dispatch_tool_emits_started_at_and_completed_at() -> None:
    ctx = TurnContext(
        response_id="resp_dispatch",
        event_queue=asyncio.Queue(),
        cancelled=asyncio.Event(),
        session_id="sess_dispatch",
    )

    async def _resolve() -> None:
        while "call_disp_1" not in ctx._pending_tool_calls:
            await asyncio.sleep(0)
        ctx._pending_tool_calls["call_disp_1"].set_result("done")

    resolver = asyncio.create_task(_resolve())
    result = await ctx.dispatch_tool("call_disp_1", "search", '{"q":"x"}', "agent-a")
    await resolver
    assert result == "done"

    items = []
    while not ctx._event_queue.empty():
        evt = ctx._event_queue.get_nowait()
        if hasattr(evt, "item"):
            items.append(evt.item)

    completed_call = next(
        item for item in items if item["type"] == "function_call" and item["status"] == "completed"
    )
    output_item = next(item for item in items if item["type"] == "function_call_output")
    assert isinstance(completed_call["started_at"], float)
    assert output_item["started_at"] == completed_call["started_at"]
    assert isinstance(output_item["completed_at"], float)
    assert output_item["completed_at"] >= output_item["started_at"]


def test_claude_cloud_acp_and_acp_executor_propagate_iso_timestamps() -> None:
    mod = _load_claude_cloud_acp()
    start_updates, _ = mod.to_updates(
        {
            "type": "assistant",
            "timestamp": "2026-12-06T10:00:00Z",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "tu_1", "name": "Read", "input": {"file": "a.py"}}
                ]
            },
        }
    )
    end_updates, _ = mod.to_updates(
        {
            "type": "user",
            "timestamp": "2026-12-06T10:00:04.250Z",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "contents"}]
            },
        }
    )
    assert start_updates[0]["_meta"]["started_at"] == 1796551200.0
    assert end_updates[0]["_meta"]["completed_at"] == 1796551204.25

    executor = AcpExecutor(AcpAgentConfig(command="true", name="Test ACP"))
    req_events = executor._handle_session_update(start_updates[0])
    done_events = executor._handle_session_update(end_updates[0])

    assert len(req_events) == 1 and isinstance(req_events[0], ToolCallRequest)
    assert req_events[0].started_at == 1796551200.0
    assert len(done_events) == 1 and isinstance(done_events[0], ToolCallComplete)
    assert done_events[0].started_at == 1796551200.0
    assert done_events[0].completed_at == 1796551204.25


def test_claude_native_jsonl_preserves_and_pairs_tool_timestamps() -> None:
    _, assistant_items = _assistant_transcript_items_from_entry(
        {
            "uuid": "u-asst",
            "timestamp": "2026-12-06T11:00:00.000Z",
            "message": {
                "role": "assistant",
                "content": [
                    {"type": "tool_use", "id": "toolu_123", "name": "Bash", "input": {"cmd": "ls"}}
                ],
            },
        },
        line_number=1,
        record_offset=0,
        agent_name="claude-native",
        current_response_id=None,
    )
    _, user_items = _user_transcript_items_from_entry(
        {
            "uuid": "u-user",
            "timestamp": "2026-12-06T11:00:06.500Z",
            "message": {
                "role": "user",
                "content": [
                    {"type": "tool_result", "tool_use_id": "toolu_123", "content": "file.txt"}
                ],
            },
        },
        line_number=2,
        record_offset=100,
        agent_name="claude-native",
        current_response_id=assistant_items[0].response_id,
    )

    call_evt: dict[str, Any] = _external_conversation_item_event(assistant_items[0])
    out_evt: dict[str, Any] = _external_conversation_item_event(user_items[0])
    call_data = call_evt["data"]["item_data"]
    out_data = out_evt["data"]["item_data"]

    assert call_data["started_at"] == 1796554800.0
    assert out_data["started_at"] == 1796554800.0
    assert out_data["completed_at"] == 1796554806.5


@pytest.mark.asyncio
async def test_codex_native_forwarder_emits_paired_tool_timestamps() -> None:
    posted: list[dict[str, Any]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        posted.append(json.loads(request.content))
        return httpx.Response(202, json={"accepted": True})

    state = _CodexForwarderState()
    params: dict[str, object] = {"threadId": "thr_1", "turnId": "turn_1"}
    item: dict[str, object] = {
        "type": "commandExecution",
        "id": "cmd_1",
        "command": "echo ok",
        "aggregatedOutput": "ok\n",
        "exitCode": 0,
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(_handler), base_url="http://example.invalid"
    ) as client:
        call_id = await _post_tool_call_item(client, "sess_1", params, item, started_at=2000.0)
        assert call_id is not None
        state.note_tool_call_posted(call_id, started_at=2000.0)
        await _post_tool_item(
            client,
            "sess_1",
            params,
            item,
            forwarder_state=state,
            source_id="src_1",
        )

    assert len(posted) == 2
    assert posted[0]["data"]["item_type"] == "function_call"
    assert posted[0]["data"]["item_data"]["started_at"] == 2000.0
    assert posted[1]["data"]["item_type"] == "function_call_output"
    assert posted[1]["data"]["item_data"]["started_at"] == 2000.0
    assert posted[1]["data"]["item_data"]["completed_at"] >= 2000.0


def test_antigravity_native_step_emits_tool_timestamps() -> None:
    step: dict[str, object] = {
        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
        "status": "CORTEX_STEP_STATUS_DONE",
        "stepIndex": 3,
        "metadata": {
            "toolAction": "Running pwd",
            "toolCall": {"id": "tc_agy_1", "name": "run_command", "argumentsJson": "{}"},
            "createdAt": "2026-12-06T12:00:00Z",
            "completedAt": "2026-12-06T12:00:02.500Z",
        },
        "runCommand": {
            "commandLine": "pwd",
            "combinedOutput": {"full": "/workspace\n"},
        },
    }
    events = map_step_to_events(step, conversation_id="conv_agy")
    assert len(events) == 2
    call_data = events[0].data["item_data"]
    out_data = events[1].data["item_data"]
    assert isinstance(call_data, dict) and isinstance(out_data, dict)
    assert call_data["started_at"] == 1796558400.0
    assert out_data["started_at"] == 1796558400.0
    assert out_data["completed_at"] == 1796558402.5


def test_items_endpoint_exposes_tool_timestamps_from_sse_and_external(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'items.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    agent_store = SqlAlchemyAgentStore(uri)
    conv = conv_store.create_conversation(title="items-ts")

    sse_call = _extract_persistent_item_from_sse(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call",
                "status": "completed",
                "agent": "agent-a",
                "name": "Bash",
                "arguments": "{}",
                "call_id": "c_sse",
                "started_at": 1700001000.0,
            },
        },
        response_id="resp_1",
        session_id=conv.id,
    )
    sse_out = _extract_persistent_item_from_sse(
        {
            "type": "response.output_item.done",
            "item": {
                "type": "function_call_output",
                "call_id": "c_sse",
                "output": "done",
                "started_at": 1700001000.0,
                "completed_at": 1700001003.25,
            },
        },
        response_id="resp_1",
        session_id=conv.id,
    )
    # External item without explicit timestamps omits started_at / completed_at
    ext_call = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "function_call",
                "item_data": {
                    "agent": "native",
                    "name": "Read",
                    "arguments": "{}",
                    "call_id": "c_ext",
                },
            },
        )
    )
    ext_out = _parse_external_conversation_item(
        SessionEventInput(
            type="external_conversation_item",
            data={
                "item_type": "function_call_output",
                "item_data": {"call_id": "c_ext", "output": "ok"},
            },
        )
    )
    assert sse_call is not None and sse_out is not None
    conv_store.append(conv.id, [sse_call, sse_out, ext_call, ext_out])

    app = FastAPI()
    router = APIRouter(prefix="/v1")
    register_items_routes(router, conversation_store=conv_store, agent_store=agent_store)
    app.include_router(router)
    client = TestClient(app)

    resp = client.get(f"/v1/sessions/{conv.id}/items")
    assert resp.status_code == 200, resp.text
    rows = resp.json()["data"]
    assert len(rows) == 4
    assert rows[0]["started_at"] == 1700001000.0
    assert rows[1]["started_at"] == 1700001000.0
    assert rows[1]["completed_at"] == 1700001003.25
    assert "started_at" not in rows[2]
    assert "started_at" not in rows[3]
    assert "completed_at" not in rows[3]


@pytest.mark.asyncio
async def test_activity_metrics_uses_exact_tool_duration_from_timestamps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime import _globals

    reader = InMemoryMetricReader()
    meter_provider = MeterProvider(metric_readers=[reader])
    span_exporter = InMemorySpanExporter()
    tracer_provider = TracerProvider()
    tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))

    activity_metrics._instruments.cache_clear()
    activity_metrics.reset_state()
    monkeypatch.setenv("OMNIGENT_TELEMETRY_ENABLED", "true")
    monkeypatch.setattr(_globals, "_conversation_store", None)
    monkeypatch.setattr(telemetry, "telemetry_enabled", lambda: True)
    monkeypatch.setattr(activity_metrics.otel_metrics, "get_meter", meter_provider.get_meter)
    monkeypatch.setattr(activity_metrics.otel_trace, "get_tracer", tracer_provider.get_tracer)

    try:
        session_id = "11111111111111111111111111111111"
        await _observe_burn_rate_tool_call(
            session_id,
            "function_call",
            FunctionCallData(
                agent="agent-a",
                name="Bash",
                arguments='{"command":"pytest"}',
                call_id="c_exact",
                started_at=1000.0,
            ),
        )
        await _observe_burn_rate_tool_call(
            session_id,
            "function_call_output",
            FunctionCallOutputData(
                call_id="c_exact",
                output="passed",
                started_at=1000.0,
                completed_at=1004.5,
            ),
        )

        metrics_data = reader.get_metrics_data()
        assert metrics_data is not None
        seconds_total = 0.0
        for rm in metrics_data.resource_metrics:
            for sm in rm.scope_metrics:
                for metric in sm.metrics:
                    if metric.name == "omnigent.activity.seconds":
                        for dp in metric.data.data_points:
                            if isinstance(dp, NumberDataPoint):
                                seconds_total += dp.value
        assert seconds_total == pytest.approx(4.5)

        spans = span_exporter.get_finished_spans()
        assert len(spans) == 1
        assert spans[0].attributes is not None
        assert spans[0].attributes["omnigent.tool.duration_s"] == pytest.approx(4.5)
    finally:
        activity_metrics._instruments.cache_clear()
        activity_metrics.reset_state()


def test_external_events_endpoint_preserves_exact_tool_timestamps(tmp_path: Path) -> None:
    uri = f"sqlite:///{tmp_path / 'external_events.db'}"
    conv_store = SqlAlchemyConversationStore(uri)
    agent_store = SqlAlchemyAgentStore(uri)
    conv = conv_store.create_conversation(title="external-exact-ts")

    app = FastAPI()
    router = APIRouter(prefix="/v1")
    register_events_routes(router, conversation_store=conv_store, agent_store=agent_store)
    register_items_routes(router, conversation_store=conv_store, agent_store=agent_store)
    app.include_router(router)
    client = TestClient(app)

    started_at = 1700000123.5
    completed_at = 1700000129.25

    call_resp = client.post(
        f"/v1/sessions/{conv.id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "function_call",
                "item_data": {
                    "agent": "claude-native",
                    "name": "Bash",
                    "arguments": '{"command":"ls"}',
                    "call_id": "call_exact_1",
                    "started_at": started_at,
                },
            },
        },
    )
    assert call_resp.status_code == 202, call_resp.text

    out_resp = client.post(
        f"/v1/sessions/{conv.id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "function_call_output",
                "item_data": {
                    "call_id": "call_exact_1",
                    "output": "ok",
                    "started_at": started_at,
                    "completed_at": completed_at,
                },
            },
        },
    )
    assert out_resp.status_code == 202, out_resp.text

    items_resp = client.get(f"/v1/sessions/{conv.id}/items")
    assert items_resp.status_code == 200, items_resp.text
    rows = items_resp.json()["data"]
    assert len(rows) == 2
    assert rows[0]["type"] == "function_call"
    assert rows[0]["started_at"] == started_at
    assert rows[1]["type"] == "function_call_output"
    assert rows[1]["started_at"] == started_at
    assert rows[1]["completed_at"] == completed_at
