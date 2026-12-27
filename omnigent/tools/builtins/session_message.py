"""Ordinary messages to owned or directly edit-shared sessions."""

import re
from typing import Any

from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.tools.base import Tool

# Sized so an automation's worker can receive long owner instructions plus the matched item.
SESSION_MESSAGE_MAX_CHARS = 32_000
# Servers that don't advertise session_message_max_chars deliver at most this.
LEGACY_SESSION_MESSAGE_MAX_CHARS = 8_000
# How long a peer send waits for a waking managed host before a retryable 503. Well under the
# sender's first read timeout (its budget, or 60 s from an older runner), so the 503 arrives.
PEER_SEND_WAKE_WAIT_S = 30.0
# Sent by a sender that retries the short wait's 503. Senders without it keep the full wait.
PEER_WAKE_RETRY_HEADER = "x-omnigent-peer-wake-retry"
# A launch failure's error, which the host refused before the server saved the message.
LAUNCH_FAILED_MESSAGE_PREFIX = "The session's managed sandbox failed to launch"
SESSION_MESSAGE_ROUTER_ALIASES = frozenset({"lead", "orchestrator"})
INVALID_SESSION_MESSAGE_TARGET = "Provide a valid session_id (UUID or numeric managed ID)"

# The first line a relayed message opens with; the web's sessionMessageOrigin.ts reads the same.
_SESSION_LABEL_RE = re.compile(r"\[Message from session ([A-Za-z0-9_-]+)\]\r?\n")
# Any relay's first line, a server or runner notice, or what sys_compact posts for its agent
# (runner/session_compact.py's prefixes).
_NOT_TYPED_RE = re.compile(
    r"\[(?:Message from [^\]\[\r\n]{1,80}\]\r?\n|System: |sys_compact (?:resume|failed)\] )"
)


def labelled_sender_session(text: str) -> str | None:
    """The session id a relayed message's first line names; a claim, not proof of the sender."""
    match = _SESSION_LABEL_RE.match(text)
    return match[1] if match else None


def has_automated_label(text: str) -> bool:
    """Whether *text* opens as a relay, a ``[System: …]`` notice or a ``[sys_compact …]`` post."""
    return _NOT_TYPED_RE.match(text) is not None


def peer_session_messaging_enabled() -> bool:
    """Whether this process's ``OMNIGENT_FEATURES`` leaves peer messaging enabled."""
    return resolve_feature_flags().enabled(Feature.PEER_SESSION_MESSAGING)


class SysSessionMessageTool(Tool):
    @classmethod
    def name(cls) -> str:
        return "sys_session_message"

    @classmethod
    def description(cls) -> str:
        return (
            "Send a message to another session the user owns or that was shared directly "
            "with them with edit access or higher. Use it only when the user "
            "explicitly asks, directly or in their instructions. For your own subagents, "
            "use sys_session_send. The server delivers it as a user message labeled with "
            "your session ID, so make it self-contained. Replies are not forwarded; read "
            "them with sys_session_get_history, or if you need an answer back, explicitly "
            "ask the receiver in the message to reply with sys_session_message (omit "
            "reply requests on FYIs, final replies, and one-way forwards to avoid "
            "ping-pong loops). A receiver's sys_session_message call may require "
            "native approval, so an unattended receiver without pre-approval may stop "
            "on a prompt. `queued` means accepted, not run; when the receiver is mid-turn "
            "and cannot take mid-turn input (e.g. ACP / claude-cloud), the response sets "
            '`delivery: "queued"` and `queued_behind_turn: true`. `delivery: "delivered"` '
            "means handed to an idle session to start a turn now. A `refused` delivery means "
            "nothing was queued, so resending is safe; an `unconfirmed` one may have been queued, "
            "so never resend it automatically. An associated Slack automation manager may use "
            "lead (or orchestrator) to message its project's live router."
        )

    def get_schema(self) -> dict[str, Any]:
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
                            "description": (
                                "Destination session ID or named role alias "
                                "(e.g. 'role:coordinator'); an associated Slack manager "
                                "may use lead or orchestrator."
                            ),
                        },
                        "message": {
                            "type": "string",
                            "minLength": 1,
                            "maxLength": SESSION_MESSAGE_MAX_CHARS,
                        },
                        "expires_in_seconds": {
                            "type": "integer",
                            "minimum": 1,
                            "description": (
                                "Drop the message if it is still waiting after this long "
                                "(default 3600). It is also dropped when you end."
                            ),
                        },
                        "delivery": {
                            "type": "string",
                            "enum": ["queue_on_idle", "steer"],
                            "description": (
                                '"queue_on_idle" holds the message until the destination '
                                "session has finished its current turn, then delivers it as "
                                "the next turn without interrupting that one; an idle session "
                                'gets it at once. "steer" (the default) sends it now.'
                            ),
                        },
                        "unarchive": {
                            "type": "boolean",
                            "default": False,
                            "description": (
                                "Unarchive the destination session before delivering the message "
                                "if it is currently archived (default false)."
                            ),
                        },
                    },
                    "required": ["session_id", "message"],
                    "additionalProperties": False,
                },
            },
        }
