"""Named session role aliases (``role:<slug>``) and atomic rebind tools."""

from __future__ import annotations

import re
from typing import Any

from omnigent.server.feature_flags import Feature, resolve_feature_flags
from omnigent.tools.base import Tool

ROLE_ALIAS_PREFIX = "role:"
_ROLE_ALIAS_RE = re.compile(r"^role:[a-z0-9][a-z0-9_-]{0,63}$")
INVALID_ROLE_ALIAS_MESSAGE = (
    "Role alias must match 'role:<slug>' using lowercase letters, digits, '-' or '_' "
    "(max 64 chars)"
)


def is_role_alias(value: object) -> bool:
    """Whether *value* is a string starting with the ``role:`` prefix."""
    return isinstance(value, str) and value.strip().startswith(ROLE_ALIAS_PREFIX)


def validate_role_alias(alias: object) -> str:
    """Validate and normalize a ``role:<slug>`` alias, raising ``ValueError`` if invalid."""
    if not isinstance(alias, str):
        raise ValueError(INVALID_ROLE_ALIAS_MESSAGE)
    cleaned = alias.strip()
    if not _ROLE_ALIAS_RE.fullmatch(cleaned):
        raise ValueError(INVALID_ROLE_ALIAS_MESSAGE)
    return cleaned


def session_role_aliases_enabled() -> bool:
    """Whether this process's ``OMNIGENT_FEATURES`` leaves session role aliases enabled."""
    return resolve_feature_flags().enabled(Feature.SESSION_ROLE_ALIASES)


_ALIAS_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": "Named role alias in 'role:<slug>' format, e.g. 'role:coordinator'.",
    "minLength": 6,
    "maxLength": 69,
}

_SESSION_ID_PROPERTY: dict[str, Any] = {
    "type": "string",
    "description": "Target session ID.",
    "minLength": 1,
}


class SysSessionAliasBindTool(Tool):
    """Bind or update a named ``role:<slug>`` alias to a session."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_alias_bind"

    @classmethod
    def description(cls) -> str:
        return (
            "Bind a stable named role alias (e.g. 'role:coordinator', 'role:project-a-pm') "
            "to a session ID so peers can address it by role via sys_session_message. "
            "Use sys_session_rebind when handing over an active role to a replacement session."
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
                        "alias": _ALIAS_PROPERTY,
                        "session_id": _SESSION_ID_PROPERTY,
                    },
                    "required": ["alias", "session_id"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionAliasUnbindTool(Tool):
    """Unbind a named ``role:<slug>`` alias."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_alias_unbind"

    @classmethod
    def description(cls) -> str:
        return "Remove a named role alias binding (e.g. 'role:coordinator'). Idempotent."

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {"alias": _ALIAS_PROPERTY},
                    "required": ["alias"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionAliasResolveTool(Tool):
    """Resolve a named ``role:<slug>`` alias to its current session ID."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_alias_resolve"

    @classmethod
    def description(cls) -> str:
        return "Resolve a named role alias (e.g. 'role:coordinator') to its current session ID."

    def get_schema(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name(),
                "description": self.description(),
                "parameters": {
                    "type": "object",
                    "properties": {"alias": _ALIAS_PROPERTY},
                    "required": ["alias"],
                    "additionalProperties": False,
                },
            },
        }


class SysSessionAliasListTool(Tool):
    """List named ``role:<slug>`` aliases owned by the current user."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_alias_list"

    @classmethod
    def description(cls) -> str:
        return (
            "List your named session role aliases (100 per page). "
            "When has_more is true, call again with after=last_id."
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
                        "after": {
                            "type": "string",
                            "description": "last_id of the previous page, to read the next one.",
                        }
                    },
                    "additionalProperties": False,
                },
            },
        }


class SysSessionRebindTool(Tool):
    """Atomically hand over a ``role:<slug>`` alias to a replacement session."""

    @classmethod
    def name(cls) -> str:
        return "sys_session_rebind"

    @classmethod
    def description(cls) -> str:
        return (
            "Atomically rebind a named role alias (e.g. 'role:coordinator') to a replacement "
            "session: updates the alias, transfers all active sys_session_subscribe subscriptions "
            "from the previous holder (deduplicating), and marks the previous session superseded "
            "so late in-flight sys_session_message calls auto-forward to the new session."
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
                        "alias": _ALIAS_PROPERTY,
                        "new_session_id": {
                            "type": "string",
                            "description": "Replacement session ID taking over the role.",
                            "minLength": 1,
                        },
                        "previous_session_id": {
                            "type": "string",
                            "description": (
                                "Optional previous session ID to supersede and transfer "
                                "subscriptions from on a first-time handover."
                            ),
                            "minLength": 1,
                        },
                    },
                    "required": ["alias", "new_session_id"],
                    "additionalProperties": False,
                },
            },
        }
