"""The fork gate's flake recorder, ``.claude/skills/cloud-dev/record-flakes.sh``, on a stub ``gh``."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / ".claude/skills/cloud-dev/record-flakes.sh"
TEST = "tests/pkg/test_a.py::test_one"

GH_STUB = """#!/usr/bin/env python3
import json, os, sys
args = sys.argv[1:]
body = next((a[len("body=@"):] for a in args if a.startswith("body=@")), None)
with open(os.environ["GH_CALLS"], "a") as calls:
    calls.write(json.dumps({"args": args, "body": open(body).read() if body else None}) + "\\n")
if "--paginate" not in args:
    if os.environ.get("GH_FAILS"):
        sys.exit("HTTP 403: rate limit exceeded")
    print("https://github.example/o/r/issues/1")
"""


class Gate:
    """A checkout holding the red head, plus what one run of the recorder wrote."""

    def __init__(self, root: Path) -> None:
        self.repo = root / "repo"
        self.work = root
        self.repo.mkdir()
        gh = root / "bin" / "gh"
        gh.parent.mkdir()
        gh.write_text(GH_STUB)
        gh.chmod(0o755)
        self.git("init", "-q")
        self.red = self.commit({TEST.split("::")[0]: "a", "README.md": "one"})

    def git(self, *args: str) -> str:
        identity = ["-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        return subprocess.run(
            ["git", "-C", str(self.repo), *identity, *args],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, files: dict[str, str] | None = None) -> str:
        for name, text in (files or {}).items():
            path = self.repo / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-qm", "c", "--allow-empty")
        return self.git("rev-parse", "HEAD")

    def record(self, head: str, tests: list[str], **env: str) -> subprocess.CompletedProcess[str]:
        lines = [f"rerun-tests: flake candidate: {test}" for test in tests]
        (self.work / "rerun.log").write_text("\n".join([*lines, "rerun-tests: green: ok"]) + "\n")
        (self.work / "failed-tests.json").write_text('{"failed": []}')
        inherited = {k: v for k, v in os.environ.items() if k != "MAX_INDIVIDUAL_FLAKES"}
        return subprocess.run(
            ["bash", str(SCRIPT), str(self.work / "rerun.log"), str(self.work)],
            cwd=self.repo,
            capture_output=True,
            text=True,
            env={
                **inherited,
                "PATH": f"{self.work / 'bin'}{os.pathsep}{os.environ['PATH']}",
                "GH_CALLS": str(self.work / "calls"),
                "GITHUB_STEP_SUMMARY": str(self.work / "summary"),
                "GH_REPO": "o/r",
                "EARLIER_RUN": "https://github.example/run/1",
                "EARLIER_SHA": self.red,
                "THIS_RUN": "https://github.example/run/2",
                "HEAD_SHA": head,
                "PR": "5",
                **env,
            },
        )

    def calls(self) -> list[dict]:
        path = self.work / "calls"
        return (
            [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []
        )

    def writes(self) -> list[dict]:
        return [call for call in self.calls() if "--paginate" not in call["args"]]

    def titles(self) -> list[str]:
        return [
            a.removeprefix("title=")
            for call in self.writes()
            for a in call["args"]
            if a.startswith("title=")
        ]

    def summary(self) -> str:
        return (self.work / "summary").read_text()

    def unfiled(self) -> list[str]:
        return json.loads((self.work / "failed-tests.json").read_text())["failed"]


@pytest.fixture
def gate(tmp_path: Path) -> Gate:
    return Gate(tmp_path)


@pytest.mark.parametrize("files", [None, {"README.md": "two", "docs/x.md": "new"}])
def test_real_flake_across_two_heads_is_recorded(gate: Gate, files: dict[str, str] | None) -> None:
    head = gate.commit(files)
    assert head != gate.red

    result = gate.record(head, [TEST])

    assert result.returncode == 0, result.stdout + result.stderr
    assert gate.titles() == [f"Flaky: {TEST}"]


@pytest.mark.parametrize(
    "changed",
    [
        "conftest.py",
        "tests/conftest.py",
        "tests/fixtures/data.json",
        "tests/_helpers/host.py",
        "pyproject.toml",
        "uv.lock",
        "web/package-lock.json",
        "mise.toml",
        ".github/workflows/gate.yml",
        "pytest.ini",
        "setup.cfg",
        "tests/pkg/data/golden.txt",
    ],
)
def test_change_that_could_be_the_fix_files_nothing(gate: Gate, changed: str) -> None:
    result = gate.record(gate.commit({changed: "x"}), [TEST])

    assert result.returncode == 0, result.stdout + result.stderr
    assert gate.calls() == []
    assert changed in gate.summary()
    assert gate.unfiled() == []


def test_renamed_shared_file_counts_under_its_old_name(gate: Gate) -> None:
    gate.red = gate.commit({"conftest.py": "a fixture long enough to be seen as a rename\n"})
    gate.git("mv", "conftest.py", "notes.txt")

    gate.record(gate.commit(), [TEST])

    assert gate.calls() == []


@pytest.mark.parametrize("red", ["0" * 40, ""])
def test_unreadable_red_head_fails_closed(gate: Gate, red: str) -> None:
    result = gate.record(gate.commit(), [TEST], EARLIER_SHA=red)

    assert result.returncode == 0, result.stdout + result.stderr
    assert gate.calls() == []
    assert "nothing filed" in gate.summary()


def test_test_id_with_no_file_fails_closed_on_a_changed_head(gate: Gate) -> None:
    gate.record(gate.commit({"README.md": "two"}), ["tests.pkg.test_a::test_one"])

    assert gate.calls() == []


@pytest.mark.parametrize("count", [6, 20, 130])
def test_above_the_cap_files_one_aggregated_issue(gate: Gate, count: int) -> None:
    tests = [f"tests/pkg/test_a.py::test_{n:03}" for n in range(count)]

    result = gate.record(gate.commit(), tests)

    assert result.returncode == 0, result.stdout + result.stderr
    assert [call["args"][1] for call in gate.calls()] == ["repos/o/r/issues"]
    assert gate.titles() == [f"Flake batch: {count} tests passed on a rerun for #5"]
    body = gate.calls()[0]["body"]
    assert "<details>" in body
    assert [line for line in body.splitlines() if line.startswith("tests/")] == tests[:100]
    assert ("https://github.example/run/2" in body.split("</details>")[1]) == (count > 100)


def test_at_the_cap_files_each_test(gate: Gate) -> None:
    tests = [f"tests/pkg/test_a.py::test_{n}" for n in range(5)]

    gate.record(gate.commit(), tests)

    assert gate.titles() == [f"Flaky: {test}" for test in tests]


def test_cap_is_configurable(gate: Gate) -> None:
    tests = ["tests/pkg/test_a.py::x", "tests/pkg/test_a.py::y"]

    gate.record(gate.commit(), tests, MAX_INDIVIDUAL_FLAKES="1")

    assert gate.titles() == ["Flake batch: 2 tests passed on a rerun for #5"]


def test_failed_aggregated_call_never_requeues(gate: Gate) -> None:
    tests = [f"tests/pkg/test_a.py::test_{n}" for n in range(20)]

    result = gate.record(gate.commit(), tests, GH_FAILS="1")

    assert result.returncode == 0, result.stdout + result.stderr
    assert len(gate.writes()) == 1
    assert gate.unfiled() == []
    assert tests[-1] in gate.summary()
