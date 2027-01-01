"""What `factory.py`'s Sessions & Hosts tab shows besides sessions and hosts: the scheduled tasks that fail."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any


def failing_tasks(og: Any, link: str, clean: Callable[..., str]) -> list[dict]:
    """The active scheduled tasks whose last run failed, latest failure first. A paused task runs no more, so its old
    failure asks for nothing. Only the name leaves here: a task's prompt can hold private text."""
    tasks = og.call("GET", "/v1/scheduled-tasks")["scheduled_tasks"]
    failing = [
        t for t in tasks if t.get("state") == "active" and t.get("last_run_status") == "failed"
    ]
    return [
        {
            "name": clean(t.get("name") or "(unnamed)", 100),
            "at": t.get("last_run_at"),
            "link": link + run if (run := t.get("last_run_conversation_id")) else "",
        }
        for t in sorted(failing, key=lambda t: t.get("last_run_at") or 0, reverse=True)
    ]
