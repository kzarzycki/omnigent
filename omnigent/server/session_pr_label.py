"""The ``omni.pr`` label: the pull requests a session works on.

Its value is one reference or several joined by commas: ``owner/name#7`` for github.com, a
bare ``7`` in the session's own repository, or the PR's URL on any other host.
"""

from __future__ import annotations

import re
from urllib.parse import urlsplit

from omnigent.db.db_models import LABEL_VALUE_MAX_LEN
from omnigent.git_providers import ParsedPullRequest, resolve_pr_url
from omnigent.server.routes._host_worktree import WORKSPACE_REPO_LABEL_KEY
from omnigent.stores import ConversationStore
from omnigent.stores.conversation_store import read_fresh_conversation

PR_LABEL_KEY = "omni.pr"
REPO_LABEL_KEY = "omni.repo"
# Ends a list that had no room for another PR. It names none, so the list reads as incomplete.
_MORE = "..."
_WRITE_ATTEMPTS = 8
_REFERENCE = re.compile(r"(?:(?P<repo>[\w.-]+/[\w.-]+)?#)?(?P<number>[1-9]\d*)", re.ASCII)


def _references(value: str | None) -> list[str]:
    return [ref for ref in re.split(r"[,\s]+", value or "") if ref]


def _parse(reference: str, own_repo: str) -> ParsedPullRequest | None:
    if "://" in reference:
        return resolve_pr_url(reference)
    match = _REFERENCE.fullmatch(reference)
    if match is None:
        return None
    repo = match["repo"] or own_repo
    return resolve_pr_url(f"https://github.com/{repo}/pull/{match['number']}") if repo else None


def _own_repo(labels: dict[str, str]) -> str:
    return (labels.get(REPO_LABEL_KEY) or labels.get(WORKSPACE_REPO_LABEL_KEY) or "").strip()


def linked_pull_requests(labels: dict[str, str]) -> list[ParsedPullRequest] | None:
    """
    Every PR the session's label names.

    :param labels: The session's labels.
    :returns: The PRs, empty without a label; ``None`` when any reference can't be read or
        the list may have been cut at the label's length limit.
    """
    value = labels.get(PR_LABEL_KEY) or ""
    if len(value) >= LABEL_VALUE_MAX_LEN:
        return None
    parsed = [_parse(reference, _own_repo(labels)) for reference in _references(value)]
    found = [pr for pr in parsed if pr is not None]
    return found if len(found) == len(parsed) else None


def _reference_for(url: str, pr: ParsedPullRequest) -> str:
    if pr.host != "github.com":
        return pr.url
    # The parsed repository is lowercased; other readers compare the name as GitHub spells it.
    owner, name = urlsplit(url.strip()).path.split("/")[1:3]
    return f"{owner}/{name}#{pr.number}"


def _changed(labels: dict[str, str], url: str, pr: ParsedPullRequest, *, linked: bool) -> str:
    """The label's value once ``pr`` is in it, or out of it."""
    value = labels.get(PR_LABEL_KEY) or ""
    held = _references(value)
    parsed = [_parse(ref, _own_repo(labels)) for ref in held]
    others = [
        ref
        for ref, known in zip(held, parsed, strict=True)
        if known is None or known.url != pr.url
    ]
    if not linked:
        return value if others == held else ",".join(others)
    if others != held:
        return value
    grown = ",".join([*held, _reference_for(url, pr)])
    if len(grown) < LABEL_VALUE_MAX_LEN:
        return grown
    # The store cuts a longer value; a full-length one reads as incomplete too.
    return value if _MORE in held else f"{value},{_MORE}"[:LABEL_VALUE_MAX_LEN]


def update_pr_label(store: ConversationStore, session_id: str, url: str, *, linked: bool) -> None:
    """
    Add a PR to the session's label, or take it out, keeping every other reference.

    :param store: The conversation store.
    :param session_id: The session to label.
    :param url: The PR's URL; one no provider recognizes changes nothing.
    :param linked: Whether the PR was linked, else unlinked.
    :raises RuntimeError: If other writers kept changing the label.
    """
    pr = resolve_pr_url(url)
    if pr is None:
        return
    for _ in range(_WRITE_ATTEMPTS):
        conversation = read_fresh_conversation(store, session_id)
        if conversation is None:
            return
        held = conversation.labels.get(PR_LABEL_KEY)
        value = _changed(conversation.labels, url, pr, linked=linked)
        if value == (held or ""):
            return
        if store.replace_label_if(session_id, PR_LABEL_KEY, expected=held, value=value or None):
            return
    raise RuntimeError(f"label {PR_LABEL_KEY!r} on {session_id!r} kept changing")
