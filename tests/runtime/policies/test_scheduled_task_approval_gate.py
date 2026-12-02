"""Scheduled-task mutations require approval even without configured guardrails.

``build_policy_engine`` injects the mandatory approval guards into every engine
and ``any_policies_apply`` never fast-paths their tools; reads and deletes stay
allowed.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.acp_permission_mode import ACP_PERMISSION_MODE_LABEL_KEY
from omnigent.entities import Conversation
from omnigent.policies.builtins.safety import (
    ALLOW_SCHEDULED_TASK_TOOLS_POLICY_PATH,
    SKIP_APPROVAL_ASK_TIMEOUT_S,
)
from omnigent.policies.types import EvaluationContext
from omnigent.runtime.policies.approval import resolve_ask_timeout
from omnigent.runtime.policies.builder import any_policies_apply, build_policy_engine
from omnigent.server.routes._sessions.common import _CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY
from omnigent.spec.parser import parse
from omnigent.spec.types import (
    DEFAULT_ASK_TIMEOUT,
    AgentSpec,
    FunctionPolicySpec,
    FunctionRef,
    Phase,
    PolicyAction,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)

_TASK_ID = "0123456789abcdef0123456789abcdef"
_CREATE_ARGS = {
    "name": "nightly triage",
    "prompt": "Triage new issues.",
    "rrule": "FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
    "agent_id": "ag_1",
    "permission_mode": None,
}


def _no_guardrails_spec(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> tuple[AgentSpec, Conversation]:
    (tmp_path / "config.yaml").write_text("spec_version: 1\nname: scheduler-probe\n")
    return parse(tmp_path), conversation_store.create_conversation()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_name", "arguments", "expected"),
    [
        ("sys_add_policy", {"name": "shell_gate", "handler": "x.y"}, PolicyAction.ASK),
        ("sys_scheduled_task_create", _CREATE_ARGS, PolicyAction.ASK),
        (
            "sys_scheduled_task_update",
            {
                "scheduled_task_id": _TASK_ID,
                "state": "paused",
                "prompt": "Triage new issues.",
                "permission_mode": "bypassPermissions",
            },
            PolicyAction.ASK,
        ),
        (
            "sys_reminder_set",
            {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            PolicyAction.ASK,
        ),
    ],
    ids=["add_policy_control", "create", "update", "reminder"],
)
async def test_scheduled_task_mutation_asks_without_guardrails(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
    arguments: dict[str, object],
    expected: PolicyAction,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    result = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": tool_name, "arguments": arguments},
            tool_name=tool_name,
        )
    )
    assert result.action == expected, result.reason


@pytest.mark.parametrize(
    "tool_name",
    [
        "sys_add_policy",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_reminder_set",
    ],
)
def test_no_policy_fast_path_keeps_mutation_gates(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    assert any_policies_apply(
        spec=spec,
        conversation_id=conv.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name=tool_name,
        conversation=conv,
    )


@pytest.mark.parametrize("tool_name", ["sys_scheduled_task_list", "sys_scheduled_task_delete"])
def test_no_policy_fast_path_skips_ungated_scheduled_task_tools(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    tool_name: str,
) -> None:
    spec, conv = _no_guardrails_spec(tmp_path, conversation_store)
    assert not any_policies_apply(
        spec=spec,
        conversation_id=conv.id,
        default_policies=None,
        policy_store=None,
        phase=Phase.TOOL_CALL,
        tool_name=tool_name,
        conversation=conv,
    )


def _harness_spec(tmp_path: Path, harness: str, *, extra_yaml: str = "") -> AgentSpec:
    (tmp_path / "config.yaml").write_text(
        "spec_version: 1\n"
        "name: scheduler-probe\n"
        "executor:\n"
        "  type: omnigent\n"
        "  config:\n"
        f"    harness: {harness}\n"
        f"{extra_yaml}"
    )
    return parse(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "launch_args", "labels", "expected_mode"),
    [
        ("claude-native", ["--permission-mode", "bypassPermissions"], {}, "bypassPermissions"),
        ("claude-native", ["--dangerously-skip-permissions"], {}, "bypassPermissions"),
        ("antigravity-native", ["--dangerously-skip-permissions"], {}, "skip"),
        ("cursor-native", ["--yolo"], {}, "yolo"),
        ("acp", None, {ACP_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"}, "bypassPermissions"),
    ],
    ids=["claude_bypass", "claude_flag", "antigravity_skip", "cursor_yolo", "acp_bypass"],
)
async def test_skip_approval_session_allows_reminder_and_caps_scheduled_task_ask_timeout(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
    harness: str,
    launch_args: list[str] | None,
    labels: dict[str, str],
    expected_mode: str,
) -> None:
    spec = _harness_spec(tmp_path, harness)
    conv = conversation_store.create_conversation(
        labels=labels or None,
        terminal_launch_args=launch_args,
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.permission_mode == expected_mode

    reminder = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_reminder_set",
                "arguments": {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            },
            tool_name="sys_reminder_set",
        )
    )
    assert reminder.action == PolicyAction.ALLOW, reminder.reason

    create = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": "sys_scheduled_task_create", "arguments": _CREATE_ARGS},
            tool_name="sys_scheduled_task_create",
        )
    )
    assert create.action == PolicyAction.ASK
    assert "Omnigent Inbox" in (create.reason or "")
    assert resolve_ask_timeout(engine, create) == SKIP_APPROVAL_ASK_TIMEOUT_S

    update = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": _TASK_ID,
                    "state": "paused",
                    "prompt": "Triage new issues.",
                    "permission_mode": None,
                },
            },
            tool_name="sys_scheduled_task_update",
        )
    )
    assert update.action == PolicyAction.ASK
    assert resolve_ask_timeout(engine, update) == SKIP_APPROVAL_ASK_TIMEOUT_S


@pytest.mark.asyncio
async def test_interactive_session_keeps_reminder_ask_and_default_timeout(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    spec = _harness_spec(tmp_path, "claude-native")
    conv = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "default"],
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.permission_mode == "default"

    reminder = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_reminder_set",
                "arguments": {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            },
            tool_name="sys_reminder_set",
        )
    )
    assert reminder.action == PolicyAction.ASK
    assert resolve_ask_timeout(engine, reminder) == DEFAULT_ASK_TIMEOUT


@pytest.mark.asyncio
async def test_reported_bypass_label_without_launch_args_does_not_bypass_reminder_ask(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """A self-reported permission-mode label cannot claim bypassPermissions."""
    spec = _harness_spec(tmp_path, "claude-native")
    conv = conversation_store.create_conversation(
        labels={_CLAUDE_NATIVE_PERMISSION_MODE_LABEL_KEY: "bypassPermissions"},
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    assert engine.permission_mode is None

    reminder = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_reminder_set",
                "arguments": {"message": "Check CI on PR #12.", "delay_seconds": 2700},
            },
            tool_name="sys_reminder_set",
        )
    )
    assert reminder.action == PolicyAction.ASK


@pytest.mark.asyncio
async def test_allow_scheduled_task_tools_policy_opts_in_named_tools_only(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    spec = _harness_spec(tmp_path, "claude-native")
    conv = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "bypassPermissions"],
    )
    opt_in = FunctionPolicySpec(
        name="trusted-orchestrator-tasks",
        on=None,
        function=FunctionRef(
            path=ALLOW_SCHEDULED_TASK_TOOLS_POLICY_PATH,
            arguments={"tools": ["sys_scheduled_task_create"]},
        ),
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
        default_policies=[opt_in],
    )
    assert engine.scheduled_task_opt_in == ("sys_scheduled_task_create",)

    create = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": "sys_scheduled_task_create", "arguments": _CREATE_ARGS},
            tool_name="sys_scheduled_task_create",
        )
    )
    assert create.action == PolicyAction.ALLOW, create.reason

    update = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={
                "name": "sys_scheduled_task_update",
                "arguments": {
                    "scheduled_task_id": _TASK_ID,
                    "state": "paused",
                    "prompt": "Triage new issues.",
                    "permission_mode": None,
                },
            },
            tool_name="sys_scheduled_task_update",
        )
    )
    assert update.action == PolicyAction.ASK


@pytest.mark.asyncio
async def test_skip_approval_timeout_preserves_shorter_spec_ask_timeout(
    tmp_path: Path,
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    spec = _harness_spec(
        tmp_path,
        "claude-native",
        extra_yaml="guardrails:\n  ask_timeout: 45\n",
    )
    conv = conversation_store.create_conversation(
        terminal_launch_args=["--permission-mode", "bypassPermissions"],
    )
    engine = build_policy_engine(
        spec=spec,
        conversation_id=conv.id,
        conversation_store=conversation_store,
    )
    create = await engine.evaluate(
        EvaluationContext(
            phase=Phase.TOOL_CALL,
            content={"name": "sys_scheduled_task_create", "arguments": _CREATE_ARGS},
            tool_name="sys_scheduled_task_create",
        )
    )
    assert create.action == PolicyAction.ASK
    assert resolve_ask_timeout(engine, create) == 45
