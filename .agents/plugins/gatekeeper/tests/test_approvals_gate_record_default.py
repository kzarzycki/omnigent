"""approvals.py: `gate-record <head>` with no command reads the narrowed record the selector picks and prints its
command, instead of defaulting to the whole gate (#4338)."""

from __future__ import annotations

from typing import Any

import pytest
from approvals_harness import approvals
from test_approvals_gate_steps_narrowing import project  # noqa: F401  (the fixture)


def test_no_command_reads_the_narrowed_record_and_prints_its_command(
    project: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    project["start"]()
    head = project["pr"](1)
    assert approvals.main(["affected-tests", "--record", "--base", "origin/main"]) == 0
    capsys.readouterr()
    assert approvals.main(["gate-record", head]) == 0
    out = capsys.readouterr().out
    assert f"reading the narrowed record: gate-record {head} -- " in out
    assert "(narrowed)" in out and "recorded:" in out


def test_no_command_and_no_record_names_the_narrowed_command(
    project: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    project["start"]()
    head = project["pr"](1)
    assert approvals.main(["gate-record", head]) == 1
    out = capsys.readouterr().out
    assert "(narrowed)" in out and "check:all" not in out
