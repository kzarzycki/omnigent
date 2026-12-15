"""gatekeeper.py: explicit opt-in `bot.<login>.waive` (`issue`, `evidence`) lets bot lanes such as Renovate
land without synthetic spec issues or `## Evidence` sections, while preserving all CI, risk, path, and author
guardrails (#4174)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "scripts"
sys.path.insert(0, str(SCRIPTS))

import gatekeeper as approvals

NO_ISSUE = "the PR names no issue: it needs a `Closes #<issue>` line for an approved spec"


def _no_evidence(number: int = 12) -> str:
    return f"PR #{number}: its body has no `## Evidence` section with content"


def _bot_pr(
    *files: str,
    number: int = 12,
    login: str = "renovate",
    typename: str = "Bot",
    branch: str = "renovate/uv-lock",
    body: str = "This PR updates dependencies.",
    labels: list[str] | None = None,
    commit_author: str | None = "renovate",
    committer: str | None = None,
    unresolved_threads: int = 0,
    changes_requested: bool = False,
    closing_issues: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "body": body,
        "headRefName": branch,
        "headRefOid": "abc1234",
        "baseRefName": "main",
        "isCrossRepository": False,
        "state": "OPEN",
        "baseRepository": {"nameWithOwner": "owner/repo", "defaultBranchRef": {"name": "main"}},
        "author": {"login": login, "__typename": typename},
        "labels": {"nodes": [{"name": name} for name in (labels or [])]},
        "files": {"totalCount": len(files), "nodes": [{"path": path} for path in files]},
        "authored": {
            "totalCount": 1,
            "nodes": [
                {
                    "commit": {
                        "author": {"user": {"login": commit_author} if commit_author else None},
                        "committer": {"user": {"login": committer} if committer else None},
                    }
                }
            ],
        },
        "closingIssuesReferences": {"nodes": closing_issues or []},
        "reviews": {"nodes": []},
        "latestReviews": {
            "nodes": (
                [{"state": "CHANGES_REQUESTED", "author": {"login": "reviewer"}}]
                if changes_requested
                else []
            )
        },
        "reviewThreads": {
            "totalCount": unresolved_threads,
            "nodes": [{"isResolved": False} for _ in range(unresolved_threads)],
        },
        "comments": {"nodes": []},
    }


def _policy(
    waive: str | None = None, *, branch: str | None = None, extra: str = ""
) -> approvals.Policy:
    lines = ["bot:"]
    if branch is not None:
        lines += ["  renovate:", f"    branch: {branch}"]
    else:
        lines += ["  renovate[bot]:"]
    lines += ["    paths:", "      - uv.lock", "      - pyproject.toml"]
    if waive is not None:
        lines += [f"    waive: {waive}"]
    if extra:
        lines.append(extra)
    return approvals.Policy("\n".join(lines) + "\n")


@pytest.fixture(autouse=True)
def _no_moved_or_forge(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(approvals, "moved_files", lambda _pull: [])
    monkeypatch.setattr(approvals, "pin_target", lambda _pull: None)
    monkeypatch.setattr(approvals, "merged_high", lambda _branch: [])


@pytest.mark.parametrize(
    ("branch_opt", "author_login", "author_type", "commit_author"),
    [
        (None, "renovate", "Bot", "renovate"),
        ("renovate/", "maintainer", "User", None),
    ],
    ids=["login-bot", "branch-bot"],
)
def test_bot_lane_waive_issue_and_evidence_passes_merge_and_ready(
    monkeypatch: pytest.MonkeyPatch,
    branch_opt: str | None,
    author_login: str,
    author_type: str,
    commit_author: str | None,
) -> None:
    """A matching `bot.<login>` PR (by login or `branch:`) with `waive: [issue, evidence]` passes
    `gated("merge", ...)`, `proof_gaps(...)`, `tracking_gaps(...)`, and `check ready` with no linked
    issue and no `## Evidence` section."""
    loop = _policy("[issue, evidence]", branch=branch_opt)
    pr = _bot_pr(
        "uv.lock",
        login=author_login,
        typename=author_type,
        commit_author=commit_author,
    )
    assert approvals.bot_waives(pr, loop) == {"issue", "evidence"}
    found, issues = approvals.gated("merge", pr, None, loop)
    assert found == [] and issues == []
    assert approvals.tracking_gaps(pr, issues, loop) == []
    assert approvals.proof_gaps(pr, None, loop) == ([], [])

    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "project", lambda: (None, loop))
    assert approvals.check("ready", 12) == 0


def test_bot_lane_waive_is_opt_in_per_requirement(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without `waive` (default) or with `waive: []`, both body checks refuse; waiving only one
    leaves the other enforced."""
    pr = _bot_pr("uv.lock")
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)

    for waive in (None, "[]"):
        loop = _policy(waive)
        assert approvals.bot_waives(pr, loop) == set()
        found, _ = approvals.gated("merge", pr, None, loop)
        assert NO_ISSUE in found and _no_evidence() in found
        monkeypatch.setattr(approvals, "project", lambda loop=loop: (None, loop))
        assert approvals.check("ready", 12) == 1

    issue_only = _policy("[issue]")
    found, _ = approvals.gated("merge", pr, None, issue_only)
    assert NO_ISSUE not in found and _no_evidence() in found
    monkeypatch.setattr(approvals, "project", lambda: (None, issue_only))
    assert approvals.check("ready", 12) == 1

    evidence_only = _policy("[evidence]")
    found, _ = approvals.gated("merge", pr, None, evidence_only)
    assert NO_ISSUE in found and _no_evidence() not in found
    monkeypatch.setattr(approvals, "project", lambda: (None, evidence_only))
    assert approvals.check("ready", 12) == 0


def test_bot_lane_waive_preserves_guardrails_and_risk(monkeypatch: pytest.MonkeyPatch) -> None:
    """Path, label, commit-author, move, risk, review-thread, linked-issue, and required-CI
    guardrails all remain enforced when `waive: [issue, evidence]` is set."""
    loop = _policy(
        "[issue, evidence]",
        extra="risk:\n  paths:\n    - pyproject.toml\nchecks:\n  required:\n    - ci-gate\n",
    )

    # 1. File outside `paths` loses the bot exemption and all waivers
    outside = _bot_pr("uv.lock", "src/app.py")
    assert approvals.bot_waives(outside, loop) == set()
    found, _ = approvals.gated("merge", outside, None, loop)
    assert NO_ISSUE in found and _no_evidence() in found

    # 2. `verify` label drops the exemption and all waivers
    labeled = _bot_pr("uv.lock", labels=["verify"])
    assert approvals.bot_waives(labeled, loop) == set()
    found, _ = approvals.gated("merge", labeled, None, loop)
    assert NO_ISSUE in found and _no_evidence() in found

    # 3. Foreign commit author drops the exemption and all waivers
    foreign = _bot_pr("uv.lock", commit_author="stranger")
    assert approvals.bot_waives(foreign, loop) == set()
    found, _ = approvals.gated("merge", foreign, None, loop)
    assert NO_ISSUE in found and _no_evidence() in found

    # 4. Moved/renamed file drops the exemption and all waivers
    monkeypatch.setattr(approvals, "moved_files", lambda _pull: ["uv.lock"])
    moved = _bot_pr("uv.lock")
    assert approvals.bot_waives(moved, loop) == set()
    monkeypatch.setattr(approvals, "moved_files", lambda _pull: [])

    # 5. Risk path still rates `high` (requires merge go) even when body checks are waived
    risky = _bot_pr("pyproject.toml")
    assert approvals.gated("merge", risky, None, loop)[0] == []
    rated = approvals.rating(risky, [], loop)
    assert rated.level == "high" and rated.merge == "go"

    # 6. `risk:high` label still rates `high`
    high_labeled = _bot_pr("uv.lock", labels=["risk:high"])
    assert approvals.rating(high_labeled, [], loop).level == "high"

    # 7. Unresolved review thread and CHANGES_REQUESTED still refuse
    threaded = _bot_pr("uv.lock", unresolved_threads=1)
    assert any("unresolved" in line for line in approvals.gated("merge", threaded, None, loop)[0])
    requested = _bot_pr("uv.lock", changes_requested=True)
    assert any(
        "requested changes" in line for line in approvals.gated("merge", requested, None, loop)[0]
    )

    # 8. If a bot PR does link an issue, that issue is still checked
    unapproved_issue = {
        "number": 99,
        "body": "spec body",
        "state": "OPEN",
        "repository": {"nameWithOwner": "owner/repo"},
        "labels": {"nodes": [{"name": approvals.NEEDS_OWNER}]},
        "comments": {"nodes": []},
        "timelineItems": {"nodes": []},
    }
    linked = _bot_pr("uv.lock", body="Closes #99", closing_issues=[unapproved_issue])
    with monkeypatch.context() as mp:
        mp.setattr(approvals, "adopted", lambda _issues, _loop: [unapproved_issue])
        found, _ = approvals.gated("merge", linked, None, loop)
        assert f"#99 waits for the owner ({approvals.NEEDS_OWNER})" in found

    # 9. Required CI checks still hold the merge in waits()
    waiting = approvals.waits(
        _bot_pr("uv.lock"), [], loop, checks=["required check `ci-gate` is pending"]
    )
    assert any("ci-gate" in line for line in waiting)


@pytest.mark.parametrize(
    ("waive_yaml", "expected"),
    [
        ("[verifier]", "bot.renovate[bot].waive` names verifier; it may name issue, evidence"),
        ("[issue, checks]", "bot.renovate[bot].waive` names checks; it may name issue, evidence"),
        ("true", "bot.renovate[bot].waive"),
        ("issue", "bot.renovate[bot].waive"),
        ("[123]", "bot.renovate[bot].waive"),
    ],
    ids=["unknown-verifier", "unknown-checks", "bool", "bare-str", "int-item"],
)
def test_bot_lane_waive_rejects_unknown_or_malformed_values(waive_yaml: str, expected: str) -> None:
    """Unknown or malformed `bot.<login>.waive` entries fail closed at policy load time."""
    with pytest.raises(approvals.Refused, match=expected.replace("[", r"\[").replace("]", r"\]")):
        approvals.settings(_policy(waive_yaml))
