"""Offline unit tests for the Google Antigravity cloud ACP spike bridge."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType

import pytest

from omnigent.inner.acp_executor import AcpExecutor

_BRIDGE_PATH = Path(__file__).parents[2] / "integrations/agy-cloud-acp/agy_cloud_acp.py"


@pytest.fixture
def bridge(tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("agy_cloud_acp_under_test", _BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE_FILE = tmp_path / "sessions.json"
    return module


def test_step_projector_maps_thoughts_text_tools_and_usage(bridge: ModuleType) -> None:
    """Streaming AgentStateUpdate frames become incremental ACP updates and Omnigent usage."""
    projector = bridge.StepProjector(start_step_index=1)
    frame_1 = {
        "mainTrajectoryUpdate": {
            "stepsUpdate": {
                "indices": [0, 1, 2],
                "steps": [
                    {"type": "CORTEX_STEP_TYPE_USER_INPUT", "status": "CORTEX_STEP_STATUS_DONE"},
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_RUNNING",
                        "plannerResponse": {"thinking": "Plan: ", "response": "Running "},
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                        "status": "CORTEX_STEP_STATUS_RUNNING",
                        "runCommand": {"commandLine": "omni-mcp list", "cwd": "/home/antigravity"},
                    },
                ],
            }
        }
    }
    updates_1 = projector.apply(frame_1)
    assert [u["sessionUpdate"] for u in updates_1] == [
        "agent_thought_chunk",
        "agent_message_chunk",
        "tool_call",
    ]
    assert updates_1[2]["title"] == "run_command"

    frame_2 = {
        "mainTrajectoryUpdate": {
            "stepsUpdate": {
                "indices": [1, 2],
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "plannerResponse": {"thinking": "Plan: check", "response": "Running ok"},
                        "metadata": {
                            "modelUsage": {
                                "inputTokens": "2048",
                                "outputTokens": "64",
                                "cacheReadTokens": "512",
                            }
                        },
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "runCommand": {
                            "commandLine": "omni-mcp list",
                            "cwd": "/home/antigravity",
                            "combinedOutput": {"full": "omnigent:sys_session_list\n"},
                        },
                    },
                ],
            }
        }
    }
    updates_2 = projector.apply(frame_2)
    assert [u["sessionUpdate"] for u in updates_2] == [
        "agent_thought_chunk",
        "agent_message_chunk",
        "tool_call_update",
    ]
    assert updates_2[0]["content"]["text"] == "check"
    assert updates_2[1]["content"]["text"] == "ok"
    assert updates_2[2]["status"] == "completed"

    acp_usage = projector.turn_usage()
    assert acp_usage == {
        "inputTokens": 2048,
        "outputTokens": 64,
        "totalTokens": 2112,
        "cachedReadTokens": 512,
    }
    # Verify Omnigent's AcpExecutor parses the bridge's usage shape directly.
    parsed = AcpExecutor._usage_from_result({"stopReason": "end_turn", "usage": acp_usage})
    assert parsed == {
        "input_tokens": 2048,
        "output_tokens": 64,
        "total_tokens": 2112,
        "cache_read_input_tokens": 512,
    }


def test_mcp_tunnel_executes_at_most_once_and_formats_preamble(bridge: ModuleType) -> None:
    """Duplicate request ids return cached results without re-invoking the host MCP child."""
    calls: list[tuple[str, dict]] = []

    class FakeProxy:
        name = "omnigent"
        tools = [
            {
                "name": "sys_session_create",
                "description": "Create child session",
                "inputSchema": {"type": "object"},
            }
        ]

        def call_tool(self, tool_name: str, arguments: dict) -> dict:
            calls.append((tool_name, arguments))
            return {"content": [{"type": "text", "text": "created"}]}

    tunnel = bridge.McpTunnel("cid-1", {"omnigent": FakeProxy()})
    first = tunnel._dispatch(
        {"id": "req-abc", "tool": "sys_session_create", "arguments": {"title": "w"}}
    )
    second = tunnel._dispatch(
        {"id": "req-abc", "tool": "sys_session_create", "arguments": {"title": "w"}}
    )
    assert first == second == {"content": [{"type": "text", "text": "created"}]}
    assert len(calls) == 1
    assert "omni-mcp call" in tunnel.prompt_preamble()
    assert "sys_session_create" in tunnel.prompt_preamble()


def test_handle_prompt_emits_marker_updates_and_usage(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ``handle_prompt`` cycle streams updates and returns ACP ``stopReason`` + ``usage``."""
    out = io.StringIO()
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(bridge, "ensure_project", lambda *_a, **_kw: "proj-1")
    monkeypatch.setattr(bridge, "create_remote_conversation", lambda *_a, **_kw: cid)
    monkeypatch.setattr(
        bridge,
        "stream_agent_updates",
        lambda _cid: iter(
            [
                {
                    "update": {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "fullyIdle": True,
                        "mainTrajectoryUpdate": {
                            "stepsUpdate": {
                                "indices": [0, 1],
                                "steps": [
                                    {
                                        "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                        "status": "CORTEX_STEP_STATUS_DONE",
                                    },
                                    {
                                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                        "status": "CORTEX_STEP_STATUS_DONE",
                                        "plannerResponse": {"response": "ALL_GOOD"},
                                        "metadata": {
                                            "modelUsage": {
                                                "inputTokens": "100",
                                                "outputTokens": "5",
                                            }
                                        },
                                    },
                                ],
                            }
                        },
                    }
                }
            ]
        ),
    )
    monkeypatch.setattr(bridge, "prompt_done", lambda: None)
    monkeypatch.setattr(bridge, "touch", lambda: None)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    bridge.SESSIONS["acp-1"] = bridge.Session("/tmp", "acp-1")
    bridge.handle_prompt(
        {"id": 9, "params": {"sessionId": "acp-1", "prompt": [{"type": "text", "text": "hello"}]}}
    )
    msgs = [json.loads(line) for line in out.getvalue().splitlines()]
    result = next(m["result"] for m in msgs if m.get("id") == 9)
    assert result["stopReason"] == "end_turn"
    assert result["usage"] == {"inputTokens": 100, "outputTokens": 5, "totalTokens": 105}
    chunks = [
        m["params"]["update"]["content"]["text"]
        for m in msgs
        if m.get("method") == "session/update"
        and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    assert any(cid in c for c in chunks)
    assert any("ALL_GOOD" in c for c in chunks)
