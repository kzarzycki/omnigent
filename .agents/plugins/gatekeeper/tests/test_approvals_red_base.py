"""approvals.py: `check merge` and `land` name the base's failed push run as advice (including when its jobs show the
pipeline down, #4092) and say nothing of a green one (#2565)."""

from __future__ import annotations

import subprocess

import pytest
from approvals_harness import LOOP, TRACKER, VERDICT, approvals, approved, pull
from test_approvals import in_project

REAL = approvals.red_base
URL = "https://github.com/o/r/actions/runs/9/job/1"


def checks(conclusion: str) -> dict[str, dict[str, str]]:
    return {
        "test": {"conclusion": conclusion, "url": URL},
        "loop:approvals": {"conclusion": "FAILURE", "url": "x"},
    }


@pytest.fixture(autouse=True)
def forge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approvals, "red_base", REAL)
    monkeypatch.setattr(approvals, "required_checks", lambda base: {"test", "loop:approvals"})
    # the run's job ran its steps unless a test says otherwise
    monkeypatch.setattr(
        approvals,
        "run_jobs",
        lambda run: [{"conclusion": "failure", "steps": [{"name": "pytest"}]}],
    )


def test_a_red_latest_push_run_is_named_with_its_link(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))
    advice, refusals = approvals.red_base("main")
    assert refusals == [] and len(advice) == 1
    assert "main is red" in advice[0] and "`test`" in advice[0] and "actions/runs/9" in advice[0]


def test_a_green_latest_push_run_says_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("SUCCESS"))
    assert approvals.red_base("main") == ([], [])


def test_a_run_that_failed_before_any_test_ran_is_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))
    monkeypatch.setattr(
        approvals, "run_jobs", lambda run: [{"conclusion": "cancelled", "steps": []}]
    )
    advice, refusals = approvals.red_base("main")
    assert refusals == [] and len(advice) == 1 and "no test ran" in advice[0]


def test_skipped_jobs_without_steps_are_not_pipeline_down(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4135: a run with a failed job plus downstream skipped jobs (no steps) is red, not pipeline down."""
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))
    monkeypatch.setattr(
        approvals,
        "run_jobs",
        lambda run: [
            {"conclusion": "success", "steps": [{"name": "lint"}]},
            {"conclusion": "failure", "steps": [{"name": "pytest"}]},
            {"conclusion": "skipped", "steps": []},
        ],
    )
    assert approvals.pipeline_down(9) is False
    advice, refusals = approvals.red_base("main")
    assert refusals == [] and len(advice) == 1
    assert "main is red" in advice[0] and "no test ran" not in advice[0]


@pytest.mark.parametrize(
    "jobs",
    [
        [{"conclusion": "failure", "steps": []}],
        [{"conclusion": "failure", "steps": []}, {"conclusion": "skipped", "steps": []}],
        [{"conclusion": "timed_out", "steps": [{"name": "pytest"}]}],
        [{"conclusion": "startup_failure", "steps": [{"name": "init"}]}],
    ],
)
def test_non_skipped_broken_or_stepless_jobs_are_still_pipeline_down(
    monkeypatch: pytest.MonkeyPatch, jobs: list[dict[str, object]]
) -> None:
    """#4135: failure with no steps (alone or alongside skipped) and broken conclusions with steps still read as down."""
    monkeypatch.setattr(approvals, "run_jobs", lambda run: jobs)
    assert approvals.pipeline_down(9) is True


def test_an_unreadable_forge_is_said_not_swallowed(monkeypatch: pytest.MonkeyPatch) -> None:
    def down(ref: str) -> dict[str, dict[str, str]]:
        raise subprocess.CalledProcessError(1, "gh")

    monkeypatch.setattr(approvals, "commit_checks", down)
    advice, refusals = approvals.red_base("main")
    assert refusals == [] and "could not be read" in advice[0]


def merge_ready(
    monkeypatch: pytest.MonkeyPatch,
    *,
    required: set[str] | None = None,
    pr_checks: tuple[tuple[str, str], ...] = (),
) -> None:
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "required_checks", lambda base: required or set())
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, LOOP))
    pr = pull(reviews=(VERDICT,), checks=pr_checks, files=("app.py",))
    pr["closingIssuesReferences"]["nodes"] = [approved(1, "area:web", "kind:bug")]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)


def test_check_merge_prints_a_red_base_and_still_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    merge_ready(monkeypatch)
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))
    assert approvals.main(["check", "merge", "7"]) == 0
    assert "main is red" in capsys.readouterr().out


def test_check_merge_prints_a_pipeline_down_base_and_still_passes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    merge_ready(monkeypatch, required={"test"}, pr_checks=(("test", "SUCCESS"),))
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))
    monkeypatch.setattr(
        approvals, "run_jobs", lambda run: [{"conclusion": "cancelled", "steps": []}]
    )
    # Green PR passes check merge while warning that main's pipeline was down
    assert approvals.main(["check", "merge", "7"]) == 0
    assert "no test ran" in capsys.readouterr().out

    # A PR whose own required check is red is still held (blocking stays on PR checks)
    merge_ready(monkeypatch, required={"test"}, pr_checks=(("test", "FAILURE"),))
    assert approvals.main(["check", "merge", "7"]) == approvals.WAITING
    out = capsys.readouterr().out
    assert "`test`" in out and "no test ran" in out


def test_land_prints_a_red_base_and_continues_when_pipeline_down(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: checks("FAILURE"))

    def stop(*_a: object, **_k: object) -> None:
        raise RuntimeError("past the red-base read")

    monkeypatch.setattr(approvals, "held_by", stop)
    with pytest.raises(RuntimeError, match="past the red-base read"):
        approvals.landing_here([], "main", 0, TRACKER, LOOP, rules={"test"}, ready=False)
    assert "main is red" in capsys.readouterr().out
    monkeypatch.setattr(
        approvals, "run_jobs", lambda run: [{"conclusion": "cancelled", "steps": []}]
    )
    with pytest.raises(RuntimeError, match="past the red-base read"):
        approvals.landing_here([], "main", 0, TRACKER, LOOP, rules={"test"}, ready=False)
    assert "no test ran" in capsys.readouterr().out


def test_a_failed_jobs_read_keeps_the_advice_already_found(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    both = {
        "lint": {"conclusion": "FAILURE", "url": "https://github.com/o/r/actions/runs/8/job/1"},
        "test": {"conclusion": "FAILURE", "url": URL},
    }
    monkeypatch.setattr(approvals, "commit_checks", lambda ref: both)
    monkeypatch.setattr(approvals, "required_checks", lambda base: set())

    def jobs(run: int) -> list[dict[str, object]]:
        if run == 9:
            raise subprocess.CalledProcessError(1, "gh")
        return [{"conclusion": "cancelled", "steps": []}]

    monkeypatch.setattr(approvals, "run_jobs", jobs)
    advice, refusals = approvals.red_base("main")
    assert refusals == []
    assert any("no test ran" in line for line in advice)
    assert any("could not be read" in line for line in advice)
