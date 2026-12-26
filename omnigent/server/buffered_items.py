"""Helpers for recording and clearing buffered message item IDs on sessions."""

from __future__ import annotations

import time
from collections.abc import Collection, Mapping
from typing import TYPE_CHECKING

from omnigent.stores.conversation_store import BUFFERED_ITEM_LABEL_PREFIX

if TYPE_CHECKING:
    from omnigent.stores.conversation_store import ConversationStore


def buffered_item_ids_from_labels(labels: Mapping[str, str] | None) -> list[str]:
    """Return buffered item IDs recorded in *labels*, ordered oldest first."""
    if not labels:
        return []
    entries: list[tuple[int, str]] = []
    prefix_len = len(BUFFERED_ITEM_LABEL_PREFIX)
    for key, raw_value in labels.items():
        if not key.startswith(BUFFERED_ITEM_LABEL_PREFIX):
            continue
        item_id = key[prefix_len:]
        if not item_id:
            continue
        try:
            order = int(raw_value)
        except (TypeError, ValueError):
            order = 0
        entries.append((order, item_id))
    entries.sort(key=lambda pair: (pair[0], pair[1]))
    return [item_id for _, item_id in entries]


def record_buffered_item_id(
    conversation_store: ConversationStore,
    session_id: str,
    item_id: str,
) -> None:
    """Persist *item_id* as buffered on *session_id* using a per-item label."""
    if not item_id:
        return
    conversation_store.set_labels(
        session_id,
        {f"{BUFFERED_ITEM_LABEL_PREFIX}{item_id}": str(time.time_ns())},
    )


def clear_buffered_item_ids(
    conversation_store: ConversationStore,
    session_id: str,
    item_ids: Collection[str],
) -> int:
    """Remove buffered labels for each ID in *item_ids*; return count processed."""
    cleared = 0
    for item_id in dict.fromkeys(item_ids):
        if not item_id:
            continue
        conversation_store.delete_label(session_id, f"{BUFFERED_ITEM_LABEL_PREFIX}{item_id}")
        cleared += 1
    return cleared


def is_buffered_forward_response(response: object) -> bool:
    """Return whether a runner ``/events`` response accepted the message as buffered."""
    if getattr(response, "status_code", None) != 202:
        return False
    json_fn = getattr(response, "json", None)
    if not callable(json_fn):
        return False
    try:
        payload = json_fn()
    except (TypeError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == "buffered"
