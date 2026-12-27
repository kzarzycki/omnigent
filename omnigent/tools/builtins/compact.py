"""Tool that compacts the calling session once its turn is over, and can resume it."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

# Bounds and valid modes the schema advertises; the runner enforces the same ones.
COMPACT_INSTRUCTIONS_MAX_CHARS = 2000
COMPACT_RESUME_MAX_CHARS = 8000
COMPACT_MODES = ("summarize", "shake")
COMPACT_DEFAULT_MODE = "summarize"


class SysCompactTool(Tool):
    """Schema-only tool that schedules compaction of the calling session."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_compact"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Compact this session's own context (the harness's own /compact) once your current "
            "turn is over. The call returns at once and nothing is compacted while you are still "
            "working, so finish your turn right after it. Pass 'mode' as 'summarize' (default, "
            "full LLM summarization) or 'shake' (fast deterministic tool-output pruning via "
            "'/compact shake' on claude-native when the compact-methods plugin is enabled; "
            "unsupported harnesses or missing plugin refuse 'shake' instead of falling back to "
            "'summarize'). Pass 'instructions' with mode='summarize' to say "
            "what the summary must keep (applied on Claude harnesses; others compact without it "
            "and say so; rejected with mode='shake'). Pass 'resume' when you have more work to "
            "do after compacting, for example between two tasks: it is sent back to you as a "
            "user message once compaction has finished, so you carry on by yourself. Leave "
            "'resume' out when your work is done: the session then simply goes quiet. If the "
            "compaction cannot run, you get a '[sys_compact failed]' user message saying why, "
            "with 'resume' after it. Harnesses with no compaction command refuse the call and "
            "schedule nothing."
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
                        "mode": {
                            "type": "string",
                            "enum": list(COMPACT_MODES),
                            "default": COMPACT_DEFAULT_MODE,
                            "description": (
                                "Compaction mode: 'summarize' (default) runs full LLM "
                                "summarization; 'shake' dispatches '/compact shake' for fast "
                                "deterministic tool-output pruning on claude-native when the "
                                "compact-methods plugin is enabled (refused otherwise)."
                            ),
                        },
                        "instructions": {
                            "type": "string",
                            "maxLength": COMPACT_INSTRUCTIONS_MAX_CHARS,
                            "description": (
                                "What the compaction summary should keep or focus on "
                                "(only valid with mode='summarize')."
                            ),
                        },
                        "resume": {
                            "type": "string",
                            "maxLength": COMPACT_RESUME_MAX_CHARS,
                            "description": (
                                "What to do next, written for yourself after compaction. Sent "
                                "as a user message once compaction has finished."
                            ),
                        },
                    },
                    "additionalProperties": False,
                },
            },
        }
