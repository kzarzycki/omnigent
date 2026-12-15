"""#4188: gatekeeper fails closed when legacy docs/agents/{gatekeeper,loop}.md exists without .gatekeeper.yml."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts"
GATEKEEPER = SCRIPTS / "gatekeeper.py"


def git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout


def init_repo(tmp_path: Path, files: dict[str, str], *, with_origin: bool = True) -> Path:
    work = tmp_path / "work"
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    git(work, "config", "user.name", "t")
    git(work, "config", "user.email", "t@invalid")
    for rel, content in files.items():
        target = work / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content)
    git(work, "add", "-A")
    git(work, "commit", "-q", "--allow-empty", "-m", "init")
    if with_origin:
        origin = tmp_path / "origin.git"
        git(tmp_path, "init", "-q", "--bare", "-b", "main", str(origin))
        git(work, "remote", "add", "origin", str(origin))
        git(work, "push", "-q", "-u", "origin", "main")
        git(work, "remote", "set-head", "origin", "main")
    return work


@pytest.mark.parametrize(
    "legacy_file",
    ["docs/agents/gatekeeper.md", "docs/agents/loop.md"],
)
@pytest.mark.parametrize("with_origin", [True, False])
def test_check_setup_fails_closed_on_legacy_layout_without_gatekeeper_yml(
    tmp_path: Path, legacy_file: str, with_origin: bool
) -> None:
    work = init_repo(tmp_path, {legacy_file: "# legacy\n"}, with_origin=with_origin)
    done = subprocess.run(
        [sys.executable, str(GATEKEEPER), "check", "setup"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert legacy_file in out
    assert ".gatekeeper.yml" in out
    assert "Migrate" in out


def test_check_setup_allows_genuinely_ungated_repo(tmp_path: Path) -> None:
    work = init_repo(tmp_path, {"README.md": "hello\n"})
    done = subprocess.run(
        [sys.executable, str(GATEKEEPER), "check", "setup"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_check_setup_does_not_fail_migration_pr_adding_gatekeeper_yml(tmp_path: Path) -> None:
    """When origin/main still holds legacy docs/agents/gatekeeper.md without .gatekeeper.yml, a migration PR
    that adds .gatekeeper.yml and removes the legacy file is not falsely blocked."""
    work = init_repo(tmp_path, {"docs/agents/gatekeeper.md": "# legacy\n"})
    (work / "docs/agents/gatekeeper.md").unlink()
    (work / ".gatekeeper.yml").write_text("spec:\n  auto: true\n")
    done = subprocess.run(
        [sys.executable, str(GATEKEEPER), "check", "setup"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode == 0, done.stdout + done.stderr


def test_check_setup_fails_closed_in_no_checkout_clone(tmp_path: Path) -> None:
    """#4188: a --no-checkout clone of a legacy repo (no working-tree files) still fails closed."""
    init_repo(tmp_path, {"docs/agents/gatekeeper.md": "# legacy\n"}, with_origin=True)
    bare_clone = tmp_path / "no-checkout"
    git(tmp_path, "clone", "-q", "--no-checkout", str(tmp_path / "origin.git"), str(bare_clone))
    done = subprocess.run(
        [sys.executable, str(GATEKEEPER), "check", "setup"],
        cwd=bare_clone,
        capture_output=True,
        text=True,
        check=False,
    )
    out = done.stdout + done.stderr
    assert done.returncode == 1, out
    assert "docs/agents/gatekeeper.md" in out
    assert ".gatekeeper.yml" in out
