"""Tool that compacts the calling session once its turn is over, and can resume it."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

# Bounds the schema advertises; the runner enforces the same ones.
COMPACT_INSTRUCTIONS_MAX_CHARS = 2000
COMPACT_RESUME_MAX_CHARS = 8000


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
            "working, so finish your turn right after it. Pass 'instructions' to say what the "
            "summary must keep (applied on Claude harnesses; others compact without it and say "
            "so). Pass 'resume' when you have more work to do after compacting, for example "
            "between two tasks: it is sent back to you as a user message once compaction has "
            "finished, so you carry on by yourself. Leave 'resume' out when your work is done: "
            "the session then simply goes quiet. If the compaction cannot run, you get a "
            "'[sys_compact failed]' user message saying why, with 'resume' after it. Harnesses "
            "with no compaction command refuse the call and schedule nothing."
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
                        "instructions": {
                            "type": "string",
                            "maxLength": COMPACT_INSTRUCTIONS_MAX_CHARS,
                            "description": "What the compaction summary should keep or focus on.",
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
