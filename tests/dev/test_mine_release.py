"""Unit and git-backed CLI tests for ``dev/release/mine_release.py``."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml

from dev.release import mine_release

REPO_ROOT = Path(__file__).resolve().parents[2]


def _git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _init_git_repo(repo: Path, version: str = "0.23.0.dev0") -> str:
    _git(repo, "init")
    _git(repo, "config", "user.name", "Test Author")
    _git(repo, "config", "user.email", "test@example.com")
    (repo / "pyproject.toml").write_text(
        f'[project]\nname = "example"\nversion = "{version}"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "feat: initial commit (#100)")
    return _git(repo, "rev-parse", "HEAD")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0.23.0.dev0", "0.23.0"),
        ("0.23.0", "0.23.0"),
        ("v0.23.0.dev0", "0.23.0"),
        ("0.24.1rc2", "0.24.1"),
        ("1.2.3a1", "1.2.3"),
        ("1.2.3b4", "1.2.3"),
        ("1.2.3.post1", "1.2.3"),
        ("2.0.0+local.1", "2.0.0"),
        ("  0.25.0.dev3  ", "0.25.0"),
    ],
)
def test_parse_upstream_base_version_valid(raw: str, expected: str) -> None:
    assert mine_release.parse_upstream_base_version(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "0.23", "abc", "0.23.0-mine.1", "0.23.0-unknown"],
)
def test_parse_upstream_base_version_invalid(raw: str) -> None:
    with pytest.raises(ValueError, match="Cannot parse upstream base version"):
        mine_release.parse_upstream_base_version(raw)


def test_read_upstream_base_version_from_repo_pyproject() -> None:
    base = mine_release.read_upstream_base_version(REPO_ROOT / "pyproject.toml")
    parts = base.split(".")
    assert len(parts) == 3
    assert all(part.isdigit() for part in parts)


def test_read_upstream_base_version_missing_fields(tmp_path: Path) -> None:
    pyproject = tmp_path / "pyproject.toml"
    pyproject.write_text("[tool.example]\nfoo = 1\n", encoding="utf-8")
    with pytest.raises(ValueError, match=r"Missing \[project\]"):
        mine_release.read_upstream_base_version(pyproject)

    pyproject.write_text('[project]\nname = "example"\n', encoding="utf-8")
    with pytest.raises(ValueError, match=r"Missing string \[project\]\.version"):
        mine_release.read_upstream_base_version(pyproject)


@pytest.mark.parametrize(
    ("tag", "expected"),
    [
        ("v0.23.0-mine.1-next", mine_release.MineTag("0.23.0", 1, True)),
        ("v0.23.0-mine.12", mine_release.MineTag("0.23.0", 12, False)),
        ("v0.23.0", None),
        ("v0.23.0rc1", None),
        ("v0.23.0-mine.0-next", None),
        ("v0.23.0-mine.01-next", None),
        ("engineering-v0.35.0-next", None),
    ],
)
def test_parse_mine_tag(tag: str, expected: mine_release.MineTag | None) -> None:
    assert mine_release.parse_mine_tag(tag) == expected


def test_compute_next_tag_initial_ignores_upstream_tags() -> None:
    plan = mine_release.compute_next_tag(
        upstream_base="0.23.0",
        existing_tags=["v0.22.0", "v0.23.0", "v0.23.0rc1"],
    )
    assert plan == mine_release.NextPlan(
        upstream_base="0.23.0",
        tag="v0.23.0-mine.1-next",
        previous_tag=None,
        already_tagged=False,
    )


def test_compute_next_tag_increments_numerically() -> None:
    plan = mine_release.compute_next_tag(
        upstream_base="0.23.0",
        existing_tags=[
            "v0.23.0-mine.1-next",
            "v0.23.0-mine.2-next",
            "v0.23.0-mine.9-next",
            "v0.23.0-mine.10-next",
            "v0.23.0-mine.9",
        ],
    )
    assert plan == mine_release.NextPlan(
        upstream_base="0.23.0",
        tag="v0.23.0-mine.11-next",
        previous_tag="v0.23.0-mine.10-next",
        already_tagged=False,
    )


def test_compute_next_tag_avoids_collision_with_orphan_stable_tag() -> None:
    plan = mine_release.compute_next_tag(
        upstream_base="0.23.0",
        existing_tags=["v0.23.0-mine.1-next", "v0.23.0-mine.2"],
    )
    assert plan == mine_release.NextPlan(
        upstream_base="0.23.0",
        tag="v0.23.0-mine.3-next",
        previous_tag="v0.23.0-mine.1-next",
        already_tagged=False,
    )


def test_compute_next_tag_resets_counter_on_upstream_bump() -> None:
    plan = mine_release.compute_next_tag(
        upstream_base="0.24.0",
        existing_tags=[
            "v0.23.0-mine.1-next",
            "v0.23.0-mine.5-next",
            "v0.23.0-mine.5",
        ],
    )
    assert plan == mine_release.NextPlan(
        upstream_base="0.24.0",
        tag="v0.24.0-mine.1-next",
        previous_tag="v0.23.0-mine.5-next",
        already_tagged=False,
    )


def test_compute_next_tag_skips_when_commit_already_tagged() -> None:
    plan = mine_release.compute_next_tag(
        upstream_base="0.23.0",
        existing_tags=["v0.23.0-mine.1-next", "v0.23.0-mine.2-next"],
        tags_on_commit=["v0.23.0-mine.2-next"],
    )
    assert plan == mine_release.NextPlan(
        upstream_base="0.23.0",
        tag="v0.23.0-mine.2-next",
        previous_tag="v0.23.0-mine.1-next",
        already_tagged=True,
    )


def test_resolve_stable_promotion_direct_commit_tag() -> None:
    plan = mine_release.resolve_stable_promotion(
        commit_tags=["v0.23.0-mine.3-next"],
        ancestor_tags=["v0.23.0-mine.1-next", "v0.23.0-mine.2-next", "v0.23.0-mine.3-next"],
        existing_tags=[
            "v0.23.0-mine.1-next",
            "v0.23.0-mine.1",
            "v0.23.0-mine.2-next",
            "v0.23.0-mine.3-next",
        ],
    )
    assert plan == mine_release.PromotionPlan(
        status="promote",
        upstream_base="0.23.0",
        next_tag="v0.23.0-mine.3-next",
        stable_tag="v0.23.0-mine.3",
        previous_stable_tag="v0.23.0-mine.1",
    )


def test_resolve_stable_promotion_idempotent_when_already_promoted() -> None:
    plan = mine_release.resolve_stable_promotion(
        commit_tags=["v0.23.0-mine.3-next", "v0.23.0-mine.3"],
        ancestor_tags=["v0.23.0-mine.1-next", "v0.23.0-mine.3-next"],
        existing_tags=["v0.23.0-mine.1", "v0.23.0-mine.3-next", "v0.23.0-mine.3"],
    )
    assert plan == mine_release.PromotionPlan(
        status="already_promoted",
        upstream_base="0.23.0",
        next_tag="v0.23.0-mine.3-next",
        stable_tag="v0.23.0-mine.3",
        previous_stable_tag="v0.23.0-mine.1",
    )


def test_resolve_stable_promotion_falls_back_to_latest_ancestor_next_tag() -> None:
    plan = mine_release.resolve_stable_promotion(
        commit_tags=[],
        ancestor_tags=[
            "v0.23.0-mine.9-next",
            "v0.23.0-mine.10-next",
            "v0.24.0-mine.1-next",
            "v0.23.0-mine.9",
        ],
        existing_tags=[
            "v0.23.0-mine.9-next",
            "v0.23.0-mine.9",
            "v0.23.0-mine.10-next",
            "v0.24.0-mine.1-next",
        ],
    )
    assert plan == mine_release.PromotionPlan(
        status="promote",
        upstream_base="0.24.0",
        next_tag="v0.24.0-mine.1-next",
        stable_tag="v0.24.0-mine.1",
        previous_stable_tag="v0.23.0-mine.9",
    )


def test_resolve_stable_promotion_no_next_tag() -> None:
    plan = mine_release.resolve_stable_promotion(
        commit_tags=["v0.23.0"],
        ancestor_tags=["v0.22.0", "v0.23.0"],
        existing_tags=["v0.22.0", "v0.23.0"],
    )
    assert plan == mine_release.PromotionPlan(
        status="no_next_tag",
        upstream_base=None,
        next_tag=None,
        stable_tag=None,
        previous_stable_tag=None,
    )


def test_format_release_notes_prerelease_and_stable() -> None:
    sha = "a" * 40
    next_notes = mine_release.format_release_notes(
        tag="v0.23.0-mine.2-next",
        upstream_base="0.23.0",
        commit_sha=sha,
        commits=["feat: first (#10)", "fix: second (#11)", "chore: third (#12)"],
        previous_tag="v0.23.0-mine.1-next",
        is_prerelease=True,
        repo="example/omnigent",
        max_commits=2,
    )
    assert "Pre-release (`-next`)" in next_notes
    assert "`0.23.0`" in next_notes
    assert "- feat: first (#10)" in next_notes
    assert "- ... and 1 more commit(s)" in next_notes
    assert (
        "https://github.com/example/omnigent/compare/v0.23.0-mine.1-next...v0.23.0-mine.2-next"
        in next_notes
    )

    stable_notes = mine_release.format_release_notes(
        tag="v0.23.0-mine.2",
        upstream_base="0.23.0",
        commit_sha=sha,
        commits=["feat: first (#10)"],
        previous_tag="v0.23.0-mine.1",
        is_prerelease=False,
        promoted_from="v0.23.0-mine.2-next",
        run_url="https://github.com/example/omnigent/actions/runs/42",
        repo="example/omnigent",
    )
    assert "Stable release" in stable_notes
    assert "**Promoted from:** `v0.23.0-mine.2-next`" in stable_notes
    assert "https://github.com/example/omnigent/actions/runs/42" in stable_notes


def test_cli_end_to_end_lifecycle(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    commit_1 = _init_git_repo(repo, version="0.23.0.dev0")

    notes_1 = tmp_path / "notes1.md"
    gh_out_1 = tmp_path / "gh_out1.txt"
    assert (
        mine_release.main(
            [
                "plan-next",
                "--repo-root",
                str(repo),
                "--repo",
                "example/omnigent",
                "--notes-file",
                str(notes_1),
                "--github-output",
                str(gh_out_1),
            ]
        )
        == 0
    )
    data_1 = json.loads(capsys.readouterr().out)
    assert data_1 == {
        "already_tagged": False,
        "commit": commit_1,
        "previous_tag": None,
        "tag": "v0.23.0-mine.1-next",
        "upstream_base": "0.23.0",
    }
    assert "feat: initial commit (#100)" in notes_1.read_text(encoding="utf-8")
    assert "tag=v0.23.0-mine.1-next\n" in gh_out_1.read_text(encoding="utf-8")

    # Tag commit 1 and verify idempotency on re-run.
    _git(repo, "tag", "-a", "v0.23.0-mine.1-next", commit_1, "-m", "Release 1-next")
    assert mine_release.main(["plan-next", "--repo-root", str(repo)]) == 0
    data_1_again = json.loads(capsys.readouterr().out)
    assert data_1_again["already_tagged"] is True
    assert data_1_again["tag"] == "v0.23.0-mine.1-next"

    # Commit 2 gets incremented tag.
    (repo / "feature.txt").write_text("hello\n", encoding="utf-8")
    _git(repo, "add", "feature.txt")
    _git(repo, "commit", "-m", "feat: add feature (#101)")
    commit_2 = _git(repo, "rev-parse", "HEAD")

    notes_2 = tmp_path / "notes2.md"
    assert (
        mine_release.main(
            [
                "plan-next",
                "--repo-root",
                str(repo),
                "--repo",
                "example/omnigent",
                "--notes-file",
                str(notes_2),
            ]
        )
        == 0
    )
    data_2 = json.loads(capsys.readouterr().out)
    assert data_2["tag"] == "v0.23.0-mine.2-next"
    assert data_2["previous_tag"] == "v0.23.0-mine.1-next"
    assert "feat: add feature (#101)" in notes_2.read_text(encoding="utf-8")
    assert "feat: initial commit (#100)" not in notes_2.read_text(encoding="utf-8")
    _git(repo, "tag", "-a", "v0.23.0-mine.2-next", commit_2, "-m", "Release 2-next")

    # Add untagged commit 3; nightly green on commit 3 should promote ancestor tag at commit 2.
    (repo / "extra.txt").write_text("extra\n", encoding="utf-8")
    _git(repo, "add", "extra.txt")
    _git(repo, "commit", "-m", "chore: untagged follow-up (#102)")
    commit_3 = _git(repo, "rev-parse", "HEAD")

    stable_notes = tmp_path / "stable.md"
    gh_out_stable = tmp_path / "gh_out_stable.txt"
    assert (
        mine_release.main(
            [
                "plan-stable",
                "--repo-root",
                str(repo),
                "--commit",
                commit_3,
                "--repo",
                "example/omnigent",
                "--run-url",
                "https://github.com/example/omnigent/actions/runs/99",
                "--notes-file",
                str(stable_notes),
                "--github-output",
                str(gh_out_stable),
            ]
        )
        == 0
    )
    stable_data = json.loads(capsys.readouterr().out)
    assert stable_data == {
        "next_tag": "v0.23.0-mine.2-next",
        "previous_stable_tag": None,
        "stable_tag": "v0.23.0-mine.2",
        "status": "promote",
        "target_commit": commit_2,
        "tested_commit": commit_3,
        "upstream_base": "0.23.0",
    }
    assert "Promoted from:** `v0.23.0-mine.2-next`" in stable_notes.read_text(encoding="utf-8")
    assert f"target_commit={commit_2}\n" in gh_out_stable.read_text(encoding="utf-8")

    # After creating stable tag, re-running plan-stable is idempotent.
    _git(repo, "tag", "-a", "v0.23.0-mine.2", commit_2, "-m", "Promote 2")
    assert mine_release.main(["plan-stable", "--repo-root", str(repo), "--commit", commit_3]) == 0
    stable_again = json.loads(capsys.readouterr().out)
    assert stable_again["status"] == "already_promoted"

    # Upstream base bump resets N to 1.
    (repo / "pyproject.toml").write_text(
        '[project]\nname = "example"\nversion = "0.24.0.dev0"\n',
        encoding="utf-8",
    )
    _git(repo, "add", "pyproject.toml")
    _git(repo, "commit", "-m", "chore: sync upstream 0.24.0 (#103)")
    assert mine_release.main(["plan-next", "--repo-root", str(repo)]) == 0
    bumped = json.loads(capsys.readouterr().out)
    assert bumped["tag"] == "v0.24.0-mine.1-next"
    assert bumped["previous_tag"] == "v0.23.0-mine.2-next"
    assert bumped["already_tagged"] is False


def _load_nightly_script():
    path = REPO_ROOT / ".claude/skills/engineering-loop/scripts/nightly.py"
    spec = importlib.util.spec_from_file_location("pack_nightly", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _moved_schedule(monkeypatch: pytest.MonkeyPatch, runs: list[dict]) -> tuple[str, list[str]]:
    nightly = _load_nightly_script()
    monkeypatch.setenv("GITHUB_REPOSITORY", "example/omnigent")
    monkeypatch.setenv("GITHUB_SHA", "a" * 40)
    monkeypatch.setenv("GITHUB_REF_NAME", "mine")
    monkeypatch.setenv(
        "GITHUB_WORKFLOW_REF",
        "example/omnigent/.github/workflows/fork-nightly.yml@refs/heads/mine",
    )
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    paths: list[str] = []

    def api(path: str) -> dict:
        paths.append(path)
        # the forge applies the status filter; a red or cancelled run is never returned for it
        return {"workflow_runs": runs if "status=success" in path else []}

    args = nightly.argparse.Namespace(mode="schedule")
    assert nightly.moved(args, api) == 0
    return "skip", paths


def test_fork_nightly_skip_reads_only_green_scheduled_runs_of_this_commit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    green = {"head_sha": "a" * 40, "html_url": "https://example.test/runs/1"}
    _, paths = _moved_schedule(monkeypatch, [green])
    assert "Skipped" in capsys.readouterr().out
    assert "fork-nightly.yml/runs?event=schedule&branch=mine&status=success" in paths[0]

    # same commit, but the newest scheduled run is not green: nothing found, the suite runs
    _, paths = _moved_schedule(monkeypatch, [])
    captured = capsys.readouterr()
    assert "Running" in captured.out
    assert "forge read failed" not in captured.err
    assert len(paths) == 1

    # a green run of another commit (mine moved) does not count either
    moved_on = {"head_sha": "b" * 40, "html_url": "https://example.test/runs/2"}
    _moved_schedule(monkeypatch, [moved_on])
    assert "Running" in capsys.readouterr().out


def test_fork_nightly_suite_waits_on_the_skip_check() -> None:
    nightly = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/fork-nightly.yml").read_text(encoding="utf-8")
    )
    jobs = nightly["jobs"]
    # the verb lists workflow runs through the job token
    assert nightly["permissions"]["actions"] == "read"
    check = jobs["check"]
    assert check["if"] == "${{ github.event_name != 'push' }}"
    assert check["outputs"] == {"skip": "${{ steps.moved.outputs.skip }}"}
    (moved_step,) = [step for step in check["steps"] if step.get("id") == "moved"]
    assert moved_step["env"]["GITHUB_TOKEN"] == "${{ github.token }}"
    assert (
        moved_step["run"]
        == "python3 .claude/skills/engineering-loop/scripts/nightly.py moved schedule"
    )
    # a push run skips `check` and still runs the suite; a cancelled run stays cancellable
    full_suite = jobs["full-suite"]
    assert full_suite["needs"] == "check"
    assert full_suite["if"] == "${{ !cancelled() && needs.check.outputs.skip != 'true' }}"


def test_release_mine_workflow_matches_nightly_workflow() -> None:
    nightly = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/fork-nightly.yml").read_text(encoding="utf-8")
    )
    release = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/release-mine.yml").read_text(encoding="utf-8")
    )
    # PyYAML parses bare `on` key as boolean True under YAML 1.1.
    triggers = release[True]
    assert triggers["push"]["branches"] == ["mine"]
    assert triggers["workflow_run"]["workflows"] == [nightly["name"]]
    assert triggers["workflow_run"]["types"] == ["completed"]
    assert set(release["jobs"].keys()) == {"cut-next", "promote-stable"}
    for job in release["jobs"].values():
        assert job["runs-on"] == "ubuntu-24.04"
