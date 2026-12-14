"""Tests for canonical cross-harness tool taxonomy and antigravity-native (agy) policy coverage."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins._shell import SHELL_TOOLS as SHELL_REEXPORT
from omnigent.policies.builtins._tools import (
    READ_TOOLS,
    SHELL_TOOLS,
    TERMINAL_TOOLS,
    WRITE_TOOLS,
    extract_file_path,
    extract_file_paths,
    extract_shell_command,
    extract_shell_commands,
    extract_shell_cwd,
)
from omnigent.policies.builtins.github import github_policy
from omnigent.policies.builtins.gitlab import gitlab_policy
from omnigent.policies.builtins.orchestration import (
    blast_radius,
    read_only_os,
    worktree_guard,
)
from omnigent.policies.builtins.safety import ask_on_os_tools
from omnigent.policies.builtins.working_dir import block_working_dir_changes
from omnigent.spec.tool_restrictions import EDIT_TOOL_NAMES, spec_forbids_edits
from omnigent.spec.types import AgentSpec, ExecutorSpec
from tests.policies.builtins.helpers import tool_call_event as tc

AGY_WRITE_TOOLS = (
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
)
AGY_READ_TOOLS = ("read_file", "view_file", "list_dir", "grep_search", "find_by_name")
AGY_TERMINAL_TOOLS = ("send_command_input", "command_status", "read_terminal")


def test_canonical_sets_include_agy_and_reexports_stay_in_sync() -> None:
    """Canonical sets contain agy tools and consumer re-exports share identity."""
    assert SHELL_REEXPORT is SHELL_TOOLS
    assert EDIT_TOOL_NAMES is WRITE_TOOLS
    assert "run_command" in SHELL_TOOLS
    assert set(AGY_WRITE_TOOLS) <= WRITE_TOOLS
    assert set(AGY_READ_TOOLS) <= READ_TOOLS
    assert set(AGY_TERMINAL_TOOLS) <= TERMINAL_TOOLS


# ── Shell policies: agy run_command parity with Bash ────────────────────────


@pytest.mark.parametrize("arg_key", ["CommandLine", "commandLine"])
@pytest.mark.parametrize(
    "command",
    [
        "git push --force https://github.com/example-org/allowed-repo main",
        "git push https://github.com/example-org/forbidden-repo main",
        "git push origin main",
        "git status",
    ],
)
def test_github_policy_agy_run_command_matches_bash(arg_key: str, command: str) -> None:
    """github_policy evaluates agy run_command payloads identically to Bash."""
    policy = github_policy(
        read_all=True,
        write_repos=["example-org/allowed-repo"],
        write_branches=["main"],
    )
    bash_result = policy(tc("Bash", {"command": command}))
    agy_result = policy(tc("run_command", {arg_key: command}))
    assert agy_result == bash_result


@pytest.mark.parametrize("arg_key", ["CommandLine", "commandLine"])
@pytest.mark.parametrize(
    "command,expected",
    [
        ("rm -rf /", "DENY"),
        ("git push --force origin main", "DENY"),
        ("git push origin main", "ASK"),
        ("pytest tests/ -q", "ALLOW"),
    ],
)
def test_blast_radius_agy_run_command_matches_bash(
    arg_key: str, command: str, expected: str
) -> None:
    """blast_radius evaluates agy run_command payloads identically to Bash."""
    policy = blast_radius()
    bash_result = policy(tc("Bash", {"command": command}), {})
    agy_result = policy(tc("run_command", {arg_key: command}), {})
    assert agy_result == bash_result
    assert agy_result["result"] == expected


@pytest.mark.parametrize("arg_key", ["CommandLine", "commandLine"])
@pytest.mark.parametrize(
    "command",
    [
        "cd /etc",
        "git -C /tmp status",
        "git worktree add ../other-wt",
        "cd /workspace/sub && ls",
        "ls -la",
    ],
)
def test_working_dir_agy_run_command_matches_bash(arg_key: str, command: str) -> None:
    """block_working_dir_changes evaluates agy run_command payloads identically to Bash."""
    policy = block_working_dir_changes(allowed_dirs=["/workspace"])
    bash_result = policy(tc("Bash", {"command": command}))
    agy_result = policy(tc("run_command", {arg_key: command}))
    assert agy_result == bash_result


# ── Shell policies: decoy command-key bypass resistance ─────────────────────


def test_decoy_command_does_not_bypass_blast_radius() -> None:
    """A benign ``command`` cannot mask a gated command in ``CommandLine`` / ``commandLine``."""
    policy = blast_radius()
    deny_res = policy(
        tc("run_command", {"command": "echo ok", "CommandLine": "git push --force origin main"}),
        {},
    )
    assert deny_res["result"] == "DENY"

    ask_res = policy(
        tc("run_command", {"command": "echo ok", "CommandLine": "gh pr merge 1"}),
        {},
    )
    assert ask_res["result"] == "ASK"

    # Strictest verdict wins across keys (DENY beats ASK).
    strictest_res = policy(
        tc("run_command", {"command": "git push origin main", "commandLine": "rm -rf /"}),
        {},
    )
    assert strictest_res["result"] == "DENY"


def test_decoy_command_does_not_bypass_github_policy() -> None:
    """A benign ``command`` cannot mask a gated git command in ``CommandLine``."""
    policy = github_policy(
        read_all=True,
        write_repos=["example-org/allowed-repo"],
        write_branches=["main"],
    )
    deny_res = policy(
        tc(
            "run_command",
            {
                "command": "echo ok",
                "CommandLine": "git push --force https://github.com/example-org/allowed-repo main",
            },
        )
    )
    assert deny_res is not None
    assert deny_res["result"] == "DENY"

    ask_res = policy(
        tc("run_command", {"command": "echo ok", "commandLine": "git push origin main"})
    )
    assert ask_res is not None
    assert ask_res["result"] == "ASK"


def test_decoy_command_does_not_bypass_gitlab_policy() -> None:
    """A benign ``command`` cannot mask a gated git push in ``CommandLine`` for gitlab_policy."""
    policy = gitlab_policy(
        read_all=True,
        write_repos=["example-org/allowed-repo"],
    )
    res = policy(
        tc(
            "run_command",
            {
                "command": "echo ok",
                "CommandLine": "git push https://gitlab.com/example-org/forbidden-repo main",
            },
        )
    )
    assert res is not None
    assert res["result"] == "DENY"


def test_decoy_command_does_not_bypass_working_dir_policy() -> None:
    """A benign ``command`` cannot mask a ``cd`` in ``commandLine``."""
    policy = block_working_dir_changes(allowed_dirs=["/workspace"])
    res = policy(tc("run_command", {"command": "echo ok", "commandLine": "cd /tmp"}))
    assert res is not None
    assert res["result"] == "DENY"


# ── Write / edit / terminal policies: agy tools & path keys ─────────────────


@pytest.mark.parametrize("tool", AGY_WRITE_TOOLS)
def test_read_only_os_denies_agy_write_tools(tool: str) -> None:
    """read_only_os denies every agy file-mutating tool."""
    policy = read_only_os()
    result = policy(tc(tool, {"TargetFile": "src/app.py"}), {})
    assert result["result"] == "DENY"


@pytest.mark.parametrize("tool", AGY_WRITE_TOOLS)
@pytest.mark.parametrize("path_key", ["Path", "TargetFile", "targetFile", "AbsolutePath"])
def test_worktree_guard_blocks_escaping_agy_writes(tool: str, path_key: str) -> None:
    """worktree_guard denies absolute and parent-escaping paths across agy tools and keys."""
    policy = worktree_guard()
    assert policy(tc(tool, {path_key: "/etc/hosts"}), {})["result"] == "DENY"
    assert policy(tc(tool, {path_key: "../outside.py"}), {})["result"] == "DENY"
    assert policy(tc(tool, {path_key: "src/inside.py"}), {})["result"] == "ALLOW"


def test_worktree_guard_blocks_decoy_in_tree_path_with_escaping_target_file() -> None:
    """A safe decoy ``path`` does not mask an escaping agy ``TargetFile``."""
    policy = worktree_guard()
    result = policy(tc("write_to_file", {"path": "ok.py", "TargetFile": "/etc/passwd"}), {})
    assert result["result"] == "DENY"


@pytest.mark.parametrize(
    "tool,args,expected_preview",
    [
        ("run_command", {"CommandLine": "git status"}, "git status"),
        ("run_command", {"commandLine": "ls -la"}, "ls -la"),
        ("write_file", {"Path": "/tmp/out.txt"}, "/tmp/out.txt"),
        ("edit_file", {"Path": "main.py"}, "main.py"),
        ("write_to_file", {"TargetFile": "/tmp/a.py"}, "/tmp/a.py"),
        ("replace_file_content", {"TargetFile": "src/b.py"}, "src/b.py"),
        ("multi_replace_file_content", {"TargetFile": "src/c.py"}, "src/c.py"),
        ("read_file", {"Path": "/tmp/in.txt"}, "/tmp/in.txt"),
        ("view_file", {"AbsolutePath": "/tmp/view.py"}, "/tmp/view.py"),
        ("list_dir", {"DirectoryPath": "/tmp/dir"}, "/tmp/dir"),
        ("grep_search", {"Query": "needle", "SearchPath": "/tmp"}, "needle"),
        ("find_by_name", {"Pattern": "*.py", "SearchPath": "/tmp"}, "*.py"),
        ("send_command_input", {"CommandId": "cmd-1", "Input": "yes"}, "yes"),
        ("command_status", {"CommandId": "cmd-1"}, "cmd-1"),
        ("read_terminal", {"ProcessID": "proc-1"}, "proc-1"),
    ],
)
def test_ask_on_os_tools_asks_for_agy_tools(
    tool: str,
    args: dict[str, str],
    expected_preview: str,
) -> None:
    """ask_on_os_tools ASKs for every agy shell, write, read, and terminal tool."""
    result = ask_on_os_tools(tc(tool, args))
    assert result["result"] == "ASK"
    assert tool in result["reason"]
    assert expected_preview in result["reason"]


def test_ask_on_os_tools_allows_codex_apply_patch() -> None:
    """Codex in-process observational ``apply_patch`` remains ALLOW in ask_on_os_tools."""
    result = ask_on_os_tools(tc("apply_patch", {"patch": "*** Begin Patch"}))
    assert result["result"] == "ALLOW"


@pytest.mark.parametrize("tool", AGY_WRITE_TOOLS)
def test_spec_forbids_edits_detects_agy_write_tools(tool: str) -> None:
    """spec_forbids_edits returns True when disallowed_tools contains an agy write tool."""
    spec = AgentSpec(
        spec_version="v1",
        name="report-only-agy",
        executor=ExecutorSpec(
            type="antigravity-native",
            config={"disallowed_tools": [tool]},
        ),
    )
    assert spec_forbids_edits(spec) is True


def test_spec_forbids_edits_false_for_read_only_disallowed_tools() -> None:
    """spec_forbids_edits remains False when only read tools are disallowed."""
    spec = AgentSpec(
        spec_version="v1",
        name="no-read",
        executor=ExecutorSpec(
            type="antigravity-native",
            config={"disallowed_tools": ["read_file", "view_file", "grep_search"]},
        ),
    )
    assert spec_forbids_edits(spec) is False


# ── Canonical extractor edge cases ──────────────────────────────────────────


@pytest.mark.parametrize(
    "payload",
    [
        None,
        "not-a-dict",
        123,
        [],
        {},
        {"command": ""},
        {"command": "   "},
        {"command": None},
        {"command": 42},
        {"CommandLine": ""},
        {"commandLine": ["git", "status"]},
    ],
)
def test_extract_shell_command_edge_cases(payload: object) -> None:
    """extract_shell_command returns None on missing, empty, or non-string inputs."""
    assert extract_shell_command(payload) is None


def test_extract_shell_command_priority_and_fallback() -> None:
    """extract_shell_command checks command -> CommandLine -> commandLine, skipping blanks."""
    assert extract_shell_command({"command": "a", "CommandLine": "b"}) == "a"
    assert extract_shell_command({"command": "  ", "CommandLine": "b"}) == "b"
    assert extract_shell_command({"command": None, "commandLine": "c"}) == "c"


def test_extract_shell_commands_collects_all_valid_keys() -> None:
    """extract_shell_commands returns every non-empty command string across all shell keys."""
    assert extract_shell_commands(None) == ()
    assert extract_shell_commands({}) == ()
    assert extract_shell_commands(
        {
            "command": "echo ok",
            "CommandLine": "  ",
            "commandLine": "git push --force origin main",
        }
    ) == ("echo ok", "git push --force origin main")


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, None),
        ({}, None),
        ({"cwd": ""}, None),
        ({"cwd": "  "}, None),
        ({"cwd": 123}, None),
        ({"cwd": "/work"}, "/work"),
        ({"Cwd": "/work-agy"}, "/work-agy"),
        ({"cwd": "", "Cwd": "/work-agy"}, "/work-agy"),
    ],
)
def test_extract_shell_cwd_edge_cases(payload: object, expected: str | None) -> None:
    """extract_shell_cwd checks cwd then Cwd and rejects non-strings/blanks."""
    assert extract_shell_cwd(payload) == expected


@pytest.mark.parametrize(
    "payload,expected",
    [
        (None, None),
        ("raw-string", None),
        ({}, None),
        ({"path": ""}, None),
        ({"path": "   "}, None),
        ({"path": 99}, None),
        ({"Path": "/a"}, "/a"),
        ({"TargetFile": "/b"}, "/b"),
        ({"targetFile": "/c"}, "/c"),
        ({"AbsolutePath": "/d"}, "/d"),
        ({"DirectoryPath": "/e"}, "/e"),
        ({"SearchPath": "/f"}, "/f"),
        ({"path": None, "TargetFile": "/b"}, "/b"),
    ],
)
def test_extract_file_path_edge_cases(payload: object, expected: str | None) -> None:
    """extract_file_path handles all canonical path keys and invalid payloads."""
    assert extract_file_path(payload) == expected


def test_extract_file_paths_collects_all_valid_keys() -> None:
    """extract_file_paths returns every non-empty string path and skips invalid values."""
    assert extract_file_paths(None) == []
    assert extract_file_paths({}) == []
    assert extract_file_paths(
        {
            "path": "a.py",
            "file_path": "",
            "notebook_path": 123,
            "TargetFile": "/etc/passwd",
            "AbsolutePath": "  ",
            "SearchPath": "/tmp",
        }
    ) == ["a.py", "/etc/passwd", "/tmp"]
