"""
One OTel span per native-harness usage update, with the "why" fields.

The counters in :mod:`omnigent.runtime.usage_metrics` are low-cardinality by
design (no session id). This module adds the per-update view an APM query can
group by session: which update grew, by how much, and why (tool output pulled
in, context size, a compaction).

The span is built from the server's usage **growth** (new minus old cumulative
total), so it is deduped by construction: a repeated cumulative post has zero
growth and emits nothing, and summing span tokens equals the counters.
"""

from __future__ import annotations

import json
from collections import OrderedDict
from collections.abc import Mapping
from typing import Any

from omnigent.runtime import telemetry

SPAN_NAME = "omnigent.usage.update"

# A context that shrinks to under this share of the previous update's is a compaction.
_COMPACTION_RATIO = 0.5
# Sessions whose pending tool-output bytes are kept; the oldest is dropped past it.
_MAX_TRACKED_SESSIONS = 2048
# Harnesses whose forwarder already records token attributes on its own span. Empty: the
# own-span name (`claude_native.usage`) is dropped by collectors that keep only `^omnigent\.`,
# so every harness writes its tokens onto `omnigent.usage.update` too.
_TOKENS_ON_OWN_SPAN: frozenset[str] = frozenset()
# Optional cache-creation split by TTL, set only when the harness reports it.
_CACHE_CREATION_TTL_ATTRIBUTES = {
    "cache_creation_1h_tokens": "omnigent.usage.cache_creation_1h_tokens",
    "cache_creation_5m_tokens": "omnigent.usage.cache_creation_5m_tokens",
}

# Wall-clock split of the time since the previous usage update, as ``omnigent.turn.<key>``.
_TURN_SPLIT_KEYS = ("llm_ms", "external_wait_ms", "idle_ms")

_tool_output_bytes: OrderedDict[str, int] = OrderedDict()


def note_tool_output(session_id: str, item: Any) -> int:
    """
    Count one tool result's output bytes toward the session's next usage span.

    :param session_id: Session id, e.g. ``"conv_abc"``.
    :param item: The ``function_call_output`` item, as a model or a mapping.
    :returns: The result's UTF-8 byte length; ``0`` without output or with telemetry off.
    """
    if not telemetry.telemetry_enabled():
        return 0
    fields = item if isinstance(item, Mapping) else getattr(item, "__dict__", {})
    output = fields.get("output")
    if output is None:
        return 0
    if not isinstance(output, str):
        try:
            output = json.dumps(output, default=str, ensure_ascii=False)
        except (TypeError, ValueError):
            return 0
    size = len(output.encode("utf-8", errors="replace"))
    _tool_output_bytes[session_id] = _tool_output_bytes.pop(session_id, 0) + size
    while len(_tool_output_bytes) > _MAX_TRACKED_SESSIONS:
        _tool_output_bytes.popitem(last=False)
    return size


def _int(value: Any) -> int | None:
    """Return ``value`` as an int when it is a non-negative number, else ``None``."""
    if isinstance(value, str) and value.isdigit():  # a label value
        return int(value)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value < 0:
        return None
    return int(value)


def record_usage_update(
    growth: Mapping[str, Any],
    *,
    session_id: str,
    model: str | None,
    context_tokens: Any = None,
    previous_context_tokens: Any = None,
    harness: str | None = None,
    role: str | None = None,
    repo: str | None = None,
    pr: str | None = None,
    activity: str | None = None,
    subactivity: str | None = None,
    active_pr: str | None = None,
    turn_split: Mapping[str, Any] | None = None,
) -> None:
    """
    Emit one ``omnigent.usage.update`` span for a usage write that grew.

    Best-effort: a no-op when telemetry is off or nothing grew, and it never
    raises into the usage write.

    :param growth: Increase per ``session_usage`` key, e.g.
        ``{"input_tokens": 120, "output_tokens": 40, "total_cost_usd": 0.01}``.
    :param session_id: Session id, e.g. ``"conv_abc"``.
    :param model: Model the growth is attributed to.
    :param context_tokens: Context size reported with this update, if any.
    :param previous_context_tokens: Context size at the previous update, if known.
    :param harness: Harness name, e.g. ``"codex-native"``.
    :param role: The session's ``omni.role``.
    :param repo: The session's repo as ``owner/name``.
    :param pr: The session's ``omni.pr``.
    :param active_pr: The one PR the session is working on, e.g. ``"o/r#42"``; set as
        ``omnigent.active_pr`` when known, so a lead with many PRs is not cut at the label length.
    :param turn_split: Wall-clock since the previous usage update, in ms, as
        ``{"llm_ms": int, "external_wait_ms": int, "idle_ms": int}``; each value that is a
        non-negative number is set as ``omnigent.turn.<key>``.
    """
    try:
        if not telemetry.telemetry_enabled():
            return
        if not any(
            isinstance(v, (int, float)) and v > 0
            for k, v in growth.items()
            if k != "by_model" and k != "total_tokens"
        ):
            return
        tool_bytes = _tool_output_bytes.pop(session_id, 0)
        attributes: dict[str, Any] = {
            "omnigent.harness": harness or "unknown",
            "omnigent.role": role or "other",
            "omnigent.repo": repo or "",
            "omnigent.pr": pr or "",
            "omnigent.usage.tool_output_bytes": tool_bytes,
        }
        if active_pr:
            attributes["omnigent.active_pr"] = active_pr
        for key in _TURN_SPLIT_KEYS:
            ms = _int((turn_split or {}).get(key))
            if ms is not None:
                attributes[f"omnigent.turn.{key}"] = ms
        if model:
            attributes["gen_ai.request.model"] = model
        if activity:
            attributes["omnigent.activity"] = activity
        if subactivity:
            attributes["omnigent.subactivity"] = subactivity
        ctx = _int(context_tokens)
        prev = _int(previous_context_tokens)
        if ctx is not None:
            attributes["omnigent.usage.context_tokens"] = ctx
            compaction = prev is not None and prev > 0 and ctx < prev * _COMPACTION_RATIO
            attributes["omnigent.usage.compaction"] = compaction
            attributes["omnigent.usage.compaction_tokens_saved"] = (
                prev - ctx if compaction and prev is not None else 0
            )
        cost = growth.get("total_cost_usd")
        if isinstance(cost, (int, float)) and cost > 0:
            attributes["omnigent.usage.cost_usd"] = float(cost)
        with (
            telemetry.session_scope(session_id),
            telemetry.span(SPAN_NAME, attributes=attributes) as span,
        ):
            if harness in _TOKENS_ON_OWN_SPAN:
                return
            usage = {
                "input_tokens": max(0, int(growth.get("input_tokens") or 0)),
                "output_tokens": max(0, int(growth.get("output_tokens") or 0)),
                "cache_read_input_tokens": max(0, int(growth.get("cache_read_input_tokens") or 0)),
                "cache_creation_input_tokens": max(
                    0, int(growth.get("cache_creation_input_tokens") or 0)
                ),
            }
            telemetry.record_llm_usage(span, usage)
            reasoning = growth.get("reasoning_output_tokens")
            if isinstance(reasoning, (int, float)) and reasoning > 0:
                span.set_attribute("omnigent.usage.reasoning_tokens", int(reasoning))
            for key, attribute in _CACHE_CREATION_TTL_ATTRIBUTES.items():
                split = _int(growth.get(key))
                if split is not None and split > 0:
                    span.set_attribute(attribute, split)
    except Exception:  # telemetry must never fail a usage write
        import logging

        logging.getLogger(__name__).warning("usage span failed", exc_info=True)
