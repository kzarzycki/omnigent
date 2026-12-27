"""Runner handler for sys_compact: compact the calling session after its turn, then resume it."""

from __future__ import annotations

import asyncio
import json
import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from omnigent.harness_aliases import canonicalize_harness
from omnigent.runner import self_control
from omnigent.spec.skill_sources import SkillSourceContext, _enabled_plugin_keys
from omnigent.tools.builtins.compact import (
    COMPACT_DEFAULT_MODE,
    COMPACT_INSTRUCTIONS_MAX_CHARS,
    COMPACT_MODES,
    COMPACT_RESUME_MAX_CHARS,
)

_logger = logging.getLogger("omnigent.runner.session_compact")

# Harnesses whose runner handles the ``compact`` session event. The runner's event dispatch is
# built from this same set (see ``runner/app.py``), so a tool call and the web UI's /compact
# can never disagree about who supports it.
COMPACT_HARNESSES = frozenset(
    {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "opencode-native",
        "cursor-native",
        "pi-native",
        "hermes-native",
        "qwen-native",
        "devin-native",
    }
)
# Harnesses whose compact command takes a focus argument (``/compact <instructions>``).
COMPACT_INSTRUCTION_HARNESSES = frozenset({"claude-native", "claude-sdk"})
# Harnesses that support fast deterministic tool-output pruning via ``/compact shake`` when the
# ``compact-methods`` plugin is enabled.
COMPACT_SHAKE_HARNESSES = frozenset({"claude-native"})
# Harnesses whose forwarder persists a ``compaction`` item once compaction ends, so the end is
# observable. The others (opencode, devin, qwen) only report a status, so resume waits for quiet.
COMPACTION_ITEM_HARNESSES = frozenset(
    {
        "claude-native",
        "claude-sdk",
        "codex-native",
        "cursor-native",
        "hermes-native",
        "pi-native",
    }
)

# A user message that begins with ``/`` or ``!`` is run as a command by a native terminal.
RESUME_PREFIX = "[sys_compact resume] "
# Tells the session its compaction did not run, so it never takes itself for compacted.
FAILED_PREFIX = "[sys_compact failed] "


@dataclass(frozen=True)
class CompactTiming:
    """How long the resume step waits for compaction to finish.

    :param poll_s: Seconds between checks for the new compaction item.
    :param cap_s: Longest wait for it, e.g. ``300.0``.
    :param fallback_s: For a harness that records no item, the quiet time to wait instead.
    """

    poll_s: float = 2.0
    cap_s: float = 300.0
    fallback_s: float = 60.0


def one_line(text: str) -> str:
    """Collapse whitespace so the text can be typed into a terminal as one line."""
    return " ".join(text.split())


async def _post_event(
    client: httpx.AsyncClient, session_id: str, event: dict[str, Any]
) -> str | None:
    """Post *event* to the session; return ``None`` once accepted, else why it was not."""
    try:
        response = await client.post(f"/v1/sessions/{session_id}/events", json=event, timeout=60.0)
    except httpx.HTTPError as exc:
        _logger.warning("sys_compact %s for %s not delivered: %s", event["type"], session_id, exc)
        return f"the request did not reach the server ({type(exc).__name__})"
    if response.is_error:
        _logger.warning(
            "sys_compact %s for %s refused: %s %s",
            event["type"],
            session_id,
            response.status_code,
            response.text[:300],
        )
        return f"the server refused it: {_error_message(response)}"
    return None


def _error_message(response: httpx.Response) -> str:
    """Return the message of an error response, e.g. ``"Compaction failed: ..."``."""
    try:
        payload = response.json()
    except ValueError:
        payload = None
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str) and isinstance(payload, dict):
        message = payload.get("detail")
    if not isinstance(message, str) or not message.strip():
        message = response.text.strip() or f"HTTP {response.status_code}"
    return one_line(message)[:500]


async def _newest_compaction_id(client: httpx.AsyncClient, session_id: str) -> str | None:
    """Return the id of the session's newest ``compaction`` item, or ``None``."""
    try:
        response = await client.get(
            f"/v1/sessions/{session_id}/items",
            params={"type": "compaction", "order": "desc", "limit": 1},
            timeout=15.0,
        )
        data = response.json().get("data") if response.is_success else None
    except (httpx.HTTPError, ValueError, AttributeError):
        return None
    if isinstance(data, list) and data and isinstance(data[0], dict):
        item_id = data[0].get("id")
        return item_id if isinstance(item_id, str) else None
    return None


async def _wait_for_compaction(
    client: httpx.AsyncClient,
    session_id: str,
    harness: str,
    previous_item_id: str | None,
    timing: CompactTiming,
) -> bool:
    """Wait until compaction looks finished: a new item, else a quiet time, else the cap.

    :returns: ``False`` when the harness records compaction items and none arrived in time.
    """
    loop = asyncio.get_running_loop()
    if harness not in COMPACTION_ITEM_HARNESSES:
        # No observable end on this harness: give the compaction a fixed quiet time, then
        # wait for the session to be idle again, as it is not while a turn or compaction runs.
        await asyncio.sleep(timing.fallback_s)
        outcome = await self_control.wait_for_idle(
            client, session_id, poll_s=timing.poll_s, max_wait_s=timing.cap_s
        )
        if outcome != "idle":
            _logger.warning("sys_compact for %s: session %s after compaction", session_id, outcome)
        return True
    deadline = loop.time() + timing.cap_s
    while loop.time() < deadline:
        await asyncio.sleep(timing.poll_s)
        newest = await _newest_compaction_id(client, session_id)
        # A failed lookup answers None: only a real, different id is the new compaction.
        if newest is not None and newest != previous_item_id:
            return True
    _logger.warning("sys_compact for %s: no new compaction item within the cap", session_id)
    return False


async def _compact_then_resume(
    client: httpx.AsyncClient,
    session_id: str,
    harness: str,
    instructions: str | None,
    resume: str | None,
    timing: CompactTiming,
) -> None:
    # Where the end is observable, it is always watched, so a compaction that never ran is told.
    observable = harness in COMPACTION_ITEM_HARNESSES
    previous_item_id = await _newest_compaction_id(client, session_id) if observable else None
    data: dict[str, Any] = {}
    if instructions is not None:
        data["instructions"] = instructions
    failure = await _post_event(client, session_id, {"type": "compact", "data": data})
    if failure is None and (observable or resume is not None):
        if not await _wait_for_compaction(client, session_id, harness, previous_item_id, timing):
            failure = f"no compaction was recorded within {timing.cap_s:g}s"
    parts = []
    if failure is not None:
        parts.append(f"{FAILED_PREFIX}Your context was not compacted: {failure}.")
    # The work should go on even when compaction failed: the session is no worse off.
    if resume is not None:
        parts.append(RESUME_PREFIX + resume)
    if not parts:
        return
    await _post_event(
        client,
        session_id,
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": "\n\n".join(parts)}],
            },
        },
    )


def _text_arg(
    args: dict[str, Any], name: str, max_chars: int, *, blank_is_error: bool = False
) -> tuple[str | None, str | None]:
    """Return ``(value, error)`` for an optional text argument.

    A blank value counts as absent, or is an error when *blank_is_error* (``resume``, where a
    blank is more likely a mistake than a choice, and nothing is scheduled for it).
    """
    value = args.get(name)
    if value is None:
        return None, None
    if not isinstance(value, str):
        return None, f"{name} must be a string"
    if len(value) > max_chars:
        return None, f"{name} must be at most {max_chars} characters"
    if not value.strip() and blank_is_error:
        return None, f"{name} must not be blank"
    return (value.strip() or None), None


def _mode_arg(args: dict[str, Any]) -> tuple[str, str | None]:
    """Return ``(mode, error)`` for the optional ``mode`` argument."""
    value = args.get("mode", COMPACT_DEFAULT_MODE)
    if not isinstance(value, str) or value not in COMPACT_MODES:
        allowed = ", ".join(repr(mode) for mode in COMPACT_MODES)
        return COMPACT_DEFAULT_MODE, f"mode must be one of {allowed}"
    return value, None


def _has_claude_compact_methods_plugin(
    config_dir: Path | None = None,
    *,
    workspace: Path | None = None,
) -> bool:
    """Return whether Claude Code settings enable the ``compact-methods`` plugin."""
    if config_dir is not None:
        resolved_config_dir: Path | None = config_dir
    else:
        configured = os.environ.get("CLAUDE_CONFIG_DIR", "").strip()
        resolved_config_dir = Path(configured).expanduser() if configured else None
    ctx = SkillSourceContext(
        roots=(workspace,) if workspace is not None else (),
        home=Path.home(),
        skills_filter="all",
        bundle_dir=None,
        claude_config_dir=resolved_config_dir,
        is_native=True,
    )
    return any(
        key == "compact-methods" or key.startswith("compact-methods@")
        for key in _enabled_plugin_keys(ctx)
    )


async def execute_compact(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    session_id: str | None,
    harness: str | None,
    *,
    timing: CompactTiming | None = None,
    poll_s: float = self_control.BOUNDARY_POLL_S,
    workspace: Path | None = None,
    claude_config_dir: Path | None = None,
) -> str:
    """Schedule compaction of the calling session for after its turn; return the JSON answer.

    :param args: Tool arguments: optional ``mode``, ``instructions``, and ``resume``.
    :param client: Authenticated server client.
    :param session_id: The calling session.
    :param harness: Canonical harness the session runs, e.g. ``"claude-native"``.
    :param timing: Resume waits; defaults suit real compactions.
    :param poll_s: Spacing of the idle polls, for tests.
    :param workspace: Session workspace root, used to inspect project Claude settings.
    :param claude_config_dir: Override for Claude Code's user config directory, for tests.
    :returns: A JSON string, ``scheduled: true`` or an error.
    """
    mode, mode_error = _mode_arg(args)
    instructions, instructions_error = _text_arg(
        args, "instructions", COMPACT_INSTRUCTIONS_MAX_CHARS
    )
    resume, resume_error = _text_arg(args, "resume", COMPACT_RESUME_MAX_CHARS, blank_is_error=True)
    error = mode_error or instructions_error or resume_error
    if error is None and mode == "shake" and instructions is not None:
        error = (
            "instructions cannot be used with mode='shake'; "
            "omit instructions for shake or use mode='summarize'"
        )
    if error is not None:
        return json.dumps({"error": f"sys_compact: {error}"})
    if client is None or session_id is None:
        return json.dumps({"error": "sys_compact requires an authenticated runner and a session"})
    canonical = canonicalize_harness(harness) if harness else None
    if canonical is None or canonical not in COMPACT_HARNESSES:
        harness_label = canonical or "unknown"
        if mode == "shake":
            error_message = (
                f"sys_compact with mode='shake' is not available: the {harness_label} harness "
                "has no compaction command (including mode='summarize'). Nothing was scheduled."
            )
        else:
            error_message = (
                f"sys_compact is not available: the {harness_label} harness "
                "has no compaction command. Nothing was scheduled."
            )
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": canonical,
                "mode": mode,
                "error": error_message,
            }
        )
    harness_name: str = canonical
    if mode == "shake" and harness_name not in COMPACT_SHAKE_HARNESSES:
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": harness_name,
                "mode": mode,
                "error": (
                    f"sys_compact with mode='shake' is not supported on the {harness_name} "
                    "harness; use mode='summarize' instead. Nothing was scheduled."
                ),
            }
        )
    if mode == "shake" and not _has_claude_compact_methods_plugin(
        config_dir=claude_config_dir, workspace=workspace
    ):
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": harness_name,
                "mode": mode,
                "error": (
                    "sys_compact with mode='shake' requires the 'compact-methods' plugin to be "
                    "enabled in Claude Code settings; enable it or use mode='summarize' instead. "
                    "Nothing was scheduled."
                ),
            }
        )
    if mode == "shake":
        applied = False
        compact_instructions: str | None = "shake"
    else:
        applied = instructions is not None and harness_name in COMPACT_INSTRUCTION_HARNESSES
        compact_instructions = (
            one_line(instructions) if applied and instructions is not None else None
        )
    result = self_control.schedule_after_turn(
        session_id,
        "compact",
        lambda: _compact_then_resume(
            client,
            session_id,
            harness_name,
            compact_instructions,
            resume,
            timing or CompactTiming(),
        ),
        server_client=client,
        poll_s=poll_s,
    )
    return json.dumps(
        {
            "scheduled": True,
            "harness": harness_name,
            "mode": mode,
            "runs": "after_turn",
            "instructions_applied": applied,
            "resume_scheduled": resume is not None,
            "replaced_pending": result.replaced,
        }
    )
