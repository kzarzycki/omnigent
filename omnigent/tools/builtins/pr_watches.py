"""Tools that let a session watch linked pull requests for generic forge events."""

from __future__ import annotations

from typing import Any

from omnigent.tools.base import Tool

PR_WATCH_EVENT_NAMES = (
    "checks_settled",
    "label_added",
    "review_submitted",
    "merged",
    "closed",
)

_PR_URL_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": "Pull request URL, e.g. https://github.com/owner/repo/pull/12.",
    "minLength": 1,
}

_UNWATCH_PARAMETERS = {
    "type": "object",
    "properties": {"pr_url": _PR_URL_PROPERTY},
    "required": ["pr_url"],
    "additionalProperties": False,
}

_WATCH_PARAMETERS = {
    "type": "object",
    "properties": {
        "pr_url": _PR_URL_PROPERTY,
        "events": {
            "type": "array",
            "description": "Events to be woken for.",
            "items": {"type": "string", "enum": list(PR_WATCH_EVENT_NAMES)},
            "minItems": 1,
            "uniqueItems": True,
        },
        "label": {
            "type": "string",
            "description": "With label_added: only wake when this exact label is added.",
            "minLength": 1,
        },
    },
    "required": ["pr_url", "events"],
    "additionalProperties": False,
}


class SysPrWatchTool(Tool):
    """Schema-only tool that watches a pull request for generic events."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_pr_watch"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Watch a pull request. You get a one-line [System: ...] message, after your "
            "current turn if you are busy, when it settles its checks (checks_settled), "
            "gains a label (label_added, optionally only the exact label given), gets a "
            "review (review_submitted), merges (merged) or closes without merging "
            "(closed). The watch ends by itself once the PR merges or closes. Watching "
            "again only updates the events."
        )

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": _WATCH_PARAMETERS,
            },
        }


class SysPrUnwatchTool(Tool):
    """Schema-only tool that stops watching a pull request."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_pr_unwatch"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return "Stop watching a pull request you watch with sys_pr_watch."

    def get_schema(self) -> dict[str, Any]:
        """Return the OpenAI-format schema."""
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": _UNWATCH_PARAMETERS,
            },
        }


class SysPrWatchesTool(Tool):
    """Schema-only tool that lists the pull requests the calling session watches."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_pr_watches"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "List the pull requests you watch (sys_pr_watch), 100 per page. When has_more "
            "is true, call again with after=last_id."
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
                        "after": {
                            "type": "string",
                            "description": "last_id of the previous page, to read the next one.",
                        }
                    },
                    "additionalProperties": False,
                },
            },
        }
