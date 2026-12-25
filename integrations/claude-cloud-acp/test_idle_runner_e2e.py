"""An idle cloud session holds no runner, and whatever wakes it reaches the same cloud session.

A real server, host, runner and bridge, against ``memory.py``'s fake sessions API and a
fake GitHub. The bridge and runner idle windows are a few seconds.
"""

from __future__ import annotations

import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from local_stack import PR_URL, Stack, running_stack

from omnigent.server import session_revival
from omnigent.tools.builtins.scheduled_tasks import reminder_prompt, reminder_rrule

# The gate caps a test at 90 s; these wait out real idle windows and a real reminder.
pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    with running_stack(tmp_path) as stack:
        yield stack


def test_an_idle_cloud_session_holds_no_runner_and_wakes_into_the_same_one(
    stack: Stack,
) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events
    assert stack.runners(session)
    stack.wait_idle_exit(session)

    # The server records why it left, so it is never counted as a crash.
    def recorded() -> bool:
        snapshot = stack.client.get(f"/v1/sessions/{session}").json()
        return snapshot["labels"].get(session_revival.IDLE_EXIT_LABEL_KEY) == snapshot["runner_id"]

    stack.wait("the idle exit was not recorded", recorded)

    # A typed message.
    stack.send(session, "second message")
    stack.wait("no reply after an idle exit", lambda: stack.replies(session) == 2)
    assert stack.cloud.heard(cloud_id, "second message")
    assert list(stack.cloud.events) == [cloud_id]

    # A session subscription.
    watched = stack.create()
    stack.send(watched, "hello")
    stack.wait("no reply from the watched session", lambda: stack.replies(watched) == 1)
    stack.client.post(
        f"/v1/sessions/{session}/subscriptions", json={"session_id": watched}
    ).raise_for_status()
    stack.wait_idle_exit(session)
    stack.send(watched, "finish a turn")
    stack.wait("subscription never woke", lambda: stack.cloud.heard(cloud_id, watched))
    stack.wait("no reply to the subscription", lambda: stack.replies(session) == 3)

    # A PR watch, on a PR the session links.
    stack.wait_idle_exit(session)
    stack.link_pr(session)
    stack.client.post(
        f"/v1/sessions/{session}/pr-watches",
        json={"pr_url": PR_URL, "events": ["merged"]},
    ).raise_for_status()
    assert not stack.runners(session)
    stack.github.merged.set()  # type: ignore[attr-defined]
    stack.wait("PR watch never woke", lambda: stack.cloud.heard(cloud_id, PR_URL))
    stack.wait("no reply to the PR watch", lambda: stack.replies(session) == 4)

    # A reminder, as sys_reminder_set saves it.
    stack.wait_idle_exit(session)
    snapshot = stack.client.get(f"/v1/sessions/{session}").json()
    when = (datetime.now(UTC) + timedelta(seconds=75)).replace(second=0, microsecond=0)
    stack.client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "Reminder: look again",
            "prompt": reminder_prompt("look again", when),
            "rrule": reminder_rrule(when),
            "timezone": "UTC",
            "agent_id": snapshot["agent_id"],
            "session_mode": "continue",
            "session_id": session,
            "kind": "reminder",
            "first_run_at": int(when.timestamp()),
        },
    ).raise_for_status()
    time.sleep(1)
    assert not stack.runners(session)
    stack.wait("reminder never woke", lambda: stack.cloud.heard(cloud_id, "look again"), 150)
    stack.wait("no reply to the reminder", lambda: stack.replies(session) == 5)

    # Still one cloud session each, and archive ends this one once.
    assert len(stack.cloud.events) == 2
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == []
    response = stack.client.patch(f"/v1/sessions/{session}", json={"archived": True})
    assert response.status_code == 200, response.text
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == [cloud_id]

    # Delete starts a runner too, and it does not stay.
    stack.wait_idle_exit(watched)
    [watched_cloud] = [c for c in stack.cloud.events if c != cloud_id]
    response = stack.client.delete(f"/v1/sessions/{watched}")
    assert response.status_code == 200, response.text
    assert stack.cloud.archived == [cloud_id, watched_cloud]
    stack.wait("the delete-woken runner stayed", lambda: not stack.runners(watched))


def test_a_card_answer_a_session_message_and_a_scheduled_task_wake_an_exited_runner(
    stack: Stack,
) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events

    # An answer to a question card.
    card = stack.client.post(
        f"/v1/sessions/{session}/questions",
        json={"questions": [{"question": "Ship it?", "options": [{"label": "Yes"}]}]},
    )
    card.raise_for_status()
    question_id = card.json()["question_id"]
    stack.wait_idle_exit(session)
    stack.client.post(
        f"/v1/sessions/{session}/elicitations/{question_id}/resolve",
        json={"action": "accept", "content": {"Ship it?": "Yes"}},
    ).raise_for_status()
    stack.wait("the answer never woke", lambda: stack.cloud.heard(cloud_id, question_id))
    stack.wait("no reply to the answer", lambda: stack.replies(session) == 2)

    # sys_session_message from another session's cloud agent.
    sender = stack.create()
    stack.send(sender, "hello")
    stack.wait("no reply from the sender", lambda: stack.replies(sender) == 1)
    [sender_cloud] = [c for c in stack.cloud.events if c != cloud_id]
    stack.wait_idle_exit(session)
    # A prompt sent while the sender's worker is still leaving can lose its tool call.
    stack.wait_idle_exit(sender)
    stack.send(sender, f"MESSAGE {session}")
    stack.wait(
        "the session message never woke",
        lambda: stack.cloud.heard(cloud_id, f"from {sender_cloud}"),
    )
    stack.wait("no reply to the session message", lambda: stack.replies(session) == 3)

    # A scheduled task that continues the session.
    stack.wait_idle_exit(session)
    stack.run_task(session, "scheduled look")
    stack.wait("the task never woke", lambda: stack.cloud.heard(cloud_id, "scheduled look"))
    stack.wait("no reply to the task", lambda: stack.replies(session) == 4)
    assert len(stack.cloud.events) == 2


def test_two_archives_while_the_runner_starts_end_the_cloud_session_once(stack: Stack) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events
    stack.wait_idle_exit(session)

    def archive(_: int) -> httpx.Response:
        return stack.client.patch(f"/v1/sessions/{session}", json={"archived": True})

    with ThreadPoolExecutor(2) as pool:
        responses = list(pool.map(archive, range(2)))

    assert [r.status_code for r in responses] == [200, 200], [r.text for r in responses]
    stack.wait_idle_exit(session)
    assert stack.cloud.archived == [cloud_id]


def test_held_messages_are_sent_once_after_an_idle_exit(stack: Stack) -> None:
    session = stack.create()
    stack.send(session, "hello")
    stack.wait("no first reply", lambda: stack.replies(session) == 1)
    [cloud_id] = stack.cloud.events

    # One sent while the runner is gone is itself the wake, which reconnects the runner.
    stack.wait_idle_exit(session)
    stack.send(session, "queued after the exit", delivery="queue_on_idle")
    stack.wait("the queued message never woke", lambda: stack.replies(session) == 2)

    # One already saved goes out once another wake has relaunched the runner.
    stack.wait_idle_exit(session)
    stack.hold(session, "held across the exit")
    time.sleep(2)
    assert not stack.runners(session)
    assert stack.cloud.heard(cloud_id, "held across the exit") == 0
    stack.run_task(session, "wake it")
    stack.wait("the held message never went", lambda: stack.replies(session) == 4)

    stack.wait_idle_exit(session)
    for text in ("queued after the exit", "held across the exit", "wake it"):
        assert stack.cloud.heard(cloud_id, text) == 1, text
