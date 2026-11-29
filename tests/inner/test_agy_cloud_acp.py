"""Offline unit tests for the Google Antigravity cloud ACP spike bridge."""

from __future__ import annotations

import importlib.util
import io
import json
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from omnigent.inner.acp_executor import AcpExecutor
from omnigent.server.machine_access import MachineSessionAccess

_BRIDGE_PATH = Path(__file__).parents[2] / "integrations/agy-cloud-acp/agy_cloud_acp.py"


@pytest.fixture
def bridge(tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("agy_cloud_acp_under_test", _BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE_FILE = tmp_path / "sessions.json"
    module.ANSWERS_DIR = tmp_path / "answers"
    return module


def test_step_projector_maps_thoughts_text_tools_permissions_and_usage(bridge: ModuleType) -> None:
    """Streaming AgentStateUpdate frames become incremental ACP updates, permissions, and usage."""
    projector = bridge.StepProjector(start_step_index=1)
    frame_1 = {
        "trajectoryId": "traj-9",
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
                        "status": "CORTEX_STEP_STATUS_WAITING",
                        "runCommand": {"commandLine": "omni-mcp list", "cwd": "/home/antigravity"},
                        "requestedInteraction": {"permission": {"action": "run"}},
                    },
                ],
            }
        },
    }
    updates_1, perms_1 = projector.apply(frame_1)
    assert [u["sessionUpdate"] for u in updates_1] == [
        "agent_thought_chunk",
        "agent_message_chunk",
        "tool_call",
    ]
    assert updates_1[2]["title"] == "run_command"
    assert len(perms_1) == 1
    assert perms_1[0]["trajectoryId"] == "traj-9"
    assert perms_1[0]["stepIndex"] == 2
    assert perms_1[0]["kind"] == "permission"

    frame_2 = {
        "trajectoryId": "traj-9",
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
        },
    }
    updates_2, perms_2 = projector.apply(frame_2)
    assert perms_2 == []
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
    parsed = AcpExecutor._usage_from_result({"stopReason": "end_turn", "usage": acp_usage})
    assert parsed == {
        "input_tokens": 2048,
        "output_tokens": 64,
        "total_tokens": 2112,
        "cache_read_input_tokens": 512,
    }


def test_mcp_tunnel_disk_at_most_once_and_interrupted_sentinel(bridge: ModuleType) -> None:
    """Completed calls persist on disk across tunnel restarts; interrupted calls fail loudly."""
    calls: list[tuple[str, dict]] = []

    class FakeProxy:
        def __init__(self) -> None:
            self.name = "omnigent"
            self.tools = [
                {
                    "name": "sys_session_create",
                    "description": "Create child session",
                    "inputSchema": {"type": "object"},
                }
            ]

        def call_tool(self, tool_name: str, arguments: dict) -> dict:
            calls.append((tool_name, arguments))
            return {"content": [{"type": "text", "text": "created"}]}

    t1 = bridge.McpTunnel("cid-1", {"omnigent": FakeProxy()})
    t2 = bridge.McpTunnel("cid-1", {"omnigent": FakeProxy()})
    first = t1._dispatch(
        {"id": "req-abc", "tool": "sys_session_create", "arguments": {"title": "w"}}
    )
    second = t2._dispatch(
        {"id": "req-abc", "tool": "sys_session_create", "arguments": {"title": "w"}}
    )
    assert first == second == {"content": [{"type": "text", "text": "created"}]}
    assert len(calls) == 1
    assert "omni-mcp call" in t1.prompt_preamble()

    # An incomplete sentinel left by a crashed bridge refuses re-execution.
    record = bridge._answer_file("req-crashed")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(json.dumps({"done": False}), encoding="utf-8")
    crashed = t2._dispatch({"id": "req-crashed", "tool": "sys_session_create", "arguments": {}})
    assert crashed["isError"] is True
    assert "already taken effect" in crashed["error"]
    assert len(calls) == 1


def test_github_remote_parse_and_graceful_unconnected_note(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GitHub SSH/HTTPS URLs parse cleanly and missing OAuth yields a helpful note."""
    assert bridge.parse_github_repo("git@github.com:org/proj.git") == "org/proj"
    assert bridge.parse_github_repo("https://github.com/org/proj") == "org/proj"
    assert bridge.parse_github_repo("https://example.com/org/proj.git") is None

    def _fail(*_a: object, **_kw: object) -> dict:
        raise RuntimeError("remote:listAvailableResources failed (400): FAILED_PRECONDITION")

    monkeypatch.setattr(bridge, "call_api", _fail)
    res, note = bridge.resolve_github_resource("org/proj", "main")
    assert res is None
    assert note is not None and bridge.GITHUB_CONNECT_URI in note


def test_inspect_backlog_detects_retried_prompt_without_resending(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A retried prompt already received by the cloud is mirrored rather than sent twice."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    bridge.remember(f"seen:{cid}", "2")
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {
            "update": {
                "status": "CASCADE_RUN_STATUS_RUNNING",
                "fullyIdle": False,
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                "userInput": {"items": [{"text": "t1"}]},
                            },
                            {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"},
                            {
                                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                "userInput": {"items": [{"text": "retry me"}]},
                            },
                        ]
                    }
                },
            }
        },
    )
    start_idx, has_unseen, same = bridge.inspect_backlog(cid, "retry me")
    assert start_idx == 2
    assert has_unseen is True
    assert same is True


def test_handle_prompt_emits_marker_updates_and_usage(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One ``handle_prompt`` cycle streams updates and returns ACP ``stopReason`` + ``usage``."""
    out = io.StringIO()
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    monkeypatch.setattr(bridge, "detect_checkout_github", lambda _cwd: (None, None))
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
    assert bridge.recall().get(f"seen:{cid}") == "2"
    chunks = [
        m["params"]["update"]["content"]["text"]
        for m in msgs
        if m.get("method") == "session/update"
        and m["params"]["update"].get("sessionUpdate") == "agent_message_chunk"
    ]
    assert any(cid in c for c in chunks)
    assert any("ALL_GOOD" in c for c in chunks)


def test_machine_session_access_permits_agy_cloud_when_cloud_sessions_enabled() -> None:
    """``OMNIGENT_MACHINE_ALLOW_CLOUD_SESSIONS`` permits both claude-cloud and agy-cloud."""
    grant = MachineSessionAccess(
        machine_sub="machine",
        acts_for="alice",
        allowed_agents=frozenset(),
        allow_cloud_sessions=True,
    )
    operator_agent = SimpleNamespace(name="agy-cloud", operator_authored=True)
    user_agent = SimpleNamespace(name="agy-cloud", operator_authored=False)
    assert grant.agent_permitted(operator_agent, "acp:agy-cloud") is True
    assert grant.agent_permitted(operator_agent, "acp:claude-cloud") is True
    assert grant.agent_permitted(operator_agent, "acp:other") is False
    assert grant.agent_permitted(user_agent, "acp:agy-cloud") is False
