"""Stdlib-only reads of the Claude bridge directory, for the hook's hot paths.

A hook process starts for every tool call, and importing
``omnigent.harnesses.claude_native.bridge`` costs more than the whole policy
check. These mirror the bridge's names; a test keeps the two in step.
"""

from __future__ import annotations

import json
import urllib.parse
from pathlib import Path
from typing import Any

BRIDGE_ID_LABEL_KEY = "omnigent.claude_native.bridge_id"
CLAUDE_STARTUP_CONTEXT_FILE = "startup_context.txt"
CLAUDE_INSTRUCTIONS_UPDATE_FILE = "instructions_update.txt"
CLAUDE_STARTUP_INSTRUCTIONS_UPDATE_FILE = "startup_instructions_update.txt"
CLAUDE_FRAMEWORK_CONTEXT_FILE = "pending_framework_context.txt"
CLAUDE_FRAMEWORK_CONTEXT_PROMPT_FILE = "pending_framework_context.prompt"
_CLAUDE_POLICY_HOOK_TIMEOUT_S = 600.0
_CONFIG_FILE = "bridge.json"
_CONTEXT_FILE = "context.json"
_PERMISSION_HOOK_FILE = "permission_hook.json"


def _read_json_file(path: Path) -> dict[str, Any]:
    """Return the JSON object in *path*, or ``{}`` when missing or malformed."""
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def read_active_session_id(bridge_dir: Path) -> str | None:
    """Return the Omnigent session receiving this bridge's events, if any."""
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    for key in ("active_session_id", "conversation_id"):
        value = config.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def read_claude_status_model(bridge_dir: Path) -> str | None:
    """Return the model id from the statusLine snapshot, if it carries one."""
    try:
        parsed = json.loads((bridge_dir / _CONTEXT_FILE).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    model = parsed.get("model") if isinstance(parsed, dict) else None
    return model if isinstance(model, str) and model else None


def read_permission_hook_config(bridge_dir: Path) -> dict[str, Any]:
    """Return the permission hook's server routing config, ``{}`` if absent."""
    return _read_json_file(bridge_dir / _PERMISSION_HOOK_FILE)


def url_component(value: str) -> str:
    """Percent-encode one URL path component."""
    return urllib.parse.quote(value, safe="")
