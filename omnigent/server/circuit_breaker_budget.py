"""A per-session-tree burn-rate budget: a human-approved raise of one spawn tree's limits.

The server's session limits (``$5`` per window by default) apply to every spawn tree alike. When
the owner knowingly starts an expensive task they can give that one tree a *budget*: a higher USD
limit, or an exemption from the session-scope limits, for a bounded time. Descendant sessions
inherit it because the breaker measures a whole tree under its root session.

A budget is data on the root session (a server-internal label, so it survives a restart) and is
only ever written by the owner's own routes, which refuse an agent's runner credentials; a client
cannot set the label directly. The user-scope limits and the retry-loop heuristic are never
relaxed by a budget.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from omnigent.server.burn_rate_config import ScopeThresholds

logger = logging.getLogger(__name__)

# Server-internal root-session label holding the budget as JSON.
BUDGET_LABEL_KEY = "omnigent.burn_rate_budget"
# How long a budget may last; there is no open-ended exemption.
BUDGET_TTLS: Mapping[str, float] = {
    "30m": 30 * 60.0,
    "2h": 2 * 3600.0,
    "8h": 8 * 3600.0,
    "24h": 24 * 3600.0,
}
MAX_BUDGET_TTL_SECONDS = BUDGET_TTLS["24h"]
# A USD limit may be at most this many times the server's session limit.
MAX_BUDGET_MULTIPLIER = 20.0


class BudgetError(ValueError):
    """A requested budget is invalid or beyond what the server allows."""


@dataclass(frozen=True)
class TreeBudget:
    """One spawn tree's approved budget.

    :param root_conversation_id: The tree's root session.
    :param limit_usd: The session-scope USD limit the tree runs under, or ``None`` for an
        exemption from every session-scope limit.
    :param granted_by: Who approved it (the owner's user id; ``"local"`` on a personal server).
    :param granted_at: Epoch second it was granted.
    :param expires_at: Epoch second it ends; a budget never outlives ``MAX_BUDGET_TTL_SECONDS``.
    """

    root_conversation_id: str
    limit_usd: float | None
    granted_by: str
    granted_at: float
    expires_at: float

    @property
    def exempt(self) -> bool:
        """Whether the tree is exempt from the session-scope limits."""
        return self.limit_usd is None

    def active(self, now: float) -> bool:
        """Whether the budget has not ended."""
        return self.expires_at > now

    def describe(self) -> str:
        """A short human description, e.g. ``"$15.00 per window until granted"``."""
        return "exempt from session limits" if self.exempt else f"${self.limit_usd:.2f} limit"

    def to_label(self) -> str:
        """Serialize for the root session's label (at most 256 characters)."""
        data: dict[str, Any] = {
            "by": self.granted_by[:80],
            "at": round(self.granted_at, 1),
            "until": round(self.expires_at, 1),
        }
        if self.limit_usd is not None:
            data["usd"] = round(self.limit_usd, 4)
        return json.dumps(data, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_label(cls, root_conversation_id: str, value: str | None) -> TreeBudget | None:
        """Parse a stored label; malformed or empty values mean no budget."""
        if not value:
            return None
        try:
            data = json.loads(value)
            usd = data.get("usd")
            limit = None if usd is None else float(usd)
            if limit is not None and not (math.isfinite(limit) and limit > 0):
                raise ValueError("limit")
            granted_at, expires_at = float(data["at"]), float(data["until"])
            if not (math.isfinite(granted_at) and math.isfinite(expires_at)):
                raise ValueError("time")
            return cls(
                root_conversation_id=root_conversation_id,
                limit_usd=limit,
                granted_by=str(data["by"]),
                granted_at=granted_at,
                expires_at=expires_at,
            )
        except (ValueError, TypeError, KeyError, AttributeError):
            logger.warning("Ignoring an unreadable %s label", BUDGET_LABEL_KEY)
            return None


def build_budget(
    root: str,
    *,
    base_usd: float | None,
    limit_usd: float | None,
    multiplier: float | None,
    exempt: bool,
    ttl_seconds: float,
    granted_by: str,
    now: float,
) -> TreeBudget:
    """
    Validate a requested budget and make it.

    Exactly one of ``limit_usd``, ``multiplier`` and ``exempt`` is given. The result must
    raise the limit (never lower it), stay within ``MAX_BUDGET_MULTIPLIER`` times the base
    limit, and end within ``MAX_BUDGET_TTL_SECONDS``.

    :param base_usd: The session-scope USD limit that applies to the tree now; ``None`` when
        that signal is off, which leaves nothing to raise.
    :raises BudgetError: When the request is invalid or beyond the caps.
    """
    if sum([limit_usd is not None, multiplier is not None, bool(exempt)]) != 1:
        raise BudgetError("give exactly one of limit_usd, multiplier or exempt")
    if not (0 < ttl_seconds <= MAX_BUDGET_TTL_SECONDS):
        raise BudgetError("a budget lasts between 1 second and 24 hours")
    limit: float | None = None
    if not exempt:
        if base_usd is None:
            raise BudgetError(
                "the USD limit is off for this session, so there is nothing to raise"
            )
        limit = limit_usd if limit_usd is not None else base_usd * float(multiplier or 0)
        if not math.isfinite(limit) or limit <= base_usd:
            raise BudgetError(f"a budget must raise the limit above ${base_usd:g}")
        if limit > base_usd * MAX_BUDGET_MULTIPLIER:
            raise BudgetError(
                f"a budget may be at most {MAX_BUDGET_MULTIPLIER:g} times the ${base_usd:g} "
                "limit; use exempt for an unbounded task"
            )
    return TreeBudget(
        root_conversation_id=root,
        limit_usd=limit,
        granted_by=granted_by,
        granted_at=now,
        expires_at=now + ttl_seconds,
    )


def apply_budget(
    thresholds: ScopeThresholds, budget: TreeBudget | None, now: float
) -> ScopeThresholds:
    """
    The session-scope thresholds with an active budget applied.

    An exemption switches the three session signals off. A USD limit replaces the USD level
    and scales the token levels by the same factor, so a $15 tree is not fenced at the token
    level of a $5 one.
    """
    if budget is None or not budget.active(now):
        return thresholds
    if budget.limit_usd is None:
        return replace(thresholds, usd=None, weighted_tokens=None, raw_tokens=None)
    base = thresholds.usd
    # A budget only raises: a base limit already above it (raised by the admin since) stays.
    usd = max(base, budget.limit_usd) if base else budget.limit_usd
    factor = max(usd / base, 1.0) if base else 1.0

    def scale(value: float | None) -> float | None:
        return None if value is None else value * factor

    return replace(
        thresholds,
        usd=usd,
        weighted_tokens=scale(thresholds.weighted_tokens),
        raw_tokens=scale(thresholds.raw_tokens),
    )
