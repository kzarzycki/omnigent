"""A long Claude transcript must not cost a runner memory in proportion to its length."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tracemalloc
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native.forwarder import _DEFAULT_POLL_INTERVAL_S
from omnigent.inner._proc import malloc_tuning_env
from tests.runner.transcript_replay import OPERATIONS, offline_pricing, prepare

_MIB = 1024 * 1024
_TRANSCRIPT_BYTES = 12 * _MIB
_PEAK_LIMIT_BYTES = 4 * _MIB
_RETURNED_LIMIT_MIB = 30
_IDLE_MINUTE_POLLS = round(60 / _DEFAULT_POLL_INTERVAL_S)


@pytest.mark.parametrize("operation", OPERATIONS)
def test_memory_peak_of_reading_a_long_transcript_stays_small(
    tmp_path: Path, operation: str
) -> None:
    """Neither the first read of a long transcript nor a poll after it grew loads all of it."""
    # Each item of a backlog is posted and checkpointed, so a shorter one keeps the test quick.
    once = operation == "backlog"
    with offline_pricing():
        _replay, operate = prepare(
            tmp_path, operation, _TRANSCRIPT_BYTES // 2 if once else _TRANSCRIPT_BYTES
        )
        tracemalloc.start()
        try:
            for _ in range(1 if once else 5):
                operate()
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()

    assert peak < _PEAK_LIMIT_BYTES, f"{operation} held {peak / _MIB:.1f} MiB at once"


def test_replayed_polls_forward_the_whole_transcripts_usage(tmp_path: Path) -> None:
    """The measured polls do the real work: all usage and each new item reach the server."""
    with offline_pricing():
        replay, _operate = prepare(tmp_path, "poll", _MIB)
        turns_before = replay.turns
        replay.poll(3, bytes_per_poll=100_000)
        items_per_turn = 4
        assert replay.posted_items == items_per_turn * (replay.turns - turns_before)
        replay.posted_items = 0
        replay.forward_backlog()
        assert replay.posted_items == items_per_turn * replay.turns

    usage = replay.posted_usage[-1]
    assert usage["cumulative_output_tokens"] == 20 * replay.turns
    assert usage["cumulative_input_tokens"] == 3 * replay.turns


@pytest.mark.slow  # The process sits idle for a real minute at the forwarder's poll interval.
@pytest.mark.timeout(300)
@pytest.mark.posix_only
def test_memory_returned_after_replay_and_an_idle_minute() -> None:
    """A process with the runner's allocator settings ends near the size it started at."""
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.runner.transcript_replay",
            "--operation=poll",
            "--megabytes=40",
            "--polls=10",
            f"--idle-polls={_IDLE_MINUTE_POLLS}",
            f"--idle-interval-s={_DEFAULT_POLL_INTERVAL_S}",
        ],
        cwd=Path(__file__).resolve().parents[2],
        env={**os.environ, **malloc_tuning_env()},
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr
    memory = json.loads(completed.stdout)
    assert memory["idle_s"] >= 60
    assert memory["after_idle_mib"] - memory["before_mib"] < _RETURNED_LIMIT_MIB, memory
