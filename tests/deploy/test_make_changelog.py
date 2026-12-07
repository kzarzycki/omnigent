"""make-changelog.sh names each commit with its release tag for the host update banner."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy" / "docker" / "make-changelog.sh"

pytestmark = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def test_commits_carry_the_release_tag_stable_over_next(tmp_path: Path) -> None:
    """Stable beats -next; foreign tags and untagged commits get no version."""
    _git(tmp_path, "init", "-q")
    for title in ("fix: untagged", "feat: both tags", "fix: next only", "chore: foreign tag"):
        _git(tmp_path, "commit", "-q", "--allow-empty", "-m", title)
        if title == "feat: both tags":
            _git(tmp_path, "tag", "v0.24.0-mine.79-next")
            _git(tmp_path, "tag", "v0.24.0-mine.79")
        elif title == "fix: next only":
            _git(tmp_path, "tag", "v0.24.0-mine.80-next")
        elif title == "chore: foreign tag":
            _git(tmp_path, "tag", "v0.24.0")
    out = subprocess.run(
        ["bash", str(SCRIPT)], cwd=tmp_path, check=True, capture_output=True, text=True
    ).stdout
    commits = json.loads(out)["commits"]
    assert [(c["title"], c.get("version")) for c in commits] == [
        ("chore: foreign tag", None),
        ("fix: next only", "v0.24.0-mine.80-next"),
        ("feat: both tags", "v0.24.0-mine.79"),
        ("fix: untagged", None),
    ]
