"""A host child's heavy step takes its lead's LOOP_HEAVY_LOCK itself, so worker.md names no lock wrapper."""

from __future__ import annotations

import fcntl
import io
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from approvals_harness import approvals


@pytest.fixture
def lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "lead" / "heavy.lock"
    path.parent.mkdir()
    monkeypatch.setenv("LOOP_HEAVY_LOCK", str(path))
    monkeypatch.setattr(approvals, "take_slot", lambda say, land: (None, ""))
    return path


def stepped_while_held(lock: Path, step: object) -> threading.Event:
    """Run `step` (which sets the event it is given once inside heavy_slot) in a thread while `lock` is held, and
    check it waits until the lock is released."""
    ran = threading.Event()
    with lock.open("a") as held:
        fcntl.flock(held, fcntl.LOCK_EX)
        worker = threading.Thread(target=step, args=(ran,))  # type: ignore[arg-type]
        worker.start()
        assert not ran.wait(0.5)  # held by another worker of the same lead
    worker.join(5)
    assert ran.is_set()
    return ran


def test_a_heavy_step_waits_for_the_lead_s_lock_and_drops_it_from_the_environment(
    lock: Path,
) -> None:
    def step(ran: threading.Event) -> None:
        with approvals.heavy_slot("test"):
            # a nested heavy step would wait on its own parent
            assert "LOOP_HEAVY_LOCK" not in os.environ
            ran.set()

    stepped_while_held(lock, step)
    with lock.open("a") as again:  # released once the step ends
        fcntl.flock(again, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_a_step_given_an_env_taken_before_the_slot_does_not_pass_the_lock_to_its_child(
    lock: Path,
) -> None:
    env = dict(os.environ)  # as affected-tests builds its env before it enters heavy_slot
    with approvals.heavy_slot("affected-tests"):
        code, out = approvals.run_heavy(
            [sys.executable, "-c", "import os; print(os.environ.get('LOOP_HEAVY_LOCK', 'none'))"],
            env=env,
            stdout=subprocess.PIPE,
            text=True,
        )
    assert (code, out.strip()) == (0, "none")


def test_each_heavy_step_of_one_process_takes_the_lock(lock: Path) -> None:
    with approvals.heavy_slot("step 1"):
        pass
    assert os.environ["LOOP_HEAVY_LOCK"] == str(lock)

    def step(ran: threading.Event) -> None:
        with approvals.heavy_slot("step 2"):
            ran.set()

    stepped_while_held(lock, step)


def test_a_lock_that_cannot_be_taken_leaves_the_variable_for_the_next_step(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "file").write_text("")
    lock = tmp_path / "file" / "heavy.lock"  # its folder is a file: no lock there
    monkeypatch.setenv("LOOP_HEAVY_LOCK", str(lock))
    with pytest.raises(OSError), approvals.heavy_slot("test"):
        pass
    assert os.environ["LOOP_HEAVY_LOCK"] == str(lock)


def test_a_wait_on_the_lead_s_lock_keeps_saying_so_and_beating(
    lock: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(approvals, "SLOT_SAY_SECONDS", 0.1)
    out, beats = io.StringIO(), []

    def step(ran: threading.Event) -> None:
        with approvals.heavy_slot("gate", out, beat=lambda: beats.append(1)):
            ran.set()

    stepped_while_held(lock, step)
    assert out.getvalue().count("local-ci: gate: waiting for the lead's heavy lock") >= 3
    assert len(beats) >= 3  # wait-for's stall check and the gate event see the wait
