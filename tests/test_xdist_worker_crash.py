"""A dead xdist worker must not leave the run waiting for work that never comes."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_FIRST_FILE = """
def test_passes():
    pass
"""

# Ends its own worker process on the first run only.
_SECOND_FILE = """
import os
from pathlib import Path

def test_crashes_once():
    marker = Path(__file__).with_name("crashed")
    if not marker.exists():
        marker.touch()
        os._exit(1)
"""


def test_run_ends_after_a_worker_dies_past_a_finished_file(tmp_path: Path) -> None:
    (tmp_path / "test_a.py").write_text(_FIRST_FILE)
    (tmp_path / "test_b.py").write_text(_SECOND_FILE)
    (tmp_path / "pytest.ini").write_text("[pytest]\n")

    # On a hang, run() raises TimeoutExpired and kills the inner pytest.
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "1", "--dist=loadfile", "-p", "no:cacheprovider"],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert "crashed while running 'test_b.py::test_crashes_once'" in result.stdout, result.stdout
    assert "1 failed, 2 passed" in result.stdout, result.stdout
