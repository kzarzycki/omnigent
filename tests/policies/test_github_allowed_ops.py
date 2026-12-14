"""Tests for ``github_policy`` fine-grained ``allowed_ops``, ``deny_ops``, and ``read_repos``."""

from __future__ import annotations

import pytest

from omnigent.policies.builtins.github import github_policy
from omnigent.policies.registry import load_registry, validate_factory_params
from tests.policies.builtins.helpers import tool_call_event as tc

_WRITE_REPO = "example-org/app"
_READ_REPO = "example-org/reference"
_OTHER_REPO = "example-org/other"


def _sh(command: str, tool: str = "Bash") -> dict[str, object]:
    return tc(tool, {"command": command})


def _result(response: dict[str, object] | None) -> str:
    return "ALLOW" if response is None else str(response["result"])


def test_allowed_ops_and_deny_ops_on_shell_and_mcp() -> None:
    policy = github_policy(
        read_all=False,
        read_repos=[_WRITE_REPO, _READ_REPO],
        write_repos=[_WRITE_REPO],
        allowed_ops=["read", "create_issue", "comment_issue", "label_issue"],
        deny_ops=["merge_pr", "approve_pr", "push"],
    )

    # Allowed reads and issue ops.
    assert _result(policy(_sh(f"gh issue list --repo {_WRITE_REPO}"))) == "ALLOW"
    assert _result(policy(_sh(f"gh issue create --repo {_WRITE_REPO} --title Bug"))) == "ALLOW"
    assert _result(policy(_sh(f"gh issue comment 12 --repo {_WRITE_REPO} --body hi"))) == "ALLOW"
    assert (
        _result(policy(_sh(f"gh issue edit 12 --repo {_WRITE_REPO} --add-label bug"))) == "ALLOW"
    )
    assert (
        _result(policy(tc("mcp__github__create_issue", {"owner": "example-org", "repo": "app"})))
        == "ALLOW"
    )
    assert (
        _result(
            policy(tc("mcp__github__add_issue_comment", {"owner": "example-org", "repo": "app"}))
        )
        == "ALLOW"
    )

    # Denied ops via shell (even without --repo).
    assert _result(policy(_sh("gh pr merge 42"))) == "DENY"
    assert _result(policy(_sh(f"gh pr merge 42 --repo {_WRITE_REPO}"))) == "DENY"
    assert _result(policy(_sh("gh pr review 42 --approve"))) == "DENY"
    assert _result(policy(_sh("gh pr review 42 -a"))) == "DENY"
    assert _result(policy(_sh("git push origin main"))) == "DENY"
    assert _result(policy(_sh("git push --delete origin feature"))) == "DENY"
    assert _result(policy(_sh(f"git push https://github.com/{_WRITE_REPO}.git main"))) == "DENY"

    # Unclassified mutating ops (e.g. issue close or title edit) are denied under allowed_ops.
    assert _result(policy(_sh(f"gh issue close 12 --repo {_WRITE_REPO}"))) == "DENY"
    assert (
        _result(policy(_sh(f"gh issue edit 12 --repo {_WRITE_REPO} --title hijacked"))) == "DENY"
    )

    # Decoy CommandLine cannot bypass enforcement.
    decoy_event = tc(
        "run_command",
        {
            "command": f"gh issue list --repo {_WRITE_REPO}",
            "CommandLine": "git push origin main",
        },
    )
    assert _result(policy(decoy_event)) == "DENY"

    # Denied ops via MCP.
    assert (
        _result(
            policy(
                tc(
                    "mcp__github__merge_pull_request",
                    {"owner": "example-org", "repo": "app", "pull_number": 7},
                )
            )
        )
        == "DENY"
    )
    assert (
        _result(
            policy(
                tc(
                    "mcp__github__create_pull_request_review",
                    {"owner": "example-org", "repo": "app", "pull_number": 7, "event": "APPROVE"},
                )
            )
        )
        == "DENY"
    )


def test_deny_ops_takes_precedence_over_allowed_ops() -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        allowed_ops=["read", "merge_pr"],
        deny_ops=["merge_pr"],
    )
    assert _result(policy(_sh(f"gh pr merge 1 --repo {_WRITE_REPO}"))) == "DENY"


def test_read_repos_allows_reads_and_denies_writes() -> None:
    policy = github_policy(
        read_all=False,
        read_repos=[_READ_REPO],
        write_repos=[_WRITE_REPO],
        allowed_ops=["read", "create_issue"],
    )

    # Read-only repo: reads allowed, writes denied.
    assert _result(policy(_sh(f"gh pr view 1 --repo {_READ_REPO}"))) == "ALLOW"
    assert (
        _result(
            policy(
                tc("mcp__github__get_file_contents", {"owner": "example-org", "repo": "reference"})
            )
        )
        == "ALLOW"
    )
    assert _result(policy(_sh(f"gh issue create --repo {_READ_REPO} --title nope"))) == "DENY"
    assert (
        _result(
            policy(tc("mcp__github__create_issue", {"owner": "example-org", "repo": "reference"}))
        )
        == "DENY"
    )

    # Unlisted repo: reads denied.
    assert _result(policy(_sh(f"gh pr view 1 --repo {_OTHER_REPO}"))) == "DENY"


def test_edit_workflow_classification_shell_and_mcp() -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        allowed_ops=["read", "push"],
        deny_ops=["edit_workflow"],
    )
    assert (
        _result(
            policy(
                tc(
                    "mcp__github__create_or_update_file",
                    {
                        "owner": "example-org",
                        "repo": "app",
                        "path": ".github/workflows/ci.yml",
                    },
                )
            )
        )
        == "DENY"
    )
    assert _result(policy(_sh(f"gh workflow run ci.yml --repo {_WRITE_REPO}"))) == "DENY"


@pytest.mark.parametrize("param", ["allowed_ops", "deny_ops"])
@pytest.mark.parametrize("bad_ops", [["not_an_op"], ["read", "merge"], "read", [123]])
def test_invalid_ops_raise_value_error(param: str, bad_ops: object) -> None:
    with pytest.raises(ValueError, match=param):
        github_policy(**{param: bad_ops})  # type: ignore[arg-type]


def test_registry_schema_accepts_allowed_ops_and_deny_ops() -> None:
    load_registry()
    handler = "omnigent.policies.builtins.github.github_policy"
    assert (
        validate_factory_params(
            handler,
            {
                "read_all": False,
                "read_repos": [_READ_REPO],
                "write_repos": [_WRITE_REPO],
                "allowed_ops": ["read", "create_issue"],
                "deny_ops": ["merge_pr", "push"],
            },
        )
        is None
    )
    assert validate_factory_params(handler, {"allowed_ops": "read"}) is not None


@pytest.mark.parametrize(
    "command",
    [
        "gh api -X PUT repos/example-org/app/contents/a.txt -f message=m -f content=Zm9v",
        "gh api repos/example-org/app/git/refs -f ref=refs/heads/x -f sha=abc",
        "gh api -X PATCH repos/example-org/app/git/refs/heads/main -f sha=abc",
        "gh api repos/example-org/app/merges -f base=main -f head=x",
        "gh api repos/example-org/app/pulls/1/reviews --input body.json",
        (
            "gh api graphql -f "
            "query='mutation{mergePullRequest(input:{pullRequestId:\"1\"}){clientMutationId}}'"
        ),
        (
            "gh api graphql -f "
            "query='mutation{updatePullRequest(input:{pullRequestId:\"1\"}){clientMutationId}}'"
        ),
    ],
)
def test_deny_ops_without_allowed_ops_blocks_gh_api_equivalents(command: str) -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        deny_ops=["merge_pr", "approve_pr", "push"],
    )
    assert _result(policy(_sh(command))) == "DENY"


def test_deny_ops_delete_branch_blocks_gh_pr_merge_delete_branch() -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        allow_destructive=True,
        deny_ops=["delete_branch"],
    )
    assert _result(policy(_sh(f"gh pr merge 1 --delete-branch --repo {_WRITE_REPO}"))) == "DENY"


def test_deny_ops_approve_pr_blocks_mcp_create_pull_request_review() -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        deny_ops=["approve_pr"],
    )
    event = tc(
        "mcp__github__create_pull_request_review",
        {"owner": "example-org", "repo": "app", "pull_number": 7, "event": "APPROVE"},
    )
    assert _result(policy(event)) == "DENY"


def test_unparseable_gh_command_escalates_to_deny_under_deny_ops() -> None:
    policy = github_policy(
        write_repos=[_WRITE_REPO],
        deny_ops=["merge_pr"],
    )
    assert _result(policy(_sh(f"gh pr merge 1 -d --repo {_WRITE_REPO}"))) == "DENY"
