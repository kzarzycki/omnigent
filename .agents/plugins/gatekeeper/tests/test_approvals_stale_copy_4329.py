"""gatekeeper.py: a copy whose record names differ from origin/main's refuses to write a record, so a stale cloud-env
copy cannot lose a green run under a ref main's gate-record never reads (#4329)."""

from __future__ import annotations

import importlib.util
import subprocess

import pytest
from approvals_harness import approvals, writers  # noqa: F401

PATH = approvals.GATEKEEPER_COPIES[0]
MAIN = 'RECORD_BRANCH = "refs/heads/loop-gate/{}"\nRECORD_REF = "refs/loop/gate/{}"\n'
OLD = 'RECORD_BRANCH = "refs/heads/loop-gate/{}"\nRECORD_REF = "refs/heads/loop-gate/{}"\n'


def main_has(monkeypatch: pytest.MonkeyPatch, text: str | None) -> None:
    def git(*args: str) -> str:
        if text is None or args[-1] != f"origin/main:{PATH}":
            raise subprocess.CalledProcessError(128, "git")
        return text

    monkeypatch.setattr(approvals, "git", git)
    monkeypatch.setattr(approvals, "forge", lambda *_a: "origin")
    monkeypatch.setattr(approvals, "default_branch", lambda: "main")
    monkeypatch.setattr(approvals, "toplevel", lambda: approvals.Path("."))


def test_a_copy_whose_names_match_mains_may_write(monkeypatch: pytest.MonkeyPatch) -> None:
    main_has(monkeypatch, MAIN)
    assert approvals.stale_copy() is None


def test_an_older_copy_refuses_and_names_both(monkeypatch: pytest.MonkeyPatch) -> None:
    main_has(monkeypatch, MAIN)
    monkeypatch.setattr(approvals.Path, "read_text", lambda _self: OLD)
    why = approvals.stale_copy()
    assert why and "default branch" in why and "gate-record" in why


def test_no_copy_in_main_refuses_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    main_has(monkeypatch, None)
    monkeypatch.setattr(approvals.Path, "read_text", lambda _self: OLD)
    assert approvals.stale_copy() is None


def test_push_record_refuses_before_pushing(monkeypatch: pytest.MonkeyPatch) -> None:
    # the harness stubs push_record on `approvals`, so the real one is read from a fresh load of the script
    spec = importlib.util.spec_from_file_location("approvals_real", approvals.__file__)
    real = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(real)
    pushed: list[str] = []
    monkeypatch.setattr(real, "stale_copy", lambda: "stale")
    monkeypatch.setattr(real, "record_commit", lambda _r: pushed.append("commit") or "x")
    record = {"tree": "a" * 40, "command": "mise run gate", "time": "2026-01-01T00:00:00Z"}
    with pytest.raises(real.Refused, match="stale"):
        real.push_record(record)
    assert pushed == []


def test_a_default_branch_other_than_main_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    # F2 of the pass-2 verdict: the branch name was hardcoded, so on `master` the guard passed in silence
    seen: list[str] = []

    def git(*args: str) -> str:
        seen.append(args[-1])
        return MAIN

    monkeypatch.setattr(approvals, "git", git)
    monkeypatch.setattr(approvals, "forge", lambda *_a: "upstream")
    monkeypatch.setattr(approvals, "default_branch", lambda: "master")
    monkeypatch.setattr(approvals, "toplevel", lambda: approvals.Path("."))
    monkeypatch.setattr(approvals.Path, "read_text", lambda _self: OLD)
    assert approvals.stale_copy()
    assert seen[0] == f"upstream/master:{PATH}"
