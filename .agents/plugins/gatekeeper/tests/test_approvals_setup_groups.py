"""check setup's two groups of findings and the allow_auto_merge warning, one wording shared with policy.md."""

from __future__ import annotations

import re
from pathlib import Path

import github_adapter
import pytest
from approvals_harness import approvals, gatekeeper_md, git_in

POLICY_MD = Path(__file__).parents[1] / "skills" / "gatekeeper" / "policy.md"
YAML_POLICY = gatekeeper_md("spec:\n  auto: true\n")
TASK = '[tasks."loop:approvals"]\nrun = "uv run .agents/skills/engineering-loop/scripts/approvals.py check merge"\n'


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    root = tmp_path / "repo"
    root.mkdir(parents=True)
    (root / ".gatekeeper.yml").write_text(YAML_POLICY)
    (root / "mise.toml").write_text(TASK)
    monkeypatch.chdir(root)
    git_in(root, "init", "-q", "-b", "main")
    return root


def setup_with(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], settings: dict[str, object]
) -> tuple[int, str]:
    monkeypatch.setattr(approvals, "repo_settings", lambda: settings)
    code = approvals.main(["check", "setup"])
    return code, capsys.readouterr().out


def test_auto_merge_off_warns_under_the_github_group_and_keeps_the_exit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out = setup_with(monkeypatch, capsys, {"allow_auto_merge": False})
    assert code == 0
    lines = out.splitlines()
    group = lines.index(f"{approvals.GITHUB_GROUP}:")
    assert lines[group + 1].strip() == approvals.AUTO_MERGE_OFF


@pytest.mark.parametrize("on", [True, None])
def test_auto_merge_on_or_unread_prints_no_warning(
    on: bool | None,
    repo: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code, out = setup_with(monkeypatch, capsys, {"allow_auto_merge": on})
    assert code == 0 and approvals.AUTO_MERGE_OFF not in out and approvals.GITHUB_GROUP not in out


def test_policy_md_lists_both_groups_and_the_warning_text(repo: Path) -> None:
    text = POLICY_MD.read_text()
    section = text.split("## Where each setting lives", 1)[1].split("\n## ", 1)[0]
    for group in (approvals.GITHUB_GROUP, approvals.POLICY_GROUP):
        assert re.search(rf"^### {re.escape(group)}$", section, re.MULTILINE)
    assert approvals.AUTO_MERGE_OFF in section


def test_policy_md_section_names_every_schema_key() -> None:
    """The section the spec calls one place for every setting: a key added to SCHEMA without a line there fails here."""
    text = POLICY_MD.read_text()
    section = text.split("## Where each setting lives", 1)[1].split("\n## ", 1)[0]
    lists = {
        m[2]: m[3] for m in re.finditer(r"^- (`(\w+)\.(?:<\w+>\.)?`) (.*)$", section, re.MULTILINE)
    }
    # `levels` nests one level deeper than the rest: its leaves are `<level>.spec`, and the list line cannot name them
    leaves = [
        (name, key)
        for name, keys in approvals.SCHEMA.items()
        for key in (next(iter(keys.values())) if name == "levels" else keys)
    ]
    missing = [
        f"{name}.{key}"
        for name, key in leaves
        if not re.search(rf"{name}\.(<\w+>\.)?{key}\b", section)
        and f"`{key}`" not in lists.get(name, "")
    ]
    assert missing == []


def test_a_policy_refusal_prints_under_the_policy_group(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    (repo / ".gatekeeper.yml").write_text(gatekeeper_md("loop:\n  opt_out: true\n"))
    code, out = setup_with(monkeypatch, capsys, {"allow_auto_merge": True})
    lines = out.splitlines()
    group = lines.index(f"{approvals.POLICY_GROUP}:")
    assert code == 1 and "loop.opt_out" in lines[group + 1]


def test_a_refused_settings_read_prints_no_warning_and_keeps_the_exit(
    repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refused() -> dict[str, object]:
        raise approvals.Refused("no access")

    monkeypatch.setattr(approvals, "repo_settings", refused)
    code = approvals.main(["check", "setup"])
    assert code == 0 and approvals.GITHUB_GROUP not in capsys.readouterr().out


@pytest.mark.parametrize("answer", [{"allow_auto_merge": False}, {"allow_auto_merge": True}, {}])
def test_the_adapter_reads_allow_auto_merge_from_the_repo_endpoint(
    answer: dict[str, bool], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked: list[str] = []
    monkeypatch.setattr(github_adapter, "rest", lambda path: asked.append(path) or answer)
    assert github_adapter.repo_settings() == {
        "allow_auto_merge": answer.get("allow_auto_merge"),
        "private": answer.get("private"),
    }
    assert asked == ["repos/{owner}/{repo}"]
