"""A PR made under a session carries the session's link (#2825): `claim <issue>` writes it on the issue before any PR
exists (lead.md step 1 runs it: tests/test_loop_rule_registry.py, claim-issue), and, where the policy opts into sessions
(`loop.session_required`, #4287), `check session` / `check merge` fail an `Impl:` line that lacks it; a body with no
`Impl:` line fails either way."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals, approved, pull
from test_approvals import TRACKER, in_project, loop_md
from test_approvals_tracking_fail_closed import issue, tracked

TRACKING = True  # the harness's `untracked` stub leaves this module the real rules (#4287)

SERVER, LEAD = "https://example.test", "0123456789abcdef0123456789abcdef"
LINK = f"{SERVER}/c/{LEAD}"
LOOP = loop_md("verifier:\n  same_family: high\n")  # its verdict is from the author's own family

WITH_SESSION = f"## Evidence\n\nlog line\n\nImpl: cc/sonnet-5.5/? · Session: {LINK}\n"
WITHOUT_SESSION = "## Evidence\n\nlog line\n\nImpl: cc/sonnet-5.5/?\n"
NO_IMPL = "## Evidence\n\nlog line\n"


def test_claim_on_an_issue_with_no_pr_writes_the_assigned_record_with_the_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Acceptance 1: no PR is read, and the issue gets its claim and a Session line."""
    in_project(monkeypatch)
    monkeypatch.setenv("OMNIGENT_SESSION_LINK", LINK)
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, LOOP))
    monkeypatch.setattr(approvals, "viewer", lambda: "owner")
    monkeypatch.setattr(approvals, "issue_node", lambda _n: approved(1, "area:web", "kind:bug"))
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pytest.fail("read a PR"))
    posted: list[str] = []
    monkeypatch.setattr(approvals, "comment", lambda _n, body: posted.append(body))
    assert approvals.main(["claim", "1"]) == 0
    assert [approvals.machine(body) for body in posted] == [
        f"Assigned: @owner\nBy: claim\nSession: {LINK}\n"
    ]


@pytest.mark.parametrize(
    ("body", "fails"),
    [(WITHOUT_SESSION, True), (WITH_SESSION, False), (NO_IMPL, True)],
    ids=["no-session-part", "session-part", "no-impl-line"],
)
def test_check_session_fails_an_impl_line_with_no_session_part_where_sessions_are_required(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    body: str,
    fails: bool,
) -> None:
    pr = tracked(body)
    pr["closingIssuesReferences"]["nodes"] = [issue()]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "toplevel", lambda: Path("."))
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: True)
    monkeypatch.setattr(
        approvals, "session_tracking_gaps", lambda _pull, _issues: []
    )  # tracking_fail_closed's
    assert approvals.main(["check", "session", "7"]) == (1 if fails else 0)
    said = capsys.readouterr().out
    assert ("no session part" in said and "check build" in said) == (body == WITHOUT_SESSION)


@pytest.mark.parametrize(
    ("body", "fails"),
    [(WITHOUT_SESSION, True), (WITH_SESSION, False), (NO_IMPL, True)],
    ids=["no-session-part", "session-part", "no-impl-line"],
)
def test_check_merge_fails_on_the_same_bodies(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    required: list[str],
    body: str,
    fails: bool,
) -> None:
    in_project(monkeypatch)
    monkeypatch.setattr(approvals, "project", lambda: (TRACKER, LOOP))
    pr: dict[str, Any] = tracked(body, checks=(), files=("app.py",))
    pr["closingIssuesReferences"]["nodes"] = [issue()]
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "session_opted_in", lambda _loop: True)
    monkeypatch.setattr(
        approvals, "session_tracking_gaps", lambda _pull, _issues: []
    )  # tracking_fail_closed's
    assert approvals.main(["check", "merge", "7"]) == (1 if fails else 0)
    assert ("no session part" in capsys.readouterr().out) == (body == WITHOUT_SESSION)
    assert required == ["main"]


def test_an_impl_line_quoted_in_a_code_block_is_no_impl_line() -> None:
    """An example in a fenced block is not the PR's own signature, so it needs no session part."""
    body = "## Evidence\n\n```\nImpl: cc/sonnet-5.5/?\n```\n"
    assert approvals.session_gap(pull(body=body)) == []


@pytest.mark.parametrize(
    "line",
    [
        f"Impl: x · Session: {LINK[:-1]}",  # 31 hex
        f"Impl: x · Session: {SERVER}/c/{LEAD}0",  # 33 hex
        f"Impl: x · Session: {SERVER}/c/not-a-hex-id-not-a-hex-id-xxxxxxx",
        f"Impl: x\nSession: {LINK}",  # not on the Impl line
    ],
)
def test_a_malformed_or_misplaced_session_part_is_a_gap(line: str) -> None:
    assert approvals.session_gap(pull(body=f"## Evidence\n\n{line}\n"))
