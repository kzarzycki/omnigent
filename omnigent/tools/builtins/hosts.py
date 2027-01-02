"""Read-only schema-only tools for inspecting owned hosts and reading host/session files."""

from __future__ import annotations

from typing import Any

from omnigent.host.dir_search import (
    DEFAULT_LIST_DIR_MAX_ENTRIES,
    DEFAULT_SEARCH_MAX_BYTES,
    DEFAULT_SEARCH_MAX_MATCHES,
    DEFAULT_SEARCH_TIMEOUT_S,
    MAX_LIST_DIR_ENTRIES,
    MAX_SEARCH_MAX_BYTES,
    MAX_SEARCH_MAX_MATCHES,
    MAX_SEARCH_TIMEOUT_S,
)
from omnigent.host.text_file import MAX_TEXT_FILE_BYTES
from omnigent.tools.base import Tool


class SysHostListTool(Tool):
    """List the caller's owned hosts with live telemetry, policies, and running session counts."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_host_list"``."""
        return "sys_host_list"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List your owned Omnigent hosts with online status, home_dir, configured "
            "harnesses, capabilities (tags), placement ('auto' or 'manual'), max_load, "
            "max_running_sessions, version, "
            "commit, live CPU/memory resources, running_sessions_count, and server "
            "orchestration/placement policy. "
            "Optionally filter by status ('online', 'offline', or 'all'), or pass "
            "online_only true as a shorthand for status 'online'. Pass compact true to omit "
            "each host's configured_harnesses map when you only need fleet state."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "status": {
                            "type": "string",
                            "enum": ["online", "offline", "all"],
                            "description": (
                                "Filter hosts by status: 'online', 'offline', or 'all' "
                                "(default 'all')."
                            ),
                        },
                        "online_only": {
                            "type": "boolean",
                            "description": (
                                "Optional: list only online hosts, the same as status "
                                "'online'. Defaults to false."
                            ),
                        },
                        "compact": {
                            "type": "boolean",
                            "description": (
                                "Optional: omit each host's configured_harnesses map, the "
                                "bulk of a host row. Defaults to false."
                            ),
                        },
                    },
                    "required": [],
                    "additionalProperties": False,
                },
            },
        }


class SysHostInspectWorkspaceTool(Tool):
    """Inspect whether a path exists on an owned host and report its git worktree metadata."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_host_inspect_workspace"``."""
        return "sys_host_inspect_workspace"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Inspect a path on an owned host to check whether it exists, whether it is "
            "a directory, and (when it is a git repository or worktree) its main checkout, "
            "checked-out branch, redacted origin remote URL, and worktree list."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "host_id": {
                            "type": "string",
                            "description": "Target host ID (from sys_host_list).",
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "Absolute or '~'-prefixed path on the host to inspect."
                            ),
                        },
                    },
                    "required": ["host_id", "path"],
                    "additionalProperties": False,
                },
            },
        }


class SysHostReadFileTool(Tool):
    """Read a bounded UTF-8 text file on an owned host or inside an authorized session."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_host_read_file"``."""
        return "sys_host_read_file"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Read a UTF-8 text file from an owned host (pass host_id and an absolute or "
            "'~'-prefixed path) or from an authorized session's workspace (pass session_id "
            "and a workspace-relative or authorized path). Pass exactly one of host_id or "
            "session_id. Supports optional byte-range pagination via offset and limit "
            f"(capped at {MAX_TEXT_FILE_BYTES} bytes per read); credential files are refused."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "host_id": {
                            "type": "string",
                            "description": (
                                "Target host ID (from sys_host_list). Mutually exclusive "
                                "with session_id."
                            ),
                        },
                        "session_id": {
                            "type": "string",
                            "description": (
                                "Target session ID (from sys_session_list). Mutually "
                                "exclusive with host_id."
                            ),
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "File path to read: absolute or '~'-prefixed in host_id "
                                "mode, or workspace-relative (or authorized absolute) in "
                                "session_id mode."
                            ),
                        },
                        "offset": {
                            "type": "integer",
                            "minimum": 0,
                            "description": (
                                "Optional starting byte offset (e.g. a prior next_offset) "
                                "for ranged reads."
                            ),
                        },
                        "limit": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_TEXT_FILE_BYTES,
                            "description": (
                                "Optional maximum bytes to read (capped at "
                                f"{MAX_TEXT_FILE_BYTES})."
                            ),
                        },
                    },
                    "required": ["path"],
                    "additionalProperties": False,
                },
            },
        }


class SysHostListDirTool(Tool):
    """List entries in a directory on an owned host with structured metadata."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_host_list_dir"``."""
        return "sys_host_list_dir"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "List entries in a directory on an owned host (pass host_id or unique host "
            "name and an absolute or '~'-prefixed path). Supports optional glob filtering, "
            "include_hidden (default false), and max_entries cap (default "
            f"{DEFAULT_LIST_DIR_MAX_ENTRIES}, max {MAX_LIST_DIR_ENTRIES}). Returns "
            "structured entries (name, type: file/dir/symlink/other, size, mtime) and a "
            "truncated indicator; credential and .ssh paths are refused."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "host_id": {
                            "type": "string",
                            "description": (
                                "Target host ID or unique host name (from sys_host_list)."
                            ),
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "Absolute or '~'-prefixed directory path on the host to list."
                            ),
                        },
                        "glob": {
                            "type": "string",
                            "description": (
                                "Optional filename glob pattern to filter entries (e.g. '*.md')."
                            ),
                        },
                        "max_entries": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_LIST_DIR_ENTRIES,
                            "description": (
                                "Optional maximum number of entries to return "
                                f"(default {DEFAULT_LIST_DIR_MAX_ENTRIES}, "
                                f"max {MAX_LIST_DIR_ENTRIES})."
                            ),
                        },
                        "include_hidden": {
                            "type": "boolean",
                            "description": (
                                "Optional: include dot-prefixed entries. Defaults to false."
                            ),
                        },
                    },
                    "required": ["host_id", "path"],
                    "additionalProperties": False,
                },
            },
        }


class SysHostSearchFilesTool(Tool):
    """Bounded read-only file and content search on an owned host."""

    @classmethod
    def name(cls) -> str:
        """:returns: ``"sys_host_search_files"``."""
        return "sys_host_search_files"

    @classmethod
    def description(cls) -> str:
        """:returns: Human-readable description of the tool."""
        return (
            "Search for files by glob and/or text lines by substring or regex under a "
            "directory on an owned host (pass host_id or unique host name, an absolute or "
            "'~'-prefixed path, and at least one of glob or pattern). Bounded by "
            f"max_matches (default {DEFAULT_SEARCH_MAX_MATCHES}, max {MAX_SEARCH_MAX_MATCHES}), "
            f"max_bytes (default {DEFAULT_SEARCH_MAX_BYTES}, max {MAX_SEARCH_MAX_BYTES}), "
            f"and timeout_s (default {int(DEFAULT_SEARCH_TIMEOUT_S)}s, max "
            f"{int(MAX_SEARCH_TIMEOUT_S)}s). Never follows symlinked directories or "
            "symlinks escaping the search root; credential and .ssh paths are skipped."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format tool schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "host_id": {
                            "type": "string",
                            "description": (
                                "Target host ID or unique host name (from sys_host_list)."
                            ),
                        },
                        "path": {
                            "type": "string",
                            "description": (
                                "Absolute or '~'-prefixed root directory path on the host."
                            ),
                        },
                        "glob": {
                            "type": "string",
                            "description": (
                                "Optional filename or relative-path glob filter "
                                "(e.g. '*.py' or 'docs/*.md')."
                            ),
                        },
                        "pattern": {
                            "type": "string",
                            "description": (
                                "Optional text substring or regular expression to match "
                                "in file lines."
                            ),
                        },
                        "regex": {
                            "type": "boolean",
                            "description": (
                                "Optional: interpret pattern as a regular expression. "
                                "Defaults to false."
                            ),
                        },
                        "case_sensitive": {
                            "type": "boolean",
                            "description": (
                                "Optional: case-sensitive content matching. Defaults to true."
                            ),
                        },
                        "include_hidden": {
                            "type": "boolean",
                            "description": (
                                "Optional: include dot-prefixed files and directories "
                                "(except .ssh). Defaults to false."
                            ),
                        },
                        "max_matches": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_MAX_MATCHES,
                            "description": (
                                "Optional maximum matches to return "
                                f"(default {DEFAULT_SEARCH_MAX_MATCHES}, "
                                f"max {MAX_SEARCH_MAX_MATCHES})."
                            ),
                        },
                        "max_bytes": {
                            "type": "integer",
                            "minimum": 1,
                            "maximum": MAX_SEARCH_MAX_BYTES,
                            "description": (
                                "Optional maximum total file bytes to scan "
                                f"(default {DEFAULT_SEARCH_MAX_BYTES}, "
                                f"max {MAX_SEARCH_MAX_BYTES})."
                            ),
                        },
                        "timeout_s": {
                            "type": "number",
                            "exclusiveMinimum": 0,
                            "maximum": MAX_SEARCH_TIMEOUT_S,
                            "description": (
                                "Optional search timeout in seconds "
                                f"(default {int(DEFAULT_SEARCH_TIMEOUT_S)}, "
                                f"max {int(MAX_SEARCH_TIMEOUT_S)})."
                            ),
                        },
                        "from_end": {
                            "type": "boolean",
                            "description": (
                                "Optional: scan each matched file backward from the end "
                                "within max_bytes (returning matches newest-first) so "
                                "large append-only logs and transcripts remain searchable "
                                "for recent entries. Defaults to false."
                            ),
                        },
                    },
                    "required": ["host_id", "path"],
                    "additionalProperties": False,
                },
            },
        }


HOST_TOOLS: tuple[type[Tool], ...] = (
    SysHostListTool,
    SysHostInspectWorkspaceTool,
    SysHostReadFileTool,
    SysHostListDirTool,
    SysHostSearchFilesTool,
)
