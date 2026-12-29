"""What a quiet session-updates stream sends, and how often it proves it is alive."""

from __future__ import annotations

from typing import Any

import pytest

from omnigent.server.quiet_session_updates import notification_key, quiet_heartbeat_s

_IDLE = {
    "status": "idle",
    "pending_elicitations_count": 0,
    "background_work_running": False,
    "runner_online": True,
    "archived": False,
    "updated_at": 100,
    "labels": {},
    "title": "a",
}


@pytest.mark.parametrize(
    ("change", "sent"),
    [
        ({"status": "running"}, True),
        ({"status": "failed"}, True),
        ({"pending_elicitations_count": 1}, True),
        ({"background_work_running": True}, True),
        ({"runner_online": False}, True),
        ({"archived": True}, True),
        ({"labels": {"omnigent.muted": "1"}}, True),
        ({"updated_at": 101}, True),
        ({"title": "b"}, False),
        ({"labels": {"omnigent.last_context_tokens": "5"}}, False),
        ({"labels": None}, False),
    ],
)
def test_only_notification_fields_make_a_quiet_stream_send(
    change: dict[str, Any], sent: bool
) -> None:
    assert (notification_key(_IDLE | change) != notification_key(_IDLE)) is sent


def test_a_running_session_does_not_send_each_step() -> None:
    running = _IDLE | {"status": "running"}
    assert notification_key(running) == notification_key(running | {"updated_at": 101})


@pytest.mark.parametrize(
    ("requested", "expected"),
    [
        (None, 240.0),
        (30, 30.0),
        (60.5, 60.5),
        (1, 30.0),
        (-5, 30.0),
        (9999, 240.0),
        (float("nan"), 240.0),
        (True, 240.0),
        ("30", 240.0),
    ],
)
def test_requested_heartbeat_stays_in_range(requested: object, expected: float) -> None:
    assert quiet_heartbeat_s(requested, normal_s=30.0, quiet_s=240.0) == expected
