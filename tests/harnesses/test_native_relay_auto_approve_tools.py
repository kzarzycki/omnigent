"""Drift guard for native-harness Omnigent relay auto-approve allowlists."""

from __future__ import annotations

from pathlib import Path

from omnigent.harnesses.antigravity_native.bridge import (
    AGY_EXCLUDED_AUTO_APPROVE_TOOLS,
)
from omnigent.harnesses.antigravity_native.bridge import (
    build_mcp_config as build_agy_mcp_config,
)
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


def test_native_harness_allowlists_match_shared_relay_registry(tmp_path: Path) -> None:
    """Every native harness derives its allowlist from the shared relay registry."""
    shared = set(native_relay_auto_approve_tools())
    assert shared

    agy_enabled = build_agy_mcp_config(tmp_path)["mcpServers"]["omnigent"]["enabledTools"]
    cursor_approved = build_cursor_mcp_config(tmp_path)["mcpServers"]["omnigent"]["autoApprove"]
    codex_plain = list(framework_approved_tools(routed_spawns=False))
    codex_routed = list(framework_approved_tools(routed_spawns=True))

    cases = (
        ("agy", agy_enabled, AGY_EXCLUDED_AUTO_APPROVE_TOOLS),
        ("cursor", cursor_approved, CURSOR_EXCLUDED_AUTO_APPROVE_TOOLS),
        ("codex_plain", codex_plain, CODEX_PLAIN_EXCLUDED_AUTO_APPROVE_TOOLS),
        ("codex_routed", codex_routed, CODEX_ROUTED_EXCLUDED_AUTO_APPROVE_TOOLS),
    )
    for harness, allowlist, exclusions in cases:
        assert set(exclusions) <= shared, f"{harness} excludes unknown relay tool(s)"
        assert all(reason.strip() for reason in exclusions.values()), (
            f"{harness} exclusion missing reason"
        )
        assert allowlist == sorted(shared - set(exclusions)), (
            f"{harness} allowlist drifted from shared relay registry"
        )

    assert {
        "sys_session_subscribe",
        "sys_session_message",
        "sys_read_inbox",
        "sys_ask_user_question",
        "sys_read_answer",
        "sys_resolve_question",
    } <= set(agy_enabled)
