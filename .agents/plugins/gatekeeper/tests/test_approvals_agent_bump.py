"""gatekeeper.py: an agent-made pack bump gets the `bot.<name>` fast path by what it is, not by who committed it.

A cloud agent commits as `Claude <noreply@anthropic.com>`, and GitHub ties that address to an unrelated person's
account (`claude`), so the commits read as another account's push, not as no account, and the commit-author check
refused the exemption. Under a `branch` section a bump whose files are the released tag's byte for byte
(pin_target) needs no author check: only a writer pushes that branch, and the content is the release's."""

from __future__ import annotations

import re
from typing import Any

import pytest
from approvals_harness import approvals, pull
from test_approvals import LOOP, add, authored
from test_approvals_pin_bump import BLOB, OLD, TAGGED, VENDORED, bump, change

# the consumer's section: its sync writes `.claude/skills/` copies too, so its paths name them
PACK_BUMP = add(
    LOOP,
    "bot",
    "pack-bump:\n  branch: claude/ready-pack-bump-\n  paths:\n    - apm.yml\n    - apm.lock.yaml\n"
    '    - ".agents/**"\n    - ".claude/**"\n',
)
BRANCH = "claude/ready-pack-bump-engineering-v0.99.0"
# GitHub's REST and GraphQL name `Claude <noreply@anthropic.com>` as the user account `claude`, for author and committer
AGENT = ("claude", "claude")


def agent_bump(
    files: tuple[str, ...],
    *,
    commits: tuple[tuple[str | None, str | None], ...] = (AGENT,),
    branch: str = BRANCH,
    moved: tuple[str, ...] = (),
) -> dict[str, Any]:
    """The PR node of a pack bump a cloud agent pushed under the writer's token: `files` changed (`moved` among them
    renamed), each commit's author and committer account from `commits`."""
    pr = {
        **pull(files=files),
        "author": {"__typename": "User", "login": "writer"},
        "headRefName": branch,
    }
    for node in pr["files"]["nodes"]:
        if node["path"] in moved:
            node["changeType"] = "RENAMED"
    pr["authored"] = {"nodes": [authored(*by) for by in commits]}
    return pr


def test_the_agents_identity_is_another_account_so_only_the_content_proof_exempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The cause: the agent's commits name the `claude` account, not the PR's author nor no account. Before the fix
    this refused; now the released tag's files prove the bump."""
    files = bump(monkeypatch)
    assert approvals.exempt(agent_bump(files), PACK_BUMP)
    # the same bump by an account-less identity, as before, and by the PR's author
    assert approvals.exempt(agent_bump(files, commits=((None, None),)), PACK_BUMP)
    assert approvals.exempt(agent_bump(files, commits=(("writer", None),)), PACK_BUMP)


def test_without_the_content_proof_another_accounts_commit_still_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A vendored file that isn't the tag's, or a file no tag ships, leaves only the author check, which another
    account's commit fails."""
    wrong = bump(monkeypatch, blob="9" * 40)
    assert not approvals.exempt(agent_bump(wrong), PACK_BUMP)
    assert approvals.exempt(agent_bump(wrong, commits=((None, None),)), PACK_BUMP)
    hook = bump(monkeypatch, extra=(change(".agents/hooks/pre.sh"),))
    assert not approvals.exempt(agent_bump(hook), PACK_BUMP)


def test_the_content_proof_keeps_every_other_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    files = bump(monkeypatch)
    forked = agent_bump(files)
    forked["isCrossRepository"] = True  # a fork may name any branch
    assert not approvals.exempt(forked, PACK_BUMP)
    assert not approvals.exempt(agent_bump(files, branch="claude/ready-feature"), PACK_BUMP)
    labelled = agent_bump(files)
    labelled["labels"]["nodes"].append({"name": "verify"})
    assert not approvals.exempt(labelled, PACK_BUMP)
    # a login section names a bot by its account, so the proof never stands in for its commits
    login = add(
        LOOP,
        "bot",
        'pin-bot[bot]:\n  paths:\n    - apm.yml\n    - apm.lock.yaml\n    - ".claude/**"\n',
    )
    bot = {**agent_bump(files), "author": {"__typename": "Bot", "login": "pin-bot"}}
    assert not approvals.exempt(bot, login)
    assert approvals.exempt({**bot, "authored": {"nodes": [authored("pin-bot")]}}, login)
    # the section's paths still bound it: one that names no `.claude/` copy refuses them
    narrow = re.sub(r'\n *- "\.claude/\*\*"', "", PACK_BUMP)
    assert not approvals.exempt(agent_bump(files), narrow)


def test_a_rename_the_tag_makes_is_proven_and_one_unproven_still_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A release that moves a skill file shows as a rename; the tag proves it, so it no longer refuses the bump."""
    files = bump(monkeypatch, extra=(change(VENDORED, BLOB, "renamed", previous_filename=OLD),))
    shown = tuple(
        dict.fromkeys(path for path in files if path != OLD)
    )  # GraphQL gives the new path only
    assert approvals.exempt(agent_bump(shown, moved=(VENDORED,)), PACK_BUMP)
    # unproven, a rename refuses whoever committed it
    monkeypatch.setattr(approvals, "pin_target", lambda _pull: None)
    assert not approvals.exempt(
        agent_bump(shown, moved=(VENDORED,), commits=((None, None),)), PACK_BUMP
    )


@pytest.mark.parametrize("tag", ["engineering-v0.99.0-dev", "engineering-v0.99.0-next"])
def test_dev_and_next_pack_bumps_match_bot_pack_bump(
    monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    """#4275: a cloud pack-bump PR pinning a `-dev` or legacy `-next` tag matches `bot.pack-bump` via `pin_target`
    even when commits are attributed to `claude`."""
    files = bump(monkeypatch, ref=tag, tags={tag: TAGGED})
    pr = agent_bump(files, branch=f"claude/ready-pack-bump-{tag}")
    assert approvals.pin_target(pr) == tag
    assert approvals.exempt(pr, PACK_BUMP)
    assert approvals.proofs("merge", pr, [], PACK_BUMP) == []


def test_renovate_pack_bump_pinning_dev_tag_matches_bot_pack_bump(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#4275: a Renovate pack-bump PR pinning a `-dev` tag matches `pin_target` and `bot.pack-bump` (both login-based
    and branch-based Renovate configs)."""
    tag = "engineering-v0.99.0-dev"
    files = bump(monkeypatch, ref=tag, tags={tag: TAGGED})

    renovate_login = add(
        LOOP,
        "bot",
        'renovate[bot]:\n  paths:\n    - apm.yml\n    - apm.lock.yaml\n    - ".agents/**"\n    - ".claude/**"\n',
    )
    bot_pr = {
        **agent_bump(
            files, branch="renovate/agent-skills-engineering", commits=(("renovate", "renovate"),)
        ),
        "author": {"__typename": "Bot", "login": "renovate"},
    }
    assert approvals.pin_target(bot_pr) == tag
    assert approvals.exempt(bot_pr, renovate_login)
    assert approvals.proofs("merge", bot_pr, [], renovate_login) == []

    renovate_branch = add(
        LOOP,
        "bot",
        'pack-bump:\n  branch: renovate/\n  paths:\n    - apm.yml\n    - apm.lock.yaml\n    - ".agents/**"\n    - ".claude/**"\n',
    )
    branch_pr = agent_bump(files, branch="renovate/agent-skills-engineering")
    assert approvals.exempt(branch_pr, renovate_branch)
    assert approvals.proofs("merge", branch_pr, [], renovate_branch) == []


@pytest.mark.parametrize(
    "tag",
    [
        "engineering-v0.99.0-rc1",
        "engineering-v0.99.0-dev-evil",
        "engineering-v0.99.0-dev.1",
        "engineering-v0.99.0-beta",
        "research-v1.0.0-dev",
        "gatekeeper-v0.1.0-dev",
    ],
)
def test_malformed_or_non_pack_dev_tags_do_not_match(
    monkeypatch: pytest.MonkeyPatch, tag: str
) -> None:
    """#4275: suffixes outside `-dev`/`-next` and tags of other packs still fail `pin_target` and `bot.pack-bump`."""
    files = bump(monkeypatch, ref=tag, tags={tag: TAGGED})
    pr = agent_bump(files, branch=f"claude/ready-pack-bump-{tag}")
    assert approvals.pin_target(pr) is None
    assert not approvals.exempt(pr, PACK_BUMP)
