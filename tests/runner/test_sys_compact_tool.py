"""sys_compact schedules the session's own compaction for after its turn, then can resume it."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.inner.terminal import TerminalInstance
from omnigent.onboarding import ambient
from omnigent.runner import self_control
from omnigent.runner.session_compact import (
    COMPACT_HARNESSES,
    COMPACT_INSTRUCTION_HARNESSES,
    COMPACT_SHAKE_HARNESSES,
    COMPACTION_ITEM_HARNESSES,
    RESUME_PREFIX,
    CompactTiming,
    _has_claude_compact_methods_plugin,
    execute_compact,
)
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals.registry import TerminalRegistry
from omnigent.tools.manager import ToolManager

_FAST = CompactTiming(poll_s=0.001, cap_s=0.05, fallback_s=0.001)
# The session reads this prefix to learn its compaction did not run.
FAILED_PREFIX = "[sys_compact failed] "
_REFUSAL = "Compaction failed: runner returned 503: a dialog holds the Claude terminal"


class _Server:
    """A fake Omnigent server: scripted status polls, compaction items and a recorded event log."""

    def __init__(
        self,
        statuses: list[str] | None = None,
        *,
        compact_status: int = 200,
        item_after_compact: bool = True,
        prior_item: bool = False,
        failing_item_polls: int = 0,
    ) -> None:
        self.statuses = statuses or ["idle"]
        self.compact_status = compact_status
        self.item_after_compact = item_after_compact
        # An earlier compaction of the session, and how many lookups after compact fail.
        self.prior_item = prior_item
        self.failing_item_polls = failing_item_polls
        self.log: list[tuple[str, Any]] = []
        self._compacted = False
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://test"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET" and path.endswith("/items"):
            self.log.append(("items", None))
            if self._compacted and self.failing_item_polls > 0:
                self.failing_item_polls -= 1
                return httpx.Response(503)
            if self._compacted and self.item_after_compact:
                return httpx.Response(200, json={"data": [{"id": "cmp_new"}]})
            prior = [{"id": "cmp_old"}] if self.prior_item else []
            return httpx.Response(200, json={"data": prior})
        if request.method == "GET":
            status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
            self.log.append(("status", status))
            return httpx.Response(200, json={"id": "conv_1", "status": status})
        body = json.loads(request.content)
        self.log.append(("event", body))
        if body["type"] == "compact":
            self._compacted = True
            if self.compact_status >= 400:
                error = {"code": "internal_error", "message": _REFUSAL}
                return httpx.Response(self.compact_status, json={"error": error})
            return httpx.Response(self.compact_status, json={"queued": False})
        return httpx.Response(202, json={"queued": False})

    @property
    def events(self) -> list[dict[str, Any]]:
        return [entry for kind, entry in self.log if kind == "event"]

    @property
    def messages(self) -> list[str]:
        return [
            event["data"]["content"][0]["text"]
            for event in self.events
            if event["type"] == "message"
        ]


@pytest.fixture(autouse=True)
def _clean_pending() -> Iterator[None]:
    yield
    for task in list(self_control._pending.values()):
        task.cancel()
    self_control._pending.clear()


def _write_claude_settings(
    config_dir: Path,
    enabled_plugins: dict[str, Any],
    *,
    filename: str = "settings.json",
) -> Path:
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / filename
    path.write_text(json.dumps({"enabledPlugins": enabled_plugins}))
    return path


async def _call(
    server: _Server,
    harness: str,
    timing: CompactTiming = _FAST,
    *,
    workspace: Path | None = None,
    claude_config_dir: Path | None = None,
    **args: Any,
) -> dict:
    out = json.loads(
        await execute_compact(
            args,
            server.client,
            "conv_1",
            harness,
            timing=timing,
            poll_s=0.001,
            workspace=workspace,
            claude_config_dir=claude_config_dir,
        )
    )
    await asyncio.gather(*list(self_control._pending.values()), return_exceptions=True)
    return out


async def test_the_supported_harnesses_are_pinned() -> None:
    assert {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "opencode-native",
        "cursor-native",
        "pi-native",
        "hermes-native",
        "qwen-native",
        "devin-native",
    } == COMPACT_HARNESSES
    assert {"claude-native", "claude-sdk"} == COMPACT_INSTRUCTION_HARNESSES
    assert {"claude-native"} == COMPACT_SHAKE_HARNESSES
    assert {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "cursor-native",
        "hermes-native",
        "pi-native",
    } == COMPACTION_ITEM_HARNESSES


@pytest.mark.parametrize("harness", ["claude-native", "claude-sdk"])
async def test_nothing_is_sent_until_the_session_has_been_idle_twice(harness: str) -> None:
    server = _Server(["running", "running", "idle", "idle"])

    answer = await _call(server, harness, instructions="keep   the\nplan")

    assert answer == {
        "scheduled": True,
        "harness": harness,
        "mode": "summarize",
        "runs": "after_turn",
        "instructions_applied": True,
        "resume_scheduled": False,
        "replaced_pending": False,
    }
    assert [entry for entry in server.log if entry[0] != "items"] == [
        ("status", "running"),
        ("status", "running"),
        ("status", "idle"),
        ("status", "idle"),
        ("event", {"type": "compact", "data": {"instructions": "keep the plan"}}),
    ]


@pytest.mark.parametrize("harness", sorted(COMPACT_HARNESSES - COMPACT_INSTRUCTION_HARNESSES))
async def test_a_harness_without_a_focus_argument_compacts_and_says_so(harness: str) -> None:
    server = _Server()

    answer = await _call(server, harness, instructions="keep the plan")

    assert answer["scheduled"] is True
    assert answer["instructions_applied"] is False
    assert server.events == [{"type": "compact", "data": {}}]


@pytest.mark.parametrize(
    "harness", ["antigravity-native", "acp", "claude-code-sdk", "omnigent", None]
)
async def test_a_harness_with_no_compaction_command_is_refused_and_nothing_is_sent(
    harness: str | None,
) -> None:
    server = _Server()

    answer = json.loads(
        await execute_compact({"resume": "go on"}, server.client, "conv_1", harness)
    )

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


async def test_resume_is_sent_once_a_new_compaction_item_exists() -> None:
    server = _Server()

    answer = await _call(server, "claude-native", resume="Start task B: fix the login test")

    assert answer["resume_scheduled"] is True
    assert server.events == [
        {"type": "compact", "data": {}},
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [
                    {
                        "type": "input_text",
                        "text": RESUME_PREFIX + "Start task B: fix the login test",
                    }
                ],
            },
        },
    ]
    assert ("items", None) in server.log
    # The resume never starts with a slash or bang, which a terminal would run as a command.
    assert RESUME_PREFIX[0] not in "/!"


async def test_resume_on_a_harness_that_records_no_item_waits_for_the_session_to_be_idle() -> None:
    # Two idle reads end the turn; after compact the session is busy once, then idle twice.
    server = _Server(["idle", "idle", "running", "idle", "idle"])

    await _call(server, "devin-native", resume="go on")

    assert [e["type"] for e in server.events] == ["compact", "message"]
    # No item is looked up at all, neither the baseline nor a new one.
    assert all(kind != "items" for kind, _ in server.log)
    # The resume is not sent while the session still reports running after the compact.
    after_compact = server.log[server.log.index(("event", server.events[0])) + 1 :]
    assert [kind for kind, _ in after_compact] == ["status", "status", "status", "event"]
    assert [value for kind, value in after_compact[:3]] == ["running", "idle", "idle"]


async def test_a_failed_item_lookup_is_not_taken_for_a_finished_compaction() -> None:
    server = _Server(prior_item=True, failing_item_polls=2)

    await _call(server, "claude-native", resume="go on", timing=CompactTiming(0.001, 5.0, 0.001))

    assert [e["type"] for e in server.events] == ["compact", "message"]
    # baseline + two failing lookups + the one that found the new item
    assert server.log.count(("items", None)) == 4


async def test_a_refused_compaction_is_reported_to_the_session_with_its_reason_then_resumed() -> (
    None
):
    server = _Server(compact_status=503)

    await _call(server, "claude-native", resume="go on")

    assert server.messages == [
        f"{FAILED_PREFIX}Your context was not compacted: the server refused it: {_REFUSAL}."
        f"\n\n{RESUME_PREFIX}go on"
    ]
    # Compaction never started, so nothing waits for a new item: only the baseline lookup ran.
    assert server.log.count(("items", None)) == 1


@pytest.mark.parametrize("harness", sorted(COMPACT_HARNESSES))
async def test_a_refused_compaction_is_reported_even_without_resume(harness: str) -> None:
    server = _Server(compact_status=503)

    await _call(server, harness)

    assert [e["type"] for e in server.events] == ["compact", "message"]
    assert server.messages[0].startswith(FAILED_PREFIX)
    assert _REFUSAL in server.messages[0]


@pytest.mark.parametrize("resume", [None, "go on"])
async def test_a_compaction_that_never_records_an_item_is_reported(resume: str | None) -> None:
    server = _Server(item_after_compact=False)

    await _call(server, "claude-native", resume=resume)

    failure = f"{FAILED_PREFIX}Your context was not compacted: no compaction was recorded within "
    assert len(server.messages) == 1
    assert server.messages[0].startswith(failure)
    assert server.messages[0].endswith(f"{RESUME_PREFIX}go on" if resume else "0.05s.")


async def test_a_compaction_that_finished_without_resume_sends_no_message(
    caplog: pytest.LogCaptureFixture,
) -> None:
    server = _Server()

    answer = await _call(server, "claude-native", instructions="   ")

    assert answer["resume_scheduled"] is False
    assert answer["instructions_applied"] is False
    assert [e["type"] for e in server.events] == ["compact"]
    # The end was still watched for, so a compaction that never ran would have been told.
    assert server.log.count(("items", None)) >= 2
    assert "failed" not in caplog.text


async def test_a_harness_with_no_observable_end_and_no_resume_sends_only_the_compact() -> None:
    server = _Server()

    await _call(server, "devin-native")

    assert server.events == [{"type": "compact", "data": {}}]
    assert all(kind != "items" for kind, _ in server.log)


async def test_resume_keeps_its_line_breaks() -> None:
    server = _Server()

    await _call(server, "claude-native", resume="Next:\n- fix the test\n- push")

    text = server.events[1]["data"]["content"][0]["text"]
    assert text == RESUME_PREFIX + "Next:\n- fix the test\n- push"


async def test_a_second_call_before_the_boundary_replaces_the_first() -> None:
    server = _Server(["running", "running", "idle"])

    first = json.loads(
        await execute_compact(
            {"instructions": "old"}, server.client, "conv_1", "claude-native", poll_s=0.001
        )
    )
    second = await _call(server, "claude-native", instructions="new")

    assert first["replaced_pending"] is False
    assert second["replaced_pending"] is True
    assert server.events == [{"type": "compact", "data": {"instructions": "new"}}]


@pytest.mark.parametrize(
    ("args", "fragment"),
    [
        ({"resume": "   "}, "resume must not be blank"),
        ({"resume": "x" * 8001}, "resume must be at most 8000"),
        ({"instructions": "x" * 2001}, "instructions must be at most 2000"),
        ({"resume": 5}, "resume must be a string"),
        ({"mode": None}, "mode must be one of 'summarize', 'shake'"),
        ({"mode": "fast"}, "mode must be one of 'summarize', 'shake'"),
        ({"mode": ""}, "mode must be one of 'summarize', 'shake'"),
        ({"mode": 42}, "mode must be one of 'summarize', 'shake'"),
        (
            {"mode": "shake", "instructions": "keep the plan"},
            "instructions cannot be used with mode='shake'",
        ),
    ],
)
async def test_bad_arguments_are_refused_before_anything_is_scheduled(
    args: dict[str, Any], fragment: str
) -> None:
    server = _Server()

    answer = json.loads(await execute_compact(args, server.client, "conv_1", "claude-native"))

    assert fragment in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


async def test_explicit_null_mode_leaves_existing_pending_compaction_untouched() -> None:
    server = _Server(["running", "running", "idle"])

    first = json.loads(
        await execute_compact(
            {"instructions": "keep"}, server.client, "conv_1", "claude-native", poll_s=0.001
        )
    )
    pending_before = dict(self_control._pending)
    assert len(pending_before) == 1

    invalid = json.loads(
        await execute_compact({"mode": None}, server.client, "conv_1", "claude-native")
    )

    assert first["scheduled"] is True
    assert "mode must be one of 'summarize', 'shake'" in invalid["error"]
    assert dict(self_control._pending) == pending_before
    await asyncio.gather(*list(self_control._pending.values()), return_exceptions=True)
    assert server.events == [{"type": "compact", "data": {"instructions": "keep"}}]


def test_has_claude_compact_methods_plugin_checks_user_and_workspace_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))

    assert _has_claude_compact_methods_plugin(workspace=workspace) is False

    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    assert _has_claude_compact_methods_plugin(workspace=workspace) is True

    # Project settings.local.json disabling it overrides user settings.json.
    _write_claude_settings(
        workspace / ".claude",
        {"compact-methods@claude-mods": False},
        filename="settings.local.json",
    )
    assert _has_claude_compact_methods_plugin(workspace=workspace) is False

    # Bare "compact-methods" key is also recognized while the marketplace key stays disabled.
    _write_claude_settings(
        workspace / ".claude",
        {"compact-methods@claude-mods": False, "compact-methods": True},
        filename="settings.local.json",
    )
    assert _has_claude_compact_methods_plugin(workspace=workspace) is True


@pytest.mark.parametrize("harness", sorted(COMPACT_SHAKE_HARNESSES))
async def test_mode_shake_dispatches_compact_shake_on_supported_harnesses(
    harness: str, tmp_path: Path
) -> None:
    config_dir = tmp_path / "claude"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    server = _Server()

    answer = await _call(
        server,
        harness,
        claude_config_dir=config_dir,
        mode="shake",
        resume="Continue task B",
    )

    assert answer == {
        "scheduled": True,
        "harness": harness,
        "mode": "shake",
        "runs": "after_turn",
        "instructions_applied": False,
        "resume_scheduled": True,
        "replaced_pending": False,
    }
    assert server.events == [
        {"type": "compact", "data": {"instructions": "shake"}},
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": RESUME_PREFIX + "Continue task B"}],
            },
        },
    ]


@pytest.mark.parametrize(
    "settings_payload",
    [
        None,
        {},
        {"enabledPlugins": {}},
        {"enabledPlugins": {"compact-methods@claude-mods": False}},
        {"enabledPlugins": {"other-plugin@claude-mods": True}},
    ],
)
async def test_mode_shake_refuses_claude_native_without_compact_methods_plugin(
    tmp_path: Path, settings_payload: dict[str, Any] | None
) -> None:
    config_dir = tmp_path / "claude"
    if settings_payload is not None:
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "settings.json").write_text(json.dumps(settings_payload))
    server = _Server()

    answer = json.loads(
        await execute_compact(
            {"mode": "shake", "resume": "go on"},
            server.client,
            "conv_1",
            "claude-native",
            claude_config_dir=config_dir,
        )
    )

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert answer["harness"] == "claude-native"
    assert answer["mode"] == "shake"
    assert "compact-methods" in answer["error"]
    assert "mode='summarize'" in answer["error"]
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


async def test_mode_shake_treats_blank_instructions_as_absent(tmp_path: Path) -> None:
    config_dir = tmp_path / "claude"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    server = _Server()

    answer = await _call(
        server,
        "claude-native",
        claude_config_dir=config_dir,
        mode="shake",
        instructions="   ",
    )

    assert answer["scheduled"] is True
    assert answer["mode"] == "shake"
    assert answer["instructions_applied"] is False
    assert server.events == [{"type": "compact", "data": {"instructions": "shake"}}]


@pytest.mark.parametrize("harness", sorted(COMPACT_HARNESSES - COMPACT_SHAKE_HARNESSES))
async def test_mode_shake_refuses_compact_harnesses_without_shake_support(
    harness: str, tmp_path: Path
) -> None:
    config_dir = tmp_path / "claude"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    server = _Server()

    answer = json.loads(
        await execute_compact(
            {"mode": "shake", "resume": "go on"},
            server.client,
            "conv_1",
            harness,
            claude_config_dir=config_dir,
        )
    )

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert answer["harness"] == harness
    assert answer["mode"] == "shake"
    assert "mode='shake'" in answer["error"]
    assert "mode='summarize'" in answer["error"]
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


async def test_mode_shake_refuses_claude_sdk_even_when_plugin_is_enabled(tmp_path: Path) -> None:
    config_dir = tmp_path / "claude"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    server = _Server()

    answer = json.loads(
        await execute_compact(
            {"mode": "shake"},
            server.client,
            "conv_1",
            "claude-sdk",
            claude_config_dir=config_dir,
        )
    )

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert answer["harness"] == "claude-sdk"
    assert answer["mode"] == "shake"
    assert "mode='shake'" in answer["error"]
    assert "mode='summarize'" in answer["error"]
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


@pytest.mark.parametrize("harness", ["antigravity-native", "acp", "omnigent", None])
async def test_mode_shake_refuses_harnesses_with_no_compaction_command(
    harness: str | None,
) -> None:
    server = _Server()

    answer = json.loads(await execute_compact({"mode": "shake"}, server.client, "conv_1", harness))

    assert answer["scheduled"] is False
    assert answer["supported"] is False
    assert answer["mode"] == "shake"
    assert "mode='shake'" in answer["error"]
    assert "has no compaction command" in answer["error"]
    assert "mode='summarize'" in answer["error"]
    assert "Nothing was scheduled" in answer["error"]
    assert server.log == []
    assert self_control._pending == {}


@pytest.mark.parametrize("harness", ["claude-native", "codex-native"])
async def test_explicit_mode_summarize_matches_default_behavior(harness: str) -> None:
    server = _Server()

    answer = await _call(server, harness, mode="summarize", instructions="keep the plan")

    assert answer["scheduled"] is True
    assert answer["mode"] == "summarize"
    expected_applied = harness in COMPACT_INSTRUCTION_HARNESSES
    assert answer["instructions_applied"] is expected_applied
    expected_data = {"instructions": "keep the plan"} if expected_applied else {}
    assert server.events == [{"type": "compact", "data": expected_data}]


def test_the_tool_is_advertised_to_every_agent_and_to_native_harnesses() -> None:
    schemas = {
        s["function"]["name"]: s["function"]
        for s in ToolManager(AgentSpec(spec_version=1)).get_tool_schemas()
    }
    assert "sys_compact" in schemas
    mode_schema = schemas["sys_compact"]["parameters"]["properties"]["mode"]
    assert mode_schema["type"] == "string"
    assert mode_schema["enum"] == ["summarize", "shake"]
    assert mode_schema["default"] == "summarize"
    for spec in (AgentSpec(spec_version=1), None):
        assert "sys_compact" in {s["name"] for s in build_native_relay_tool_schemas(spec)}


async def test_the_dispatcher_runs_the_tool_for_the_sessions_own_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps({"instructions": "keep the plan"}),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="claude-native",
    )
    shake_output = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps({"mode": "shake"}),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="claude-native",
    )
    refused = await execute_tool(
        tool_name="sys_compact",
        arguments="{}",
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="antigravity-native",
    )
    shake_refused = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps({"mode": "shake"}),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="codex-native",
    )

    assert json.loads(output)["scheduled"] is True
    assert json.loads(shake_output)["scheduled"] is True
    assert json.loads(shake_output)["mode"] == "shake"
    assert json.loads(refused)["supported"] is False
    assert json.loads(shake_refused)["supported"] is False


async def test_the_dispatcher_refuses_shake_when_project_local_settings_disable_plugin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    _write_claude_settings(
        workspace / ".claude",
        {"compact-methods@claude-mods": False},
        filename="settings.local.json",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            session_workspace=workspace,
        )
    )

    assert output["scheduled"] is False
    assert output["supported"] is False
    assert output["mode"] == "shake"
    assert server.log == []
    assert self_control._pending == {}


async def test_per_agent_settings_disable_overrides_user_enable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    server = _Server(["running"])
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(
            type="claude-native",
            config={
                "settings": {
                    "enabledPlugins": {"compact-methods@claude-mods": False},
                }
            },
        ),
    )

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            session_workspace=workspace,
        )
    )

    assert output["scheduled"] is False
    assert output["supported"] is False
    assert output["mode"] == "shake"
    assert server.log == []
    assert self_control._pending == {}


@pytest.mark.parametrize("user_disabled", [False, True])
async def test_per_agent_settings_enable_overrides_absent_or_disabled_user_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user_disabled: bool
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    if user_disabled:
        _write_claude_settings(config_dir, {"compact-methods@claude-mods": False})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    server = _Server(["running"])
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(
            type="claude-native",
            config={
                "settings": {
                    "enabledPlugins": {"compact-methods@claude-mods": True},
                }
            },
        ),
    )

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            session_workspace=workspace,
        )
    )

    assert output["scheduled"] is True
    assert output["mode"] == "shake"
    assert len(self_control._pending) == 1


@pytest.mark.parametrize(
    ("managed_enabled", "agent_enabled", "expected_scheduled"),
    [
        (False, True, False),
        (True, False, True),
    ],
)
async def test_managed_settings_override_wins_over_per_agent_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_enabled: bool,
    agent_enabled: bool,
    expected_scheduled: bool,
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    managed_dir = tmp_path / "managed"
    managed_path = _write_claude_settings(
        managed_dir,
        {"compact-methods@claude-mods": managed_enabled},
        filename="managed-settings.json",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(
        ambient,
        "claude_code_platform_managed_settings_paths",
        lambda: (managed_path,),
    )
    server = _Server(["running"])
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(
            type="claude-native",
            config={
                "settings": {
                    "enabledPlugins": {"compact-methods@claude-mods": agent_enabled},
                }
            },
        ),
    )

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            session_workspace=workspace,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


async def test_managed_plugins_file_wins_over_per_agent_disable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    workspace = tmp_path / "repo"
    plugins_dir = config_dir / "plugins"
    plugins_dir.mkdir(parents=True, exist_ok=True)
    (plugins_dir / "managed_plugins.json").write_text(
        json.dumps({"managed_plugins": ["compact-methods@claude-mods"]})
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())
    server = _Server(["running"])
    spec = AgentSpec(
        spec_version=1,
        executor=ExecutorSpec(
            type="claude-native",
            config={
                "settings": {
                    "enabledPlugins": {"compact-methods@claude-mods": False},
                }
            },
        ),
    )

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            session_workspace=workspace,
        )
    )

    assert output["scheduled"] is True
    assert output["mode"] == "shake"


@pytest.mark.parametrize(
    ("runner_enabled", "launch_enabled", "expected_scheduled"),
    [
        (True, False, False),
        (False, True, True),
    ],
)
async def test_relative_claude_config_dir_resolves_against_session_launch_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_enabled: bool,
    launch_enabled: bool,
    expected_scheduled: bool,
) -> None:
    runner_cwd = tmp_path / "runner_cwd"
    launch_dir = tmp_path / "launch_dir"
    _write_claude_settings(
        runner_cwd / "rel-claude", {"compact-methods@claude-mods": runner_enabled}
    )
    _write_claude_settings(
        launch_dir / "rel-claude", {"compact-methods@claude-mods": launch_enabled}
    )
    monkeypatch.chdir(runner_cwd)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "rel-claude")
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)
    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=[],
        env={"CLAUDE_CONFIG_DIR": "rel-claude"},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


async def test_launched_terminal_merged_settings_file_controls_shake_support(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    merged_settings_path = tmp_path / "claude-settings.json"
    merged_settings_path.write_text(
        json.dumps({"enabledPlugins": {"compact-methods@claude-mods": False}})
    )
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=["--settings", str(merged_settings_path)],
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    refused = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )
    assert refused["scheduled"] is False
    assert refused["supported"] is False
    assert server.log == []
    assert self_control._pending == {}

    # Missing/unreadable --settings file also fails closed.
    merged_settings_path.unlink()
    unreadable = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )
    assert unreadable["scheduled"] is False
    assert unreadable["supported"] is False
    assert server.log == []
    assert self_control._pending == {}


def test_relative_claude_config_dir_without_launch_dir_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _write_claude_settings(tmp_path / "rel-claude", {"compact-methods@claude-mods": True})
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", "rel-claude")

    assert _has_claude_compact_methods_plugin(workspace=None) is False


@pytest.mark.parametrize(
    ("cowork_env", "expected_scheduled"),
    [
        pytest.param("0", False, id="cowork_off"),
        pytest.param("1", True, id="cowork_on"),
    ],
)
async def test_cowork_plugins_env_selects_cowork_settings_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cowork_env: str,
    expected_scheduled: bool,
) -> None:
    config_dir = tmp_path / "claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(
        config_dir, {"compact-methods@claude-mods": False}, filename="settings.json"
    )
    _write_claude_settings(
        config_dir, {"compact-methods@claude-mods": True}, filename="cowork_settings.json"
    )
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=[],
        env={
            "CLAUDE_CONFIG_DIR": str(config_dir),
            "CLAUDE_CODE_USE_COWORK_PLUGINS": cowork_env,
        },
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


@pytest.mark.parametrize(
    ("home_enabled", "launch_enabled", "expected_scheduled"),
    [
        (True, False, False),
        (False, True, True),
    ],
)
async def test_empty_claude_config_dir_resolves_to_launch_dir_not_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    home_enabled: bool,
    launch_enabled: bool,
    expected_scheduled: bool,
) -> None:
    home_dir = tmp_path / "home"
    launch_dir = tmp_path / "launch_dir"
    _write_claude_settings(home_dir / ".claude", {"compact-methods@claude-mods": home_enabled})
    _write_claude_settings(launch_dir, {"compact-methods@claude-mods": launch_enabled})
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=[],
        env={"HOME": str(home_dir), "CLAUDE_CONFIG_DIR": ""},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}

    # Explicitly empty CLAUDE_CONFIG_DIR without a known launch directory fails closed.
    assert (
        _has_claude_compact_methods_plugin(
            workspace=None,
            env={"HOME": str(home_dir), "CLAUDE_CONFIG_DIR": ""},
            managed_settings_paths=(),
        )
        is False
    )


@pytest.mark.parametrize(
    ("command", "args"),
    [
        pytest.param(
            "sh",
            ["-c", 'CLAUDE_CONFIG_DIR=other exec claude "$@"', "sh"],
            id="sh_wrapper",
        ),
        pytest.param(
            "env",
            ["sh", "-c", 'CLAUDE_CONFIG_DIR=other exec claude "$@"', "sh"],
            id="env_sh_wrapper",
        ),
        pytest.param(
            "env",
            ["FOO=1", "sh", "-c", 'CLAUDE_CONFIG_DIR=other exec claude "$@"', "sh"],
            id="env_assign_sh_wrapper",
        ),
    ],
)
async def test_unresolved_shell_wrappers_refuse_shake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str,
    args: list[str],
) -> None:
    config_dir = tmp_path / "claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command=command,
        args=args,
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is False
    assert output["supported"] is False
    assert output["mode"] == "shake"
    assert server.log == []
    assert self_control._pending == {}


@pytest.mark.parametrize(
    ("tool_args", "expected_scheduled", "expected_mode"),
    [
        pytest.param({}, True, "summarize", id="default"),
        pytest.param({"mode": "summarize"}, True, "summarize", id="summarize"),
        pytest.param({"mode": "shake"}, False, "shake", id="shake"),
    ],
)
async def test_invalid_utf8_in_settings_arg_only_refuses_shake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_args: dict[str, str],
    expected_scheduled: bool,
    expected_mode: str,
) -> None:
    config_dir = tmp_path / "claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    corrupt_settings = tmp_path / "corrupt-settings.json"
    corrupt_settings.write_bytes(b"\xff")
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=["--settings", str(corrupt_settings)],
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    raw_output = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps(tool_args),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="claude-native",
        terminal_registry=registry,
    )
    output = json.loads(raw_output)

    assert output["scheduled"] is expected_scheduled
    assert output["mode"] == expected_mode
    if not expected_scheduled:
        assert output["supported"] is False
        assert "compact-methods" in output["error"]
        assert "UnicodeDecodeError" not in raw_output
        assert server.log == []
        assert self_control._pending == {}


async def test_invalid_utf8_in_user_settings_returns_structured_shake_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config_dir = tmp_path / "claude"
    config_dir.mkdir(parents=True, exist_ok=True)
    (config_dir / "settings.json").write_bytes(b"\xff")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config_dir))
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    raw_output = await execute_tool(
        tool_name="sys_compact",
        arguments=json.dumps({"mode": "shake"}),
        server_client=server.client,
        conversation_id="conv_1",
        agent_spec=spec,
        effective_harness="claude-native",
        session_workspace=tmp_path,
    )
    output = json.loads(raw_output)

    assert output["scheduled"] is False
    assert output["supported"] is False
    assert "UnicodeDecodeError" not in raw_output


@pytest.mark.parametrize(
    ("orig_enabled", "chdir_enabled", "expected_scheduled"),
    [
        (True, False, False),
        (False, True, True),
    ],
)
async def test_env_chdir_changes_launch_dir_for_shake_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    orig_enabled: bool,
    chdir_enabled: bool,
    expected_scheduled: bool,
) -> None:
    orig_dir = tmp_path / "orig"
    target_dir = tmp_path / "target"
    _write_claude_settings(orig_dir / "rel-claude", {"compact-methods@claude-mods": orig_enabled})
    _write_claude_settings(
        target_dir / "rel-claude", {"compact-methods@claude-mods": chdir_enabled}
    )
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="env",
        args=["-C", str(target_dir), "claude"],
        env={"CLAUDE_CONFIG_DIR": "rel-claude"},
        launch_cwd=str(orig_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


@pytest.mark.parametrize(
    ("override_enabled", "home_enabled", "expected_scheduled"),
    [
        (True, False, False),
        (False, True, True),
    ],
)
async def test_env_unset_claude_config_dir_falls_back_to_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    override_enabled: bool,
    home_enabled: bool,
    expected_scheduled: bool,
) -> None:
    override_dir = tmp_path / "override"
    home_dir = tmp_path / "home"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(override_dir, {"compact-methods@claude-mods": override_enabled})
    _write_claude_settings(home_dir / ".claude", {"compact-methods@claude-mods": home_enabled})
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="env",
        args=["-u", "CLAUDE_CONFIG_DIR", "claude"],
        env={"HOME": str(home_dir), "CLAUDE_CONFIG_DIR": str(override_dir)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


@pytest.mark.parametrize(
    ("runner_enabled", "session_enabled", "expected_scheduled"),
    [
        (True, False, False),
        (False, True, True),
    ],
)
async def test_conflicting_claude_config_dir_prefers_terminal_session_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    runner_enabled: bool,
    session_enabled: bool,
    expected_scheduled: bool,
) -> None:
    runner_config = tmp_path / "runner-claude"
    session_config = tmp_path / "session-claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(runner_config, {"compact-methods@claude-mods": runner_enabled})
    _write_claude_settings(session_config, {"compact-methods@claude-mods": session_enabled})
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(runner_config))
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=[],
        env={"CLAUDE_CONFIG_DIR": str(session_config)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


@pytest.mark.parametrize(
    ("setting_sources", "expected_scheduled"),
    [
        pytest.param("project,local", False, id="user_excluded"),
        pytest.param("user", True, id="user_included"),
    ],
)
async def test_setting_sources_excluding_only_enabled_source_refuses_shake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    setting_sources: str,
    expected_scheduled: bool,
) -> None:
    config_dir = tmp_path / "claude"
    launch_dir = tmp_path / "launch_dir"
    launch_dir.mkdir(parents=True, exist_ok=True)
    _write_claude_settings(config_dir, {"compact-methods@claude-mods": True})
    monkeypatch.setattr(ambient, "claude_code_platform_managed_settings_paths", lambda: ())

    registry = TerminalRegistry()
    instance = TerminalInstance(
        name="claude",
        session_key="main",
        socket_path=tmp_path / "tmux.sock",
        private_dir=tmp_path / "private",
        command="claude",
        args=["--setting-sources", setting_sources],
        env={"CLAUDE_CONFIG_DIR": str(config_dir)},
        launch_cwd=str(launch_dir),
    )
    registry._by_conversation["conv_1"] = {("claude", "main"): instance}
    server = _Server(["running"])
    spec = AgentSpec(spec_version=1)

    output = json.loads(
        await execute_tool(
            tool_name="sys_compact",
            arguments=json.dumps({"mode": "shake"}),
            server_client=server.client,
            conversation_id="conv_1",
            agent_spec=spec,
            effective_harness="claude-native",
            terminal_registry=registry,
        )
    )

    assert output["scheduled"] is expected_scheduled
    if not expected_scheduled:
        assert output["supported"] is False
        assert server.log == []
        assert self_control._pending == {}


def test_every_instruction_and_shake_harness_can_compact() -> None:
    assert COMPACT_SHAKE_HARNESSES <= COMPACT_INSTRUCTION_HARNESSES <= COMPACT_HARNESSES
