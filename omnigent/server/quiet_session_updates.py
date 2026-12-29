"""The quiet mode of ``WS /v1/sessions/updates``, for a phone app in the background.

A quiet stream sends only what can raise a notification or change the badge, and
rarely proves it is alive, so the phone's radio can sleep in between.
"""

from __future__ import annotations

import math
from collections.abc import Hashable, Mapping
from typing import Any

from omnigent.stores.conversation_store import MUTED_LABEL_KEY


def notification_key(item: Mapping[str, Any]) -> Hashable:
    """
    Return the part of a session row that decides notifications and the badge.

    ``updated_at`` moves with every step of a running turn, and a running session is
    never unread, so it counts only once the session stopped.

    :param item: A serialized session list row.
    :returns: A value that differs exactly when a quiet stream must send the row.
    """
    status = item.get("status")
    labels = item.get("labels") or {}
    return (
        status,
        item.get("pending_elicitations_count"),
        item.get("background_work_running"),
        item.get("runner_online"),
        item.get("archived"),
        labels.get(MUTED_LABEL_KEY),
        None if status == "running" else item.get("updated_at"),
    )


def quiet_heartbeat_s(requested: object, *, normal_s: float, quiet_s: float) -> float:
    """
    Return the heartbeat interval for a quiet stream.

    :param requested: The client's ``heartbeat_s``, which it sends when something on
        the way closes connections that stay silent for longer.
    :param normal_s: The full stream's interval, the shortest allowed.
    :param quiet_s: The quiet interval, the default and the longest allowed.
    :returns: The interval in seconds.
    """
    if isinstance(requested, bool) or not isinstance(requested, (int, float)):
        return quiet_s
    if not math.isfinite(requested):
        return quiet_s
    return min(max(float(requested), normal_s), quiet_s)
