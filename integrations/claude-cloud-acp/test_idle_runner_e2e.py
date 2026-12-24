"""An idle cloud session holds no runner, and everything that should reach it starts one.

A real server, host, runner, harness worker and bridge, against a fake sessions API.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib.util
import json
import sys
import uuid
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from omnigent.runner.subagent_work import SUBAGENT_DISPATCH_ID_LABEL_KEY
from omnigent.server import pr_watches
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.tools.builtins.scheduled_tasks import reminder_rrule
from tests._helpers.live_server import terminate_process
from tests._helpers.polling import poll_until

_spec = importlib.util.spec_from_file_location("memory", Path(__file__).with_name("memory.py"))
memory = importlib.util.module_from_spec(_spec)
sys.modules["memory"] = memory
_spec.loader.exec_module(memory)

pytestmark = pytest.mark.skipif(
    not Path("/proc/self/smaps_rollup").exists(), reason="reads processes from /proc"
)

WEBHOOK_SECRET = uuid.uuid4().hex
PER_SESSION_ROLES = {"runner", "harness-worker", "bridge", "terminal-tmux", "terminal-attach"}


@pytest.fixture(scope="module")
def stack(tmp_path_factory: pytest.TempPathFactory) -> Iterator[memory.Stack]:
    with memory.local_stack(
        tmp_path_factory.mktemp("idle-runner"),
        bridge_idle_s=2,
        runner_idle_s=2,
        server_env={
            "OMNIGENT_GITHUB_WEBHOOK_SECRET": WEBHOOK_SECRET,
            "OMNIGENT_FEATURES": "automations_v2,one_time_automations",
        },
    ) as running:
        yield running


def prompts(stack: memory.Stack, cloud_id: str) -> list[str]:
    """The user messages a cloud session took after its first prompt."""
    return [
        str(event["payload"]["message"]["content"])
        for event in stack.fake.events[cloud_id][1:]
        if event["source"] == "client" and event["payload"].get("type") == "user"
    ]


def wait(condition: Callable[[], object], what: str) -> None:
    try:
        poll_until(condition, timeout_s=45)
    except AssertionError as exc:
        raise AssertionError(f"still waiting for {what}") from exc


def at_rest(
    stack: memory.Stack, first_prompts: list[str], **metadata: str
) -> list[tuple[str, str]]:
    """Start a session per prompt; return ``(session, cloud session)`` once no process is left."""
    session_ids = [stack.start(**metadata) for _ in first_prompts]
    for session_id, text in zip(session_ids, first_prompts, strict=True):
        stack.send(session_id, text)

    def cloud_id(text: str) -> str | None:
        clouds = list(stack.fake.events.items())
        return next((cid for cid, events in clouds if text in json.dumps(events[:1])), None)

    wait(lambda: all(map(cloud_id, first_prompts)), "a cloud session per prompt")
    wait_no_process(stack)
    return [(s, cloud_id(t) or "") for s, t in zip(session_ids, first_prompts, strict=True)]


def wait_no_process(stack: memory.Stack) -> None:
    def held() -> list[str]:
        return [p["role"] for p in stack.processes() if p["role"] in PER_SESSION_ROLES]

    wait(lambda: not held(), "no per-session process left on the host")


def test_after_an_idle_exit_a_message_resumes_the_same_cloud_session_and_archive_ends_it_once(
    stack: memory.Stack,
) -> None:
    ((session_id, cloud_id),) = at_rest(stack, ["first message"])
    clouds = set(stack.fake.events)

    stack.send(session_id, "second message")
    wait(lambda: "second message" in str(prompts(stack, cloud_id)), "the second message")

    def replies() -> int:
        items = stack.client.get(f"/v1/sessions/{session_id}/items").json()["data"]
        return sum(item.get("role") == "assistant" for item in items)

    wait(lambda: replies() == 2, "its reply in the Omnigent session")
    wait_no_process(stack)
    assert prompts(stack, cloud_id) == ["second message"]
    assert set(stack.fake.events) == clouds, "no second cloud session"

    archived = stack.client.patch(f"/v1/sessions/{session_id}", json={"archived": True})
    assert archived.status_code == 200, archived.text
    assert stack.fake.archived.count(cloud_id) == 1
    wait_no_process(stack)
    assert stack.fake.archived.count(cloud_id) == 1


def test_deleting_a_session_with_no_runner_ends_its_cloud_session_and_leaves_no_runner(
    stack: memory.Stack,
) -> None:
    ((session_id, cloud_id),) = at_rest(stack, ["to be deleted"])
    deleted = stack.client.delete(f"/v1/sessions/{session_id}")
    assert deleted.status_code == 200, deleted.text
    assert stack.fake.archived.count(cloud_id) == 1
    wait_no_process(stack)


def test_every_wake_reaches_a_session_whose_runner_left(stack: memory.Stack) -> None:
    """A message, subscription, PR watch, reminder, answered question and child's report."""
    client = stack.client
    names = ["watched", "subscriber", "pr watcher", "reminded", "asking", "parent"]
    sessions = dict(zip(names, at_rest(stack, [f"I am the {n}" for n in names]), strict=True))
    ((child_id, _),) = at_rest(stack, ["I am the child"], parent_session_id=sessions["parent"][0])

    def session(name: str) -> str:
        return sessions[name][0]

    client.post(
        f"/v1/sessions/{session('subscriber')}/subscriptions",
        json={"session_id": session("watched")},
    ).raise_for_status()
    question = {"question": "Proceed?", "options": [{"label": "Yes"}, {"label": "No"}]}
    asked = client.post(
        f"/v1/sessions/{session('asking')}/questions", json={"questions": [question]}
    )
    pr_url = "https://github.com/example/repo/pull/7"
    store = pr_watches.open_store(
        SqlAlchemyConversationStore(f"sqlite:///{stack.root / 'server' / 'chat.db'}")
    )
    assert store is not None
    store.upsert_watch(
        session("pr watcher"),
        pr_url,
        provider="github",
        repository="example/repo",
        pr_number=7,
        events=["label_added"],
        label_filter=None,
    )
    due = (datetime.now(UTC) + timedelta(minutes=30)).replace(second=0, microsecond=0)
    reminder = client.post(
        "/v1/scheduled-tasks",
        json={
            "name": "reminder",
            "prompt": "the reminder fired",
            "rrule": reminder_rrule(due),
            "timezone": "UTC",
            "agent_id": client.get(f"/v1/sessions/{session('reminded')}").json()["agent_id"],
            "permission_mode": None,
            "session_mode": "continue",
            "session_id": session("reminded"),
            "kind": "reminder",
            "first_run_at": int(due.timestamp()),
        },
    )
    assert reminder.status_code < 300, reminder.text
    client.patch(
        f"/v1/sessions/{child_id}", json={"labels": {SUBAGENT_DISPATCH_ID_LABEL_KEY: "work_1"}}
    ).raise_for_status()
    wait_no_process(stack)

    # A plain message; the end of its turn is what the subscriber hears about.
    stack.send(session("watched"), "a plain message")
    client.post(f"/v1/scheduled-tasks/{reminder.json()['id']}/run").raise_for_status()
    client.post(
        f"/v1/sessions/{session('asking')}/elicitations/{asked.json()['question_id']}/resolve",
        json={"action": "accept", "content": {"Proceed?": "Yes"}},
    ).raise_for_status()
    labeled = json.dumps(
        {
            "action": "labeled",
            "label": {"name": "ready"},
            "pull_request": {"html_url": pr_url, "head": {"sha": "a" * 40}},
        }
    ).encode()
    signature = hmac.new(WEBHOOK_SECRET.encode(), labeled, hashlib.sha256).hexdigest()
    client.post(
        "/v1/webhooks/github",
        content=labeled,
        headers={"X-GitHub-Event": "pull_request", "X-Hub-Signature-256": f"sha256={signature}"},
    ).raise_for_status()

    def child_reports() -> bool:
        # As a forwarder does: refused until the parent's runner is back, then taken.
        reported = client.post(
            f"/v1/sessions/{child_id}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "turn_completed": True, "output": "child result"},
            },
        )
        return reported.status_code < 300

    wait(child_reports, "the child's report taken")

    expected = {
        "watched": "a plain message",
        "subscriber": "ended its turn (completed)",
        "pr watcher": "label ready",
        "reminded": "the reminder fired",
        "asking": "Proceed?: Yes",
        "parent": "1 result waiting in inbox",
    }
    for name, text in expected.items():
        cloud_id = sessions[name][1]
        wait(lambda c=cloud_id, t=text: t in str(prompts(stack, c)), f"the {name}'s wake")
        assert len(prompts(stack, cloud_id)) == 1, (name, prompts(stack, cloud_id))
    # Its unread result keeps the parent's runner, so end it here.
    client.patch(f"/v1/sessions/{session('parent')}", json={"archived": True}).raise_for_status()
    wait_no_process(stack)


def test_archive_and_delete_fail_naming_the_cloud_session_while_the_host_is_offline(
    stack: memory.Stack,
) -> None:
    """Last in the file: it stops the module's host."""
    ((session_id, cloud_id),) = at_rest(stack, ["host goes away"])
    terminate_process(stack.host.proc)

    def host_online() -> bool:
        return stack.client.get(f"/v1/sessions/{session_id}").json()["host_online"]

    wait(lambda: not host_online(), "the host read offline")
    for refused in (
        stack.client.patch(f"/v1/sessions/{session_id}", json={"archived": True}),
        stack.client.delete(f"/v1/sessions/{session_id}"),
    ):
        assert refused.status_code == 503, refused.text
        assert "bridge runner is offline" in refused.text
        assert cloud_id in refused.text
    assert stack.client.get(f"/v1/sessions/{session_id}").json()["archived"] is False
    assert stack.fake.archived.count(cloud_id) == 0
