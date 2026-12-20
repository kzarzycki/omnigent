"""Read-only schema-only tools for inspecting owned hosts and reading host/session files."""

from __future__ import annotations

from typing import Any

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


HOST_TOOLS: tuple[type[Tool], ...] = (
    SysHostListTool,
    SysHostInspectWorkspaceTool,
    SysHostReadFileTool,
)
