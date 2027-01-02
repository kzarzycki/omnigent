"""Drift guard for native-harness Omnigent relay auto-approve allowlists."""

from __future__ import annotations

from pathlib import Path

from omnigent.harnesses.codex_native.app_server import (
    CODEX_PLAIN_EXCLUDED_AUTO_APPROVE_TOOLS,
    CODEX_ROUTED_EXCLUDED_AUTO_APPROVE_TOOLS,
    framework_approved_tools,
)
from omnigent.harnesses.cursor_native.bridge import (
    CURSOR_EXCLUDED_AUTO_APPROVE_TOOLS,
)
from omnigent.harnesses.cursor_native.bridge import (
    build_mcp_config as build_cursor_mcp_config,
)
from omnigent.runner.tool_dispatch import native_relay_auto_approve_tools

# Spell out each harness's expected auto-approved relay tools so any unintended
# expansion of the auto-approve surface fails CI instead of passing silently.
_EXPECTED_CURSOR_TOOLS: frozenset[str] = frozenset(
    {
        "browser_check",
        "browser_click",
        "browser_drag",
        "browser_go_back",
        "browser_go_forward",
        "browser_hover",
        "browser_navigate",
        "browser_press_key",
        "browser_reload",
        "browser_screenshot",
        "browser_scroll",
        "browser_select_option",
        "browser_snapshot",
        "browser_tabs",
        "browser_type",
        "hindsight_recall",
        "hindsight_reflect",
        "hindsight_retain",
        "list_comments",
        "load_skill",
        "memory_get",
        "memory_list",
        "memory_search",
        "memory_write",
        "read_skill_file",
        "sys_add_policy",
        "sys_advise_models",
        "sys_agent_download",
        "sys_agent_get",
        "sys_agent_list",
        "sys_ask_user_question",
        "sys_call_async",
        "sys_cancel_async",
        "sys_cancel_task",
        "sys_compact",
        "sys_host_inspect_workspace",
        "sys_host_list",
        "sys_host_list_dir",
        "sys_host_read_file",
        "sys_host_search_files",
        "sys_journal_read",
        "sys_journal_write_note",
        "sys_journal_write_plan",
        "sys_journal_write_status",
        "sys_list_models",
        "sys_policy_registry",
        "sys_pr_unwatch",
        "sys_pr_watch",
        "sys_pr_watches",
        "sys_project_list",
        "sys_project_update",
        "sys_read_answer",
        "sys_read_inbox",
        "sys_reminder_set",
        "sys_resolve_question",
        "sys_scheduled_run_report",
        "sys_scheduled_task_create",
        "sys_scheduled_task_list",
        "sys_scheduled_task_propose_batch",
        "sys_scheduled_task_update",
        "sys_session_alias_bind",
        "sys_session_alias_list",
        "sys_session_alias_resolve",
        "sys_session_alias_unbind",
        "sys_session_answer_question",
        "sys_session_close",
        "sys_session_compact",
        "sys_session_create",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_keep",
        "sys_session_link_pr",
        "sys_session_list",
        "sys_session_message",
        "sys_session_move",
        "sys_session_rebind",
        "sys_session_rename",
        "sys_session_search_history",
        "sys_session_send",
        "sys_session_stop",
        "sys_session_subscribe",
        "sys_session_subscriptions",
        "sys_session_unsubscribe",
        "sys_session_update",
        "sys_terminal_close",
        "sys_terminal_launch",
        "sys_terminal_list",
        "sys_terminal_read",
        "sys_terminal_send",
        "sys_timer_cancel",
        "sys_timer_set",
        "sys_trigger_subscription_update",
        "sys_user_inbox_list",
        "sys_user_inbox_post",
        "sys_watch_cancel",
        "sys_watch_set",
        "sys_workflow_list",
        "sys_workflow_load",
        "sys_workflow_request_input",
        "sys_workflow_save",
        "ui_open_file",
        "update_comment",
    }
)

_EXPECTED_CODEX_PLAIN_TOOLS: frozenset[str] = frozenset(
    {
        "list_comments",
        "load_skill",
        "read_skill_file",
        "sys_advise_models",
        "sys_agent_get",
        "sys_agent_list",
        "sys_ask_user_question",
        "sys_cancel_async",
        "sys_cancel_task",
        "sys_compact",
        "sys_files_download",
        "sys_files_list",
        "sys_journal_read",
        "sys_journal_write_note",
        "sys_journal_write_plan",
        "sys_journal_write_status",
        "sys_list_models",
        "sys_policy_registry",
        "sys_project_update",
        "sys_read_answer",
        "sys_read_inbox",
        "sys_reminder_set",
        "sys_resolve_question",
        "sys_scheduled_run_report",
        "sys_scheduled_task_create",
        "sys_scheduled_task_list",
        "sys_scheduled_task_propose_batch",
        "sys_scheduled_task_update",
        "sys_session_compact",
        "sys_session_get_history",
        "sys_session_get_info",
        "sys_session_keep",
        "sys_session_link_pr",
        "sys_session_list",
        "sys_session_rename",
        "sys_session_search_history",
        "sys_space_action_list",
        "sys_space_comment_list",
        "sys_space_describe",
        "sys_space_get",
        "sys_space_list",
        "sys_space_revision_get",
        "sys_terminal_list",
        "sys_terminal_read",
        "sys_timer_cancel",
        "sys_timer_set",
        "sys_trigger_subscription_update",
        "sys_user_inbox_list",
        "sys_user_inbox_post",
        "sys_watch_cancel",
        "sys_workflow_list",
        "sys_workflow_load",
        "sys_workflow_request_input",
        "sys_workflow_save",
        "ui_open_file",
        "update_comment",
    }
)

_EXPECTED_CODEX_ROUTED_TOOLS: frozenset[str] = _EXPECTED_CODEX_PLAIN_TOOLS | {
    "sys_session_create",
    "sys_session_send",
}


def test_native_harness_allowlists_match_shared_relay_registry(tmp_path: Path) -> None:
    """Every native harness derives its allowlist from the shared relay registry."""
    shared = set(native_relay_auto_approve_tools())
    assert shared

    cursor_approved = build_cursor_mcp_config(tmp_path)["mcpServers"]["omnigent"]["autoApprove"]
    codex_plain = list(framework_approved_tools(routed_spawns=False))
    codex_routed = list(framework_approved_tools(routed_spawns=True))

    cases = (
        (
            "cursor",
            cursor_approved,
            CURSOR_EXCLUDED_AUTO_APPROVE_TOOLS,
            _EXPECTED_CURSOR_TOOLS,
        ),
        (
            "codex_plain",
            codex_plain,
            CODEX_PLAIN_EXCLUDED_AUTO_APPROVE_TOOLS,
            _EXPECTED_CODEX_PLAIN_TOOLS,
        ),
        (
            "codex_routed",
            codex_routed,
            CODEX_ROUTED_EXCLUDED_AUTO_APPROVE_TOOLS,
            _EXPECTED_CODEX_ROUTED_TOOLS,
        ),
    )
    for harness, allowlist, exclusions, expected in cases:
        assert set(exclusions) <= shared, f"{harness} excludes unknown relay tool(s)"
        assert all(reason.strip() for reason in exclusions.values()), (
            f"{harness} exclusion missing reason"
        )
        assert allowlist == sorted(shared - set(exclusions)), (
            f"{harness} allowlist drifted from shared relay registry"
        )
        assert allowlist == sorted(expected), (
            f"{harness} allowlist changed unexpectedly; update expected set if intentional"
        )

    assert {
        "sys_session_subscribe",
        "sys_session_message",
        "sys_read_inbox",
        "sys_ask_user_question",
        "sys_read_answer",
        "sys_resolve_question",
    } <= set(cursor_approved)
    for destructive_or_permission_tool in (
        "memory_delete",
        "sys_scheduled_task_delete",
        "sys_session_resolve_elicitation",
        "sys_session_share",
    ):
        assert destructive_or_permission_tool not in cursor_approved
        assert destructive_or_permission_tool not in codex_plain
        assert destructive_or_permission_tool not in codex_routed

    from omnigent.harnesses.antigravity_native.bridge import _AGY_AUTO_APPROVE_TOOLS

    assert "sys_session_stop" not in _AGY_AUTO_APPROVE_TOOLS
    assert "sys_session_resolve_elicitation" not in _AGY_AUTO_APPROVE_TOOLS
    assert "sys_session_stop" not in codex_plain
    assert "sys_session_stop" not in codex_routed
