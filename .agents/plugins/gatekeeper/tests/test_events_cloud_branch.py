"""events.py in a cloud session: the event is also a branch the VM can push, and `read` takes either form (#1603)."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "loop_events_cloud",
    Path(__file__).resolve().parent.parent / "skills" / "gatekeeper" / "scripts" / "events.py",
)
events = importlib.util.module_from_spec(spec)
sys.modules["loop_events_cloud"] = events
spec.loader.exec_module(events)

BRANCH = "refs/heads/loop-event/lead/feat/x"
CLAUDE_BRANCH = "refs/heads/claude/loop-event/lead/feat/x"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout


@pytest.fixture
def clones(tmp_path: Path) -> tuple[Path, Path, Path]:
    bare = tmp_path / "origin.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    made = []
    for name in ("a", "b"):
        clone = tmp_path / name
        git(tmp_path, "init", "-q", str(clone))
        git(clone, "remote", "add", "origin", str(bare))
        made.append(clone)
    return bare, made[0], made[1]


def heads(bare: Path, pattern: str) -> list[str]:
    return git(bare, "for-each-ref", "--format=%(refname)", pattern).split()


def refuse_refs_loop(bare: Path) -> None:
    """Origin as a cloud session's proxy is: a push outside refs/heads/ is refused."""
    hook = bare / "hooks" / "pre-receive"
    hook.write_text(
        '#!/bin/sh\nwhile read old new ref; do case "$ref" in refs/heads/*) ;; *) exit 1;; esac; done\n'
    )
    hook.chmod(0o755)


def test_emit_pushes_the_ref_and_no_branch_where_origin_takes_it(
    clones: tuple[Path, Path, Path],
) -> None:
    """#2821: a host's event is the `refs/loop/` ref alone, so no branch list shows it."""
    bare, a, _ = clones
    commit = events.emit("lead", "feat/x", "waiting", cwd=a)
    assert git(bare, "rev-parse", "refs/loop/lead/feat/x").strip() == commit
    assert heads(bare, "refs/heads/") == []


def test_emit_falls_back_to_the_branch_where_origin_refuses_the_ref(
    clones: tuple[Path, Path, Path],
) -> None:
    bare, a, _ = clones
    refuse_refs_loop(bare)
    commit = events.emit("lead", "feat/x", "waiting", cwd=a)
    assert git(bare, "rev-parse", BRANCH).strip() == commit
    assert heads(bare, "refs/loop/") == []


def test_read_ignores_a_gate_record_under_refs_loop_gate(
    clones: tuple[Path, Path, Path],
) -> None:
    """#2821: a gate record is named `<tree>-<key>`, under the same prefix as the gate's events, and is no event."""
    bare, a, b = clones
    events.emit("gate", "feat/x", "ok", cwd=a)
    git(
        bare,
        "update-ref",
        f"refs/loop/gate/{'a' * 40}-{'b' * 12}",
        git(bare, "rev-parse", "refs/loop/gate/feat/x").strip(),
    )
    assert [e["branch"] for e in events.read(cwd=b)] == ["feat/x"]


def test_read_ignores_a_rerun_record_with_a_run_id_under_refs_loop_gate(
    clones: tuple[Path, Path, Path],
) -> None:
    """#3256: a rerun record is named `<tree>-<key>-<run id>`, and is no event either."""
    bare, a, b = clones
    events.emit("gate", "feat/x", "ok", cwd=a)
    sha = git(bare, "rev-parse", "refs/loop/gate/feat/x").strip()
    git(bare, "update-ref", f"refs/loop/gate/{'a' * 40}-{'b' * 12}-{'c' * 8}", sha)
    assert [e["branch"] for e in events.read(cwd=b)] == ["feat/x"]


def test_read_picks_up_a_branch_only_event(
    clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, a, b = clones
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    refuse_refs_loop(bare)  # the proxy takes only the branch
    events.emit("lead", "feat/x", "needs-owner", question="Which?\n", cwd=a)
    (got,) = events.read(cwd=b)
    assert (got["kind"], got["branch"], got["ref"], got["state"], got["question"]) == (
        "lead",
        "feat/x",
        "refs/loop/lead/feat/x",
        "needs-owner",
        "Which?\n",
    )
    assert git(b, "rev-parse", "refs/loop-remote/lead/feat/x").strip() == got["sha"]


def stale_event(clone: Path, state: str, at: str) -> str:
    """A parentless commit holding an event written at `at`, as a producer on another clock would have."""
    data = {"state": state, "seq": 1, "at": at, "beat_s": 300, "url": ""}
    blob = subprocess.run(
        ["git", "hash-object", "-w", "--stdin"],
        cwd=clone,
        input=json.dumps(data),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    tree = subprocess.run(
        ["git", "mktree"],
        cwd=clone,
        input=f"100644 blob {blob}\tevent.json\n",
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return subprocess.run(
        ["git", "commit-tree", "-m", "event", tree],
        cwd=clone,
        env={**os.environ, **events.IDENTITY},
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def test_the_newer_event_wins_when_both_forms_exist(
    clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, a, b = clones
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    events.emit("lead", "feat/x", "needs-owner", cwd=a)
    # the branch form is older than the ref form
    git(
        a,
        "push",
        "-q",
        "-f",
        "origin",
        f"{stale_event(a, 'waiting', '2000-01-01T00:00:00Z')}:{BRANCH}",
    )
    (got,) = events.read(cwd=b)
    assert got["state"] == "needs-owner"
    # and now newer
    git(a, "push", "-q", "-f", "origin", f"{stale_event(a, 'ok', '2999-01-01T00:00:00Z')}:{BRANCH}")
    (got,) = events.read(cwd=b)
    assert got["state"] == "ok"


def test_a_host_emit_is_unchanged(
    clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, a, b = clones
    monkeypatch.delenv("CLAUDE_CODE_REMOTE", raising=False)
    events.emit("lead", "feat/x", "waiting", cwd=a)
    assert heads(bare, "refs/heads/") == []
    assert heads(bare, "refs/loop/") == ["refs/loop/lead/feat/x"]
    (got,) = events.read(cwd=b)
    assert got["state"] == "waiting"


def test_clear_removes_the_branch_forms(
    clones: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    bare, a, _ = clones
    monkeypatch.setenv("CLAUDE_CODE_REMOTE", "true")
    events.emit("lead", "feat/x", "ok", cwd=a)
    sha = git(bare, "rev-parse", "refs/loop/lead/feat/x").strip()
    git(bare, "update-ref", BRANCH, sha)
    git(bare, "update-ref", CLAUDE_BRANCH, sha)  # the `claude/` prefix too
    events.clear("feat/x", cwd=a)
    assert heads(bare, "refs/heads/") == []
    assert heads(bare, "refs/loop/") == []
