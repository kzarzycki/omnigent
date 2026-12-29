"""A native session's history of any length adds little to its runner's memory."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

_REPOSITORY = Path(__file__).resolve().parents[2]
_HISTORY_MB = 60
_MOST_GROWTH_MB = 60


@pytest.mark.parametrize(
    "path_name", ["agy-poll", "agy-stream", "claude-resume", "claude-spawn-scan"]
)
def test_a_long_history_adds_little_to_peak_memory(path_name: str) -> None:
    """Measured in a fresh process, since a process's peak never goes down again."""
    result = subprocess.run(
        [sys.executable, "-m", "tests.native.history_memory", path_name, str(_HISTORY_MB)],
        cwd=_REPOSITORY,
        capture_output=True,
        text=True,
        timeout=240,
    )
    assert result.returncode == 0, result.stderr[-4000:]
    growth_mb = json.loads(result.stdout.splitlines()[-1])["growth_mb"]
    print(f"{path_name}: +{growth_mb:.0f} MB for {_HISTORY_MB} MB of history")
    assert growth_mb < _MOST_GROWTH_MB
