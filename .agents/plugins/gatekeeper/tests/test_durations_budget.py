"""`durations --check` judges only the fast suite (#4087): a test the project's runner names in the durations log as
exempt (`budget-exempt <node id>`) is never over `timeouts.test_budget` and counts toward no file's `file_budget`,
while `durations --record` writes the same per-file and per-test times it always did."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from approvals_harness import LOOP, add, approvals

BUDGETS = "file_budget: 1m\ntest_budget: 30s\n"
# a fast test, and a test the runner exempts (this repo's `slow` mark), whose time alone is over both budgets
LOG = (
    "0.200s setup tests/test_a.py::test_installs\n"
    "120.000s call tests/test_a.py::test_installs\n"
    "1.000s call tests/test_a.py::test_quick\n"
    "budget-exempt tests/test_a.py::test_installs\n"
)


def durations(*args: str) -> int:
    """`gatekeeper.py durations <args>` as the nightly runs it."""
    return approvals.main(["durations", *args])


@pytest.fixture
def nightly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A checkout whose `.gatekeeper.yml` sets both budgets, holding the nightly's durations log."""
    (tmp_path / ".gatekeeper.yml").write_text(add(LOOP, "timeouts", BUDGETS))
    monkeypatch.setattr(approvals, "toplevel", lambda: tmp_path)
    return tmp_path


def record_and_check(root: Path, log: str) -> int:
    (root / "durations.log").write_text(log)
    assert (
        durations(
            "--record",
            str(root / "durations.log"),
            "--out",
            str(root / "durations.json"),
            "--tests-out",
            str(root / "durations-tests.json"),
        )
        == 0
    )
    return durations(
        "--check", str(root / "durations.json"), "--tests", str(root / "durations-tests.json")
    )


def test_the_budget_judges_the_fast_suite_only(
    nightly: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert record_and_check(nightly, LOG) == 0
    said = capsys.readouterr().out
    assert "120.2s  tests/test_a.py::test_installs" in said  # still listed among the slowest
    assert "within its budget" in said
    # --record still writes every test's time: `shards --durations` and the estimate read the exempt ones too
    assert json.loads((nightly / "durations.json").read_text()) == {"tests/test_a.py": 121.2}
    assert json.loads((nightly / "durations-tests.json").read_text()) == {
        "tests/test_a.py::test_installs": 120.2,
        "tests/test_a.py::test_quick": 1.0,
    }

    assert record_and_check(nightly, LOG + "31.000s call tests/test_b.py::test_waits\n") == 1
    said = capsys.readouterr().out
    assert "test tests/test_b.py::test_waits (file tests/test_b.py) took 31.0s" in said
    assert "test_installs (file" not in said and "file tests/test_a.py took" not in said


def test_a_fast_test_over_its_files_budget_still_fails_it(
    nightly: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Only the exempt tests' time leaves the file's total: its fast tests' own total is still judged."""
    fast = "".join(f"20.000s call tests/test_a.py::test_f{i}\n" for i in range(4))
    assert record_and_check(nightly, LOG + fast) == 1
    assert "file tests/test_a.py took 81.0s, over its budget of 60s" in capsys.readouterr().out


def test_a_log_naming_no_exempt_test_records_no_exempt_list(nightly: Path) -> None:
    """A runner that names none (any project without the line) gets the check it always had, and a list a past
    record left beside the tests' file is gone, so it exempts nothing it no longer names."""
    assert record_and_check(nightly, LOG) == 0
    assert record_and_check(nightly, LOG.replace("budget-exempt", "#")) == 1
    assert not (nightly / "durations.exempt.json").exists()


def test_the_file_budget_exempts_without_the_tests_file(
    nightly: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """`durations --check` takes `--tests` as optional: an exempt test's time leaves its file's total either way."""
    log = (
        "301.000s call tests/a.py::test_slow\n1.000s call tests/a.py::test_fast\n"
        "budget-exempt tests/a.py::test_slow\n"
    )
    assert record_and_check(nightly, log) == 0
    assert json.loads((nightly / "durations.exempt.json").read_text()) == {
        "tests/a.py::test_slow": 301.0
    }
    assert durations("--check", str(nightly / "durations.json")) == 0
    assert "file tests/a.py took" not in capsys.readouterr().out
