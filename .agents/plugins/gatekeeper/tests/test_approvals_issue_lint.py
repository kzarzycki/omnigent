"""`gatekeeper.py lint-issue` and the `issue_lint` policy block (#3928): a file, stdin, a live issue read through the
tracker port with its `spec_sha256` as `approve spec` names the spec, the sticky comment kept through the port, and the
schema's refusals. issue_lint.py's rules are test_issue_lint.py's."""

from __future__ import annotations

import io
import json
import subprocess
import sys
from typing import Any

import pytest
from approvals_harness import SCRIPTS, TRACKER, approvals, gatekeeper_md, issue, note

GOOD = """# Keep imported rows

## Problem

The importer drops rows.

## Solution

Keep them.

## Acceptance

### Before merge

- Rows survive an import. Check: `uv run pytest tests/test_import.py`

### After merge

none

## Out of Scope

- The exporter.
"""
LABELS = "kind:bug,area:web,size:S"


@pytest.fixture
def lint(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A project whose tracker knows area:web and whose policy a test sets (state["policy"]), with one issue, #9, on a
    tracker port that records each comment posted and each edit."""
    state: dict[str, Any] = {"policy": "", "posted": [], "edited": []}
    node = issue(9, "kind:bug", "area:web", "size:S", body=GOOD.split("\n", 2)[2])
    node |= {"title": "Keep imported rows", "createdAt": "2026-12-01T00:00:00Z"}
    state["node"] = node
    monkeypatch.setattr(
        approvals, "project", lambda: (TRACKER, approvals.Policy(gatekeeper_md(state["policy"])))
    )
    monkeypatch.setattr(approvals, "one_repo", lambda: None)
    monkeypatch.setattr(approvals, "issue_node", lambda n: state["node"])
    monkeypatch.setattr(
        approvals, "repo_settings", lambda: {"allow_auto_merge": None, "private": True}
    )

    # as the GitHub adapter posts: refused on a deny-list term, home and temp paths masked
    def post(n: int, body: str) -> None:
        approvals.denied(body)
        body = approvals.public(body)
        state["posted"].append((n, body))
        state["node"]["comments"]["nodes"].append(note(body))

    def edit(n: int, comment_id: str, body: str) -> None:
        approvals.denied(body)
        body = approvals.public(body)
        state["edited"].append((n, comment_id, body))
        for found in state["node"]["comments"]["nodes"]:
            if found["id"] == comment_id:
                found["body"] = body

    monkeypatch.setattr(approvals, "comment", post)
    monkeypatch.setattr(approvals, "edit_comment", edit)
    return state


def lint_file(tmp_path, text: str, *args: str) -> int:
    path = tmp_path / "issue.md"
    path.write_text(text)
    return approvals.main(["lint-issue", "--file", str(path), *args])


def test_a_file_is_linted_with_its_heading_as_the_title(lint, tmp_path, capsys) -> None:
    assert lint_file(tmp_path, GOOD, "--labels", LABELS) == 0
    assert capsys.readouterr().out.strip().endswith("(spec): 0 error(s), 0 warning(s)")
    assert lint_file(tmp_path, GOOD.replace("## Out of Scope", "## Later"), "--labels", LABELS) == 1
    out = capsys.readouterr().out
    assert "error SPEC-001: the spec lacks `## Out of Scope`" in out
    assert lint_file(tmp_path, GOOD, "--labels", "kind:bug,area:nowhere,size:S") == 1
    assert "LBL-001" in capsys.readouterr().out


def test_stdin_with_json_gives_the_stage_2_payload(lint, monkeypatch, capsys) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(GOOD))
    assert approvals.main(["lint-issue", "--stdin", "--json", "--labels", LABELS]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1 and data["item"] == "-" and data["ok"] is True
    # the body an issue made from the text would hold: the title line is the issue's title
    assert data["spec_sha256"] == approvals.issue_lint.sha256(GOOD.split("\n", 2)[2])
    assert data["labels"] == ["area:web", "kind:bug", "size:S"]


def test_strict_fails_on_a_warning(lint, tmp_path, capsys) -> None:
    one = "- Rows survive an import. Check: `uv run pytest tests/test_import.py`"
    two = "- One holds. Check: `mise run check-fast`\n- Two holds. Check: `mise run check-fast`"
    same = GOOD.replace(one, two)
    assert lint_file(tmp_path, same, "--labels", LABELS) == 0
    assert lint_file(tmp_path, same, "--labels", LABELS, "--strict") == 1
    assert "warning SPEC-006" in capsys.readouterr().out


def test_a_live_issue_names_its_spec_as_approve_spec_does(lint, capsys) -> None:
    spec = "> 🤖 AI\n## Spec\r\n\r\n" + GOOD.split("\n", 2)[2].replace("\n", "\r\n")
    lint["node"]["body"] = "Tool-owned body."
    lint["node"]["comments"]["nodes"].append(note(spec))
    assert approvals.main(["lint-issue", "9", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    holder = approvals.spec_holder(lint["node"])
    assert holder["body"] == spec
    assert "sha256 " + data["spec_sha256"] == approvals.texted(holder)
    assert data["spec_source"] == "comment" and data["item"] == 9 and data["ok"]


def test_post_comment_keeps_one_sticky_comment(lint, capsys) -> None:
    node = lint["node"]
    good = node["body"]
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 0
    assert lint["posted"] == [] and "sticky comment not posted (clean)" in capsys.readouterr().out
    node["body"] = good.replace("## Out of Scope", "## Later")
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert len(lint["posted"]) == 1 and approvals.issue_lint.is_sticky(lint["posted"][0][1])
    assert "sticky comment posted" in capsys.readouterr().out
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert len(lint["posted"]) == 1 and lint["edited"] == []
    assert "sticky comment unchanged" in capsys.readouterr().out
    node["body"] = good.replace("## Out of Scope", "## Later").replace("## Solution", "## Fix")
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert len(lint["edited"]) == 1 and "2 error(s)" in lint["edited"][0][2]
    node["body"] = good
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 0
    assert len(lint["posted"]) == 1 and len(lint["edited"]) == 2
    assert "passed" in lint["edited"][-1][2] and "sticky comment updated" in capsys.readouterr().out
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 0
    assert len(lint["edited"]) == 2


@pytest.mark.parametrize(
    "argv, said",
    [
        (["lint-issue"], "one of an issue number"),
        (["lint-issue", "9", "--stdin"], "one of an issue number"),
        (["lint-issue", "--stdin", "--post-comment"], "needs an issue number"),
    ],
)
def test_one_source_and_a_comment_only_on_an_issue(lint, capsys, argv, said) -> None:
    assert approvals.main(argv) == 1
    assert said in capsys.readouterr().out


def test_the_policy_reaches_the_rules(lint, tmp_path, capsys) -> None:
    lint["policy"] = (
        "signoff:\n  labels:\n    - area:ios\nissue_lint:\n  public_repo_hygiene: true\n"
    )
    text = GOOD + "\nLogs: /home/alice/run.log\n"
    assert lint_file(tmp_path, text, "--labels", LABELS) == 1
    out = capsys.readouterr().out
    assert "SPEC-004" in out and "HYG-002" in out
    lint["policy"] = "issue_lint:\n  exempt_kinds:\n    - bug\n"
    assert lint_file(tmp_path, text, "--labels", LABELS) == 0
    assert "exempt (kind:bug)" in capsys.readouterr().out


@pytest.mark.parametrize(
    "private, setting, flagged",
    [
        (False, "", True),
        (True, "", False),
        (False, "issue_lint:\n  public_repo_hygiene: false\n", False),
        (True, "issue_lint:\n  public_repo_hygiene: true\n", True),
    ],
)
def test_hygiene_holds_a_public_repos_issue_unless_the_policy_says(
    lint, monkeypatch, capsys, private, setting, flagged
) -> None:
    monkeypatch.setattr(
        approvals, "repo_settings", lambda: {"allow_auto_merge": None, "private": private}
    )
    lint["policy"] = setting
    lint["node"]["body"] += "\nLogs: /home/alice/run.log\n"
    assert approvals.main(["lint-issue", "9"]) == (1 if flagged else 0)
    assert ("HYG-002" in capsys.readouterr().out) is flagged


def test_since_leaves_an_older_issue_unlinted(lint, capsys) -> None:
    lint["policy"] = "issue_lint:\n  since: '2026-12-02'\n"
    lint["node"]["body"] = "TODO"
    assert approvals.main(["lint-issue", "9"]) == 0
    assert "(spec): exempt (since:2026-12-02)" in capsys.readouterr().out
    lint["policy"] = "issue_lint:\n  since: '2026-11-30'\n"
    assert approvals.main(["lint-issue", "9"]) == 1


def test_the_schema_types_issue_lint_and_fills_its_defaults() -> None:
    policy = approvals.Policy(
        gatekeeper_md(
            "issue_lint:\n  mode: warn\n  exempt_labels:\n    - bot\n  since: '2026-12-01'\n"
        )
    )
    found = approvals.issue_lint_settings(policy)
    assert (
        found["mode"] == "warn"
        and found["exempt_labels"] == ["bot"]
        and found["since"] == "2026-12-01"
    )
    assert found["require_after_merge"] is True and found["require_before_merge_checks"] is True
    assert found["require_signoff"] is False
    assert approvals.issue_lint_settings(None) == approvals.ISSUE_LINT_DEFAULTS | {
        "require_signoff": False
    }


@pytest.mark.parametrize(
    "block, said",
    [
        ("  mode: loud\n", "must be one of off, warn, enforce"),
        ("  require_after_merge: 'yes'\n", "must be"),
        ("  since: 2026-12-01\n", "must be"),
        ("  exempt_kind:\n    - bug\n", "did you mean .exempt_kinds."),
    ],
)
def test_the_schema_refuses_a_bad_value_or_a_near_typo(block: str, said: str) -> None:
    with pytest.raises(approvals.Refused, match=said):
        approvals.settings(approvals.Policy(gatekeeper_md("issue_lint:\n" + block)))


def test_an_unknown_key_is_said_and_dropped(capsys, monkeypatch) -> None:
    monkeypatch.setattr(approvals, "DEPRECATED", set())
    found = approvals.settings(approvals.Policy(gatekeeper_md("issue_lint:\n  colour: blue\n")))
    assert found["issue_lint"] == {} and "issue_lint.colour" in capsys.readouterr().err


def test_the_github_adapter_edits_a_comment_by_graphql_else_rest(monkeypatch) -> None:
    github = approvals.github
    calls: list[tuple[tuple[str, ...], str | None]] = []

    def gh(*args: str, data: str | None = None) -> str:
        calls.append((args, data))
        if args[:2] == ("api", "graphql"):
            raise subprocess.CalledProcessError(1, "gh", "", "HTTP 403: refused")
        return ""

    monkeypatch.setattr(github, "gh", gh)
    monkeypatch.setattr(github, "_rest_only", False)
    monkeypatch.setattr(github, "REFUSALS", ("HTTP 403",))
    monkeypatch.setattr(
        github,
        "rest_pages",
        lambda path: [{"id": 4, "node_id": "IC_a"}, {"id": 5, "node_id": "IC_b"}],
    )
    github.edit_comment(9, "IC_b", "new text")
    assert "updateIssueComment" in " ".join(calls[0][0]) and calls[0][1] == "new text"
    assert calls[1] == (
        (
            "api",
            "-X",
            "PATCH",
            "repos/{owner}/{repo}/issues/comments/5",
            "-F",
            "body=@-",
            "--silent",
        ),
        "new text",
    )
    with pytest.raises(approvals.Refused, match="no comment IC_z"):
        github.edit_comment(9, "IC_z", "x")


@pytest.mark.slow  # spawns a Python that loads the gatekeeper uncached, outside any checkout
def test_approvals_py_runs_lint_issue_outside_a_checkout(tmp_path) -> None:
    path = tmp_path / "issue.md"
    path.write_text(GOOD)
    ran = subprocess.run(
        [
            sys.executable,
            str(SCRIPTS / "approvals.py"),
            "lint-issue",
            "--file",
            str(path),
            "--labels",
            LABELS,
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert ran.returncode == 0, ran.stdout + ran.stderr
    assert "(spec): 0 error(s), 0 warning(s)" in ran.stdout


# ---- fix round 1


def test_a_grandfathered_issue_gives_the_json_payload(lint, capsys) -> None:
    lint["policy"] = "issue_lint:\n  since: '2026-12-02'\n"
    lint["node"]["body"] = "TODO"
    assert approvals.main(["lint-issue", "9", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["schema_version"] == 1 and data["item"] == 9 and data["ok"] is True
    assert data["exempt"] == "since:2026-12-02" and data["violations"] == []
    assert "sha256 " + data["spec_sha256"] == approvals.texted(approvals.spec_holder(lint["node"]))
    assert data["labels"] == ["area:web", "kind:bug", "size:S"] and data["stage"] == "spec"
    assert data["spec_source"] == "body" and "sections" in data and "signoff" in data


def test_an_issue_with_no_creation_date_is_linted_whatever_since_says(lint, capsys) -> None:
    lint["policy"] = "issue_lint:\n  since: '2026-12-02'\n"
    lint["node"]["body"] = "TODO"
    del lint["node"]["createdAt"]
    assert approvals.main(["lint-issue", "9"]) == 1
    assert "HYG-003" in capsys.readouterr().out


@pytest.mark.parametrize("where", ["title", "body", "spec comment"])
def test_post_comment_survives_a_deny_list_term_and_never_repeats_it(
    lint, tmp_path, monkeypatch, capsys, where: str
) -> None:
    listed = tmp_path / "deny"
    listed.write_text("acme-internal\n")
    monkeypatch.setenv("LOOP_DENY_LIST", str(listed))
    node = lint["node"]
    if where == "title":
        node["title"] = "Keep acme-internal rows"
    elif where == "body":
        node["body"] += "\nSee acme-internal.\n"
    else:
        node["comments"]["nodes"].append(
            note("## Spec\n\n" + node["body"] + "\nSee acme-internal.\n")
        )
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert "sticky comment posted" in capsys.readouterr().out
    posted = lint["posted"][0][1]
    assert (
        "acme-internal" not in posted and f"the {where} names a term from the deny list" in posted
    )


def test_post_comment_never_echoes_a_home_path_and_stays_idempotent(
    lint, monkeypatch, capsys
) -> None:
    monkeypatch.setattr(
        approvals, "repo_settings", lambda: {"allow_auto_merge": None, "private": False}
    )
    home = str(approvals.Path.home())
    lint["node"]["body"] += f"\nLogs: {home}/run.log and /home/alice/x, box.tail1.ts.net\n"
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    posted = lint["posted"][0][1]
    assert home not in posted and "/home/alice" not in posted and "ts.net" not in posted
    assert "(redacted)" in posted and "sticky comment posted" in capsys.readouterr().out
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert lint["edited"] == [] and "sticky comment unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("stored", ["crlf", "banner"])
def test_a_sticky_comment_stored_with_crlf_or_a_banner_is_unchanged(
    lint, capsys, stored: str
) -> None:
    lint["node"]["body"] = lint["node"]["body"].replace("## Out of Scope", "## Later")
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    kept = lint["node"]["comments"]["nodes"][-1]
    kept["body"] = (
        kept["body"].replace("\n", "\r\n") if stored == "crlf" else "> 🤖 AI\n\n" + kept["body"]
    )
    capsys.readouterr()
    assert approvals.main(["lint-issue", "9", "--post-comment"]) == 1
    assert lint["edited"] == [] and "sticky comment unchanged" in capsys.readouterr().out


@pytest.mark.parametrize("banner", ["> 🤖 AI\r\n## Spec\r\n\r\n", "> 🤖 AI (agent)\n## Spec\n\n"])
def test_a_crlf_or_extended_banner_spec_comment_names_the_spec_approve_spec_names(
    lint, capsys, banner: str
) -> None:
    body = GOOD.split("\n", 2)[2]
    spec = banner + (body.replace("\n", "\r\n") if "\r" in banner else body)
    lint["node"]["body"] = "Tool-owned body."
    lint["node"]["comments"]["nodes"].append(note(spec))
    assert approvals.main(["lint-issue", "9", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["spec_source"] == "comment"
    assert data["spec_sha256"] == approvals.issue_lint.sha256(spec)
    assert "sha256 " + data["spec_sha256"] == approvals.texted(approvals.spec_holder(lint["node"]))
