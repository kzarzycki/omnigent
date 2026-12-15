"""gatekeeper.py: re-approving an edited spec refreshes `approved:spec` and is no business of another session's
claim (#4330)."""

from __future__ import annotations

import pytest
from approvals_harness import approvals, writers  # noqa: F401
from test_approvals_withdraw_spec_3639 import _issue_state, _wire_issue_store

pytestmark = pytest.mark.usefixtures("writers")
CLAIM = {
    "id": "c-claim",
    "body": "Assigned: @owner\nBy: claim\nSession: https://omnigent.example/c/" + "b" * 32 + "\n",
    "createdAt": "2026-01-01T00:00:30Z",
    "author": {"login": "owner"},
    "isMinimized": False,
    "viewerCanMinimize": True,
}


def wired(monkeypatch: pytest.MonkeyPatch, labels: list[str], comments: list[dict] | None = None):
    state = _issue_state(1, body="## Problem\nx", labels=labels, comments=comments)
    _wire_issue_store(monkeypatch, state)
    calls: list[tuple[str, bool]] = []
    inner = approvals.label

    def watched(number: int, name: str, *, add: bool) -> None:
        calls.append((name, add))
        inner(number, name, add=add)

    monkeypatch.setattr(approvals, "label", watched)
    return state, calls


def test_re_approving_removes_then_re_adds_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    state, calls = wired(monkeypatch, ["kind:bug", "area:web", "approved:spec"])
    assert approvals.main(["approve", "spec", "1"]) == 0
    spec = [c for c in calls if c[0] == "approved:spec"]
    assert spec == [
        ("approved:spec", False),
        ("approved:spec", True),
    ]  # a new LabeledEvent dates it
    assert "approved:spec" in {n["name"] for n in state["labels"]["nodes"]}


def test_a_first_approval_only_adds_the_label(monkeypatch: pytest.MonkeyPatch) -> None:
    _, calls = wired(monkeypatch, ["kind:bug", "area:web", "needs-owner"])
    assert approvals.main(["approve", "spec", "1"]) == 0
    assert [c for c in calls if c[0] == "approved:spec"] == [("approved:spec", True)]


def test_another_sessions_claim_does_not_block_the_re_approval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_LINK", "https://omnigent.example/c/" + "a" * 32)
    state, _ = wired(monkeypatch, ["kind:bug", "area:web", "approved:spec"], [CLAIM])
    assert approvals.main(["approve", "spec", "1"]) == 0
    assert any(c["body"].startswith("Approved: spec") for c in state["comments"]["nodes"])


def test_adopting_an_approvers_label_leaves_their_label_event(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # F1 of the pass-1 verdict: `seen` marks an approval given on the tracker, whose label must stay as it is
    _, calls = wired(monkeypatch, ["kind:bug", "area:web", "approved:spec"])
    value = approvals.texted(approvals.spec_holder(approvals.issue_node(1)))
    assert approvals.approve("spec", 1, value) == 0
    assert [c for c in calls if c[0] == "approved:spec"] == [("approved:spec", True)]
