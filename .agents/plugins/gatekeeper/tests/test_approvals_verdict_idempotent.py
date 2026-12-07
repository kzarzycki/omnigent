"""`record verdict` is idempotent: recording the same verdict twice at the same head posts no new review or threads,
while a changed verdict at the same head still posts (#3101)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from approvals_harness import HEAD, approvals, pull
from test_approvals import REPORT


@pytest.fixture
def forge(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A stateful fake forge: each `post_review` stores the review and its inline threads on the PR."""
    pr = pull()
    pr["reviewThreads"] = {"totalCount": 0, "nodes": []}
    posts: list[dict[str, Any]] = []

    def post(number: int, review: dict[str, Any]) -> None:
        assert number == pr["number"]
        posts.append(review)
        pr["reviews"]["nodes"].append(
            {
                "author": {"login": "loop"},
                "state": "COMMENTED",
                "body": approvals.public(review["body"]),
                "commit": {"oid": review["commit_id"]},
            }
        )
        for comment in review.get("comments") or []:
            pr["reviewThreads"]["nodes"].append(
                {
                    "isResolved": False,
                    "comments": {"nodes": [{"body": approvals.public(comment["body"])}]},
                }
            )
        pr["reviewThreads"]["totalCount"] = len(pr["reviewThreads"]["nodes"])

    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(
        approvals, "diff_lines", lambda _base, _head: {"app.py": [10, 11, 12, 13, 30, 31]}
    )
    monkeypatch.setattr(approvals, "post_review", post)
    monkeypatch.setattr(approvals, "hand_over", lambda _n: None)
    return {"pr": pr, "posts": posts}


def test_recording_the_same_verdict_twice_posts_no_new_review_or_threads(
    forge: dict[str, Any], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    report = tmp_path / "report.md"
    report.write_text(REPORT)
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 1
    assert len(forge["pr"]["reviews"]["nodes"]) == 1
    assert len(forge["pr"]["reviewThreads"]["nodes"]) == 2

    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 1
    assert len(forge["pr"]["reviews"]["nodes"]) == 1
    assert len(forge["pr"]["reviewThreads"]["nodes"]) == 2
    assert f"already on {HEAD[:7]}" in capsys.readouterr().out


def test_recording_the_same_zero_finding_verdict_twice_posts_once(
    forge: dict[str, Any], tmp_path: Path
) -> None:
    report = tmp_path / "clean.md"
    report.write_text(
        "Verifier: claude, pass 1\n\n## Criteria\n\n- Works.\n\n"
        f"Head: {HEAD}\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: low — fixture\n"
    )
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 1
    assert len(forge["pr"]["reviews"]["nodes"]) == 1
    assert len(forge["pr"]["reviewThreads"]["nodes"]) == 0


def test_recording_a_changed_verdict_at_the_same_head_still_posts(
    forge: dict[str, Any], tmp_path: Path
) -> None:
    report = tmp_path / "report.md"
    report.write_text(REPORT)
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 1
    assert len(forge["pr"]["reviewThreads"]["nodes"]) == 2

    # Same summary/counts on the same head, but an inline finding's body changed: must still post.
    report.write_text(REPORT.replace("Evidence: the run.", "Evidence: the updated run."))
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 2
    assert len(forge["pr"]["reviews"]["nodes"]) == 2
    assert len(forge["pr"]["reviewThreads"]["nodes"]) == 4

    # Changed verdict counts/satisfaction on the same head: must still post.
    report.write_text(
        "Verifier: claude, same-family, pass 2\n\n## Criteria\n\n"
        "- A draft never merges on its skipped checks: Before merge line 1, its check.\n\n"
        f"Head: {HEAD}\nVERDICT: 0 blocker, 0 major, 0 minor\nSATISFIED: yes\nRisk: low — a test fixture\n"
    )
    assert approvals.main(["record", "verdict", "7", str(report)]) == 0
    assert len(forge["posts"]) == 3
    assert len(forge["pr"]["reviews"]["nodes"]) == 3
