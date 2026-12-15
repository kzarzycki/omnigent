"""gatekeeper.py: a spec approval recorded inside Omnigent names the session that recorded it, the mark the
supervisor's build watch reads to leave a lead's own approved issue to it (#3970)."""

from __future__ import annotations

import re

import pytest
from approvals_harness import approvals, writers  # noqa: F401
from test_approvals_withdraw_spec_3639 import _issue_state, _wire_issue_store

pytestmark = pytest.mark.usefixtures("writers")
LINK = "https://omnigent.example/c/" + "a" * 32


def approve(monkeypatch: pytest.MonkeyPatch, link: str | None) -> str:
    state = _issue_state(1, body="## Problem\nx", labels=["kind:bug", "area:web", "needs-owner"])
    _wire_issue_store(monkeypatch, state)
    if link:
        monkeypatch.setenv("OMNIGENT_SESSION_LINK", link)
    assert approvals.main(["approve", "spec", "1"]) == 0
    [record] = [c["body"] for c in state["comments"]["nodes"]]
    return record


def test_an_approval_in_omnigent_names_its_session(monkeypatch: pytest.MonkeyPatch) -> None:
    record = approve(monkeypatch, LINK)
    assert record.startswith("Approved: spec")
    assert re.search(rf"^Session: {re.escape(LINK)}$", record, re.MULTILINE)
    assert approvals.parsed(record, "spec")["by"] == "owner"


def test_an_approval_outside_omnigent_names_none(monkeypatch: pytest.MonkeyPatch) -> None:
    assert "Session:" not in approve(monkeypatch, None)
