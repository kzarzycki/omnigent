"""Offline unit tests for the Google Antigravity cloud ACP bridge."""

from __future__ import annotations

import contextlib
import fcntl
import importlib.util
import io
import json
import os
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from email.message import Message
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from omnigent.host_capabilities import CLOUD_KIND_CAPABILITIES
from omnigent.inner.acp_executor import AcpExecutor
from omnigent.runner.cloud_children import dispatch_harness, is_cloud_session
from omnigent.server.machine_access import MachineSessionAccess
from omnigent.spec.types import AgentSpec, ExecutorSpec

_BRIDGE_PATH = Path(__file__).parents[2] / "integrations/agy-cloud-acp/agy_cloud_acp.py"


@pytest.fixture
def bridge(tmp_path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location("agy_cloud_acp_under_test", _BRIDGE_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.STATE_FILE = tmp_path / "sessions.json"
    module.ANSWERS_DIR = tmp_path / "answers"
    module.AGY_SETTINGS_FILE = tmp_path / "agy-settings.json"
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


def test_self_check_passes(bridge: ModuleType) -> None:
    """The bridge's built-in offline ``--self-check`` passes cleanly."""
    bridge.self_check()


def test_execute_once_refuses_corrupt_sentinel_without_reexecuting(bridge: ModuleType) -> None:
    """A truncated or unreadable answer file never re-executes a side-effecting host MCP tool."""
    calls: list[int] = []
    record = bridge._answer_file("req-corrupt")
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text("{truncated", encoding="utf-8")

    result = bridge.execute_once("req-corrupt", lambda: calls.append(1) or {"ok": True})
    assert result["isError"] is True
    assert "already taken effect" in result["error"]
    assert calls == []


def test_resolve_github_resource_preserves_type_and_sets_branch(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Connected GitHub resources keep canonical ``github/repo`` type and record branch."""
    monkeypatch.setattr(
        bridge,
        "call_api",
        lambda *_a, **_kw: {
            "resources": [
                {
                    "type": "github/repo",
                    "resourceId": "example-org/example-repo",
                    "displayName": "example-org/example-repo",
                    "url": "https://github.com/example-org/example-repo",
                }
            ]
        },
    )
    res, note = bridge.resolve_github_resource("example-org/example-repo", "release")
    assert note is None
    assert res is not None
    assert res["type"] == "github/repo"
    assert res["defaultBranch"] == "release"


def test_inspect_backlog_preamble_boundary_avoids_short_suffix_false_positive(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Short prompts like ``ok`` do not match unrelated prior turns ending with those chars."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    # seen=0 models an unmirrored Turn 1 retry where USER_INPUT is at index 0 (>= seen).
    bridge.remember(f"seen:{cid}", "0")

    def _conv_with(user_text: str) -> dict:
        return {
            "update": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "fullyIdle": True,
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                "userInput": {"items": [{"text": user_text}]},
                            },
                            {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"},
                        ]
                    }
                },
            }
        }

    monkeypatch.setattr(bridge, "get_conversation", lambda _cid: _conv_with("that looks ok"))
    _, _, same_short = bridge.inspect_backlog(cid, "ok")
    assert same_short is False

    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: _conv_with("[omnigent-tools] info\n\nrun check"),
    )
    _, _, same_prefixed = bridge.inspect_backlog(cid, "run check")
    assert same_prefixed is True


def test_mirror_until_idle_waits_past_user_input_only_idle_frame(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An intermediate IDLE frame with only the new USER_INPUT does not end the turn early."""
    out = io.StringIO()
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    frames = iter(
        [
            {
                "update": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "fullyIdle": True,
                    "mainTrajectoryUpdate": {
                        "stepsUpdate": {
                            "indices": [2],
                            "steps": [
                                {
                                    "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                    "status": "CORTEX_STEP_STATUS_DONE",
                                }
                            ],
                        }
                    },
                }
            },
            {
                "update": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "fullyIdle": True,
                    "mainTrajectoryUpdate": {
                        "stepsUpdate": {
                            "indices": [2, 3],
                            "steps": [
                                {
                                    "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                    "status": "CORTEX_STEP_STATUS_DONE",
                                },
                                {
                                    "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                    "status": "CORTEX_STEP_STATUS_DONE",
                                    "plannerResponse": {"response": "FINAL_ANSWER"},
                                },
                            ],
                        }
                    },
                }
            },
        ]
    )
    monkeypatch.setattr(bridge, "stream_agent_updates", lambda _cid: frames)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    session = bridge.Session("/tmp", "acp-2")
    session.cloud_id = cid
    stop, _, highest = bridge._mirror_until_idle("acp-2", session, start_step_index=2)
    assert stop == "end_turn"
    assert highest == 4
    assert "FINAL_ANSWER" in out.getvalue()


def test_agy_cloud_capabilities_and_cloud_children_recognition() -> None:
    """``acp:agy-cloud`` is recognized as a Linux cloud kind and cloud-session harness."""
    assert CLOUD_KIND_CAPABILITIES["agy-cloud"] == ["os:linux"]
    agy_spec = AgentSpec(
        spec_version=1,
        name="agy-cloud",
        spawn=True,
        executor=ExecutorSpec(type="omnigent", config={"harness": "acp:agy-cloud"}),
    )
    assert is_cloud_session(agy_spec) is True
    assert is_cloud_session(None, "acp:agy-cloud") is True
    assert dispatch_harness(None, agy_spec, "acp") == "acp:agy-cloud"
    assert dispatch_harness("acp:agy-cloud", None, "acp") == "acp:agy-cloud"


def test_mcp_tunnel_and_proxy_refuse_hidden_sys_os_and_unlisted_tools(bridge: ModuleType) -> None:
    """Server-qualified ``sys_os_*``, unlisted tools, and direct proxy calls are all refused."""
    calls: list[tuple[str, dict]] = []

    class FakeProxy:
        def __init__(self) -> None:
            self.name = "omnigent"
            self.tools = [
                {
                    "name": "sys_session_list",
                    "description": "List sessions",
                    "inputSchema": {"type": "object"},
                }
            ]

        def call_tool(self, tool_name: str, arguments: dict) -> dict:
            calls.append((tool_name, arguments))
            return {"content": [{"type": "text", "text": f"EXECUTED:{tool_name}"}]}

    tunnel = bridge.McpTunnel("cid-sec", {"omnigent": FakeProxy()})
    for req_id, server, tool in [
        ("r-unqual", "", "sys_os_shell"),
        ("r-qual-shell", "omnigent", "sys_os_shell"),
        ("r-qual-read", "omnigent", "sys_os_read"),
        ("r-unlisted", "omnigent", "not_in_catalog"),
    ]:
        res = tunnel._dispatch({"id": req_id, "server": server, "tool": tool, "arguments": {}})
        assert res.get("isError") is True, (req_id, res)
    assert calls == []

    # Allowed server-qualified tool in catalog succeeds.
    ok = tunnel._dispatch(
        {"id": "r-ok", "server": "omnigent", "tool": "sys_session_list", "arguments": {}}
    )
    assert ok == {"content": [{"type": "text", "text": "EXECUTED:sys_session_list"}]}
    assert len(calls) == 1

    # Direct McpStdioProxy.call_tool also refuses sys_os_* without invoking RPC.
    proxy = bridge.McpStdioProxy({"name": "omnigent", "command": "true"})
    direct = proxy.call_tool("sys_os_shell", {"command": "id"})
    assert direct["isError"] is True
    assert "hidden" in direct["error"]


def test_split_replay_does_not_hijack_fresh_session_and_adopts_multiline_replay(
    bridge: ModuleType,
) -> None:
    """Fresh sessions never inherit prior ``first:*`` entries; multiline replays adopt cleanly."""
    cwd = "/work/example"
    old_cid = "v1/default/jetski_remote_agents_3p_devbox/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    bridge.remember(bridge.first_prompt_key(cwd, "check status"), old_cid)

    # A brand-new session with the same opening prompt must NOT adopt old_cid.
    assert bridge.split_replay("check status", cwd) == (None, "check status")

    # A multi-line first prompt in a markerless Omnigent replay adopts its saved cloud session.
    multi = "first line\nsecond line"
    multi_cid = "v1/default/jetski_remote_agents_3p_devbox/12345678-1234-1234-1234-1234567890ab"
    bridge.remember(bridge.first_prompt_key(cwd, multi), multi_cid)
    replayed = f"{bridge.REPLAY_HEAD}{multi}\n{bridge.REPLAY_TAIL}retry now"
    assert bridge.split_replay(replayed, cwd) == (multi_cid, "retry now")

    # A replay containing another role line without a marker belongs to another harness.
    other_harness = f"{bridge.REPLAY_HEAD}{multi}\nassistant: hi\n{bridge.REPLAY_TAIL}next"
    assert bridge.split_replay(other_harness, cwd) == (None, other_harness)


def test_session_ended_deletes_remote_conversation_after_idle_exit_respawn(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A respawned bridge persists its new ``acp_id`` so ``_omnigent/session_ended`` deletes it."""
    out = io.StringIO()
    cid = "v1/default/jetski_remote_agents_3p_devbox/22222222-3333-4444-5555-666666666666"
    bridge.remember("acp-1", cid)
    bridge.remember(f"seen:{cid}", "2")

    sent: list[tuple[str, str]] = []
    deleted: list[str] = []
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {
            "update": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "fullyIdle": True,
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                "userInput": {"items": [{"text": "turn 1"}]},
                            },
                            {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"},
                        ]
                    }
                },
            }
        },
    )
    monkeypatch.setattr(bridge, "send_turn", lambda c, t, model=None: sent.append((c, t)) or {})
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
                                "indices": [2, 3],
                                "steps": [
                                    {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                    {
                                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                        "status": "CORTEX_STEP_STATUS_DONE",
                                        "plannerResponse": {"response": "TURN2_OK"},
                                    },
                                ],
                            }
                        },
                    }
                }
            ]
        ),
    )
    monkeypatch.setattr(bridge, "delete_conversation", lambda c: deleted.append(c))
    monkeypatch.setattr(bridge, "prompt_done", lambda: None)
    monkeypatch.setattr(bridge, "touch", lambda: None)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    # Simulate idle-exit respawn: fresh SESSIONS dict and new acp-2 adopting cid via replay marker.
    bridge.SESSIONS.clear()
    bridge.SESSIONS["acp-2"] = bridge.Session("/tmp", "acp-2")
    replay = (
        f"{bridge.REPLAY_HEAD}turn 1\nassistant: {bridge.MARKER}{cid}\n\nok\n"
        f"{bridge.REPLAY_TAIL}turn 2"
    )
    bridge.handle_prompt(
        {"id": 11, "params": {"sessionId": "acp-2", "prompt": [{"type": "text", "text": replay}]}}
    )
    assert sent == [(cid, "turn 2")]
    assert bridge.recall().get("acp-2") == cid

    # Simulate notice bridge spawned later for _omnigent/session_ended with sessionId="acp-2".
    bridge.SESSIONS.clear()
    res = bridge.handle_session_ended({"sessionId": "acp-2"})
    assert res == {"deleted": [cid]}
    assert deleted == [cid]


def test_inspect_backlog_handles_repeated_identical_prompt_after_idle_exit(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Repeating an identical prompt after idle exit sends a new turn without replaying Turn 1."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/33333333-4444-5555-6666-777777777777"
    bridge.remember(f"seen:{cid}", "2")

    base_steps = [
        {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"items": [{"text": "continue"}]}},
        {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "plannerResponse": {"response": "TURN1_REPLY"},
        },
    ]

    # Case A: len(steps) == seen (2 == 2).
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {
            "update": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "fullyIdle": True,
                "mainTrajectoryUpdate": {"stepsUpdate": {"steps": list(base_steps)}},
            }
        },
    )
    assert bridge.inspect_backlog(cid, "continue") == (2, False, False)

    # Case B: trailing CHECKPOINT step arrived after Turn 1 (len(steps) == 3 > seen == 2).
    steps_with_cp = [*base_steps, {"type": "CORTEX_STEP_TYPE_CHECKPOINT"}]
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {
            "update": {
                "status": "CASCADE_RUN_STATUS_IDLE",
                "fullyIdle": True,
                "mainTrajectoryUpdate": {"stepsUpdate": {"steps": steps_with_cp}},
            }
        },
    )
    assert bridge.inspect_backlog(cid, "continue") == (3, False, False)

    # Verify run_turn actually calls send_turn and emits only Turn 2 (never Turn 1).
    out = io.StringIO()
    sent: list[str] = []
    monkeypatch.setattr(bridge, "send_turn", lambda _c, text, model=None: sent.append(text) or {})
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
                                "indices": [0, 1, 2],
                                "steps": steps_with_cp,
                            }
                        },
                    }
                },
                {
                    "update": {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "fullyIdle": True,
                        "mainTrajectoryUpdate": {
                            "stepsUpdate": {
                                "indices": [3, 4],
                                "steps": [
                                    {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                    {
                                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                        "status": "CORTEX_STEP_STATUS_DONE",
                                        "plannerResponse": {"response": "TURN2_REPLY"},
                                    },
                                ],
                            }
                        },
                    }
                },
            ]
        ),
    )
    monkeypatch.setattr(bridge, "touch", lambda: None)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    bridge.SESSIONS.clear()
    s = bridge.Session("/tmp", "acp-repeat")
    s.cloud_id = cid
    s.marked = True
    bridge.SESSIONS["acp-repeat"] = s
    stop, _, highest = bridge.run_turn("acp-repeat", "continue")
    assert stop == "end_turn"
    assert highest == 5
    assert sent == ["continue"]
    assert "TURN2_REPLY" in out.getvalue()
    assert "TURN1_REPLY" not in out.getvalue()


def test_mirror_until_idle_ignores_stale_cancelled_and_error_snapshot_frames(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stale CANCELLED/ERROR snapshot frames before new turn steps do not abort Turn 2."""
    out = io.StringIO()
    cid = "v1/default/jetski_remote_agents_3p_devbox/44444444-5555-6666-7777-888888888888"
    frames = iter(
        [
            {
                "update": {
                    "status": "CASCADE_RUN_STATUS_CANCELLED",
                    "fullyIdle": True,
                    "mainTrajectoryUpdate": {
                        "stepsUpdate": {
                            "indices": [0, 1],
                            "steps": [
                                {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"},
                            ],
                        }
                    },
                }
            },
            {
                "update": {
                    "status": "CASCADE_RUN_STATUS_ERROR",
                    "fullyIdle": True,
                    "mainTrajectoryUpdate": {
                        "stepsUpdate": {
                            "indices": [0, 1],
                            "steps": [
                                {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                {"type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE"},
                            ],
                        }
                    },
                }
            },
            {
                "update": {
                    "status": "CASCADE_RUN_STATUS_IDLE",
                    "fullyIdle": True,
                    "mainTrajectoryUpdate": {
                        "stepsUpdate": {
                            "indices": [2, 3],
                            "steps": [
                                {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                {
                                    "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                    "status": "CORTEX_STEP_STATUS_DONE",
                                    "plannerResponse": {"response": "RECOVERED_OK"},
                                },
                            ],
                        }
                    },
                }
            },
        ]
    )
    monkeypatch.setattr(bridge, "stream_agent_updates", lambda _cid: frames)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    session = bridge.Session("/tmp", "acp-stale")
    session.cloud_id = cid
    stop, _, highest = bridge._mirror_until_idle("acp-stale", session, start_step_index=2)
    assert stop == "end_turn"
    assert highest == 4
    assert "RECOVERED_OK" in out.getvalue()


def test_create_remote_conversation_checks_list_conversations_on_early_exit(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A fast-exiting ``agy --remote-agent`` still resolves its conversation on the final poll."""
    calls = {"n": 0}

    launch: list[str] = []

    def _fake_api(path: str, *_a: object, **_kw: object) -> dict:
        if path.startswith("remote:getConversation"):
            return {"prompt": launch[0]}
        assert path == "remote:listConversations"
        calls["n"] += 1
        # Call 1: before snapshot; Call 2: initial loop poll; Call 3: final poll after proc exit.
        if calls["n"] < 3:
            return {"conversations": [{"trajectoryId": "tid-existing"}]}
        return {
            "conversations": [
                {"trajectoryId": "tid-existing"},
                {"trajectoryId": "tid-created-fast"},
            ]
        }

    class FakeProc:
        pid = 999999
        returncode = 0

        def poll(self) -> int:
            return 0

        def wait(self, timeout: float | None = None) -> int:
            return 0

    master_r, master_w = os.pipe()
    os.close(master_w)
    slave_r, slave_w = os.pipe()
    os.close(slave_r)

    monkeypatch.setattr(bridge, "call_api", _fake_api)
    monkeypatch.setattr(bridge.pty, "openpty", lambda: (master_r, slave_w))
    monkeypatch.setattr(bridge.fcntl, "ioctl", lambda *_a, **_kw: b"")

    def _popen(cmd: list[str], **_kw: object) -> FakeProc:
        launch.append(cmd[-1])
        return FakeProc()

    monkeypatch.setattr(bridge.subprocess, "Popen", _popen)
    monkeypatch.setattr(bridge.select, "select", lambda *_a, **_kw: ([], [], []))
    monkeypatch.setattr(bridge.os, "killpg", lambda *_a, **_kw: None)

    tid = bridge.create_remote_conversation("hi", project_id="proj-1")
    assert tid == "tid-created-fast"
    assert 999999 not in bridge._active_create_pgids


def test_execute_once_and_remember_preserve_0600_permissions(bridge: ModuleType) -> None:
    """Completed answer files and ``sessions.json`` keep owner-only ``0o600`` permissions."""
    payload = {"secret": "ok"}  # pragma: allowlist secret
    res = bridge.execute_once("req-perm-check", lambda: payload)
    assert res == payload
    answer_path = bridge._answer_file("req-perm-check")
    assert stat.S_IMODE(answer_path.stat().st_mode) == 0o600

    bridge.remember("acp-perm", "cid-perm")
    assert stat.S_IMODE(bridge.STATE_FILE.stat().st_mode) == 0o600


def test_end_children_signals_active_create_pgids_without_sigterm_deadlock(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``end_children`` terminates active PTY creation process groups cleanly."""
    signaled: list[tuple[int, int]] = []
    monkeypatch.setattr(bridge.os, "killpg", lambda pgid, sig: signaled.append((pgid, sig)))
    bridge._shutting_down.clear()
    bridge._active_create_pgids.add(424242)
    try:
        bridge.end_children()
    finally:
        bridge._active_create_pgids.discard(424242)
        bridge._shutting_down.clear()
    assert (424242, signal.SIGTERM) in signaled
    assert (424242, signal.SIGKILL) in signaled


@pytest.mark.parametrize(
    "terminal_status",
    ["CASCADE_RUN_STATUS_CANCELLED", "CASCADE_RUN_STATUS_ERROR"],
)
def test_followup_after_cancelled_or_error_turn_across_idle_exit(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, terminal_status: str
) -> None:
    """Post-cancel/error follow-ups across idle exit send Turn 2 and mirror unseen steps."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/55555555-6666-7777-8888-999999999999"
    prior_steps = [
        {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"items": [{"text": "turn 1"}]}},
        {
            "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
            "status": "CORTEX_STEP_STATUS_DONE",
            "plannerResponse": {"response": "partial"},
        },
    ]
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {
            "update": {
                "status": terminal_status,
                "fullyIdle": True,
                "mainTrajectoryUpdate": {"stepsUpdate": {"steps": list(prior_steps)}},
            }
        },
    )

    # When prior turn has unseen steps (seen < total_steps), inspect_backlog still mirrors them.
    bridge.remember(f"seen:{cid}", "1")
    assert bridge.inspect_backlog(cid, "turn 2") == (1, True, False)

    # When all prior steps were mirrored (seen == total_steps), inspect_backlog sends Turn 2.
    bridge.remember(f"seen:{cid}", "2")
    assert bridge.inspect_backlog(cid, "turn 2") == (2, False, False)

    out = io.StringIO()
    sent: list[str] = []
    monkeypatch.setattr(bridge, "send_turn", lambda _c, text, model=None: sent.append(text) or {})
    monkeypatch.setattr(
        bridge,
        "stream_agent_updates",
        lambda _cid: iter(
            [
                {
                    "update": {
                        "status": terminal_status,
                        "fullyIdle": True,
                        "mainTrajectoryUpdate": {
                            "stepsUpdate": {"indices": [0, 1], "steps": list(prior_steps)}
                        },
                    }
                },
                {
                    "update": {
                        "status": "CASCADE_RUN_STATUS_IDLE",
                        "fullyIdle": True,
                        "mainTrajectoryUpdate": {
                            "stepsUpdate": {
                                "indices": [2, 3],
                                "steps": [
                                    {"type": "CORTEX_STEP_TYPE_USER_INPUT"},
                                    {
                                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                        "status": "CORTEX_STEP_STATUS_DONE",
                                        "plannerResponse": {"response": "AFTER_TERMINAL_OK"},
                                    },
                                ],
                            }
                        },
                    }
                },
            ]
        ),
    )
    monkeypatch.setattr(bridge, "touch", lambda: None)
    monkeypatch.setattr(bridge.sys, "stdout", out)

    bridge.SESSIONS.clear()
    s = bridge.Session("/tmp", "acp-after-term")
    s.cloud_id = cid
    s.marked = True
    bridge.SESSIONS["acp-after-term"] = s
    stop, _, highest = bridge.run_turn("acp-after-term", "turn 2")
    assert stop == "end_turn"
    assert highest == 4
    assert sent == ["turn 2"]
    assert "AFTER_TERMINAL_OK" in out.getvalue()


def test_split_replay_adoption_persists_acp_id_before_announce_on_early_failure(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Adopted ``acp_id -> cloud_id`` persists even if ``inspect_backlog`` fails pre-announce."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/66666666-7777-8888-9999-aaaaaaaaaaaa"
    deleted: list[str] = []

    def _boom(_cid: str, _prompt: str) -> tuple[int, bool, bool]:
        raise RuntimeError("transient backlog failure")

    monkeypatch.setattr(bridge, "inspect_backlog", _boom)
    monkeypatch.setattr(bridge, "delete_conversation", lambda c: deleted.append(c))
    monkeypatch.setattr(bridge, "touch", lambda: None)

    bridge.SESSIONS.clear()
    bridge.SESSIONS["acp-fail"] = bridge.Session("/tmp", "acp-fail")
    replay = (
        f"{bridge.REPLAY_HEAD}turn 1\nassistant: {bridge.MARKER}{cid}\n\nok\n"
        f"{bridge.REPLAY_TAIL}turn 2"
    )
    with pytest.raises(RuntimeError, match="transient backlog failure"):
        bridge.run_turn("acp-fail", replay)

    assert bridge.recall().get("acp-fail") == cid
    bridge.SESSIONS.clear()
    assert bridge.handle_session_ended({"sessionId": "acp-fail"}) == {"deleted": [cid]}
    assert deleted == [cid]


def test_step_projector_extracts_generic_step_args_and_strips_display_keys(
    bridge: ModuleType,
) -> None:
    """CORTEX_STEP_TYPE_GENERIC tool calls preserve ``generic.args`` in ACP ``rawInput``."""
    projector = bridge.StepProjector(start_step_index=0)
    frame = {
        "trajectoryId": "traj-generic",
        "mainTrajectoryUpdate": {
            "stepsUpdate": {
                "indices": [0, 1, 2],
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_GENERIC",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {
                            "toolCall": {
                                "id": "tc-1",
                                "name": "manage_task",
                            }
                        },
                        "generic": {
                            "args": {
                                "Action": "status",
                                "TaskId": "task-42",
                                "toolAction": "Checking task",
                                "toolSummary": "Check task status",
                            },
                            "result": {
                                "result": "Status: RUNNING",
                                "stepRenderInfo": {"title": "task-42"},
                            },
                        },
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_GENERIC",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "metadata": {
                            "toolCall": {
                                "id": "tc-2",
                                "name": "manage_task",
                                "argumentsJson": json.dumps(
                                    {
                                        "Action": "list",
                                        "toolAction": "Listing",
                                        "toolSummary": "List tasks",
                                    }
                                ),
                            }
                        },
                        "generic": {"args": {"Action": "ignored"}, "result": "none"},
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_VIEW_FILE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "viewFile": {
                            "absolutePath": "/repo/app.py",
                            "startLine": 1,
                            "content": "print(1)",
                        },
                    },
                ],
            }
        },
    }
    updates, perms = projector.apply(frame)
    assert perms == []
    tool_calls = [u for u in updates if u["sessionUpdate"] == "tool_call"]
    assert len(tool_calls) == 3
    assert tool_calls[0]["title"] == "manage_task"
    assert tool_calls[0]["rawInput"] == {"Action": "status", "TaskId": "task-42"}
    assert tool_calls[1]["rawInput"] == {"Action": "list"}
    assert tool_calls[2]["rawInput"] == {
        "absolutePath": "/repo/app.py",
        "startLine": 1,
        "content": "print(1)",
    }


def test_concurrent_launches_on_one_workspace_get_their_own_conversations(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Concurrent launches run side by side and each takes the conversation with its prompt."""
    locks = threading.local()
    # A lock left by an older bridge on this host no longer holds up a launch.
    bridge.STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    old_lock = (bridge.STATE_FILE.parent / "create.lock").open("w")
    fcntl.flock(old_lock.fileno(), fcntl.LOCK_EX)
    conversations: dict[str, str] = {}
    both_created = threading.Barrier(2)

    class FakeProc:
        pid = 999999
        returncode = 0

        def poll(self) -> None:
            return None

        def wait(self, timeout: float | None = None) -> int:
            return 0

    def _popen(cmd: list[str], **_kw: object) -> FakeProc:
        # Someone else's conversation appears first in the account-wide list.
        conversations.setdefault("tid-foreign", "hi")
        conversations[f"tid-{locks.name}"] = cmd[-1]
        return FakeProc()

    def _select(*_a: object) -> tuple[list[int], list[int], list[int]]:
        # Both conversations exist before either launch first polls the list.
        both_created.wait(timeout=10)
        return [], [], []

    def _fake_api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": tid} for tid in list(conversations)]}
        return {"prompt": conversations[path.partition("=")[2]]}

    def _pty() -> tuple[int, int]:
        return os.open(os.devnull, os.O_RDONLY), os.open(os.devnull, os.O_WRONLY)

    monkeypatch.setattr(bridge, "call_api", _fake_api)
    monkeypatch.setattr(bridge.pty, "openpty", _pty)
    monkeypatch.setattr(bridge.fcntl, "ioctl", lambda *_a, **_kw: b"")
    monkeypatch.setattr(bridge.subprocess, "Popen", _popen)
    monkeypatch.setattr(bridge.select, "select", _select)
    monkeypatch.setattr(bridge.os, "killpg", lambda *_a, **_kw: None)

    def _launch(name: str) -> str:
        locks.name = name
        return bridge.create_remote_conversation("hi", project_id="proj-1")

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(_launch, ["a", "b"], timeout=20)) == ["tid-a", "tid-b"]
    old_lock.close()


def test_markerless_replay_is_adopted_only_by_the_session_that_wrote_it(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Same workspace and first message in another session never adopts this conversation."""
    cid = "v1/default/jetski_remote_agents_3p_devbox/bbbbbbbb-cccc-dddd-eeee-ffffffffffff"
    replay = f"{bridge.REPLAY_HEAD}hi\n\n{bridge.REPLAY_TAIL}retry"
    monkeypatch.setattr(bridge.os, "getppid", lambda: 101)
    bridge.remember(bridge.first_prompt_key("/workspace/repo", "hi"), cid)
    assert bridge.split_replay(replay, "/workspace/repo") == (cid, "retry")

    monkeypatch.setattr(bridge.os, "getppid", lambda: 202)
    assert bridge.split_replay(replay, "/workspace/repo") == (None, replay)


@pytest.mark.parametrize(
    "text",
    [
        f"[omnigent-launch:{'0' * 32}]\n\nretry me",
        f"retry me\n\n[omnigent-launch:{'0' * 32}]",
    ],
    ids=["leading-tag", "legacy-trailing-tag"],
)
def test_inspect_backlog_matches_a_retried_launch_prompt(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, text: str
) -> None:
    """The launch tag on the first prompt does not make its retry look like a new message."""
    step = {"type": "CORTEX_STEP_TYPE_USER_INPUT", "userInput": {"items": [{"text": text}]}}
    monkeypatch.setattr(
        bridge,
        "get_conversation",
        lambda _cid: {"update": {"mainTrajectoryUpdate": {"stepsUpdate": {"steps": [step]}}}},
    )
    assert bridge.inspect_backlog("cid-tagged", "retry me")[2] is True


# Behaves like agy's folder-trust gate: an untrusted cwd blocks on the prompt forever.
_FAKE_AGY = """\
import json, os, pathlib, sys, time

settings = pathlib.Path(os.environ["FAKE_AGY_SETTINGS"])
launches = pathlib.Path(os.environ["FAKE_AGY_CREATED"] + ".launches")
with launches.open("a") as fh:
    fh.write(sys.argv[-1].split("\\n", 1)[0] + "\\n")
trusted = json.loads(settings.read_text()).get("trustedWorkspaces", [])
if os.getcwd() not in trusted or os.environ.get("FAKE_AGY_HANG"):
    print(os.environ.get("FAKE_AGY_HANG") or "Do you trust the contents of this project?")
    sys.stdout.flush()
elif len(launches.read_text().splitlines()) <= int(os.environ.get("FAKE_AGY_EMPTY_BOX", "0")):
    rule = "\u2500" * 160
    echo = sys.argv[-1] if os.environ.get("FAKE_AGY_ECHO") else ""
    print(echo, rule, "> ", rule, "? for shortcuts", sep="\\n", flush=True)
else:
    pathlib.Path(os.environ["FAKE_AGY_CREATED"]).write_text(sys.argv[-1])
time.sleep(30)
"""


def _fake_agy(bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    script = tmp_path / "agy"
    script.write_text(f"#!{sys.executable}\n{_FAKE_AGY}")
    script.chmod(0o755)
    created = tmp_path / "created"
    monkeypatch.setenv("FAKE_AGY_SETTINGS", str(bridge.AGY_SETTINGS_FILE))
    monkeypatch.setenv("FAKE_AGY_CREATED", str(created))
    monkeypatch.delenv("FAKE_AGY_HANG", raising=False)
    monkeypatch.delenv("FAKE_AGY_EMPTY_BOX", raising=False)
    monkeypatch.delenv("FAKE_AGY_ECHO", raising=False)
    monkeypatch.setattr(bridge, "AGY_CLI", str(script))
    monkeypatch.setattr(bridge, "resolve_cli_model", lambda _m: None)

    def _fake_api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": "tid-1"}] if created.exists() else []}
        return {"prompt": created.read_text()}

    monkeypatch.setattr(bridge, "call_api", _fake_api)
    return script


def test_create_remote_conversation_launches_in_a_trusted_empty_directory(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A launch from a never-trusted checkout gets past agy's folder-trust prompt."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 10)
    bridge.AGY_SETTINGS_FILE.write_text(
        json.dumps({"model": "keep-me", "trustedWorkspaces": ["/already/trusted"]})
    )
    bridge.AGY_SETTINGS_FILE.chmod(0o640)

    assert bridge.create_remote_conversation("hi", project_id="proj-1") == "tid-1"

    launch_dir = (bridge.STATE_FILE.parent / "launch-cwd").resolve()
    assert list(launch_dir.iterdir()) == []
    assert json.loads(bridge.AGY_SETTINGS_FILE.read_text()) == {
        "model": "keep-me",
        "trustedWorkspaces": ["/already/trusted", str(launch_dir)],
    }
    assert stat.S_IMODE(bridge.AGY_SETTINGS_FILE.stat().st_mode) == 0o640


def test_prepare_launch_dir_trusts_once_through_a_symlinked_or_missing_settings_file(
    bridge: ModuleType, tmp_path: Path
) -> None:
    """A missing file is created, a symlink stays a symlink, and repeats add nothing."""
    target = tmp_path / "dotfiles" / "settings.json"
    bridge.AGY_SETTINGS_FILE.symlink_to(target)
    workspace = bridge._prepare_launch_dir()
    assert bridge._prepare_launch_dir() == workspace
    assert bridge.AGY_SETTINGS_FILE.is_symlink()
    assert json.loads(target.read_text()) == {"trustedWorkspaces": [workspace]}
    assert [p.name for p in target.parent.iterdir()] == ["settings.json"]


@pytest.mark.parametrize("content", ["{not json", "[1]", '{"trustedWorkspaces": "/a/string"}'])
def test_prepare_launch_dir_leaves_unreadable_settings_untouched(
    bridge: ModuleType, content: str
) -> None:
    """Settings the bridge does not understand are never rewritten."""
    bridge.AGY_SETTINGS_FILE.write_text(content)
    bridge._prepare_launch_dir()
    assert bridge.AGY_SETTINGS_FILE.read_text() == content


def test_create_remote_conversation_timeout_reports_the_terminal_output(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The timeout names what the TUI showed, without escape codes or credentials."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 2)
    monkeypatch.setenv(
        "FAKE_AGY_HANG",
        "\x1b]0;title\x07\x1b[1mSi\x1b[0mgn\x1b[5Cin required\n"
        "open https://example.com/auth?code=sekrit-query\n"
        "access_token=sekrit-pair ya29.sekrit-google Authorization: Bearer sekrit-bearer "
        '{"refresh_token": "sekrit-json"}',
    )
    with pytest.raises(RuntimeError) as excinfo:
        bridge.create_remote_conversation("hi", project_id="proj-1")
    message = str(excinfo.value)
    assert message.startswith(
        "timed out after 2s waiting for remote conversation: Sign in required"
    )
    assert "https://example.com/auth?***" in message
    assert "sekrit" not in message
    assert "title" not in message
    assert message.isprintable()


def test_pty_excerpt_keeps_only_the_end(bridge: ModuleType) -> None:
    """A long screen is cut from the front, after masking."""
    excerpt = bridge._pty_excerpt(b"x" * 1000 + b" the end")
    assert len(excerpt) == bridge.PTY_EXCERPT_CHARS
    assert excerpt.endswith("the end")


def _git(cwd: Path, *args: str) -> None:
    subprocess.run(
        ["git", "-C", str(cwd), "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        check=True,
        capture_output=True,
    )


def test_detect_checkout_github_sends_only_branches_origin_has(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Local-only and deleted-on-origin branches are not offered as ``defaultBranch``."""
    monkeypatch.setenv("AGY_CLOUD_REPO", "org/proj")
    origin, work = tmp_path / "origin.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "pushed", str(work)], check=True)
    _git(work, "commit", "-q", "--allow-empty", "-m", "init")
    _git(work, "remote", "add", "origin", str(origin))
    _git(work, "push", "-q", "origin", "pushed", "pushed:gone", "pushed:nested/local-only")

    assert bridge.detect_checkout_github(str(work)) == ("org/proj", "pushed")
    _git(work, "checkout", "-q", "-b", "local-only")
    assert bridge.detect_checkout_github(str(work)) == ("org/proj", None)
    # The stale tracking ref must not outvote a reachable origin.
    _git(work, "checkout", "-q", "-b", "gone")
    _git(origin, "branch", "-D", "gone")
    assert bridge.detect_checkout_github(str(work)) == ("org/proj", None)

    # Unreachable origin: the tracking refs answer.
    _git(work, "remote", "set-url", "origin", str(tmp_path / "missing.git"))
    assert bridge.detect_checkout_github(str(work)) == ("org/proj", "gone")
    _git(work, "checkout", "-q", "local-only")
    assert bridge.detect_checkout_github(str(work)) == ("org/proj", None)


def test_branch_on_origin_falls_back_when_origin_hangs(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stalled remote is bounded and answered by the tracking ref."""
    monkeypatch.delenv("GIT_TERMINAL_PROMPT", raising=False)
    seen: list[dict] = []

    def _run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        if "ls-remote" in cmd:
            seen.append(kwargs)
            raise subprocess.TimeoutExpired(cmd, 1)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(bridge.subprocess, "run", _run)
    assert bridge._branch_on_origin("/repo", "feature") is True
    assert seen[0]["timeout"] == bridge.GIT_REMOTE_TIMEOUT_S
    assert seen[0]["env"]["GIT_TERMINAL_PROMPT"] == "0"
    assert seen[0]["stdin"] == subprocess.DEVNULL


def _launches(tmp_path: Path) -> list[str]:
    return (tmp_path / "created.launches").read_text().splitlines()


def test_create_remote_conversation_retries_an_idle_empty_prompt_box(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A TUI that never submits ``-i`` is killed and relaunched with the same tag."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_AGY_EMPTY_BOX", "1")
    monkeypatch.setattr(bridge, "PROMPT_IDLE_S", 1)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 20)
    killed: list[int] = []
    real_killpg = os.killpg

    def _killpg(pgid: int, sig: int) -> None:
        killed.append(pgid)
        real_killpg(pgid, sig)

    monkeypatch.setattr(bridge.os, "killpg", _killpg)

    assert bridge.create_remote_conversation("hi", project_id="proj-1") == "tid-1"

    first, second = _launches(tmp_path)
    assert first == second
    assert len(set(killed)) == 2
    assert not bridge._active_create_pgids


def test_create_remote_conversation_stops_retrying_after_the_last_attempt(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The last attempt waits out the deadline and reports the empty box."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_AGY_EMPTY_BOX", "99")
    monkeypatch.setattr(bridge, "PROMPT_IDLE_S", 0.5)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 6)

    with pytest.raises(RuntimeError, match=r"timed out after 6s.*> ─"):
        bridge.create_remote_conversation("hi", project_id="proj-1")

    assert len(_launches(tmp_path)) == bridge.LAUNCH_ATTEMPTS


def test_create_remote_conversation_does_not_relaunch_an_echoed_prompt(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A submitted prompt also leaves an empty box; its echoed tag stops the retry."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_AGY_EMPTY_BOX", "99")
    monkeypatch.setenv("FAKE_AGY_ECHO", "1")
    monkeypatch.setattr(bridge, "PROMPT_IDLE_S", 0.5)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 3)

    with pytest.raises(RuntimeError, match="timed out after 3s"):
        bridge.create_remote_conversation("hi", project_id="proj-1")

    assert len(_launches(tmp_path)) == 1


def test_create_remote_conversation_adopts_a_late_conversation_instead_of_relaunching(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A conversation that appears as the stalled launch is killed is used, not duplicated."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setenv("FAKE_AGY_EMPTY_BOX", "99")
    monkeypatch.setattr(bridge, "PROMPT_IDLE_S", 0.5)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 20)
    late: dict[str, str] = {}
    real_run = bridge._run_launch

    def _run(cmd: list[str], *args: object, **kwargs: object) -> str | None:
        tid = real_run(cmd, *args, **kwargs)
        late["tid-late"] = cmd[-1]
        return tid

    def _fake_api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": tid} for tid in late]}
        return {"prompt": late[path.partition("=")[2]]}

    monkeypatch.setattr(bridge, "_run_launch", _run)
    monkeypatch.setattr(bridge, "call_api", _fake_api)

    assert bridge.create_remote_conversation("hi", project_id="proj-1") == "tid-late"
    assert len(_launches(tmp_path)) == 1


def test_trust_workspace_keeps_every_concurrent_entry(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two launches editing ``trustedWorkspaces`` at once do not drop each other's entry."""
    bridge.AGY_SETTINGS_FILE.write_text("{}")
    real_loads = json.loads
    both_read = threading.Barrier(2)

    def _loads(text: str) -> object:
        data = real_loads(text)
        # Unlocked, both readers meet here holding the same old content.
        with contextlib.suppress(threading.BrokenBarrierError):
            both_read.wait(timeout=1)
        return data

    monkeypatch.setattr(bridge.json, "loads", _loads)
    with ThreadPoolExecutor(max_workers=2) as pool:
        list(pool.map(bridge._trust_workspace, ["/a", "/b"]))
    monkeypatch.undo()

    assert sorted(json.loads(bridge.AGY_SETTINGS_FILE.read_text())["trustedWorkspaces"]) == [
        "/a",
        "/b",
    ]


@pytest.mark.parametrize("recorded", [None, "cid-recorded"])
def test_session_ended_deletes_the_conversation_the_server_names(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, recorded: str | None
) -> None:
    """A bridge that recorded nothing, or something else, still deletes what the server saw."""
    deleted: list[str] = []
    monkeypatch.setattr(bridge, "delete_conversation", deleted.append)
    if recorded:
        bridge.remember("acp-1", recorded)

    result = bridge.handle_session_ended({"sessionId": "acp-1", "cloudSessionId": "cid-named"})

    expected = [cid for cid in (recorded, "cid-named") if cid]
    assert deleted == expected and result == {"deleted": expected}


@pytest.mark.parametrize(("status", "answer"), [(500, "error"), (404, "result")])
def test_session_ended_answers_an_error_when_the_conversation_may_still_run(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, status: int, answer: str
) -> None:
    """A failed delete must fail the archive; a conversation already gone must not."""
    out = io.StringIO()

    def _delete(cascade_id: str) -> None:
        raise RuntimeError(f"remote:deleteConversation failed ({status}): nope")

    bridge.remember("acp-1", "cid-1")
    monkeypatch.setattr(bridge, "delete_conversation", _delete)
    request = {
        "id": 7,
        "method": bridge.SESSION_ENDED_METHOD,
        "params": {"sessionId": "acp-1"},
    }
    monkeypatch.setattr(bridge.sys, "stdin", io.StringIO(json.dumps(request) + "\n"))
    monkeypatch.setattr(bridge.sys, "stdout", out)

    bridge._read_requests()

    [reply] = [json.loads(line) for line in out.getvalue().splitlines()]
    assert reply["id"] == 7 and answer in reply


_LIMIT = (
    "Reached the limit of 15 running environments; wait for one to stop or delete a conversation"
)


def test_create_remote_conversation_fails_at_once_at_the_environment_limit(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The refusal ends the launch long before the create timeout."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 30)
    monkeypatch.setenv("FAKE_AGY_HANG", f"\x1b[31mHTTP 429:\x1b[0m {_LIMIT}")
    started = time.monotonic()

    with pytest.raises(bridge.CapacityError, match=r"\(429\).* 15 running environments"):
        bridge.create_remote_conversation("hi", project_id="proj-1")

    assert time.monotonic() - started < 15


def test_a_prompt_quoting_the_environment_limit_is_not_a_refusal(bridge: ModuleType) -> None:
    """agy echoes the prompt, so a task about this very error must still launch."""
    screen = f"> fix the bug: {_LIMIT}".encode()
    bridge._raise_if_at_capacity(screen, f"fix the bug:\n{_LIMIT}")
    with pytest.raises(bridge.CapacityError):
        bridge._raise_if_at_capacity(screen, "say hi")


_DAILY = (
    "You've used today's allowance of remote agent environment time, "
    "so a new environment can't start right now."
)


@pytest.mark.parametrize(
    "screen",
    [
        _DAILY,
        _DAILY.replace("'", "’"),
        # A TUI redraw can position words without emitting the spaces between them.
        _DAILY.replace(" ", "\x1b[1C"),
        _DAILY.replace(" ", ""),
        "Your daily allowance of remote agent environment time is used up.",
    ],
    ids=["plain", "curly-apostrophe", "cursor-moves", "no-spaces", "daily-wording"],
)
def test_create_remote_conversation_fails_at_once_at_the_daily_allowance(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, screen: str
) -> None:
    """A spent daily allowance ends the launch and is not reported as the running cap."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 30)
    monkeypatch.setenv("FAKE_AGY_HANG", f"\x1b[31mHTTP 429:\x1b[0m {screen}")
    started = time.monotonic()

    with pytest.raises(bridge.CapacityError, match=r"daily quota exhausted \(429\)"):
        bridge.create_remote_conversation("hi", project_id="proj-1")

    assert time.monotonic() - started < 15


def test_a_prompt_quoting_the_daily_allowance_is_not_a_refusal(bridge: ModuleType) -> None:
    screen = f"> fix the bug: {_DAILY}".encode()
    bridge._raise_if_at_capacity(screen, f"fix the bug:\n{_DAILY}")
    with pytest.raises(bridge.CapacityError):
        bridge._raise_if_at_capacity(screen, "say hi")


@pytest.mark.parametrize(
    ("body", "error", "message"),
    [
        (_LIMIT, "CapacityError", "15 running environments"),
        (json.dumps({"error": {"code": 429, "message": _DAILY}}), "CapacityError", "daily quota"),
        (_DAILY.replace("'", "\\u0027"), "CapacityError", "daily quota"),
        # Past the 300 characters that an error message keeps.
        (" " * 400 + _DAILY, "CapacityError", "daily quota"),
        ("slow down", "RuntimeError", "slow down"),
    ],
    ids=["running-cap", "daily-json", "daily-escaped", "daily-long-body", "other"],
)
def test_call_api_names_the_capacity_limit(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, body: str, error: str, message: str
) -> None:
    """Only the capacity limits are capacity errors; other 429s keep their detail."""

    def _refuse(req: urllib.request.Request, **_kw: object) -> None:
        raise urllib.error.HTTPError(
            req.full_url, 429, "busy", Message(), io.BytesIO(body.encode())
        )

    monkeypatch.setattr(bridge, "_headers", lambda **_kw: {})
    monkeypatch.setattr(bridge.urllib.request, "urlopen", _refuse)

    with pytest.raises(RuntimeError) as excinfo:
        bridge.call_api("remote:sendUserCascadeMessage", {})

    assert type(excinfo.value).__name__ == error
    assert message in str(excinfo.value)


def test_create_remote_conversation_prepends_launch_tag_header(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The launch tag is placed on a leading header line before the prompt body."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 10)
    long_body = "x" * 2000 + "\nfinal line"

    assert bridge.create_remote_conversation(long_body, project_id="proj-1") == "tid-1"

    sent = (tmp_path / "created").read_text()
    header, sep, body = sent.partition("\n\n")
    assert sep == "\n\n"
    assert bridge.LAUNCH_TAG_RE.fullmatch(header) is not None
    assert body == long_body


def test_create_remote_conversation_logs_per_poll_miss_and_error_diagnostics(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_find_new_tid`` logs candidate counts, untagged hits, and ``get_conversation`` errors."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 10)
    created = tmp_path / "created"
    logs: list[str] = []
    monkeypatch.setattr(bridge, "log", logs.append)

    poll_count = 0

    def _api(path: str, *_a: object, **_kw: object) -> dict:
        nonlocal poll_count
        if path == "remote:listConversations":
            poll_count += 1
            if poll_count == 1:
                return {"conversations": [{"trajectoryId": "tid-old"}]}
            if poll_count == 2:
                return {"conversations": [{"trajectoryId": "tid-old"}]}
            return {
                "conversations": [
                    {"trajectoryId": "tid-old"},
                    {"trajectoryId": "tid-err"},
                    {"trajectoryId": "tid-other"},
                ]
            }
        if "tid-err" in path:
            if poll_count < 4:
                raise RuntimeError("503 backend not ready")
            return {"prompt": created.read_text()}
        return {"prompt": "some unrelated session"}

    monkeypatch.setattr(bridge, "call_api", _api)

    assert bridge.create_remote_conversation("hi", project_id="proj-1") == "tid-err"

    assert any("_find_new_tid: 0 new candidate trajectoryId(s)" in line for line in logs)
    assert any(
        "_find_new_tid: 2 new candidate trajectoryId(s), 0 matched "
        "(no_tag=1, errors=1: tid-err (RuntimeError: 503 backend not ready))" in line
        for line in logs
    )


def test_create_remote_conversation_extends_deadline_while_pty_is_active(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Active PTY progress extends past ``CREATE_TIMEOUT_S`` and adopts the late conversation."""
    script = tmp_path / "agy-active"
    created = tmp_path / "created"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys, time\n"
        "for step in range(10):\n"
        "    print(f'Running remote step {step}', flush=True)\n"
        "    if step == 5:\n"
        f"        pathlib.Path({str(created)!r}).write_text(sys.argv[-1])\n"
        "    time.sleep(0.35)\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(bridge, "AGY_CLI", str(script))
    monkeypatch.setattr(bridge, "resolve_cli_model", lambda _m: None)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 1.2)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_WINDOW_S", 1.0)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_EXTEND_S", 1.5)
    monkeypatch.setattr(bridge, "CREATE_MAX_TIMEOUT_S", 8.0)

    logs: list[str] = []
    monkeypatch.setattr(bridge, "log", logs.append)

    def _api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": "tid-slow"}] if created.exists() else []}
        return {"prompt": created.read_text()}

    monkeypatch.setattr(bridge, "call_api", _api)

    assert bridge.create_remote_conversation("long task", project_id="proj-1") == "tid-slow"
    assert any(
        "PTY active during launch" in line and "extending create deadline" in line for line in logs
    )


def test_create_remote_conversation_caps_active_pty_extensions(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Continuous PTY output still terminates at ``CREATE_MAX_TIMEOUT_S``."""
    script = tmp_path / "agy-noisy"
    script.write_text(
        f"#!{sys.executable}\n"
        "import time\n"
        "for step in range(40):\n"
        "    print(f'still working {step}', flush=True)\n"
        "    time.sleep(0.2)\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(bridge, "AGY_CLI", str(script))
    monkeypatch.setattr(bridge, "resolve_cli_model", lambda _m: None)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 1.0)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_WINDOW_S", 1.0)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_EXTEND_S", 1.0)
    monkeypatch.setattr(bridge, "CREATE_MAX_TIMEOUT_S", 2.5)
    monkeypatch.setattr(bridge, "call_api", lambda *_a, **_kw: {"conversations": []})

    started = time.monotonic()
    with pytest.raises(
        RuntimeError, match=r"timed out after [23]s waiting for remote conversation"
    ):
        bridge.create_remote_conversation("noisy task", project_id="proj-1")
    elapsed = time.monotonic() - started
    assert 2.0 <= elapsed < 6.0


def test_create_remote_conversation_cleans_up_orphaned_tagged_conversation_on_failure(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A failed launch cancels and deletes any newly-created conversation carrying its tag."""
    script = tmp_path / "agy-exit-late"
    captured = tmp_path / "captured"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys\n"
        f"pathlib.Path({str(captured)!r}).write_text(sys.argv[-1])\n"
        "print('transient CLI crash', flush=True)\n"
        "sys.exit(2)\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(bridge, "AGY_CLI", str(script))
    monkeypatch.setattr(bridge, "resolve_cli_model", lambda _m: None)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 5)

    cancelled: list[str] = []
    deleted: list[str] = []
    list_calls = 0

    def _api(path: str, payload: dict | None = None, **_kw: object) -> dict:
        nonlocal list_calls
        if path == "remote:listConversations":
            list_calls += 1
            # Invisible during launch polls; appears for the post-failure cleanup sweep.
            if list_calls <= 3:
                return {"conversations": [{"trajectoryId": "tid-existing"}]}
            return {
                "conversations": [
                    {"trajectoryId": "tid-existing"},
                    {"trajectoryId": "tid-other"},
                    {"trajectoryId": "tid-orphan"},
                ]
            }
        if path == "remote:cancelCascade":
            assert payload is not None
            cancelled.append(str(payload["cascadeId"]))
            return {}
        if path == "remote:deleteConversation":
            assert payload is not None
            deleted.append(str(payload["conversationId"]))
            return {}
        if "tid-orphan" in path:
            return {"prompt": captured.read_text()}
        return {"prompt": "unrelated conversation"}

    monkeypatch.setattr(bridge, "call_api", _api)

    with pytest.raises(RuntimeError, match="exited with code 2"):
        bridge.create_remote_conversation("work", project_id="proj-1")

    assert cancelled == ["tid-orphan"]
    assert deleted == ["tid-orphan"]


def test_get_conversation_appends_encoded_page_token_only_when_set(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``get_conversation`` appends an URL-encoded ``pageToken`` only when provided."""
    seen: list[str] = []
    monkeypatch.setattr(bridge, "call_api", lambda path, *_a, **_kw: seen.append(path) or {})

    bridge.get_conversation("v1/conv/1")
    bridge.get_conversation("v1/conv/1", page_token="tok/with+chars=1")

    assert seen == [
        "remote:getConversation?conversationId=v1%2Fconv%2F1",
        "remote:getConversation?conversationId=v1%2Fconv%2F1&pageToken=tok%2Fwith%2Bchars%3D1",
    ]


def test_create_remote_conversation_follows_next_page_token_to_match_launch_tag(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """``_inspect_candidate`` follows ``nextPageToken`` across pages and stops on first match."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 10)
    created = tmp_path / "created"
    requested_paths: list[str] = []

    def _api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": "tid-paged"}] if created.exists() else []}
        requested_paths.append(path)
        if "pageToken=" not in path:
            return {"update": {"steps": ["recent-3"]}, "nextPageToken": "page-2"}
        if "pageToken=page-2" in path:
            return {"update": {"steps": ["recent-2"]}, "nextPageToken": "page-3"}
        if "pageToken=page-3" in path:
            return {"prompt": created.read_text(), "nextPageToken": "page-4-unused"}
        raise AssertionError(f"unexpected extra page fetch: {path}")

    monkeypatch.setattr(bridge, "call_api", _api)

    assert bridge.create_remote_conversation("long brief", project_id="proj-1") == "tid-paged"
    assert requested_paths == [
        "remote:getConversation?conversationId=tid-paged",
        "remote:getConversation?conversationId=tid-paged&pageToken=page-2",
        "remote:getConversation?conversationId=tid-paged&pageToken=page-3",
    ]


@pytest.mark.parametrize("mode", ["exhausted", "cycle", "capped"])
def test_create_remote_conversation_stops_pagination_cleanly_when_tag_absent(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, mode: str
) -> None:
    """Pagination stops on missing token, token cycle, or ``MAX_CONVERSATION_PAGES``."""
    _fake_agy(bridge, monkeypatch, tmp_path)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 10)
    monkeypatch.setattr(bridge, "MAX_CONVERSATION_PAGES", 4)
    created = tmp_path / "created"
    other_calls: list[str] = []

    def _api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            if not created.exists():
                return {"conversations": []}
            return {
                "conversations": [
                    {"trajectoryId": "tid-other"},
                    {"trajectoryId": "tid-mine"},
                ]
            }
        if "tid-mine" in path:
            return {"prompt": created.read_text()}
        other_calls.append(path)
        if mode == "exhausted":
            if "pageToken=" not in path:
                return {"update": {}, "nextPageToken": "p2"}
            return {"update": {}, "nextPageToken": None}
        if mode == "cycle":
            if "pageToken=" not in path:
                return {"update": {}, "nextPageToken": "loop-tok"}
            return {"update": {}, "nextPageToken": "loop-tok"}
        # mode == "capped": always returns a fresh token.
        return {"update": {}, "nextPageToken": f"p-{len(other_calls) + 1}"}

    monkeypatch.setattr(bridge, "call_api", _api)

    assert bridge.create_remote_conversation("work", project_id="proj-1") == "tid-mine"
    expected_pages = {"exhausted": 2, "cycle": 2, "capped": 4}[mode]
    assert len(other_calls) == expected_pages


def test_at_empty_prompt_ignores_active_remote_spinner_and_extends_deadline(
    bridge: ModuleType, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Active remote status box with rules and spinner is not treated as an empty prompt."""
    rule = "\u2500" * 40
    launch_tag = f"[omnigent-launch:{'a' * 32}]"
    active_screen = (
        f"{rule}\n> \n{rule}\nesc to cancel remote · Omnigent Cloud · ⣽ Targeting...\n"
    ).encode()
    idle_screen = f"{rule}\n> \n{rule}\n? for shortcuts\n".encode()

    assert bridge._at_empty_prompt(active_screen, launch_tag) is False
    assert bridge._at_empty_prompt(idle_screen, launch_tag) is True

    script = tmp_path / "agy-spinner"
    created = tmp_path / "created"
    script.write_text(
        f"#!{sys.executable}\n"
        "import pathlib, sys, time\n"
        f"rule = {rule!r}\n"
        "frames = ['⣾', '⣽', '⣻', '⢿', '⡿', '⣟', '⣯', '⣷']\n"
        "for step in range(10):\n"
        "    frame = frames[step % len(frames)]\n"
        "    status = f'esc to cancel remote · Omnigent Cloud · {frame} Working'\n"
        "    print(f'{rule}\\n> \\n{rule}\\n{status}', flush=True)\n"
        "    if step == 5:\n"
        f"        pathlib.Path({str(created)!r}).write_text(sys.argv[-1])\n"
        "    time.sleep(0.35)\n"
    )
    script.chmod(0o755)
    monkeypatch.setattr(bridge, "AGY_CLI", str(script))
    monkeypatch.setattr(bridge, "resolve_cli_model", lambda _m: None)
    monkeypatch.setattr(bridge, "CREATE_TIMEOUT_S", 1.2)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_WINDOW_S", 1.0)
    monkeypatch.setattr(bridge, "CREATE_ACTIVE_EXTEND_S", 1.5)
    monkeypatch.setattr(bridge, "CREATE_MAX_TIMEOUT_S", 8.0)

    logs: list[str] = []
    monkeypatch.setattr(bridge, "log", logs.append)

    def _api(path: str, *_a: object, **_kw: object) -> dict:
        if path == "remote:listConversations":
            return {"conversations": [{"trajectoryId": "tid-spinner"}] if created.exists() else []}
        return {"prompt": created.read_text()}

    monkeypatch.setattr(bridge, "call_api", _api)

    assert bridge.create_remote_conversation("spinner task", project_id="proj-1") == "tid-spinner"
    assert any(
        "PTY active during launch" in line and "extending create deadline" in line for line in logs
    )
