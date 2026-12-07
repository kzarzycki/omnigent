"""What changed between a host's build and the deploy's target, for the update banner.

The server image has no git, so the deploy bakes the list: a JSON file named by
``OMNIGENT_DEPLOY_CHANGELOG`` holding the fork's squashed-PR commits (newest
first) and, optionally, release entries::

    {
        "commits": [
            {"sha": "c25ddceb8...", "title": "feat(web): ... (#12)", "version": "v0.24.0-mine.80"},
            ...,
        ],
        "releases": [{"version": "0.20.0", "changes": ["fix: ...", ...]}, ...],
    }

A commit's optional ``version`` is its release tag, which the banner shows in place
of the short hash. ``releases`` is newest first too. Only conventional ``feat`` and ``fix``
titles are listed; other types (chore, docs, ...) are not user-visible changes. A missing,
unreadable or malformed file, or a host build the list doesn't cover, yields no list.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Any

from packaging.version import InvalidVersion, Version

logger = logging.getLogger(__name__)

CHANGELOG_ENV = "OMNIGENT_DEPLOY_CHANGELOG"
# Shortest commit prefix trusted to name one commit (git's own default abbreviation).
_MIN_COMMIT_PREFIX = 7
_TITLE = re.compile(
    r"^(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?!?:\s*(?P<text>.+)$", re.IGNORECASE
)

_cache: tuple[tuple[str, int, int, int], dict[str, Any]] | None = None


def same_commit(left: str, right: str) -> bool:
    left, right = left.lower(), right.lower()
    if min(len(left), len(right)) < _MIN_COMMIT_PREFIX:
        return False
    return left.startswith(right) or right.startswith(left)


def build_label(commit: str) -> str:
    """The banner's name for a build: its release ``version``, else the short commit.

    :param commit: Full or abbreviated commit the host runs or the deploy targets.
    :returns: The ``version`` of the changelog entry for ``commit``, or its first
        nine characters when the entry has none or the changelog is not available.
    """
    path = (os.environ.get(CHANGELOG_ENV) or "").strip()
    data = _load(path) if path else None
    commits = data.get("commits") if data else None
    for entry in commits if isinstance(commits, list) else []:
        sha = str(entry.get("sha") or "") if isinstance(entry, dict) else ""
        version = str(entry.get("version") or "").strip() if sha else ""
        if version and same_commit(sha, commit):
            return version
    return commit[:9]


def _load(path: str) -> dict[str, Any] | None:
    """Read the changelog file, re-reading only when it changes on disk."""
    global _cache
    try:
        st = Path(path).stat()
        key = (path, st.st_mtime_ns, st.st_size, st.st_ino)
        if _cache and _cache[0] == key:
            return _cache[1]
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("host changelog %s is missing or not JSON; banner shows no list", path)
        return None
    if not isinstance(data, dict):
        return None
    _cache = (key, data)
    return data


def commit_range(commits: list[dict[str, Any]], host_commit: str, target: str) -> list[str] | None:
    """Titles of the commits after ``host_commit`` up to and including ``target``.

    :param commits: Newest-first ``{"sha", "title"}`` entries.
    :returns: Titles newest first, or ``None`` when either end isn't in the list
        (the range would be a guess) or the target sits at or behind the host.
    """
    entries = [c for c in commits if isinstance(c, dict)]
    shas = [str(c.get("sha") or "") for c in entries]
    end = next((i for i, s in enumerate(shas) if s and same_commit(s, target)), None)
    start = next((i for i, s in enumerate(shas) if s and same_commit(s, host_commit)), None)
    if end is None or start is None or start <= end:
        return None
    return [str(entries[i].get("title") or "") for i in range(end, start)]


def release_range(
    releases: list[dict[str, Any]], host_version: str, target: str
) -> list[str] | None:
    """Changelog entries of the releases after ``host_version`` up to ``target``.

    :param releases: ``{"version", "changes"}`` entries, any order.
    :param target: The release version the deploy wants hosts on.
    :returns: Entries of every release in ``(host_version, target]``, newest release
        first, or ``None`` when either version is unparseable or not newer.
    """
    try:
        low, high = Version(host_version), Version(target)
    except InvalidVersion:
        return None
    if low >= high:
        return None
    picked: list[tuple[Version, list[str]]] = []
    for entry in releases:
        if not isinstance(entry, dict):
            continue
        try:
            version = Version(str(entry.get("version")))
        except InvalidVersion:
            continue
        changes = entry.get("changes")
        if low < version <= high and isinstance(changes, list):
            picked.append((version, [str(c) for c in changes]))
    picked.sort(key=lambda p: p[0], reverse=True)
    return [change for _, changes in picked for change in changes]


def group_titles(titles: list[str]) -> dict[str, list[str]]:
    """Group conventional titles into ``features`` and ``fixes``, dropping other types.

    A scope reads as a prefix (``feat(web): x`` -> ``web: x``); a trailing PR
    number is kept, so each line stays traceable.
    """
    grouped: dict[str, list[str]] = {"features": [], "fixes": []}
    for title in titles:
        match = _TITLE.match(title.strip())
        if not match:
            continue
        kind = {"feat": "features", "fix": "fixes"}.get(match["type"].lower())
        if kind is None:
            continue
        scope = (match["scope"] or "").strip()
        grouped[kind].append(f"{scope}: {match['text']}" if scope else match["text"])
    return grouped


def changes_for_host(
    host_commit: str | None,
    host_version: str | None,
    target_commit: str | None,
    target_version: str | None = None,
) -> dict[str, list[str]] | None:
    """The banner's "What's new": changes between the host's build and the target.

    Commits first: when the host reports a commit that the list covers, the list
    holds exactly the commits after it up to the target. Otherwise, a host on an
    older release gets the changelog entries of the releases since its version, up to
    ``target_version`` (no release fallback without one: the range would be a guess).

    :returns: ``{"features": [...], "fixes": [...]}``, or ``None`` when no list is
        configured or available, or it holds no feature or fix.
    """
    path = (os.environ.get(CHANGELOG_ENV) or "").strip()
    data = _load(path) if path else None
    if data is None:
        return None
    titles: list[str] | None = None
    commits = data.get("commits")
    if host_commit and target_commit and isinstance(commits, list):
        titles = commit_range(commits, host_commit, target_commit)
    releases = data.get("releases")
    if titles is None and host_version and target_version and isinstance(releases, list):
        titles = release_range(releases, host_version, target_version)
    if titles is None:
        return None
    grouped = group_titles(titles)
    return grouped if grouped["features"] or grouped["fixes"] else None
