"""Tests for allowlist-first ``AgentSpec.tool_groups_mode`` and ``ToolGroupsConfig``."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.errors import OmnigentError
from omnigent.inner.datamodel import AgentDef, TerminalEnvSpec
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas
from omnigent.spec.omnigent import agent_def_to_agent_spec
from omnigent.spec.parser import parse, parse_tool_groups, parse_tool_groups_mode
from omnigent.spec.types import ToolGroupsConfig
from omnigent.tools.manager import ToolManager


def _write_config(tmp_path: Path, body: str) -> Path:
    (tmp_path / "config.yaml").write_text(body, encoding="utf-8")
    return tmp_path


def test_allowlist_mode_disables_all_other_groups_and_gates_tool_manager(
    tmp_path: Path,
) -> None:
    root = _write_config(
        tmp_path,
        """
spec_version: 1
name: minimal-reader
tool_groups_mode: allowlist
tool_groups:
  session_read: true
terminals:
  shell:
    command: /bin/sh
""",
    )
    spec = parse(root)
    assert spec.tool_groups_mode == "allowlist"
    assert spec.tool_groups == ToolGroupsConfig(
        browser=False,
        scheduled_tasks=False,
        comments=False,
        policies=False,
        agent_discovery=False,
        journal=False,
        projects=False,
        user_inbox=False,
        memory=False,
        files=False,
        gadgets=False,
        session_read=True,
        session_control=False,
        host_inspect=False,
        terminals=False,
        ui_open_file=False,
    )

    tool_names = set(ToolManager(spec).get_tool_names())
    # Enabled group tools are registered.
    assert {"sys_session_list", "sys_session_get_history", "sys_session_get_info"} <= tool_names

    # Disabled groups' tools are absent from ToolManager(spec).
    disabled_tools = {
        "sys_terminal_launch",
        "sys_terminal_send",
        "sys_terminal_read",
        "sys_terminal_list",
        "sys_terminal_close",
        "sys_files_upload",
        "sys_files_list",
        "sys_files_download",
        "browser_navigate",
        "memory_search",
        "memory_write",
        "sys_add_policy",
        "sys_policy_registry",
        "sys_session_stop",
        "sys_session_rename",
        "sys_ask_user_question",
        "sys_session_keep",
        "sys_compact",
        "sys_session_subscribe",
        "sys_host_list",
        "sys_host_inspect_workspace",
        "sys_host_read_file",
        "sys_host_list_dir",
        "sys_host_search_files",
        "ui_open_file",
        "sys_agent_list",
        "sys_project_list",
        "list_comments",
        "sys_scheduled_task_list",
        "sys_user_inbox_list",
    }
    assert tool_names.isdisjoint(disabled_tools)

    # Native relay inherits the exact same ToolManager gate.
    relay_names = {entry["name"] for entry in build_native_relay_tool_schemas(spec)}
    assert {"sys_session_list", "sys_session_get_history", "sys_session_get_info"} <= relay_names
    assert relay_names.isdisjoint(disabled_tools)


def test_omitting_tool_groups_mode_preserves_denylist_defaults(tmp_path: Path) -> None:
    root = _write_config(
        tmp_path,
        """
spec_version: 1
name: default-agent
""",
    )
    spec = parse(root)
    assert spec.tool_groups_mode == "denylist"
    assert spec.tool_groups == ToolGroupsConfig()
    assert spec.tool_groups.files is False
    assert spec.tool_groups.session_read is True
    assert spec.tool_groups.session_control is True
    assert spec.tool_groups.host_inspect is True
    assert spec.tool_groups.terminals is True
    assert spec.tool_groups.ui_open_file is True


def test_allowlist_mode_without_tool_groups_block_disables_all_groups(tmp_path: Path) -> None:
    root = _write_config(
        tmp_path,
        """
spec_version: 1
name: zero-groups
tool_groups_mode: allowlist
""",
    )
    spec = parse(root)
    assert spec.tool_groups_mode == "allowlist"
    assert not any(vars(spec.tool_groups).values())


def test_allowlist_empty_tool_groups_omits_session_read_tools(tmp_path: Path) -> None:
    root = _write_config(
        tmp_path,
        """
spec_version: 1
name: no-session-read
tool_groups_mode: allowlist
tool_groups: {}
""",
    )
    spec = parse(root)
    assert spec.tool_groups.session_read is False
    tool_names = set(ToolManager(spec).get_tool_names())
    assert tool_names.isdisjoint(
        {"sys_session_list", "sys_session_get_history", "sys_session_get_info"}
    )


def test_allowlist_mode_still_enforces_agent_discovery_dependency() -> None:
    # Enabling scheduled_tasks without agent_discovery is rejected.
    with pytest.raises(OmnigentError, match="agent_discovery"):
        parse_tool_groups({"scheduled_tasks": True}, spawn=False, mode="allowlist")

    # Enabling spawn without agent_discovery is rejected.
    with pytest.raises(OmnigentError, match="agent_discovery"):
        parse_tool_groups({"session_read": True}, spawn=True, mode="allowlist")


@pytest.mark.parametrize("bad_mode", ["whitelist", "ALLOWLIST", True, 123, ["allowlist"]])
def test_invalid_tool_groups_mode_raises(tmp_path: Path, bad_mode: object) -> None:
    with pytest.raises(OmnigentError, match="tool_groups_mode"):
        parse_tool_groups_mode(bad_mode)

    root = _write_config(
        tmp_path,
        f"""
spec_version: 1
name: invalid-mode
tool_groups_mode: {bad_mode!r}
""",
    )
    with pytest.raises(OmnigentError, match="tool_groups_mode"):
        parse(root)


def test_omnigent_yaml_adapter_honors_tool_groups_mode() -> None:
    agent_def = AgentDef(
        name="compat-reader",
        terminals={"shell": TerminalEnvSpec(command="/bin/sh")},
    )
    spec = agent_def_to_agent_spec(
        agent_def,
        raw_yaml={
            "name": "compat-reader",
            "tool_groups_mode": "allowlist",
            "tool_groups": {"session_read": True, "host_inspect": True},
        },
    )
    assert spec.tool_groups_mode == "allowlist"
    assert spec.tool_groups.session_read is True
    assert spec.tool_groups.host_inspect is True
    assert spec.tool_groups.terminals is False
    assert spec.tool_groups.session_control is False
    assert spec.tool_groups.ui_open_file is False
    assert spec.tool_groups.browser is False

    tool_names = set(ToolManager(spec).get_tool_names())
    assert "sys_session_list" in tool_names
    assert "sys_host_list" in tool_names
    assert "sys_terminal_launch" not in tool_names
    assert "ui_open_file" not in tool_names
