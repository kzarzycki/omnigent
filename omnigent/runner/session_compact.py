"""Runner handler for sys_compact: compact the calling session after its turn, then resume it."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass
from typing import Any

import httpx

from omnigent.harness_aliases import canonicalize_harness
from omnigent.runner import self_control
from omnigent.tools.builtins.compact import (
    COMPACT_INSTRUCTIONS_MAX_CHARS,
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


async def _post_event(client: httpx.AsyncClient, session_id: str, event: dict[str, Any]) -> bool:
    try:
        response = await client.post(f"/v1/sessions/{session_id}/events", json=event, timeout=60.0)
    except httpx.HTTPError as exc:
        _logger.warning("sys_compact %s for %s not delivered: %s", event["type"], session_id, exc)
        return False
    if response.is_error:
        _logger.warning(
            "sys_compact %s for %s refused: %s %s",
            event["type"],
            session_id,
            response.status_code,
            response.text[:300],
        )
        return False
    return True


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
) -> None:
    """Wait until compaction looks finished: a new item, else a quiet time, else the cap."""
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
        return
    deadline = loop.time() + timing.cap_s
    while loop.time() < deadline:
        await asyncio.sleep(timing.poll_s)
        newest = await _newest_compaction_id(client, session_id)
        # A failed lookup answers None: only a real, different id is the new compaction.
        if newest is not None and newest != previous_item_id:
            return
    _logger.warning("sys_compact for %s: no new compaction item within the cap", session_id)


async def _compact_then_resume(
    client: httpx.AsyncClient,
    session_id: str,
    harness: str,
    instructions: str | None,
    resume: str | None,
    timing: CompactTiming,
) -> None:
    previous_item_id = (
        await _newest_compaction_id(client, session_id)
        if resume and harness in COMPACTION_ITEM_HARNESSES
        else None
    )
    data: dict[str, Any] = {}
    if instructions is not None:
        data["instructions"] = instructions
    compacted = await _post_event(client, session_id, {"type": "compact", "data": data})
    if resume is None:
        return
    if compacted:
        await _wait_for_compaction(client, session_id, harness, previous_item_id, timing)
    # The work should go on even when compaction failed: the session is no worse off.
    await _post_event(
        client,
        session_id,
        {
            "type": "message",
            "data": {
                "role": "user",
                "content": [{"type": "input_text", "text": RESUME_PREFIX + resume}],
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


async def execute_compact(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
    session_id: str | None,
    harness: str | None,
    *,
    timing: CompactTiming | None = None,
    poll_s: float = self_control.BOUNDARY_POLL_S,
) -> str:
    """Schedule compaction of the calling session for after its turn; return the JSON answer.

    :param args: Tool arguments: optional ``instructions`` and ``resume``.
    :param client: Authenticated server client.
    :param session_id: The calling session.
    :param harness: Canonical harness the session runs, e.g. ``"claude-native"``.
    :param timing: Resume waits; defaults suit real compactions.
    :param poll_s: Spacing of the idle polls, for tests.
    :returns: A JSON string, ``scheduled: true`` or an error.
    """
    instructions, instructions_error = _text_arg(
        args, "instructions", COMPACT_INSTRUCTIONS_MAX_CHARS
    )
    resume, resume_error = _text_arg(args, "resume", COMPACT_RESUME_MAX_CHARS, blank_is_error=True)
    error = instructions_error or resume_error
    if error is not None:
        return json.dumps({"error": f"sys_compact: {error}"})
    if client is None or session_id is None:
        return json.dumps({"error": "sys_compact requires an authenticated runner and a session"})
    canonical = canonicalize_harness(harness) if harness else None
    if canonical is None or canonical not in COMPACT_HARNESSES:
        return json.dumps(
            {
                "scheduled": False,
                "supported": False,
                "harness": canonical,
                "error": f"sys_compact is not available: the {canonical or 'unknown'} harness "
                "has no compaction command. Nothing was scheduled.",
            }
        )
    harness_name: str = canonical
    applied = instructions is not None and harness_name in COMPACT_INSTRUCTION_HARNESSES
    if instructions is not None:
        instructions = one_line(instructions)
    if not applied:
        instructions = None
    result = self_control.schedule_after_turn(
        session_id,
        "compact",
        lambda: _compact_then_resume(
            client, session_id, harness_name, instructions, resume, timing or CompactTiming()
        ),
        server_client=client,
        poll_s=poll_s,
    )
    return json.dumps(
        {
            "scheduled": True,
            "harness": harness_name,
            "runs": "after_turn",
            "instructions_applied": applied,
            "resume_scheduled": resume is not None,
            "replaced_pending": result.replaced,
        }
    )
