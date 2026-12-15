"""practice.test schema validation (gatekeeper.py & loop_config.py) and check setup's light PBT PR CI check (#4225)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest
from approvals_harness import approvals, gatekeeper_md, git_in

OMNIGENT_SCRIPTS = Path(__file__).parents[2] / "omnigent" / "skills" / "omnigent-agents" / "scripts"
if str(OMNIGENT_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(OMNIGENT_SCRIPTS))
import loop_config

UV_TASK = '[tasks."loop:approvals"]\nrun = "uv run .agents/skills/engineering-loop/scripts/approvals.py check merge"\n'


@pytest.fixture(autouse=True)
def fresh() -> None:
    for cached in (approvals.default_base, approvals.unbased, approvals.differs):
        if clear := getattr(cached, "cache_clear", None):
            clear()


def repo_with(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, files: dict[str, str]) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    git_in(repo, "init", "-q", "-b", "main")
    for name, text in files.items():
        (repo / name).parent.mkdir(parents=True, exist_ok=True)
        (repo / name).write_text(text)
    monkeypatch.chdir(repo)
    return repo


def run_setup(capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    code = approvals.main(["check", "setup"])
    return code, capsys.readouterr().out


@pytest.mark.parametrize(
    "yaml_val, expected",
    [
        ("property-testing", "property-testing"),
        ('"none"', "none"),
        ("none", "none"),
        ("external/heavy-pbt", "external/heavy-pbt"),
        ("[tdd, property-testing]", ["tdd", "property-testing"]),
    ],
)
def test_practice_test_accepts_string_none_and_non_empty_list(yaml_val: str, expected: Any) -> None:
    policy = gatekeeper_md(f"practice:\n  test: {yaml_val}\n")
    parsed = approvals.settings(policy)
    assert parsed["practice"]["test"] == expected
    loop_config.validate_gatekeeper({"practice": {"test": expected}}, ".gatekeeper.yml")


@pytest.mark.parametrize(
    "yaml_val, py_val",
    [
        ('""', ""),
        ('"   "', "   "),
        ("[]", []),
        ('[""]', [""]),
        ('["  "]', ["  "]),
        ("[tdd, 123]", ["tdd", 123]),
        ("123", 123),
        ("true", True),
        ("{skill: property-testing}", {"skill": "property-testing"}),
    ],
)
def test_practice_test_refuses_malformed_types_and_empty_values(yaml_val: str, py_val: Any) -> None:
    policy = gatekeeper_md(f"practice:\n  test: {yaml_val}\n")
    with pytest.raises(approvals.Refused, match=r"practice\.test"):
        approvals.settings(policy)
    with pytest.raises(loop_config.ConfigError, match=r"practice\.test"):
        loop_config.validate_gatekeeper({"practice": {"test": py_val}}, ".gatekeeper.yml")


def test_practice_test_refuses_null_in_gatekeeper() -> None:
    policy = gatekeeper_md("practice:\n  test: null\n")
    with pytest.raises(approvals.Refused, match=r"practice\.test"):
        approvals.settings(policy)


def test_practice_refuses_unknown_stage_naming_the_key() -> None:
    policy = gatekeeper_md("practice:\n  tests: property-testing\n")
    with pytest.raises(approvals.Refused, match=r"practice\.tests"):
        approvals.settings(policy)
    with pytest.raises(loop_config.ConfigError, match=r"practice\.bogus"):
        loop_config.validate_gatekeeper(
            {"practice": {"bogus": "property-testing"}}, ".gatekeeper.yml", strict=True
        )


@pytest.mark.parametrize(
    "workflow",
    [
        # No PBT override on PR CI (default `pr` profile)
        """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest
""",
        # Explicit deterministic `pr` profile on PR CI
        """name: ci
on: [pull_request, merge_group]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: pr
    steps:
      - run: uv run pytest --hypothesis-profile=pr
""",
        # Nightly workflow (schedule only) may run non-deterministic nightly profile
        """name: nightly
on:
  schedule:
    - cron: '0 3 * * *'
jobs:
  deep-pbt:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: nightly
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
        # Shared workflow gating nightly job on schedule event
        """name: ci
on:
  pull_request: {}
  schedule:
    - cron: '0 3 * * *'
jobs:
  pr-test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest
  nightly-test:
    if: github.event_name == 'schedule'
    runs-on: ubuntu-latest
    steps:
      - run: PBT_PROFILE=nightly uv run pytest --hypothesis-profile=nightly
""",
        # Step-level schedule-only guard
        """name: ci
on:
  pull_request: {}
  schedule:
    - cron: '0 3 * * *'
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest
      - if: github.event_name == 'schedule'
        run: uv run pytest --hypothesis-profile=nightly
""",
        # Event-selected GitHub Actions expression resolving to `pr` on PRs (F2)
        """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name == 'schedule' && 'nightly' || 'pr' }}
    steps:
      - run: uv run pytest
""",
        # Event-selected expression with `pull_request` branch first (F2)
        """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - env:
          HYPOTHESIS_PROFILE: ${{ github.event_name == 'pull_request' && 'pr' || 'nightly' }}
        run: uv run pytest
""",
        # Dynamic shell variable in run (F2)
        """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: HYPOTHESIS_PROFILE=$PROFILE uv run pytest
""",
        # Workflow-level nightly overridden by job-level `pr` (F4)
        """name: ci
on: pull_request
env:
  HYPOTHESIS_PROFILE: nightly
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: pr
    steps:
      - run: uv run pytest
""",
        # Compound non-PR guards (G1)
        """name: ci
on: [pull_request, schedule, workflow_dispatch]
jobs:
  nightly-or:
    if: github.event_name == 'schedule' || github.event_name == 'workflow_dispatch'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
  nightly-and:
    if: ${{ github.event_name == 'schedule' && github.repository == 'o/r' }}
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
  nightly-cron:
    if: github.event.schedule == '0 3 * * *'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
        # != 'pull_request' on [push, pull_request] without merge_group (G1 sibling)
        """name: ci
on: [push, pull_request]
jobs:
  push-only:
    if: github.event_name != 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
        # Inline event-selected expression in run: (G3)
        """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=${{ github.event_name == 'schedule' && 'nightly' || 'pr' }}
      - run: HYPOTHESIS_PROFILE=${{ github.event_name == 'schedule' && 'nightly' || 'pr' }} uv run pytest
""",
        # Parenthesized guards, reversed operands, inputs/!schedule ternaries, matrix pr, and step-scoped event narrowing (H1/H3/H4/H6)
        """name: ci
on: [pull_request, merge_group, schedule]
jobs:
  paren-guards:
    if: github.event_name == 'schedule' && (github.repository == 'a/b' || github.repository == 'c/d')
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
  paren-right:
    if: (github.ref == 'x' || github.ref == 'y') && github.event_name == 'schedule'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
  reversed-cmp:
    if: "'schedule' == github.event_name"
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
  pr-safe-exprs:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        profile: [pr]
    env:
      HYPOTHESIS_PROFILE: ${{ matrix.profile }}
    steps:
      - env:
          PBT_PROFILE: ${{ inputs.deep && 'nightly' || 'pr' }}
          FC_PROFILE: ${{ !github.event.schedule && 'pr' || 'nightly' }}
        run: uv run pytest
  step-narrowed-by-job:
    if: github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - if: github.event_name == 'merge_group'
        run: uv run pytest --hypothesis-profile=nightly
""",
    ],
)
def test_check_setup_passes_with_deterministic_pr_ci(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workflow: str,
) -> None:
    policy = gatekeeper_md("practice:\n  test: [tdd, property-testing]\n")
    repo_with(
        tmp_path,
        monkeypatch,
        {
            ".gatekeeper.yml": policy,
            "mise.toml": UV_TASK,
            ".github/workflows/ci.yml": workflow,
        },
    )
    code, out = run_setup(capsys)
    assert code == 0, out


@pytest.mark.parametrize(
    "workflow, expected_token",
    [
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on:
  pull_request: {}
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-seed=random
""",
            "--hypothesis-seed=random",
        ),
        (
            """name: ci
on: [push, merge_group]
env:
  HYPOTHESIS_PROFILE: verify
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=verify",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: PBT_PROFILE=nightly npm test
""",
            "PBT_PROFILE=nightly",
        ),
        # Quoted CLI flags and env assignments (F1)
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: HYPOTHESIS_PROFILE="nightly" uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: export HYPOTHESIS_PROFILE='nightly' && uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile='nightly'
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile "verify"
""",
            "--hypothesis-profile=verify",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-seed="random"
""",
            "--hypothesis-seed=random",
        ),
        # Non-narrowing `if:` still running on merge_group or pull_request (F3)
        (
            """name: ci
on: [pull_request, merge_group]
jobs:
  test:
    if: github.event_name != 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: [push, pull_request]
jobs:
  test:
    if: github.event_name == 'push' || github.event_name == 'pull_request'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        # Job-level env, step-level env, and pull_request_target (F5)
        (
            """name: ci
on: pull_request_target
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: nightly
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - env:
          PBT_PROFILE: nightly
        run: npm test
""",
            "PBT_PROFILE=nightly",
        ),
        # Expressions containing 'pr' that evaluate to 'nightly' on PR or merge_group (G2)
        (
            """name: ci
on: [pull_request, merge_group]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name != 'pull_request' && 'nightly' || 'pr' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name == 'pull_request' && 'nightly' || 'pr' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: [pull_request, merge_group]
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name == 'pull_request' && 'pr' || 'nightly' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        # Non-PR branch OR'd with unknown condition still runs on PR (G4)
        (
            """name: ci
on: [pull_request, push]
jobs:
  test:
    if: always() || github.event_name == 'push'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        # Non-ternary expressions resolving to nightly on PR (H1)
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    strategy:
      matrix:
        profile: [nightly]
    env:
      HYPOTHESIS_PROFILE: ${{ matrix.profile }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name != 'schedule' && 'nightly' || '' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.event_name != 'schedule' && 'nightly' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ 'nightly' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        # Negated / empty schedule guards still run on PRs (H2)
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    if: github.event.schedule != '0 3 * * *'
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    if: ${{ !github.event.schedule }}
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    if: github.event.schedule == ''
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    if: ${{ !(github.event_name == 'schedule') }}
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
""",
            "--hypothesis-profile=nightly",
        ),
        # Unknown / falsy ternary conditions picking nightly on PR (H3)
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ github.ref == 'refs/heads/main' && 'pr' || 'nightly' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        (
            """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    env:
      HYPOTHESIS_PROFILE: ${{ inputs.quick && 'pr' || 'nightly' }}
    steps:
      - run: uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
        # Quoted inline expressions in run: (H5)
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile="${{ github.event_name != 'schedule' && 'nightly' || 'pr' }}"
""",
            "--hypothesis-profile=nightly",
        ),
        (
            """name: ci
on: [pull_request, schedule]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: HYPOTHESIS_PROFILE="${{ github.event_name != 'schedule' && 'nightly' || 'pr' }}" uv run pytest
""",
            "HYPOTHESIS_PROFILE=nightly",
        ),
    ],
)
def test_check_setup_reports_non_deterministic_pr_ci_pbt_profile(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    workflow: str,
    expected_token: str,
) -> None:
    policy = gatekeeper_md("practice:\n  test: property-testing\n")
    repo_with(
        tmp_path,
        monkeypatch,
        {
            ".gatekeeper.yml": policy,
            "mise.toml": UV_TASK,
            ".github/workflows/ci.yml": workflow,
        },
    )
    code, out = run_setup(capsys)
    assert code == 1
    assert expected_token in out
    assert ".github/workflows/ci.yml" in out


@pytest.mark.parametrize(
    "practice_yaml", ["", "practice:\n  test: none\n", "practice:\n  test: tdd\n"]
)
def test_check_setup_skips_pbt_ci_check_when_pbt_not_configured(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    practice_yaml: str,
) -> None:
    policy = gatekeeper_md(practice_yaml or "spec:\n  auto: true\n")
    workflow = """name: ci
on: pull_request
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - run: uv run pytest --hypothesis-profile=nightly
"""
    repo_with(
        tmp_path,
        monkeypatch,
        {
            ".gatekeeper.yml": policy,
            "mise.toml": UV_TASK,
            ".github/workflows/ci.yml": workflow,
        },
    )
    code, out = run_setup(capsys)
    assert code == 0, out
