"""Tool that keeps the calling session visible after its turn ends."""

from __future__ import annotations

import re
from typing import Any

from omnigent.stores.conversation_store import FINDING_LABEL_PREFIX, KEEP_LABEL_KEY
from omnigent.tools.base import Tool

__all__ = ["FINDING_CLOSE", "FINDING_KEEP", "KEEP_LABEL_KEY", "SysSessionKeepTool", "keep_labels"]

# What a finding label's value starts with: report the finding, or close it.
FINDING_KEEP = "keep:"
FINDING_CLOSE = "close:"

# A key is part of a label key, so it is short and has no spaces.
FINDING_KEY_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9._:/#@-]{0,79}$"
_FINDING_KEY = re.compile(FINDING_KEY_PATTERN)
# Leaves room for the value's prefix inside the label value column.
_REASON_CHARS = 240


def keep_labels(reason: str, key: str | None = None, *, close: bool = False) -> dict[str, str]:
    """The session labels one ``sys_session_keep`` call writes.

    The server turns them into the task's findings when the run ends. A server
    too old to know them still keeps the session visible.

    :param reason: Why the session is worth reading, or why the finding is resolved.
    :param key: Names the finding across runs, e.g. ``"bill-2026-12-24"``; ``None``
        reports one that belongs to this run alone.
    :param close: Close the finding *key* names instead of reporting it.
    :returns: Labels to upsert on the calling session.
    :raises ValueError: If the key is malformed, or *close* comes without one.
    """
    if key is not None and _FINDING_KEY.fullmatch(key) is None:
        raise ValueError(
            "'key' must be 1 to 80 letters, digits or . _ : / # @ - characters, "
            "starting with a letter or digit"
        )
    if close and key is None:
        raise ValueError("'close' needs the 'key' of the finding to close")
    if len(reason) > _REASON_CHARS:
        reason = reason[: _REASON_CHARS - 1] + "…"
    action = FINDING_CLOSE if close else FINDING_KEEP
    finding = {FINDING_LABEL_PREFIX + (key or ""): action + reason}
    return finding if close else {KEEP_LABEL_KEY: reason, **finding}


class SysSessionKeepTool(Tool):
    """Schema-only tool that labels the calling session to stay visible."""

    @classmethod
    def name(cls) -> str:
        """Return the tool name."""
        return "sys_session_keep"

    @classmethod
    def description(cls) -> str:
        """Return the LLM-facing description."""
        return (
            "Mark this session as worth reading. Call it when you found something the "
            "user should look at; give the reason in one line. In a scheduled run each "
            "finding becomes a card in the user's Inbox, linked to this session. Pass a "
            "stable key per finding: a later run that reports the same key updates that "
            "card instead of adding another, and one that passes close with the key "
            "closes it once the finding is resolved. Calling it again with the same key, "
            "or again without one, replaces the reason."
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
                        "reason": {
                            "type": "string",
                            "description": (
                                "Why this session is worth reading, in one line; with "
                                "close, why the finding is resolved."
                            ),
                            "minLength": 1,
                        },
                        "key": {
                            "type": "string",
                            "description": (
                                "Names the finding across runs, e.g. bill-2026-12-24. "
                                "Omit it for one that belongs to this run alone."
                            ),
                            "pattern": FINDING_KEY_PATTERN,
                        },
                        "close": {
                            "type": "boolean",
                            "description": (
                                "Close the open finding with this key instead of "
                                "reporting it, after checking that it is resolved."
                            ),
                        },
                    },
                    "required": ["reason"],
                    "additionalProperties": False,
                },
            },
        }
