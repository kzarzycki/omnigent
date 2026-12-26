"""Session control built-in tools: interrupt/stop and opt-in elicitation resolution."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool


class SysSessionStopTool(Tool):
    """Schema-only tool that interrupts or stops an owned peer or child session."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_stop"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Interrupt or stop another session the user owns (peer or child). "
            "Use mode='interrupt' (default) to cancel the active turn while keeping the "
            "runner alive, or mode='stop' to terminate the live runner process (also used "
            "as fallback when no live runner accepts an interrupt). Refused for your own "
            "session and any ancestor session."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Target session ID to interrupt or stop.",
                        },
                        "mode": {
                            "type": "string",
                            "enum": ["interrupt", "stop"],
                            "default": "interrupt",
                            "description": (
                                "'interrupt' cancels the active turn (default); "
                                "'stop' terminates the session's live runner."
                            ),
                        },
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionResolveElicitationTool(Tool):
    """Schema-only opt-in tool for resolving non-question elicitations on another owned session."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_resolve_elicitation"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Resolve a pending non-question approval prompt (elicitation) on another session "
            "the user owns. Strictly opt-in via agent_elicitation_resolution: true. Refused "
            "for your own session and for question_* cards (use sys_resolve_question for "
            "question cards)."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Target session ID that owns the pending approval prompt."
                            ),
                        },
                        "elicitation_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Pending non-question elicitation ID to resolve.",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["accept", "decline", "cancel"],
                            "description": "Approval verdict: 'accept', 'decline', or 'cancel'.",
                        },
                        "content": {
                            "type": "object",
                            "description": "Optional form content when action is 'accept'.",
                            "additionalProperties": {
                                "anyOf": [
                                    {"type": "string"},
                                    {"type": "number"},
                                    {"type": "boolean"},
                                    {"type": "null"},
                                    {"type": "array", "items": {"type": "string"}},
                                ]
                            },
                        },
                    },
                    "required": ["session_id", "elicitation_id", "action"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionMoveTool(Tool):
    """Schema-only tool that moves an owned session to another host and/or agent."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_move"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Move an owned session to another online host and/or switch its agent/harness "
            "in place while preserving its session_id, conversation history, workspace/branch "
            "context, family links, and active subscriptions. Requires the server "
            "session_agent_move feature flag when changing agent or model."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "session_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": "Target session ID to move.",
                        },
                        "host_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Target host ID. Omit to keep the session's current host "
                                "(when switching agent/harness in place)."
                            ),
                        },
                        "workspace": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Absolute workspace directory on the target host. Omit to "
                                "keep the session's current workspace."
                            ),
                        },
                        "agent_id": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Target agent ID to switch the session to. Omit to keep "
                                "the session's current agent."
                            ),
                        },
                        "model": {
                            "type": "string",
                            "minLength": 1,
                            "description": (
                                "Optional model override for the target agent. Omit to "
                                "use the target agent's default model."
                            ),
                        },
                    },
                    "required": ["session_id"],
                    "additionalProperties": False,
                },
            },
        }
