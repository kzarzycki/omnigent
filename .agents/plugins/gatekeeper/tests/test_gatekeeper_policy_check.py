"""#4364: `check policy` says at a session's start whether this pack reads the base's policy, which `land` reads too."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest
from test_legacy_layout_fail_closed import GATEKEEPER, init_repo


def policy(work: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(GATEKEEPER), "check", "policy"],
        cwd=work,
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize("with_origin", [True, False])
def test_a_legacy_layout_fails_at_the_start_with_the_migration_line(
    tmp_path: Path, with_origin: bool
) -> None:
    work = init_repo(tmp_path, {"docs/agents/gatekeeper.md": "# legacy\n"}, with_origin=with_origin)
    done = policy(work)
    assert done.returncode == 1, done.stdout + done.stderr
    assert done.stdout.startswith("policy: found legacy policy file(s) (docs/agents/gatekeeper.md)")
    assert "Migrate" in done.stdout


def test_a_policy_off_this_pack_s_schema_fails_naming_the_key(tmp_path: Path) -> None:
    work = init_repo(tmp_path, {".gatekeeper.yml": "loop:\n  cap: many\n"})
    done = policy(work)
    assert done.returncode == 1, done.stdout + done.stderr
    assert "policy: .gatekeeper.yml's `loop.cap` must be a whole number" in done.stdout


def test_the_base_s_policy_is_read_not_the_checkout_s(tmp_path: Path) -> None:
    work = init_repo(tmp_path, {".gatekeeper.yml": "loop:\n  cap: many\n"})
    (work / ".gatekeeper.yml").write_text("loop:\n  cap: 3\n")  # a fix not yet on the base
    assert policy(work).returncode == 1


@pytest.mark.parametrize(
    ("files", "said"),
    [
        (
            {".gatekeeper.yml": "loop:\n  cap: 3\n"},
            "policy: this pack reads the base's .gatekeeper.yml",
        ),
        ({"README.md": "hi\n"}, "policy: the base has no .gatekeeper.yml"),
    ],
)
def test_a_policy_this_pack_reads_passes(tmp_path: Path, files: dict[str, str], said: str) -> None:
    done = policy(init_repo(tmp_path, files))
    assert done.returncode == 0, done.stdout + done.stderr
    assert said in done.stdout
