"""All sessions of an agent with ``shared_worker: true`` on a host use one runner.

What one more session costs, and that sessions on that runner stay apart: ending one leaves
the others running, and each works in its own directory.
"""

from __future__ import annotations

import contextlib
import os
import shutil
import signal
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from local_stack import Stack, memory, running_stack

# The gate caps a test at 90 s; these start a real stack and wait out real idle windows.
pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]

_WORKING = memory.WORK_MARK
_MAX_MB_PER_SESSION = 10


@pytest.fixture
def stack(tmp_path: Path) -> Iterator[Stack]:
    with running_stack(tmp_path, agent_options={"shared_worker": True}) as stack:
        yield stack


def _start_working(stack: Stack, name: str, workspace: Path | None = None) -> tuple[str, str]:
    """A session whose first turn stays running, and its cloud session."""
    session = stack.create(workspace)
    stack.send(session, f"{_WORKING} {name}")
    prompt = f"{_WORKING} {name}"

    def running() -> bool:
        clouds = list(stack.cloud.events)
        heard = any(stack.cloud.heard(cloud_id, prompt) for cloud_id in clouds)
        return heard and stack.snapshot(session)["status"] == "running"

    stack.wait(f"{name} never started", running)
    return session, stack.cloud.session_of(prompt)


def _finish(stack: Stack, session: str, cloud_id: str) -> None:
    """End the running turn and check the session shows it as done, not failed or stopped."""
    assert stack.snapshot(session)["status"] == "running"
    stack.cloud.finish(cloud_id)
    stack.wait(
        "the turn never ended", lambda: stack.snapshot(session)["status"] not in ("running",)
    )
    snapshot = stack.snapshot(session)
    assert snapshot["status"] == "idle", snapshot.get("last_task_error")
    assert "omnigent.intentionally_stopped" not in snapshot["labels"]


def _host_mb(stack: Stack) -> float:
    return sum(proc["kb"] for proc in memory.processes(stack.host.proc.pid)) / 1024


def test_with_ten_working_sessions_one_more_costs_at_most_ten_mb(stack: Stack) -> None:
    _start_working(stack, "first")
    time.sleep(15)  # memory settles after the start
    one = _host_mb(stack)
    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda n: _start_working(stack, f"number-{n}"), range(9)))
    time.sleep(15)
    ten = _host_mb(stack)

    assert len(stack.runner_pids()) == 1
    per_session = (ten - one) / 9
    print(f"1 session {one:.1f} MB, 10 sessions {ten:.1f} MB: {per_session:.1f} MB each")
    assert per_session <= _MAX_MB_PER_SESSION


@pytest.mark.parametrize("ending", ["archive", "stop", "delete"])
def test_ending_one_of_two_working_sessions_leaves_the_other_turn_running(
    stack: Stack, ending: str
) -> None:
    ended, ended_cloud = _start_working(stack, "ended")
    kept, kept_cloud = _start_working(stack, "kept")
    [runner] = stack.runner_pids()

    if ending == "archive":
        response = stack.client.patch(f"/v1/sessions/{ended}", json={"archived": True})
    elif ending == "delete":
        response = stack.client.delete(f"/v1/sessions/{ended}")
    else:
        response = stack.client.post(
            f"/v1/sessions/{ended}/events", json={"type": "stop_session", "data": {}}
        )
    assert response.status_code < 300, response.text
    if ending != "stop":
        stack.wait("not archived", lambda: stack.cloud.archived == [ended_cloud])
    # The archive's teardown runs after the undo window.
    time.sleep(12)
    assert stack.runner_pids() == [runner]
    _finish(stack, kept, kept_cloud)

    if ending == "stop":
        # A message brings the stopped session back, beside the other one.
        stack.send(ended, "zebra-crossing")
        # The bridge sends it once the cloud session's stopped turn has ended.
        stack.cloud.finish(ended_cloud)
        stack.wait(
            "the stopped session never woke",
            lambda: stack.cloud.heard(ended_cloud, "zebra-crossing"),
        )
        stack.wait("the stopped session never answered", lambda: stack.replies(ended) >= 1)
        assert stack.cloud.heard(ended_cloud, "zebra-crossing") == 1
        assert stack.runner_pids() == [runner]


def test_the_last_session_out_ends_the_runner_and_a_new_one_gets_a_live_one(
    stack: Stack,
) -> None:
    first, _ = _start_working(stack, "first")
    second, _ = _start_working(stack, "second")
    [runner] = stack.runner_pids()
    for session in (first, second):
        stop = {"type": "stop_session", "data": {}}
        stack.client.post(f"/v1/sessions/{session}/events", json=stop).raise_for_status()
    stack.wait("the runner outlived its last session", lambda: runner not in stack.runner_pids())

    # A session made just as the last one ends.
    last, _ = _start_working(stack, "last")
    with ThreadPoolExecutor(2) as pool:
        stopping = pool.submit(
            stack.client.post,
            f"/v1/sessions/{last}/events",
            json={"type": "stop_session", "data": {}},
        )
        created = pool.submit(stack.create).result()
        stopping.result().raise_for_status()
    stack.send(created, "do not lose me")
    stack.wait("the first message was lost", lambda: stack.replies(created) == 1)
    assert stack.cloud.heard(stack.cloud.session_of("do not lose me"), "do not lose me") == 1


def test_a_runner_slower_than_a_message_waits_for_it_stays_the_only_one(stack: Stack) -> None:
    frozen: list[int] = []

    def freeze() -> None:
        while not frozen:
            frozen.extend(stack.runner_pids())
        os.kill(frozen[0], signal.SIGSTOP)
        time.sleep(14)  # a message waits 10 s for its session's runner
        os.kill(frozen[0], signal.SIGCONT)

    with ThreadPoolExecutor(5) as pool:
        slow_start = pool.submit(freeze)
        sessions = [stack.create() for _ in range(4)]
        list(pool.map(lambda session: stack.send(session, f"to {session}"), sessions))
        slow_start.result()
    for session in sessions:
        stack.wait("no answer", lambda s=session: stack.replies(s) >= 1)
        assert stack.cloud.heard(stack.cloud.session_of(f"to {session}"), f"to {session}") == 1
    assert stack.host.log_path.read_text().count("Forked runner via zygote") == 1


def _stuck_runner(stack: Stack) -> tuple[str, int]:
    """A session, and its runner stopped before it could connect."""

    def freeze() -> int:
        # From before the launch: a runner can connect within one poll of ``stack.wait``.
        deadline = time.monotonic() + 60
        while time.monotonic() < deadline:
            for runner in stack.runner_pids():
                os.kill(runner, signal.SIGSTOP)
                return runner
        raise AssertionError("no runner")

    with ThreadPoolExecutor(1) as pool:
        frozen = pool.submit(freeze)
        session = stack.create()
        stuck = frozen.result()
    assert not stack.snapshot(session)["runner_online"], "the runner connected before it stopped"
    return session, stuck


def test_a_runner_that_connects_while_the_host_is_asked_stays_the_only_one(stack: Stack) -> None:
    session, runner = _stuck_runner(stack)
    host = stack.host.proc.pid

    def thaw() -> None:
        # The message waits 10 s for the runner, then up to 3 s for the host's word on it.
        time.sleep(9)
        os.kill(host, signal.SIGSTOP)
        time.sleep(2)
        os.kill(runner, signal.SIGCONT)
        time.sleep(3)
        os.kill(host, signal.SIGCONT)

    with ThreadPoolExecutor(1) as pool:
        thawed = pool.submit(thaw)
        stack.send(session, "hello")
        thawed.result()
    stack.wait("no answer", lambda: stack.replies(session) == 1)
    assert stack.host.log_path.read_text().count("Forked runner via zygote") == 1


def test_a_runner_that_never_connects_is_replaced_for_the_first_message(stack: Stack) -> None:
    session, stuck = _stuck_runner(stack)
    try:
        sent = time.monotonic()
        stack.send(session, "hello")
        # 10 s for the runner and 30 s more once rejoined, then a new one; not the 60 s
        # a runner the host has just started gets.
        assert time.monotonic() - sent < 65
        stack.wait("no answer", lambda: stack.replies(session) == 1)
        assert stack.cloud.heard(stack.cloud.session_of("hello"), "hello") == 1
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(stuck, signal.SIGKILL)


def _answered_once(stack: Stack, session: str, text: str) -> None:
    stack.wait("no answer", lambda: stack.replies(session) == 1)
    assert stack.cloud.heard(stack.cloud.session_of(text), text) == 1


def test_a_stuck_runner_is_replaced_for_a_message_sent_well_after_its_start(stack: Stack) -> None:
    session, stuck = _stuck_runner(stack)
    try:
        # The message's wait then ends after the runner's time to boot.
        time.sleep(25)
        stack.send(session, "sent after 25 s")
        _answered_once(stack, session, "sent after 25 s")
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(stuck, signal.SIGKILL)


def test_every_session_waiting_on_a_stuck_runner_moves_to_the_same_new_one(stack: Stack) -> None:
    first, stuck = _stuck_runner(stack)
    second = stack.create()
    assert stack.runner_pids() == [stuck]
    try:
        with ThreadPoolExecutor(2) as pool:
            sends = [pool.submit(stack.send, first, "from first")]
            time.sleep(5)  # the first session's wait ends while the second still waits
            sends.append(pool.submit(stack.send, second, "from second"))
            for send in sends:
                send.result()
        _answered_once(stack, first, "from first")
        _answered_once(stack, second, "from second")
        assert stack.host.log_path.read_text().count("Forked runner via zygote") == 2
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(stuck, signal.SIGKILL)


def test_sessions_woken_together_after_an_idle_exit_end_on_one_runner(stack: Stack) -> None:
    sessions = [stack.create() for _ in range(4)]
    for number, session in enumerate(sessions):
        stack.send(session, f"hello {number}")
    for session in sessions:
        stack.wait("no first reply", lambda s=session: stack.replies(s) == 1)
    clouds = [stack.cloud.session_of(f"hello {number}") for number in range(4)]
    for number, cloud_id in enumerate(clouds):
        assert stack.cloud.heard(cloud_id, f"hello {number}") == 1
    # Archiving the first session must not hold the runner on its long timeout.
    stack.client.patch(f"/v1/sessions/{sessions[0]}", json={"archived": True}).raise_for_status()
    watcher, messaged, queued, scheduled = stack.create(), *sessions[1:]
    stack.client.post(
        f"/v1/sessions/{watcher}/subscriptions", json={"session_id": messaged}
    ).raise_for_status()
    stack.wait("the runner stayed after everyone went idle", lambda: not stack.runner_pids())

    with ThreadPoolExecutor(3) as pool:
        wakes = [
            pool.submit(stack.send, messaged, "wake by message"),
            pool.submit(stack.send, queued, "wake by queue", delivery="queue_on_idle"),
            pool.submit(stack.run_task, scheduled, "wake by schedule"),
        ]
        for wake in wakes:
            wake.result()
    for session in (messaged, queued, scheduled):
        stack.wait("a woken session never answered", lambda s=session: stack.replies(s) == 2)
    stack.wait("the subscription never woke", lambda: stack.replies(watcher) == 1)

    snapshots = [stack.snapshot(s) for s in (messaged, queued, scheduled)]
    assert len({snapshot["runner_id"] for snapshot in snapshots}) == 1
    for cloud_id, text in zip(
        clouds[1:], ("wake by message", "wake by queue", "wake by schedule"), strict=True
    ):
        assert stack.cloud.heard(cloud_id, text) == 1
    stack.wait("a runner stayed", lambda: not stack.runner_pids())


def test_two_workspaces_each_see_their_own_files(stack: Stack, tmp_path: Path) -> None:
    sessions = {}
    for name in ("one", "two"):
        workspace = tmp_path / name
        workspace.mkdir()
        (workspace / f"{name}.txt").write_text(name)
        sessions[name] = _start_working(stack, name, workspace)
    assert len(stack.runner_pids()) == 1

    def files(session: str) -> set[str]:
        root = f"/v1/sessions/{session}/resources/environments/default/filesystem"
        response = stack.client.get(root)
        response.raise_for_status()
        return {Path(entry["path"]).name for entry in response.json()["data"]}

    assert files(sessions["one"][0]) == {"one.txt"}
    assert files(sessions["two"][0]) == {"two.txt"}

    # The directory of the session the runner was started for goes away.
    shutil.rmtree(tmp_path / "one")
    third, third_cloud = _start_working(stack, "three")
    assert files(sessions["two"][0]) == {"two.txt"}
    _finish(stack, *sessions["two"])
    _finish(stack, third, third_cloud)


def test_a_killed_runner_fails_each_turn_and_the_next_messages_start_one(stack: Stack) -> None:
    started = [_start_working(stack, f"killed-{number}") for number in range(3)]
    sessions = [session for session, _ in started]
    [runner] = stack.runner_pids()
    os.kill(runner, signal.SIGKILL)
    for session in sessions:
        stack.wait(
            "a session does not show the crash",
            lambda s=session: stack.snapshot(s)["status"] == "failed",
        )
        error = stack.snapshot(session)["last_task_error"]
        assert error["code"] == "runner_process_crash", error

    with ThreadPoolExecutor(3) as pool:
        list(pool.map(lambda session: stack.send(session, "zebra-crossing"), sessions))
    for session, cloud_id in started:
        stack.cloud.finish(cloud_id)
        stack.wait(
            "a message was lost", lambda c=cloud_id: stack.cloud.heard(c, "zebra-crossing") == 1
        )
        stack.wait("a session never recovered", lambda s=session: stack.replies(s) >= 1)
    assert len({stack.snapshot(session)["runner_id"] for session in sessions}) == 1
    assert len(stack.runner_pids()) == 1


def test_debug_logs_finds_the_shared_runner_log_for_every_session(stack: Stack) -> None:
    sessions = [_start_working(stack, name)[0] for name in ("one", "two")]
    env = {**os.environ, "OMNIGENT_DATA_DIR": str(stack.host.home / ".omnigent")}
    for session in sessions:
        found = subprocess.run(
            [sys.executable, "-m", "omnigent", "debug", "logs", "--session", session, "-n", "0"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert found.returncode == 0, found.stderr
        # One log holds the lines of both.
        assert all(other in found.stdout for other in sessions)


def test_sessions_of_an_agent_that_does_not_opt_in_each_get_their_own_runner(
    tmp_path: Path,
) -> None:
    with running_stack(tmp_path) as stack:
        sessions = [_start_working(stack, name)[0] for name in ("one", "two")]
        assert len(stack.runner_pids()) == 2
        assert len({stack.snapshot(session)["runner_id"] for session in sessions}) == 2
