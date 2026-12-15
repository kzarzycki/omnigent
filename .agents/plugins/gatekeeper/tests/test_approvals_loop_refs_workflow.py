"""`check setup` flags a GitHub consumer repo missing a `loop-refs.yml` workflow (#4152)."""

from __future__ import annotations

from pathlib import Path

import pytest
from approvals_harness import approvals, gatekeeper_md
from test_approvals_setup_check import POLICY, repo_with, run_setup

LOOP_REFS_FLOW = ".github/workflows/loop-refs.yml"
SHIPPED = Path(__file__).resolve().parents[1] / "skills" / "gatekeeper" / "loop-refs.yml"


def test_check_setup_warns_when_loop_refs_workflow_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = repo_with(tmp_path, monkeypatch, {POLICY: gatekeeper_md("spec:\n  auto: true\n")})
    code, out = run_setup(capsys)
    assert code == 0
    assert "loop-refs.yml" in out
    assert "refs/loop/" in out

    # An unrelated workflow (missing triggers or missing refs/loop/ move) still warns
    (repo / ".github" / "workflows").mkdir(parents=True, exist_ok=True)
    (repo / ".github" / "workflows" / "ci.yml").write_text(
        "on:\n  push:\n    branches: [main]\njobs:\n  test:\n    runs-on: ubuntu-latest\n"
        "    steps:\n      - run: echo refs/loop/ignored\n"
    )
    code, out = run_setup(capsys)
    assert code == 0 and "loop-refs.yml" in out

    (repo / ".github" / "workflows" / "partial.yml").write_text(
        "on:\n  push:\n    branches: [loop-gate/**, loop-event/**]\njobs:\n  noop:\n"
        "    runs-on: ubuntu-latest\n    steps:\n      - run: echo noop\n"
    )
    code, out = run_setup(capsys)
    assert code == 0 and "loop-refs.yml" in out

    (repo / LOOP_REFS_FLOW).write_text(SHIPPED.read_text())
    code, out = run_setup(capsys)
    assert code == 0
    assert "loop-refs.yml" not in out


def test_check_setup_skips_loop_refs_warning_for_non_github_forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    repo_with(tmp_path, monkeypatch, {POLICY: gatekeeper_md("spec:\n  auto: true\n")})
    real_settings = approvals.settings
    monkeypatch.setattr(
        approvals,
        "settings",
        lambda loop: {**real_settings(loop), "adapters": {"forge": "custom"}},
    )
    assert approvals.loop_refs_workflow_gap(tmp_path, "spec:\n  auto: true\n") is None
    code, out = run_setup(capsys)
    assert code == 0
    assert "loop-refs.yml" not in out
