"""Rich content an agent can attach to an Inbox item, as typed blocks.

An item's ``media`` is a list of blocks shaped like OpenAI content parts:
``{"type": "chart", "chart": {...}}``. The server accepts only block types it
can validate, and the web app skips types it cannot draw, so a new type (an
SVG, a reference to a stored file) adds a block model here and a renderer in
the web app, with no schema change.
"""

from __future__ import annotations

import json
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from omnigent.server.inbox_chart import InboxChartV1

MAX_MEDIA_BLOCKS = 3
# Serialized size limit for all blocks, below the column's 16,383 stored-byte cap.
MAX_MEDIA_JSON_BYTES = 16_000


class ChartBlock(BaseModel):
    """A chart drawn on the card; see :class:`InboxChartV1`."""

    model_config = ConfigDict(extra="forbid")

    type: Literal["chart"]
    chart: InboxChartV1

    def stored(self) -> dict[str, Any]:
        """The block as stored and returned, using the wire field names."""
        return {"type": self.type, "chart": self.chart.stored()}


class BreakerToolCall(BaseModel):
    """One of the last tool calls on a circuit-breaker card."""

    model_config = ConfigDict(extra="forbid")

    tool: str
    args: str = ""
    status: Literal["ok", "error", "pending"] = "pending"


class BreakerContributor(BaseModel):
    """A session of a tripped spawn tree and what it burned in the window."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None = None
    usd: float = 0.0
    weighted_tokens: float = 0.0


class CircuitBreakerCard(BaseModel):
    """What a burn-rate alert shows; see :mod:`omnigent.server.circuit_breaker_inbox`.

    :param trip_id: The root session the breaker acted on; what the resume and stop routes take.
    :param stage: ``"warning"``, ``"interrupted"`` (and fenced) or ``"stopped"`` (escalated).
    :param summary: The observed level against the limit, e.g. ``"$6.20 in 10m > $5.00"``.
    """

    model_config = ConfigDict(extra="forbid")

    trip_id: str
    stage: Literal["warning", "interrupted", "stopped"]
    scope: Literal["session", "user"]
    signal: str
    mode: Literal["audit", "enforce"]
    summary: str
    value: float
    threshold: float
    window_seconds: float
    session_title: str | None = None
    harness: str | None = None
    model: str | None = None
    host: str | None = None
    contributors: list[BreakerContributor] = []
    tool_calls: list[BreakerToolCall] = []


class CircuitBreakerBlock(BaseModel):
    """A burn-rate alert, drawn with the Resume / Snooze and Hard Stop controls.

    Only the server writes this block: an agent's own post accepts :data:`InboxMediaBlock`.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["circuit_breaker"]
    circuit_breaker: CircuitBreakerCard

    def stored(self) -> dict[str, Any]:
        """The block as stored and returned, using the wire field names."""
        return {"type": self.type, "circuit_breaker": self.circuit_breaker.model_dump()}


class ModelUpgradeSession(BaseModel):
    """An open session on an older version of the offered model."""

    model_config = ConfigDict(extra="forbid")

    session_id: str
    title: str | None = None
    model: str | None = None


class ModelUpgradeCard(BaseModel):
    """What a model-upgrade offer shows; see :mod:`omnigent.server.model_upgrade`.

    :param family: The family alias, e.g. ``"opus"``.
    :param version: The offered version's numbers, e.g. ``[5, 1]``.
    :param label: The offered version for people, e.g. ``"Opus 5.1"``.
    :param default_model: The outdated new-session default, or ``None`` when it is not affected.
    :param sessions: The first affected sessions.
    :param session_count: How many sessions are affected in all.
    """

    model_config = ConfigDict(extra="forbid")

    family: str
    version: list[int]
    label: str
    default_model: str | None = None
    sessions: list[ModelUpgradeSession] = []
    session_count: int = 0


class ModelUpgradeBlock(BaseModel):
    """A newer-model offer, drawn with the Upgrade and Keep current version controls.

    Only the server writes this block: an agent's own post accepts :data:`InboxMediaBlock`.
    """

    model_config = ConfigDict(extra="forbid")

    type: Literal["model_upgrade"]
    model_upgrade: ModelUpgradeCard

    def stored(self) -> dict[str, Any]:
        """The block as stored and returned, using the wire field names."""
        return {"type": self.type, "model_upgrade": self.model_upgrade.model_dump()}


# The block types the server accepts. Add a type as a union member with a
# ``type`` literal and annotate the union with ``Field(discriminator="type")``.
InboxMediaBlock = ChartBlock


def stored_media(blocks: list[InboxMediaBlock]) -> list[dict[str, Any]]:
    """Return *blocks* as stored.

    :raises ValueError: If they serialize to more than
        :data:`MAX_MEDIA_JSON_BYTES` bytes of JSON.
    """
    stored = [block.stored() for block in blocks]
    if len(json.dumps(stored).encode("utf-8")) > MAX_MEDIA_JSON_BYTES:
        raise ValueError(f"media is larger than {MAX_MEDIA_JSON_BYTES} bytes of JSON")
    return stored
