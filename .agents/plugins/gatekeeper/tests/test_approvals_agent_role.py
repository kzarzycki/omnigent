"""approvals.py: `approve` refuses when `AGENT_ROLE` is `land`, `worker` or `verifier` (#3104)."""

from __future__ import annotations

from typing import Any

import pytest
from approvals_harness import HEAD, approvals, loop_md, pull

ALL = loop_md("risk:\n  paths:\n    - .github/**\n")


def _stub_pr(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    pr = pull(files=(".github/ci.yml",))
    posted: list[str] = []
    monkeypatch.setattr(approvals, "pull_request", lambda _n: pr)
    monkeypatch.setattr(approvals, "comment", lambda _n, body: posted.append(body))
    monkeypatch.setattr(approvals, "base_policy", lambda _base, _loop: ALL)
    monkeypatch.setattr(approvals, "project", lambda: ("", ALL))
    return posted


@pytest.mark.parametrize("role", ["land", "worker", "verifier"])
@pytest.mark.parametrize(
    "argv",
    [
        ["approve", "merge", "7", "--head", HEAD],
        ["approve", "spec", "1"],
        ["approve", "breakglass", "7", "--head", HEAD, "--reason", "flake"],
    ],
)
def test_approve_refuses_disallowed_agent_roles_and_records_nothing(
    role: str,
    argv: list[str],
    monkeypatch: pytest.MonkeyPatch,
    hub: dict[str, list[dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted = _stub_pr(monkeypatch)
    monkeypatch.setenv("AGENT_ROLE", role)
    code = approvals.main(argv)
    out = capsys.readouterr().out
    assert code == 1
    assert role in out
    assert (posted, hub) == ([], {})


@pytest.mark.parametrize("role", [None, "lead"])
def test_approve_unchanged_when_agent_role_is_unset_or_allowed(
    role: str | None,
    monkeypatch: pytest.MonkeyPatch,
    hub: dict[str, list[dict[str, Any]]],
    capsys: pytest.CaptureFixture[str],
) -> None:
    posted = _stub_pr(monkeypatch)
    if role is None:
        monkeypatch.delenv("AGENT_ROLE", raising=False)
    else:
        monkeypatch.setenv("AGENT_ROLE", role)
    code = approvals.main(["approve", "merge", "7", "--head", HEAD])
    capsys.readouterr()
    assert code == 0
    assert len(posted) == 1
    assert f"Approved: merge\nBy: owner\nHead: {HEAD}" in posted[0]
    assert hub[HEAD][0]["state"] == "success"
