"""Canonical cross-harness tool taxonomy and argument extractors for built-in policies.

Built-in policies gate OS/file/shell/terminal operations across every supported
harness (Omnigent built-ins, Claude Code, Codex, Cursor, Pi, Hermes, Goose,
opencode, and Antigravity native ``agy``). Keeping the tool-name sets and
argument extractors in one module prevents individual policies from drifting
and silently failing open on a harness they omit.
"""

from __future__ import annotations

from collections.abc import Mapping

# Shell / command-execution tools across every supported harness.
SHELL_TOOLS: frozenset[str] = frozenset(
    {
        "sys_os_shell",  # Omnigent built-in (SDK harnesses)
        "Bash",  # Claude Code / Codex native
        "bash",  # pi / opencode native
        "Shell",  # Cursor
        "terminal",  # Hermes
        "developer__shell",  # Goose
        "shell",  # codex in-process harness / opencode
        "run_command",  # antigravity-native (agy)
        "sys_watch_set",  # Omnigent session watcher (runs its command in a shell)
        "mcp__omnigent__sys_watch_set",  # The watcher as native harnesses name it
    }
)

# File-mutating (write / edit / patch) tools across every supported harness.
WRITE_TOOLS: frozenset[str] = frozenset(
    {
        "sys_os_write",  # Omnigent built-in
        "sys_os_edit",  # Omnigent built-in
        "Write",  # Claude Code / Codex / Cursor native
        "Edit",  # Claude Code / Codex / Cursor native
        "MultiEdit",  # Claude Code / Codex native
        "NotebookEdit",  # Claude Code / Codex native
        "write",  # pi native
        "edit",  # pi / opencode native
        "apply_patch",  # codex in-process harness
        "developer__write",  # Goose
        "developer__edit",  # Goose
        "developer__text_editor",  # Goose
        "write_file",  # Hermes / antigravity-native (agy)
        "edit_file",  # antigravity-native (agy)
        "write_to_file",  # antigravity-native (agy)
        "replace_file_content",  # antigravity-native (agy)
        "multi_replace_file_content",  # antigravity-native (agy)
    }
)

# File-reading and filesystem-search tools across every supported harness.
READ_TOOLS: frozenset[str] = frozenset(
    {
        "sys_os_read",  # Omnigent built-in
        "Read",  # Claude Code / Codex / Cursor native
        "Glob",  # Claude Code / Codex native
        "Grep",  # Claude Code / Codex native
        "read",  # pi / opencode native
        "grep",  # opencode native
        "glob",  # opencode native
        "read_file",  # Hermes / antigravity-native (agy)
        "search_files",  # Hermes
        "developer__read_image",  # Goose
        "developer__tree",  # Goose
        "view_file",  # antigravity-native (agy)
        "list_dir",  # antigravity-native (agy)
        "grep_search",  # antigravity-native (agy)
        "find_by_name",  # antigravity-native (agy)
    }
)

# Interactive terminal-control tools across supported harnesses.
# ``sys_terminal_list`` only names terminals and is intentionally omitted.
TERMINAL_TOOLS: frozenset[str] = frozenset(
    {
        "sys_terminal_launch",  # Omnigent terminal built-in
        "sys_terminal_send",  # Omnigent terminal built-in
        "sys_terminal_read",  # Omnigent terminal built-in
        "sys_terminal_close",  # Omnigent terminal built-in
        "send_command_input",  # antigravity-native (agy)
        "command_status",  # antigravity-native (agy)
        "read_terminal",  # antigravity-native (agy)
    }
)

# Argument keys carrying a shell command string, in priority order.
SHELL_COMMAND_ARG_KEYS: tuple[str, ...] = ("command", "CommandLine", "commandLine")

# Argument keys carrying a shell working directory, in priority order.
SHELL_CWD_ARG_KEYS: tuple[str, ...] = ("cwd", "Cwd")

# Argument keys carrying a file or directory path, in priority order.
FILE_PATH_ARG_KEYS: tuple[str, ...] = (
    "path",
    "file_path",
    "notebook_path",
    "Path",
    "TargetFile",
    "targetFile",
    "AbsolutePath",
    "DirectoryPath",
    "SearchPath",
)


def _extract_first_str(args: object, keys: tuple[str, ...]) -> str | None:
    """Return the first non-empty string value for *keys* in *args*, else ``None``."""
    if not isinstance(args, Mapping):
        return None
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


def extract_shell_command(args: object) -> str | None:
    """Extract the shell command string from a tool call's arguments.

    Checks ``command``, ``CommandLine``, and ``commandLine`` in order.
    Returns ``None`` if *args* is not a mapping or no key holds a non-empty string.
    """
    return _extract_first_str(args, SHELL_COMMAND_ARG_KEYS)


def extract_shell_commands(args: object) -> tuple[str, ...]:
    """Extract every non-empty shell command string present in *args*.

    Used by shell-gating policies so a benign decoy key (e.g. ``command``)
    cannot mask a gated command carried under another harness key
    (e.g. ``CommandLine`` or ``commandLine``).
    """
    if not isinstance(args, Mapping):
        return ()
    return tuple(
        value
        for key in SHELL_COMMAND_ARG_KEYS
        if isinstance(value := args.get(key), str) and value.strip()
    )


def extract_shell_cwd(args: object) -> str | None:
    """Extract the working directory from a shell tool call's arguments.

    Checks ``cwd`` and ``Cwd`` in order.
    Returns ``None`` if *args* is not a mapping or no key holds a non-empty string.
    """
    return _extract_first_str(args, SHELL_CWD_ARG_KEYS)


def extract_file_path(args: object) -> str | None:
    """Extract the first file or directory path from a tool call's arguments.

    Checks ``path``, ``file_path``, ``notebook_path``, ``Path``, ``TargetFile``,
    ``targetFile``, ``AbsolutePath``, ``DirectoryPath``, and ``SearchPath`` in order.
    Returns ``None`` if *args* is not a mapping or no key holds a non-empty string.
    """
    return _extract_first_str(args, FILE_PATH_ARG_KEYS)


def extract_file_paths(args: object) -> list[str]:
    """Extract every non-empty file or directory path string present in *args*.

    Used by containment policies (such as ``worktree_guard``) that must inspect
    every path-like argument so a decoy in-tree key cannot mask an escaping key.
    """
    if not isinstance(args, Mapping):
        return []
    return [
        value
        for key in FILE_PATH_ARG_KEYS
        if isinstance(value := args.get(key), str) and value.strip()
    ]
