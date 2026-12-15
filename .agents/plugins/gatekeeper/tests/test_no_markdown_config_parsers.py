"""#4039: the Markdown and `Key: value` config parsers are gone. The policy is .gatekeeper.yml (pure YAML) and the loop
config .agents/loop.yml, each read by one YAML loader, so no script holds a reader of `## Loop settings` blocks,
`## Settings`/`## Policy` fences, or loop.md's old lines, and none reads docs/agents/."""

from __future__ import annotations

import ast
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GATEKEEPER = ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts" / "gatekeeper.py"
OMNIGENT = ROOT / "omnigent" / "skills" / "omnigent-agents" / "scripts" / "omnigent_agent.py"
# every script that read a docs/agents/ file before #4039
READERS = [
    GATEKEEPER,
    OMNIGENT,
    ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts" / "acceptance.py",
    ROOT / "gatekeeper" / "skills" / "gatekeeper" / "scripts" / "events.py",
    ROOT / "github" / "skills" / "github-tracker" / "scripts" / "labels.py",
    ROOT / "github" / "skills" / "github-tracker" / "scripts" / "board.py",
    ROOT / "github" / "skills" / "github-tracker" / "scripts" / "issue.py",
    ROOT / "github" / "skills" / "github-tracker" / "scripts" / "issue_forms.py",
    ROOT / "loop" / "skills" / "engineering-loop" / "scripts" / "loop.py",
    ROOT / "loop" / "skills" / "engineering-loop" / "scripts" / "cloud_verifier.py",
    ROOT / "loop" / "skills" / "engineering-loop" / "scripts" / "one_shot.py",
    ROOT / "omnigent" / "skills" / "omnigent-agents" / "scripts" / "claude_environments.py",
    ROOT / "engineering-hooks" / "hooks" / "heavy_run_guard.py",
    ROOT / "engineering-hooks" / "hooks" / "hold_guard.py",
    ROOT / "engineering-hooks" / "hooks" / "push_merge_guard.py",
    ROOT / "chief-of-staff" / "skills" / "chief-of-staff" / "scripts" / "hygiene.py",
    ROOT / "tools" / "affected_tests.py",
    ROOT / "tools" / "timeouts_plugin.py",
]
# the names the old parsers went by, in gatekeeper.py and omnigent_agent.py
GONE_NAMES = (
    "FENCE_MARK",
    "loop_heads",
    "LOOP_HEAD",
    "LOOP_HEADING",
    "LOOP_BLOCK",
    "LOOP_LABELS",
    "LOOP_LINES",
    "LOOP_KEYS",
    "AFFECTED",
    "TEST_REPORT",
    "FULL_GATE",
    "legacy_placement",
    "legacy_cloud",
    "loop_migrate",
    "loop_block",
    "loop_setting",
    "loop_value",
    "project_line",
    "CLOUD_SETUP",
)


def names(path: Path) -> set[str]:
    """Every module-level name `path` defines: functions, classes and assigned names."""
    found: set[str] = set()
    for node in ast.parse(path.read_text()).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            found.add(node.name)
        elif isinstance(node, (ast.Assign, ast.AnnAssign)):
            for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                found |= {n.id for n in ast.walk(target) if isinstance(n, ast.Name)}
    return found


@pytest.mark.parametrize("path", [GATEKEEPER, OMNIGENT], ids=["gatekeeper", "omnigent_agent"])
def test_no_markdown_parser_is_left_by_name(path: Path) -> None:
    assert sorted(names(path) & set(GONE_NAMES)) == []


# Only the two existence-check path constants (#4188) may name legacy docs/agents/{gatekeeper,loop}.md
LEGACY_CONSTANTS = re.compile(
    r"LEGACY_(?:POLICY|GATEKEEPER)_FILES\s*=\s*\(\s*"
    r'Path\("docs/agents/gatekeeper\.md"\),\s*'
    r'Path\("docs/agents/loop\.md"\),?\s*'
    r"\)"
)


@pytest.mark.parametrize("path", READERS, ids=lambda p: p.name)
def test_no_script_reads_docs_agents_or_a_markdown_settings_heading(path: Path) -> None:
    code = path.read_text()
    stripped = LEGACY_CONSTANTS.sub("", code)
    assert "docs/agents" not in stripped and '"docs" / "agents"' not in stripped
    for heading in ("## Loop settings", "## Settings", "## Policy"):
        assert heading not in code, heading
    # no regex reading a loop.md line: `Affected tests:`, `Gate: full`, `Cloud worker:` ...
    for line in (
        "Affected tests:",
        "Test report:",
        "Gate: full",
        "Cloud worker:",
        "Cloud setup script:",
        "Gate cost:",
    ):
        assert not re.search(rf"re\.compile\([^)]*{re.escape(line)}", code), line


def test_the_loop_migrate_verb_is_gone() -> None:
    done = subprocess.run(
        [sys.executable, str(GATEKEEPER), "loop-migrate", "--help"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert done.returncode != 0 and "invalid choice: 'loop-migrate'" in done.stderr
    assert "loop-migrate" not in GATEKEEPER.read_text()
