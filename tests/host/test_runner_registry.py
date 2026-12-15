"""Runner registry: release, adoption, deliberate stop and the runner's watchdog."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import psutil
import pytest

from omnigent.host import runner_registry
from omnigent.host.runner_registry import (
    AdoptedRunnerProc,
    RegisteredRunner,
    RegistryOwner,
    RegistrySnapshot,
    RunnerRegistry,
    adoptable_runners,
    end_runner_sessions,
    live_runner_pids,
    next_owner,
    process_matches,
    process_start_stamp,
    read_registry,
    session_leaders,
    stop_registered_runners,
)
from omnigent.native.owner_claim import current_boot_id
from omnigent.runner import _entry
from omnigent.runner._zygote import ZYGOTE_RUNNER_FORKED_ENV_VAR


@pytest.fixture
def spawn_process() -> Iterator[callable]:
    """Start idle processes that stand in for daemons and runners."""
    started: list[subprocess.Popen[bytes]] = []

    def spawn() -> subprocess.Popen[bytes]:
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"])
        started.append(proc)
        return proc

    yield spawn
    for proc in started:
        if proc.poll() is None:
            proc.kill()
        proc.wait()


def _end(proc: subprocess.Popen[bytes]) -> None:
    proc.kill()
    proc.wait()


def _owner(proc: subprocess.Popen[bytes], *, released: bool) -> RegistryOwner:
    stamp = process_start_stamp(proc.pid)
    assert stamp is not None
    return RegistryOwner(
        pid=proc.pid, started_at=stamp, released=released, boot_id=current_boot_id()
    )


def _runner(runner_id: str, proc: subprocess.Popen[bytes], log_path: Path) -> RegisteredRunner:
    stamp = process_start_stamp(proc.pid)
    assert stamp is not None
    return RegisteredRunner(
        runner_id=runner_id,
        pid=proc.pid,
        started_at=stamp,
        session_id="session-1",
        log_path=str(log_path),
        connect_marker=None,
    )


def _write(path: Path, owner: RegistryOwner, *runners: RegisteredRunner) -> None:
    runner_registry._write_registry(
        path, RegistrySnapshot(owner, {entry.runner_id: entry for entry in runners})
    )


def test_released_registry_is_adopted_by_the_next_daemon(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    old_daemon, live_runner, other = spawn_process(), spawn_process(), spawn_process()
    recycled = _runner("runner-recycled", other, tmp_path / "b.log")
    recycled = RegisteredRunner(**{**recycled.__dict__, "started_at": recycled.started_at - 60})
    _write(
        path,
        _owner(old_daemon, released=True),
        _runner("runner-live", live_runner, tmp_path / "a.log"),
        recycled,
    )
    # The previous daemon still runs: nothing is up for adoption.
    assert adoptable_runners(read_registry(path)) == []
    _end(old_daemon)

    adopted = RunnerRegistry(path).claim()

    assert [entry.runner_id for entry in adopted] == ["runner-live"]
    snapshot = read_registry(path)
    assert snapshot is not None
    assert snapshot.owner.released is False
    assert list(snapshot.runners) == ["runner-live"]
    # A pid that no longer names the recorded process is dropped, never signalled.
    assert other.poll() is None


def test_a_runner_entry_carries_the_commit_it_loaded(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        runner_registry,
        "loaded_commit",
        lambda: "abc123def",  # pragma: allowlist secret
    )
    runner = spawn_process()
    path = tmp_path / "target.runners"
    registry = RunnerRegistry(path)
    registry.add(
        "runner_a", runner.pid, session_id="s1", log_path=tmp_path / "a.log", connect_marker=None
    )
    snapshot = read_registry(path)
    assert snapshot is not None
    assert snapshot.runners["runner_a"].commit == "abc123def"  # pragma: allowlist secret


def test_unreleased_registry_is_not_adopted(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    old_daemon, runner = spawn_process(), spawn_process()
    _write(path, _owner(old_daemon, released=False), _runner("runner-1", runner, tmp_path / "log"))
    _end(old_daemon)

    assert RunnerRegistry(path).claim() == []
    assert runner.poll() is None


def test_registry_from_another_boot_is_not_adopted(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    old_daemon, runner = spawn_process(), spawn_process()
    owner = RegistryOwner(**{**_owner(old_daemon, released=True).__dict__, "boot_id": "other"})
    _write(path, owner, _runner("runner-1", runner, tmp_path / "log"))
    _end(old_daemon)

    assert RunnerRegistry(path).claim() == []


def test_release_keeps_runners_added_before_and_after(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    registry = RunnerRegistry(path)
    first, late, gone = spawn_process(), spawn_process(), spawn_process()
    registry.add(
        "runner-first",
        first.pid,
        session_id=None,
        log_path=tmp_path / "a.log",
        connect_marker=None,
    )
    registry.add(
        "runner-gone", gone.pid, session_id=None, log_path=tmp_path / "c.log", connect_marker=None
    )
    registry.remove("runner-gone")
    registry.release()
    # A spawn that lands while the daemon is on its way out is still recorded.
    registry.add(
        "runner-late",
        late.pid,
        session_id="s",
        log_path=tmp_path / "b.log",
        connect_marker=tmp_path / "b.connected",
    )

    snapshot = read_registry(path)
    assert snapshot is not None
    assert snapshot.owner.released is True
    assert sorted(snapshot.runners) == ["runner-first", "runner-late"]
    assert snapshot.runners["runner-late"].connect_marker == str(tmp_path / "b.connected")

    registry.clear()
    snapshot = read_registry(path)
    assert snapshot is not None
    assert snapshot.runners == {}


def test_registry_written_by_another_build_is_still_read(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    daemon, runner = spawn_process(), spawn_process()
    _write(path, _owner(daemon, released=True), _runner("runner-1", runner, tmp_path / "log"))
    raw = json.loads(path.read_text())
    raw["daemon"]["added_by_a_newer_build"] = 1
    raw["runners"]["runner-1"]["added_by_a_newer_build"] = 1
    path.write_text(json.dumps(raw))

    snapshot = read_registry(path)

    assert snapshot is not None
    assert snapshot.runners["runner-1"].pid == runner.pid


@pytest.mark.parametrize(
    ("section", "field", "value"),
    [
        ("daemon", "pid", "12"),
        ("daemon", "started_at", None),
        ("daemon", "released", "yes"),
        ("runner", "pid", True),
        ("runner", "started_at", "now"),
    ],
)
def test_registry_with_a_wrongly_typed_field_is_not_read(
    tmp_path: Path, spawn_process, section: str, field: str, value: object
) -> None:
    path = tmp_path / "target.runners"
    daemon, runner = spawn_process(), spawn_process()
    _write(path, _owner(daemon, released=True), _runner("runner-1", runner, tmp_path / "log"))
    raw = json.loads(path.read_text())
    record = raw["daemon"] if section == "daemon" else raw["runners"]["runner-1"]
    record[field] = value
    path.write_text(json.dumps(raw))

    assert read_registry(path) is None
    assert next_owner(path, "runner-1") is False
    assert stop_registered_runners(path) == []
    assert runner.poll() is None


def test_next_owner_decisions(tmp_path: Path, spawn_process) -> None:
    path = tmp_path / "target.runners"
    daemon, runner = spawn_process(), spawn_process()
    entry = _runner("runner-1", runner, tmp_path / "log")

    assert next_owner(path, "runner-1") is False  # no registry

    _write(path, _owner(daemon, released=True), entry)
    assert next_owner(path, "runner-1") == (daemon.pid, process_start_stamp(daemon.pid))
    assert next_owner(path, "runner-other") is False  # a daemon that does not list it

    owner = _owner(daemon, released=True)
    crashed = _owner(daemon, released=False)
    _end(daemon)
    _write(path, owner, entry)
    assert next_owner(path, "runner-1") is True  # released, nobody adopted yet
    _write(path, crashed, entry)
    assert next_owner(path, "runner-1") is False  # died without releasing


def test_stop_registered_runners_ends_only_recorded_processes(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "target.runners"
    daemon, runner, other = spawn_process(), spawn_process(), spawn_process()
    recycled = _runner("runner-recycled", other, tmp_path / "b.log")
    recycled = RegisteredRunner(**{**recycled.__dict__, "started_at": recycled.started_at - 60})
    _write(
        path, _owner(daemon, released=True), _runner("runner-1", runner, tmp_path / "a"), recycled
    )

    sent: list[tuple[int, int]] = []
    real_kill = os.kill

    def recording_kill(pid: int, signum: int) -> None:
        sent.append((pid, signum))
        real_kill(pid, signum)

    monkeypatch.setattr(runner_registry.os, "kill", recording_kill)

    assert stop_registered_runners(path, grace_s=5.0) == [runner.pid]

    # SIGTERM first: the runner gets the chance to shut down cleanly.
    assert runner.wait(timeout=5) == -signal.SIGTERM
    # It exited inside the grace period, so its pid gets nothing more.
    assert sent == [(runner.pid, signal.SIGTERM)]
    assert other.poll() is None
    assert not path.exists()
    assert stop_registered_runners(path) == []


def test_stop_registered_runners_leaves_another_boots_registry_alone(
    tmp_path: Path, spawn_process
) -> None:
    path = tmp_path / "target.runners"
    daemon, runner = spawn_process(), spawn_process()
    owner = RegistryOwner(**{**_owner(daemon, released=True).__dict__, "boot_id": "another-boot"})
    _write(path, owner, _runner("runner-1", runner, tmp_path / "log"))

    assert stop_registered_runners(path) == []

    assert runner.poll() is None
    assert not path.exists()


def test_stop_registered_runners_kills_a_runner_that_ignores_sigterm(tmp_path: Path) -> None:
    path = tmp_path / "target.runners"
    stubborn = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import signal, sys, time\n"
            "signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
            "print('ready', flush=True)\n"
            "time.sleep(120)\n",
        ],
        stdout=subprocess.PIPE,
    )
    try:
        assert stubborn.stdout is not None
        assert stubborn.stdout.readline().strip() == b"ready"
        daemon = subprocess.Popen([sys.executable, "-c", "pass"])
        owner = _owner(daemon, released=True)
        daemon.wait()
        _write(path, owner, _runner("runner-stubborn", stubborn, tmp_path / "log"))

        assert stop_registered_runners(path, grace_s=0.3) == [stubborn.pid]

        assert stubborn.wait(timeout=5) == -signal.SIGKILL
    finally:
        if stubborn.poll() is None:
            stubborn.kill()
        stubborn.wait()


def test_adopted_runner_handle(tmp_path: Path, spawn_process) -> None:
    runner = spawn_process()
    log_path = tmp_path / "runner.log"
    log_path.write_text("runner exiting: idle timeout\n")
    handle = AdoptedRunnerProc(_runner("runner-1", runner, log_path))

    assert handle.poll() is None
    with pytest.raises(subprocess.TimeoutExpired):
        handle.wait(timeout=0.2)
    handle.terminate()
    runner.wait(timeout=5)
    assert handle.wait(timeout=5) == 0  # the log shows an orderly exit
    handle.kill()  # a no-op on a runner that is gone

    crashed = spawn_process()
    crashed_handle = AdoptedRunnerProc(_runner("runner-2", crashed, tmp_path / "missing.log"))
    _end(crashed)
    assert crashed_handle.poll() == 1


def test_watchdog_survives_a_released_daemon_and_follows_its_successor(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Probe the daemon pid instead of getppid(), as a zygote-forked runner does.
    monkeypatch.setenv(ZYGOTE_RUNNER_FORKED_ENV_VAR, "1")
    path = tmp_path / "target.runners"
    first_daemon, second_daemon, runner = spawn_process(), spawn_process(), spawn_process()
    entry = _runner("runner-1", runner, tmp_path / "log")
    _write(path, _owner(first_daemon, released=True), entry)
    reads: list[Path] = []
    real_next_owner = runner_registry.next_owner

    def _counting_next_owner(registry_path: Path, runner_id: str) -> tuple[int, float] | bool:
        reads.append(registry_path)
        return real_next_owner(registry_path, runner_id)

    monkeypatch.setattr(runner_registry, "next_owner", _counting_next_owner)
    shutdown_requested = threading.Event()
    exited = threading.Event()
    watchdog = threading.Thread(
        target=_entry._run_parent_death_killer,
        args=(first_daemon.pid, shutdown_requested.set),
        kwargs={
            "registry_path": path,
            "runner_id": "runner-1",
            "poll_interval_s": 0.02,
            "grace_s": 0.0,
            "exit_fn": lambda _code: exited.set(),
        },
        daemon=True,
    )
    watchdog.start()

    _end(first_daemon)
    time.sleep(0.3)
    assert not shutdown_requested.is_set()  # released: keeps serving

    _write(path, _owner(second_daemon, released=False), entry)
    time.sleep(0.3)
    assert not shutdown_requested.is_set()  # adopted: watches the new daemon
    # It watches the adopter's process, not the registry.
    registry_reads = len(reads)
    time.sleep(0.3)  # custom-lint: disable=sleep-then-assert -- no new reads
    assert len(reads) == registry_reads

    _end(second_daemon)  # the adopter dies without releasing
    assert shutdown_requested.wait(timeout=5)
    assert exited.wait(timeout=5)


def test_watchdog_ends_the_runner_when_the_daemon_dies_unreleased(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ZYGOTE_RUNNER_FORKED_ENV_VAR, "1")
    path = tmp_path / "target.runners"
    daemon, runner = spawn_process(), spawn_process()
    _write(path, _owner(daemon, released=False), _runner("runner-1", runner, tmp_path / "log"))
    shutdown_requested, session_ended = threading.Event(), threading.Event()
    order: list[str] = []
    watchdog = threading.Thread(
        target=_entry._run_parent_death_killer,
        args=(daemon.pid, lambda: order.append("shutdown") or shutdown_requested.set()),
        kwargs={
            "registry_path": path,
            "runner_id": "runner-1",
            "end_session": lambda: order.append("end_session") or session_ended.set(),
            "poll_interval_s": 0.02,
            "grace_s": 0.0,
            "exit_fn": lambda _code: None,
        },
        daemon=True,
    )
    watchdog.start()

    _end(daemon)

    assert shutdown_requested.wait(timeout=5)
    assert session_ended.wait(timeout=5)
    # The runner stops taking work before its tool processes are ended.
    assert order == ["shutdown", "end_session"]
    assert process_matches(runner.pid, process_start_stamp(runner.pid) or 0.0)


def test_watchdog_shuts_the_runner_down_when_the_registry_cannot_be_read(
    spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ZYGOTE_RUNNER_FORKED_ENV_VAR, "1")

    def broken(*_args: object) -> None:
        raise RuntimeError("registry lookup failed")

    monkeypatch.setattr(_entry, "_await_next_host_daemon", broken)
    daemon = spawn_process()
    shutdown_requested = threading.Event()
    watchdog = threading.Thread(
        target=_entry._run_parent_death_killer,
        args=(daemon.pid, shutdown_requested.set),
        kwargs={"poll_interval_s": 0.02, "grace_s": 0.0, "exit_fn": lambda _code: None},
        daemon=True,
    )
    watchdog.start()

    _end(daemon)

    assert shutdown_requested.wait(timeout=5)


def test_claim_that_cannot_be_written_ends_the_runners_instead_of_adopting(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "target.runners"
    old_daemon = spawn_process()
    # The released runner has a job in its session and a harness leading another.
    runner, harness_pid = _runner_with_a_nested_harness()
    try:
        (job,) = psutil.Process(runner.pid).children()
        owner = _owner(old_daemon, released=True)
        _end(old_daemon)
        _write(path, owner, _runner("runner-1", runner, tmp_path / "log"))

        def full_disk(*_args: object) -> None:
            raise OSError("no space left")

        real_write = runner_registry._write_registry
        monkeypatch.setattr(runner_registry, "_write_registry", full_disk)
        registry = RunnerRegistry(path)

        assert registry.claim() == []
        # The session sweep reaps the exited runner, so only its absence is observable.
        assert process_start_stamp(runner.pid) is None
        # With no daemon to stop them later, what the runner left is ended too.
        assert process_start_stamp(job.pid) is None
        assert process_start_stamp(harness_pid) is None
        # Once the disk has room again, the ended runner is not listed as this daemon's.
        monkeypatch.setattr(runner_registry, "_write_registry", real_write)
        registry.release()
        snapshot = read_registry(path)
        assert snapshot is not None
        assert snapshot.runners == {}
    finally:
        _end_runner_tree(runner, harness_pid)


def test_claim_that_cannot_be_written_ends_a_runner_outside_a_session_of_its_own(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A runner an older build launched shares a session, so no sweep reaches it.
    path = tmp_path / "target.runners"
    old_daemon, runner = spawn_process(), spawn_process()
    owner = _owner(old_daemon, released=True)
    _end(old_daemon)
    _write(path, owner, _runner("runner-1", runner, tmp_path / "log"))

    def full_disk(*_args: object) -> None:
        raise OSError("no space left")

    monkeypatch.setattr(runner_registry, "_write_registry", full_disk)

    assert RunnerRegistry(path).claim() == []
    assert runner.wait(timeout=5) == -signal.SIGTERM


def _runner_with_a_nested_harness() -> tuple[subprocess.Popen[bytes], int]:
    """Start a runner stand-in whose child starts a harness in a session of its own."""
    idle = [sys.executable, "-c", "import time; time.sleep(120)"]
    middle = (
        "import subprocess, time\n"
        f"harness = subprocess.Popen({idle!r}, start_new_session=True)\n"
        "print(harness.pid, flush=True)\n"
        "time.sleep(120)\n"
    )
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, time\n"
            f"subprocess.Popen({[sys.executable, '-c', middle]!r})\n"
            "time.sleep(120)\n",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert runner.stdout is not None
    return runner, int(runner.stdout.readline())


def _end_runner_tree(runner: subprocess.Popen[bytes], harness_pid: int) -> None:
    with contextlib.suppress(psutil.Error):
        for child in psutil.Process(runner.pid).children(recursive=True):
            with contextlib.suppress(psutil.Error):
                child.kill()
    with contextlib.suppress(OSError):
        os.kill(harness_pid, signal.SIGKILL)
    runner.kill()
    runner.wait()


def test_live_runner_pids_lists_the_running_runners_of_this_boot(
    tmp_path: Path, spawn_process
) -> None:
    path = tmp_path / "target.runners"
    daemon, gone = spawn_process(), spawn_process()
    live, harness_pid = _runner_with_a_nested_harness()
    try:
        owner = _owner(daemon, released=True)
        entries = (
            _runner("runner-live", live, tmp_path / "a"),
            _runner("runner-gone", gone, tmp_path / "b"),
        )
        _end(gone)
        _write(path, owner, *entries)

        # A harness that leads its own session, however deep, is swept with its runner.
        assert live_runner_pids(path) == {live.pid, harness_pid}

        _write(path, RegistryOwner(**{**owner.__dict__, "boot_id": "another-boot"}), *entries)
        assert live_runner_pids(path) == set()
    finally:
        _end_runner_tree(live, harness_pid)


def test_runner_ends_its_own_session_but_not_itself() -> None:
    # A session leader stands in for a runner whose daemon died unreleased.
    runner = subprocess.run(
        [
            sys.executable,
            "-c",
            "import subprocess, sys\n"
            "idle = [sys.executable, '-c', 'import time; time.sleep(120)']\n"
            "job = subprocess.Popen(idle)\n"
            "harness = subprocess.Popen(idle, start_new_session=True)\n"
            "from omnigent.runner import _entry\n"
            "_entry._end_own_session()\n"
            "import psutil\n"
            "for proc in (job, harness):\n"
            "    print('alive' if psutil.pid_exists(proc.pid) else 'gone', end=' ')\n",
        ],
        capture_output=True,
        text=True,
        timeout=60,
        start_new_session=True,
    )

    # The sweep reaps its own children, so their pids are gone, not zombies.
    # The harness in a session of its own is swept with the runner's.
    assert runner.returncode == 0, runner.stderr
    assert runner.stdout.strip() == "gone gone"


def test_end_runner_sessions_ends_what_a_runner_left_in_its_session(spawn_process) -> None:
    # The leader stands in for a runner: it starts a job in its session and exits.
    leader = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys\n"
            "job = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "stubborn = subprocess.Popen([sys.executable, '-c', "
            "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
            "print(1, flush=True); time.sleep(120)'], stdout=subprocess.PIPE)\n"
            "stubborn.stdout.readline()\n"
            "print(job.pid, stubborn.pid, flush=True)\n",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    assert leader.stdout is not None
    job_pid, stubborn_pid = map(int, leader.stdout.readline().split())
    # The exited leader stays a zombie in its session; the sweep does not count it.
    deadline = time.monotonic() + 5
    while psutil.Process(leader.pid).status() != psutil.STATUS_ZOMBIE:
        assert time.monotonic() < deadline, "the leader did not exit"
        time.sleep(0.05)
    bystander = spawn_process()
    seen_at = time.time()

    ended = end_runner_sessions({leader.pid}, started_before=seen_at, grace_s=0.5)
    leader.wait()
    assert sorted(ended) == sorted([job_pid, stubborn_pid])
    assert process_start_stamp(job_pid) is None
    # A member that ignores SIGTERM is killed after the grace period.
    deadline = time.monotonic() + 5
    while process_start_stamp(stubborn_pid) is not None:
        assert time.monotonic() < deadline, "the member that ignores SIGTERM survived"
        time.sleep(0.05)
    assert bystander.poll() is None


def test_session_leaders_include_a_runners_children_that_lead_a_session() -> None:
    # The runner stand-in starts a harness in a session of its own and a plain child.
    idle = "[sys.executable, '-c', 'import time; time.sleep(120)']"
    runner = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import subprocess, sys, time\n"
            f"harness = subprocess.Popen({idle}, start_new_session=True)\n"
            f"plain = subprocess.Popen({idle})\n"
            "print(harness.pid, plain.pid, flush=True)\n"
            "time.sleep(120)\n",
        ],
        stdout=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        assert runner.stdout is not None
        harness_pid, plain_pid = map(int, runner.stdout.readline().split())

        leaders = session_leaders({runner.pid})

        assert leaders == {runner.pid, harness_pid}
        ended = end_runner_sessions(leaders, started_before=time.time())
        assert set(ended) == {runner.pid, harness_pid, plain_pid}
        assert process_start_stamp(harness_pid) is None
    finally:
        runner.kill()
        runner.wait()


def test_end_runner_sessions_skips_pid_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    # macOS lists pid 0, and getsid(0) answers with the caller's own session.
    class _KernelTask:
        pid = 0

        def create_time(self) -> float:
            return 0.0

        def terminate(self) -> None:
            raise ValueError("refusing to signal pid 0")

    monkeypatch.setattr(runner_registry.psutil, "process_iter", lambda: [_KernelTask()])

    assert end_runner_sessions({os.getsid(0)}, started_before=time.time(), grace_s=0.0) == []


def test_watchdog_still_forces_the_exit_when_the_session_sweep_fails(
    spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ZYGOTE_RUNNER_FORKED_ENV_VAR, "1")

    def broken_sweep() -> None:
        raise RuntimeError("sweep failed")

    daemon = spawn_process()
    exited = threading.Event()
    watchdog = threading.Thread(
        target=_entry._run_parent_death_killer,
        args=(daemon.pid, lambda: None),
        kwargs={
            "end_session": broken_sweep,
            "poll_interval_s": 0.02,
            "grace_s": 0.0,
            "exit_fn": lambda _code: exited.set(),
        },
        daemon=True,
    )
    watchdog.start()

    _end(daemon)

    assert exited.wait(timeout=5)


def test_end_runner_sessions_ends_a_late_job_but_leaves_a_reused_leaders_session() -> None:
    # The runner stand-in starts a job only when told to, after the snapshot.
    runner = subprocess.Popen(
        [
            sys.executable,
            "-u",
            "-c",
            "import subprocess, sys, time\n"
            "print('ready', flush=True)\n"
            "input()\n"
            "job = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "print(job.pid, flush=True)\n"
            "time.sleep(120)\n",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert runner.stdout is not None and runner.stdin is not None
        assert runner.stdout.readline().strip() == "ready"
        # The snapshot is on the clock process start times are read from, which
        # can run up to a second behind the wall clock.
        seen_at = psutil.Process(runner.pid).create_time()
        time.sleep(0.2)
        runner.stdin.write("go\n")
        runner.stdin.flush()
        job_pid = int(runner.stdout.readline())
        assert psutil.Process(job_pid).create_time() > seen_at, "the job is not a late one"

        # A leader that started after the snapshot holds a reused pid.
        assert end_runner_sessions({runner.pid}, started_before=seen_at - 3600) == []
        assert process_start_stamp(job_pid) is not None

        assert set(end_runner_sessions({runner.pid}, started_before=seen_at)) == {
            runner.pid,
            job_pid,
        }
        assert process_start_stamp(job_pid) is None
    finally:
        runner.kill()
        runner.wait()


def test_end_runner_sessions_ends_a_job_a_member_starts_while_it_is_swept() -> None:
    # The member starts a job when it is told to end, after the sweep listed the session.
    member = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import os, signal, subprocess, sys, time\n"
            "def spawn(*_):\n"
            "    job = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(120)'])\n"
            "    os.write(1, f'{job.pid}\\n'.encode())\n"
            "    os._exit(0)\n"
            "signal.signal(signal.SIGTERM, spawn)\n"
            "print('ready', flush=True)\n"
            "time.sleep(120)\n",
        ],
        stdout=subprocess.PIPE,
        text=True,
        start_new_session=True,
    )
    try:
        assert member.stdout is not None
        assert member.stdout.readline().strip() == "ready"

        ended = end_runner_sessions({member.pid}, started_before=time.time())

        job_pid = int(member.stdout.readline())
        assert ended == [member.pid, job_pid]
        assert process_start_stamp(job_pid) is None
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(member.pid, signal.SIGKILL)
        member.wait()


def test_claim_adopts_released_sibling_remote_runners_and_syncs_watchdog(
    tmp_path: Path, spawn_process, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Switching remote --server URL adopts released runners and updates their old registry."""
    monkeypatch.setattr(runner_registry, "loaded_commit", lambda: "same111111")
    old_path = runner_registry.runner_registry_path("https://old.example.com", base_dir=tmp_path)
    new_path = runner_registry.runner_registry_path("https://new.example.com", base_dir=tmp_path)
    old_daemon, r1, r2 = spawn_process(), spawn_process(), spawn_process()
    owner = RegistryOwner(
        pid=old_daemon.pid,
        started_at=process_start_stamp(old_daemon.pid) or 0.0,
        released=True,
        boot_id=current_boot_id(),
        host_id="host-1",
        server_url="https://old.example.com",
    )
    _end(old_daemon)
    e1 = RegisteredRunner(
        runner_id="runner-1",
        pid=r1.pid,
        started_at=process_start_stamp(r1.pid) or 0.0,
        session_id="sess-1",
        log_path=str(tmp_path / "r1.log"),
        connect_marker=None,
        commit="same111111",
        server_url="https://old.example.com",
    )
    # Legacy entry with server_url=None from an older build.
    e2 = RegisteredRunner(
        runner_id="runner-2",
        pid=r2.pid,
        started_at=process_start_stamp(r2.pid) or 0.0,
        session_id="sess-2",
        log_path=str(tmp_path / "r2.log"),
        connect_marker=None,
        commit="same111111",
        server_url=None,
    )
    _write(old_path, owner, e1, e2)

    registry = RunnerRegistry(
        new_path,
        host_id="host-1",
        server_url="https://new.example.com",
        adopt_other_targets=True,
    )
    adopted = {entry.runner_id: entry for entry in registry.claim()}

    assert set(adopted) == {"runner-1", "runner-2"}
    assert adopted["runner-1"].server_url == "https://old.example.com"
    assert adopted["runner-2"].server_url == "https://old.example.com"
    assert runner_registry.is_stale_runner(
        adopted["runner-1"], server_url="https://new.example.com"
    )
    assert runner_registry.is_stale_runner(
        adopted["runner-2"], server_url="https://new.example.com"
    )

    # Already-running old runners polling old_path immediately adopt this daemon.
    owner_from_old = next_owner(old_path, "runner-1")
    assert isinstance(owner_from_old, tuple)
    assert owner_from_old[0] == os.getpid()

    # Releasing keeps old_path released too until runners are replaced.
    registry.release()
    old_snap = read_registry(old_path)
    assert old_snap is not None and old_snap.owner.released is True

    # Removing runners keeps old_path synced and unlinks it once empty.
    registry.remove("runner-1")
    assert old_path.exists()
    assert next_owner(old_path, "runner-1") is False
    registry.remove("runner-2")
    assert not old_path.exists()


def test_sibling_registry_synced_on_remove_pid_and_clear(tmp_path: Path, spawn_process) -> None:
    """``remove_pid`` and ``clear`` sync adopted sibling ``.runners`` files and unlink them."""
    old_path = runner_registry.runner_registry_path("https://old.example.com", base_dir=tmp_path)
    new_path = runner_registry.runner_registry_path("https://new.example.com", base_dir=tmp_path)
    old_daemon, r1, r2 = spawn_process(), spawn_process(), spawn_process()
    owner = RegistryOwner(
        pid=old_daemon.pid,
        started_at=process_start_stamp(old_daemon.pid) or 0.0,
        released=True,
        boot_id=current_boot_id(),
        host_id="host-1",
        server_url="https://old.example.com",
    )
    _end(old_daemon)
    e1 = _runner("runner-1", r1, tmp_path / "r1.log")
    e2 = _runner("runner-2", r2, tmp_path / "r2.log")
    _write(old_path, owner, e1, e2)

    registry = RunnerRegistry(
        new_path,
        host_id="host-1",
        server_url="https://new.example.com",
        adopt_other_targets=True,
    )
    assert {entry.runner_id for entry in registry.claim()} == {"runner-1", "runner-2"}

    # remove_pid removes the entry from old_path while keeping the remaining runner.
    registry.remove_pid(r1.pid)
    assert old_path.exists()
    assert next_owner(old_path, "runner-1") is False
    assert isinstance(next_owner(old_path, "runner-2"), tuple)

    # clear removes all remaining entries and unlinks old_path.
    registry.clear()
    assert not old_path.exists()


def test_claim_respects_local_remote_and_host_id_boundaries(tmp_path: Path, spawn_process) -> None:
    """Cross-target claim never crosses local/remote or mismatched host_id boundaries."""
    local_path = runner_registry.runner_registry_path("local", base_dir=tmp_path)
    other_host_path = runner_registry.runner_registry_path(
        "https://other.example.com", base_dir=tmp_path
    )
    new_remote_path = runner_registry.runner_registry_path(
        "https://new.example.com", base_dir=tmp_path
    )
    old_local, old_other, r_local, r_other = (
        spawn_process(),
        spawn_process(),
        spawn_process(),
        spawn_process(),
    )
    local_owner = RegistryOwner(
        pid=old_local.pid,
        started_at=process_start_stamp(old_local.pid) or 0.0,
        released=True,
        boot_id=current_boot_id(),
        host_id="host-a",
        server_url="http://127.0.0.1:6767",
    )
    other_owner = RegistryOwner(
        pid=old_other.pid,
        started_at=process_start_stamp(old_other.pid) or 0.0,
        released=True,
        boot_id=current_boot_id(),
        host_id="host-b",
        server_url="https://other.example.com",
    )
    _end(old_local)
    _end(old_other)
    _write(local_path, local_owner, _runner("runner-local", r_local, tmp_path / "l.log"))
    _write(other_host_path, other_owner, _runner("runner-other", r_other, tmp_path / "o.log"))

    # Remote daemon with host-a must adopt neither local nor host-b runners.
    remote_reg = RunnerRegistry(
        new_remote_path,
        host_id="host-a",
        server_url="https://new.example.com",
        adopt_other_targets=True,
    )
    assert remote_reg.claim() == []

    # Local daemon must not adopt remote runners even if host_id matches.
    local_reg = RunnerRegistry(
        local_path,
        host_id="host-b",
        server_url="http://127.0.0.1:6767",
        adopt_other_targets=True,
    )
    claimed_ids = {e.runner_id for e in local_reg.claim()}
    assert claimed_ids == {"runner-local"}


def test_is_stale_runner_detects_server_url_mismatch_on_same_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runner_registry, "loaded_commit", lambda: "same111111")
    base = RegisteredRunner(
        runner_id="r-1",
        pid=1234,
        started_at=1.0,
        session_id="s-1",
        log_path="/tmp/r.log",
        connect_marker=None,
        commit="same111111",
    )
    assert not runner_registry.is_stale_runner(
        dataclasses.replace(base, server_url="https://new.example.com/"),
        server_url="https://new.example.com",
    )
    assert runner_registry.is_stale_runner(
        dataclasses.replace(base, server_url="https://old.example.com"),
        server_url="https://new.example.com",
    )
    assert runner_registry.is_stale_runner(
        dataclasses.replace(base, server_url=""),
        server_url="https://new.example.com",
    )
    assert not runner_registry.is_stale_runner(
        dataclasses.replace(base, server_url=None),
        server_url="https://new.example.com",
    )


async def test_host_server_url_change_adopts_marks_stale_stops_and_launches_with_new_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Changing --server with keep_runners_on_restart adopts, marks stale, and stops runners."""
    import logging

    import yaml

    from omnigent.host.connect import HostProcess, _build_runner_env
    from omnigent.host.frames import (
        SERVER_CAP_REPLACE_RUNNER,
        HostReplaceRunnerResultFrame,
        HostStopRunnerFrame,
    )
    from omnigent.host.identity import HostIdentity

    monkeypatch.setattr(runner_registry, "loaded_commit", lambda: "same111111")
    monkeypatch.setattr("omnigent.host.connect.loaded_commit", lambda: "same111111")
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({"host": {"replace_stale_runners": True}}))

    old_path = runner_registry.runner_registry_path("https://old.example.com", base_dir=tmp_path)
    new_path = runner_registry.runner_registry_path("https://new.example.com", base_dir=tmp_path)
    old_daemon = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    runner = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(60)"], start_new_session=True
    )
    host = HostProcess(
        HostIdentity(host_id="host_url_migration", name="test-laptop"),
        "https://new.example.com",
        config_path=config_path,
    )
    host._server_capabilities = frozenset({SERVER_CAP_REPLACE_RUNNER})
    try:
        owner = RegistryOwner(
            pid=old_daemon.pid,
            started_at=process_start_stamp(old_daemon.pid) or 0.0,
            released=True,
            boot_id=current_boot_id(),
            host_id="host_url_migration",
            server_url="https://old.example.com",
        )
        old_daemon.kill()
        old_daemon.wait()
        entry = RegisteredRunner(
            runner_id="runner_old_url",
            pid=runner.pid,
            started_at=process_start_stamp(runner.pid) or 0.0,
            session_id="session-migrated",
            log_path=str(tmp_path / "runner.log"),
            connect_marker=None,
            commit="same111111",
            server_url="https://old.example.com",
        )
        _write(old_path, owner, entry)

        host._runner_registry = RunnerRegistry(
            new_path,
            host_id="host_url_migration",
            server_url="https://new.example.com",
            adopt_other_targets=True,
        )
        with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
            for claimed in host._runner_registry.claim():
                host._adopt_runner(claimed)

        assert "runner_old_url" in host._runners
        assert "runner_old_url" in host._stale_adopted_runner_ids
        assert any("targets server" in record.getMessage() for record in caplog.records)

        # replace_stale_runners offers the old-URL runner even though commit is unchanged.
        sent: list[str] = []

        async def _capture(_ws: object, payload: str) -> None:
            sent.append(payload)
            parsed = json.loads(payload)
            req_id = parsed["request_id"]
            host._pending_replacements[req_id].set_result(
                HostReplaceRunnerResultFrame(req_id, "skipped", "owner_active")
            )

        monkeypatch.setattr(host, "_send_text", _capture)
        await host._check_stale_runners(None)  # type: ignore[arg-type]
        if host._replacement_task is not None:
            await host._replacement_task
        assert any(json.loads(payload).get("runner_id") == "runner_old_url" for payload in sent)

        # HostStopRunnerFrame (used by sys_session_stop(mode="stop")) stops the adopted runner.
        stop_result = await host._handle_stop(
            HostStopRunnerFrame(
                request_id="req-stop-1",
                runner_id="runner_old_url",
                session_id="session-migrated",
                reason="stop",
            )
        )
        assert stop_result.status == "stopped"
        assert runner.wait(timeout=5) is not None
        assert "runner_old_url" not in host._runners
        assert not old_path.exists()

        # Any newly launched runner receives the host's current --server URL.
        new_env = _build_runner_env(
            {},
            server_url=host._server_url,
            runner_id="runner_new_url",
            binding_token="tok",
            workspace=str(tmp_path),
            parent_pid=os.getpid(),
        )
        assert new_env["RUNNER_SERVER_URL"] == "https://new.example.com"
    finally:
        if old_daemon.poll() is None:
            old_daemon.kill()
            old_daemon.wait()
        if runner.poll() is None:
            runner.kill()
            runner.wait()
        for task in list(host._watcher_tasks):
            task.cancel()
