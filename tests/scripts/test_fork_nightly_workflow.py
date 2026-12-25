"""Pin the fork nightly's sharding and its single red-issue job."""

from __future__ import annotations

from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
JOBS = yaml.safe_load((ROOT / ".github/workflows/fork-nightly.yml").read_text())["jobs"]


def _steps_running(job: str, text: str) -> list[dict]:
    return [step for step in JOBS[job]["steps"] if text in step.get("run", "")]


def test_shard_count_comes_from_the_matrix_size() -> None:
    strategy = JOBS["full-suite"]["strategy"]
    assert strategy["fail-fast"] is False
    assert strategy["matrix"] == {"shard": list(range(8))}
    (suite,) = _steps_running("full-suite", "pytest")
    assert suite["env"]["SHARDS"] == "${{ strategy.job-total }}"
    assert suite["env"]["SHARD"] == "${{ matrix.shard }}"
    assert '--num-shards "$SHARDS" --shard-id "$SHARD"' in suite["run"]


def test_only_the_red_issue_job_reports_and_it_needs_the_shards() -> None:
    assert [job for job in JOBS if _steps_running(job, "nightly.py red")] == ["red-issue"]
    assert JOBS["red-issue"]["needs"] == "full-suite"


def test_red_issue_job_runs_on_a_failed_or_timed_out_shard_only() -> None:
    # `!cancelled()` keeps a superseded run quiet; a skipped suite (green commit) reports nothing.
    assert JOBS["red-issue"]["if"] == (
        "${{ !cancelled() && (needs.full-suite.result == 'failure'"
        " || needs.full-suite.result == 'cancelled') }}"
    )
