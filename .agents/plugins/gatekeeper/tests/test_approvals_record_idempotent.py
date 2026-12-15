"""approvals.py: pushing a record origin already holds is success, one with other content stays refused (#4336)."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals, git_in

REAL_PUSH = approvals.push_record


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    origin, clone = tmp_path / "origin.git", tmp_path / "repo"
    git_in(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
    git_in(tmp_path, "clone", "-q", str(origin), str(clone))
    git_in(clone, "config", "user.email", "loop@example.com")
    git_in(clone, "config", "user.name", "loop")
    git_in(clone, "checkout", "-q", "-b", "main")
    (clone / "a.txt").write_text("a\n")
    git_in(clone, "add", "-A")
    git_in(clone, "commit", "-qm", "base")
    git_in(clone, "push", "-q", "-u", "origin", "main")
    monkeypatch.chdir(clone)
    monkeypatch.setattr(approvals, "push_record", REAL_PUSH)
    return clone


def record(repo: Path, **more: Any) -> dict[str, Any]:
    return {
        "head": git_in(repo, "rev-parse", "HEAD").strip(),
        "tree": git_in(repo, "rev-parse", "HEAD^{tree}").strip(),
        "command": "affected-tests --base main",
        "exit": 0,
        "env": {},
        "time": "2026-01-01T00:00:00Z",
        **more,
    }


def test_a_record_pushed_again_with_a_later_time_is_success(
    repo: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    first = approvals.push_record(record(repo))
    capsys.readouterr()
    second = approvals.push_record(record(repo, time="2026-01-01T00:00:09Z"))
    assert second == first
    assert "already in origin" in capsys.readouterr().out


def test_a_ref_holding_a_different_record_is_still_refused(repo: Path) -> None:
    approvals.push_record(record(repo))
    git_in(repo, "commit", "-q", "--allow-empty", "-m", "same tree, other head")
    other = record(repo, time="2026-01-01T00:00:09Z")
    with pytest.raises(subprocess.CalledProcessError):
        approvals.push_record(other)
