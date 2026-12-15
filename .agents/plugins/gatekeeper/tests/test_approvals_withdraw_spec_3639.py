"""gatekeeper.py: `approve spec --withdraw` and `approve plan --withdraw` supersede approvals (#3639)."""

from __future__ import annotations

from typing import Any

import pytest
from approvals_harness import (
    HEAD,
    LOOP,
    add,
    approvals,
    lands,  # noqa: F401
    loop_md,
    pull,
    verdict_on,
    writers,  # noqa: F401
)

OWNER = "worker"
pytestmark = pytest.mark.usefixtures("writers")


def _issue_state(
    number: int = 1,
    body: str = "the spec",
    labels: list[str] | None = None,
    comments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "number": number,
        "body": body,
        "createdAt": "2026-01-01T00:00:00Z",
        "lastEditedAt": None,
        "author": {"login": OWNER},
        "labels": {"nodes": [{"name": name} for name in (labels or [])]},
        "comments": {"nodes": list(comments or [])},
        "timelineItems": {"nodes": []},
    }


def _wire_issue_store(
    monkeypatch: pytest.MonkeyPatch, state: dict[str, Any]
) -> dict[str, list[Any]]:
    log: dict[str, list[Any]] = {"minimized": []}
    counter = [0]

    def get_issue(num: int) -> dict[str, Any]:
        assert num == state["number"]
        return state

    def post_comment(num: int, body: str) -> None:
        assert num == state["number"]
        counter[0] += 1
        state["comments"]["nodes"].append(
            {
                "id": f"c-{counter[0]}",
                "body": body,
                "createdAt": f"2026-01-01T00:0{counter[0]}:00Z",
                "author": {"login": OWNER},
                "isMinimized": False,
                "viewerCanMinimize": True,
            }
        )

    def set_label(num: int, name: str, *, add: bool) -> None:
        assert num == state["number"]
        existing = [n["name"] for n in state["labels"]["nodes"]]
        if add and name not in existing:
            existing.append(name)
        elif not add and name in existing:
            existing.remove(name)
        state["labels"]["nodes"] = [{"name": n} for n in existing]

    def do_minimize(cid: str) -> None:
        log["minimized"].append(cid)
        for c in state["comments"]["nodes"]:
            if c["id"] == cid:
                c["isMinimized"] = True

    monkeypatch.setattr(approvals, "issue_node", get_issue)
    monkeypatch.setattr(approvals, "comment", post_comment)
    monkeypatch.setattr(approvals, "label", set_label)
    monkeypatch.setattr(approvals, "minimize", do_minimize)
    return log


def test_approve_spec_then_withdraw_blocks_check_build(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Approve spec -> check build passes -> withdraw -> check build refuses -> re-approve passes (#3639)."""
    state = _issue_state(
        1, body="## Problem\nx", labels=["kind:feature", "area:web", "needs-owner"]
    )
    log = _wire_issue_store(monkeypatch, state)
    policy = loop_md("")  # spec.auto off: owner spec approval required

    # 1. Approve spec
    assert approvals.main(["approve", "spec", "1"]) == 0
    label_names = {n["name"] for n in state["labels"]["nodes"]}
    assert "approved:spec" in label_names
    assert "needs-owner" not in label_names
    assert approvals.proofs("build", pull(), [state], policy) == []

    # 2. Withdraw spec approval
    capsys.readouterr()
    assert approvals.main(["approve", "spec", "1", "--withdraw"]) == 0
    assert "withdrawn" in capsys.readouterr().out.lower()
    label_names = {n["name"] for n in state["labels"]["nodes"]}
    assert "approved:spec" not in label_names
    assert "needs-owner" in label_names
    assert "c-1" in log["minimized"]
    assert any("Withdrawn: spec" in c["body"] for c in state["comments"]["nodes"])

    # 3. check build refuses (needs-owner wait + withdrawn record + missing approved:spec label)
    problems = approvals.proofs("build", pull(), [state], policy)
    assert any("withdrawn" in p.lower() for p in problems)
    assert any("approved:spec" in p for p in problems)
    assert any("needs-owner" in p for p in approvals.problems([state], None))

    # Even with labels manually restored without a fresh Approved: spec record, withdrawal still holds!
    state_toggled = {
        **state,
        "labels": {
            "nodes": [{"name": "kind:feature"}, {"name": "area:web"}, {"name": "approved:spec"}]
        },
    }
    problems_toggled = approvals.proofs("build", pull(), [state_toggled], policy)
    assert any("withdrawn" in p.lower() for p in problems_toggled)

    # 4. Re-approving after withdrawal restores passing state and minimizes the withdrawal comment
    assert approvals.main(["approve", "spec", "1"]) == 0
    assert "c-2" in log["minimized"]
    assert approvals.proofs("build", pull(), [state], policy) == []

    # 5. Editing the spec after re-approval reports a stale spec, not a withdrawal
    edited = {**state, "body": "## Problem\nedited after re-approval"}
    edited_problems = approvals.proofs("build", pull(), [edited], policy)
    assert any("for its current spec" in p for p in edited_problems)
    assert not any("withdrawn" in p.lower() for p in edited_problems)


def test_approve_plan_then_withdraw_blocks_check_build(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """approve plan --withdraw posts Withdrawn: plan, removes approved:plan, restores needs-owner (#3639)."""
    plan_comment = {
        "id": "p-0",
        "body": "## Plan\n\nStep 1: do the thing.",
        "createdAt": "2026-01-01T00:00:10Z",
        "lastEditedAt": None,
        "author": {"login": OWNER},
        "isMinimized": False,
        "viewerCanMinimize": False,
    }
    state = _issue_state(
        2,
        body="## Spec\nx",
        labels=["kind:bug", "area:web", "size:S", "needs-owner"],
        comments=[plan_comment],
    )
    _wire_issue_store(monkeypatch, state)
    policy = add(loop_md("spec:\n  auto: true\n"), "plan", "always: true\n")

    assert approvals.main(["approve", "spec", "2"]) == 0
    assert approvals.main(["approve", "plan", "2"]) == 0
    assert approvals.proofs("build", pull(), [state], policy) == []

    assert approvals.main(["approve", "plan", "2", "--withdraw"]) == 0
    label_names = {n["name"] for n in state["labels"]["nodes"]}
    assert "approved:plan" not in label_names
    assert "needs-owner" in label_names
    assert any("Withdrawn: plan" in c["body"] for c in state["comments"]["nodes"])

    problems = approvals.proofs("build", pull(), [state], policy)
    assert any("withdrawn" in p.lower() for p in problems)
    assert any("approved:plan" in p for p in problems)


def test_bot_and_non_approver_withdrawn_comments_are_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither a bot nor a non-approver user posting `Withdrawn: spec|plan` can revoke an approval."""
    plan_comment = {
        "id": "p-0",
        "body": "## Plan\n\nStep 1: do it.",
        "createdAt": "2026-01-01T00:00:10Z",
        "lastEditedAt": None,
        "author": {"login": OWNER},
        "isMinimized": False,
        "viewerCanMinimize": False,
    }
    state = _issue_state(
        1,
        body="the spec",
        labels=["kind:feature", "area:web", "size:S"],
        comments=[plan_comment],
    )
    _wire_issue_store(monkeypatch, state)
    policy = add(loop_md(""), "plan", "always: true\n")

    assert approvals.main(["approve", "spec", "1"]) == 0
    assert approvals.main(["approve", "plan", "1"]) == 0
    assert approvals.proofs("build", pull(), [state], policy) == []

    # Both a bot and an unprivileged human commenter ("stranger") attempt forged withdrawals
    state["comments"]["nodes"].extend(
        [
            {
                "id": "bot-spec",
                "body": approvals.fold("Withdrawn: spec", "bot", "By: owner\n"),
                "createdAt": "2026-01-01T00:09:00Z",
                "author": {"login": "some-bot", "__typename": "Bot"},
                "isMinimized": False,
                "viewerCanMinimize": False,
            },
            {
                "id": "stranger-spec",
                "body": approvals.fold("Withdrawn: spec", "forged", "By: owner\n"),
                "createdAt": "2026-01-01T00:10:00Z",
                "author": {"login": "stranger", "__typename": "User"},
                "isMinimized": False,
                "viewerCanMinimize": False,
            },
            {
                "id": "stranger-plan",
                "body": approvals.fold("Withdrawn: plan", "forged", "By: owner\n"),
                "createdAt": "2026-01-01T00:11:00Z",
                "author": {"login": "stranger", "__typename": "User"},
                "isMinimized": False,
                "viewerCanMinimize": False,
            },
        ]
    )
    assert approvals.proofs("build", pull(), [state], policy) == []
    assert approvals.current(state, "spec", "spec", approvals.versions(state), "owner") is True
    assert (
        approvals.current(state, "plan", "plan", approvals.versions(plan_comment), "owner") is True
    )


def test_approve_spec_withdraw_refuses_closes_and_head(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """--closes and --head are rejected on `approve spec --withdraw`."""
    assert (
        approvals.main(
            [
                "approve",
                "spec",
                "1",
                "--withdraw",
                "--closes",
                "F1 of the pass-1 verdict on " + HEAD,
            ]
        )
        == 1
    )
    assert "--closes" in capsys.readouterr().out
    assert approvals.main(["approve", "spec", "1", "--withdraw", "--head", HEAD]) == 1
    assert "--head" in capsys.readouterr().out


def test_withdrawn_spec_approval_no_longer_closes_verdict_findings(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any, writers: Any
) -> None:
    """A `Withdrawn: spec` posted after an `Approved: spec --closes` revokes the closed finding too."""
    report = tmp_path / "claude.md"
    report.write_text(
        "Verifier: claude, pass 1\n\n## Criteria\n\n- c\n\n"
        "## Correctness\n\n"
        "### F1 (major) a.py:1: missing spec line\n\nbody\nBreaks: Acceptance line 1\n\n"
        f"Head: {HEAD}\nVERDICT: 0 blocker, 1 major, 0 minor\nSATISFIED: no\nRisk: low — whole diff\n"
    )
    sent: list[dict[str, Any]] = []
    monkeypatch.setattr(approvals, "diff_lines", lambda *_: {"a.py": [1]})
    monkeypatch.setattr(approvals, "post_review", lambda _pr, review: sent.append(review))
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pull())
    monkeypatch.setattr(approvals, "hand_over", lambda _n: None)
    assert approvals.verdict(7, report) == 0
    review = {
        **verdict_on(
            HEAD, "0 blocker, 1 major, 0 minor", satisfied="no", heading="Verifier (claude), pass 1"
        ),
        "body": sent[0]["body"],
        "comments": {"nodes": [{"body": c["body"]} for c in sent[0]["comments"]]},
        "submittedAt": "2026-01-01T00:30:00Z",
    }

    state = _issue_state(1, body="the spec", labels=["kind:bug", "area:web", "size:S"])
    _wire_issue_store(monkeypatch, state)
    assert (
        approvals.main(["approve", "spec", "1", "--closes", f"F1 of the pass-1 verdict on {HEAD}"])
        == 0
    )
    state["comments"]["nodes"][-1]["createdAt"] = "2026-01-01T01:00:00Z"
    pr = pull(reviews=(review,))
    # Before withdrawal: finding F1 is closed by the spec approval
    assert approvals.proofs("merge", pr, [state], LOOP) == []

    # Forged withdrawals by a bot or non-approver user cannot un-close F1
    state["comments"]["nodes"].extend(
        [
            {
                "id": "bot-withdraw",
                "body": approvals.fold("Withdrawn: spec", "bot", "By: owner\n"),
                "createdAt": "2026-01-01T01:15:00Z",
                "author": {"login": "some-bot", "__typename": "Bot"},
                "isMinimized": False,
                "viewerCanMinimize": False,
            },
            {
                "id": "stranger-withdraw",
                "body": approvals.fold("Withdrawn: spec", "forged", "By: owner\n"),
                "createdAt": "2026-01-01T01:30:00Z",
                "author": {"login": "stranger", "__typename": "User"},
                "isMinimized": False,
                "viewerCanMinimize": False,
            },
        ]
    )
    assert approvals.proofs("merge", pr, [state], LOOP) == []

    # After an approver's real withdrawal: F1 is no longer closed
    assert approvals.main(["approve", "spec", "1", "--withdraw"]) == 0
    state["comments"]["nodes"][-1]["createdAt"] = "2026-01-01T02:00:00Z"
    # Even if labels are restored without a fresh Approved: spec, the withdrawn approval cannot close F1
    state["labels"]["nodes"] = [
        {"name": "kind:bug"},
        {"name": "area:web"},
        {"name": "size:S"},
        {"name": "approved:spec"},
    ]
    problems = approvals.proofs("merge", pr, [state], LOOP)
    assert any("not satisfied" in p for p in problems)
