"""Tests for the host update banner's changelog range selection."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from omnigent.server import host_changelog as hc

COMMITS = [
    {"sha": "eeeeeee1111", "title": "feat(web): newest thing (#5)"},
    {"sha": "ddddddd1111", "title": "fix(server): patch d (#4)"},
    {"sha": "ccccccc1111", "title": "chore: bump deps (#3)"},
    {"sha": "bbbbbbb1111", "title": "feat: older feature (#2)"},
    {"sha": "aaaaaaa1111", "title": "fix: oldest (#1)"},
]


def test_commit_range_is_exactly_after_host_up_to_target() -> None:
    """Host at b, target at e: c, d, e only, not the host's own commit or older ones."""
    titles = hc.commit_range(COMMITS, "bbbbbbb", "eeeeeee1111")
    assert titles == [c["title"] for c in COMMITS[:3]]


def test_commit_range_target_below_newest_excludes_newer() -> None:
    """A target older than the newest entry leaves the newer entries out."""
    assert hc.commit_range(COMMITS, "aaaaaaa1111", "ccccccc") == [
        COMMITS[2]["title"],
        COMMITS[3]["title"],
    ]


@pytest.mark.parametrize(
    ("host", "target"),
    [
        ("zzzzzzz1111", "eeeeeee"),  # host commit not in the list
        ("bbbbbbb", "yyyyyyy"),  # target not in the list
        ("eeeeeee", "bbbbbbb"),  # host ahead of target
        ("eeeeeee", "eeeeeee"),  # same commit
        ("bbb", "eeeeeee"),  # too short to name a commit
    ],
)
def test_commit_range_gives_none_when_it_would_be_a_guess(host: str, target: str) -> None:
    """An uncovered end, an ahead host or a too-short prefix gives no range."""
    assert hc.commit_range(COMMITS, host, target) is None


def test_release_range_holds_entries_between_two_releases() -> None:
    """Entries of releases in (host, target], newest first; none when not behind."""
    releases = [
        {"version": "0.21.0", "changes": ["feat: c"]},
        {"version": "0.20.1", "changes": ["fix: b"]},
        {"version": "0.20.0", "changes": ["feat: a"]},
        {"version": "0.19.0", "changes": ["feat: old"]},
    ]
    assert hc.release_range(releases, "0.20.0", "0.21.0") == ["feat: c", "fix: b"]
    assert hc.release_range(releases, "0.21.0", "0.21.0") is None
    assert hc.release_range(releases, "junk", "0.21.0") is None


def test_group_titles_keeps_features_and_fixes_only() -> None:
    """Only feat and fix titles are listed, scope read as a prefix."""
    grouped = hc.group_titles(
        ["feat(web): a (#1)", "fix: b", "chore: c", "docs(x): d", "no convention", "feat!: e"]
    )
    assert grouped == {"features": ["web: a (#1)", "e"], "fixes": ["b"]}


def _write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data: object) -> Path:
    path = tmp_path / "changelog.json"
    path.write_text(json.dumps(data))
    monkeypatch.setenv(hc.CHANGELOG_ENV, str(path))
    return path


def test_changes_for_host_by_commit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A host behind by commits gets exactly the feat/fix commits between."""
    _write(tmp_path, monkeypatch, {"commits": COMMITS})
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "eeeeeee") == {
        "features": ["web: newest thing (#5)"],
        "fixes": ["server: patch d (#4)"],
    }


def test_changes_for_host_by_release_when_commit_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with no commit but an older release gets the later releases' entries."""
    _write(
        tmp_path,
        monkeypatch,
        {
            "commits": COMMITS,
            "releases": [
                {"version": "0.21.0", "changes": ["feat: c", "fix: d"]},
                {"version": "0.20.0", "changes": ["feat: a"]},
            ],
        },
    )
    assert hc.changes_for_host(None, "0.20.0", "eeeeeee", "0.21.0") == {
        "features": ["c"],
        "fixes": ["d"],
    }


def test_no_list_when_unconfigured_missing_or_malformed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No file, a missing file or bad JSON all give no list."""
    monkeypatch.delenv(hc.CHANGELOG_ENV, raising=False)
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "eeeeeee") is None
    monkeypatch.setenv(hc.CHANGELOG_ENV, str(tmp_path / "absent.json"))
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "eeeeeee") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json")
    monkeypatch.setenv(hc.CHANGELOG_ENV, str(bad))
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "eeeeeee") is None


def test_no_list_when_range_has_no_feature_or_fix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A range of only chores yields no list, so the banner stays as before."""
    _write(tmp_path, monkeypatch, {"commits": COMMITS})
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "ccccccc") is None


def test_release_fallback_stops_at_target_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Releases newer than the target version never reach the list; no target, no list."""
    _write(
        tmp_path,
        monkeypatch,
        {
            "releases": [
                {"version": "0.22.0", "changes": ["feat: future"]},
                {"version": "0.21.0", "changes": ["feat: c"]},
                {"version": "0.20.0", "changes": ["fix: a"]},
            ]
        },
    )
    assert hc.changes_for_host(None, "0.19.0", None, "0.21.0") == {
        "features": ["c"],
        "fixes": ["a"],
    }
    assert hc.changes_for_host(None, "0.19.0", None, None) is None


@pytest.mark.parametrize(
    "data",
    [
        {"commits": ["junk", None, 7], "releases": [1, "x"]},
        {"releases": [1, "x", None]},
        {"releases": [{"version": "0.21.0", "changes": 123}]},
        {"releases": [{"version": "0.21.0", "changes": True}]},
        {"releases": [{"version": "0.21.0", "changes": "feat: char by char"}]},
    ],
)
def test_malformed_entries_give_no_list_not_a_crash(
    data: dict, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-dict entries and non-list ``changes`` are skipped, never raised or split."""
    _write(tmp_path, monkeypatch, data)
    assert hc.changes_for_host("bbbbbbb", "0.20.0", "eeeeeee", "0.21.0") is None


def test_non_dict_commit_entries_do_not_shift_titles() -> None:
    """A junk entry between real ones leaves each sha paired with its own title."""
    commits = [COMMITS[0], "junk", *COMMITS[1:]]
    assert hc.commit_range(commits, "bbbbbbb", "eeeeeee") == [c["title"] for c in COMMITS[:3]]


def test_changelog_reloads_when_file_changes_in_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The cache key includes size and inode, so an in-place edit is never served stale."""
    path = _write(tmp_path, monkeypatch, {"commits": COMMITS})
    assert hc.changes_for_host("bbbbbbb", None, "eeeeeee") is not None
    path.write_text(json.dumps({"commits": []}))
    assert hc.changes_for_host("bbbbbbb", None, "eeeeeee") is None


def test_build_label_is_the_release_version_else_the_short_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A tagged commit shows its version, on a full or short sha; others the short hash."""
    commits = [
        {"sha": "eeeeeee1111aaaa", "title": "feat: new", "version": "v0.24.0-mine.80"},
        {"sha": "ddddddd1111aaaa", "title": "fix: untagged"},
    ]
    path = tmp_path / "changelog.json"
    path.write_text(json.dumps({"commits": commits}), encoding="utf-8")
    monkeypatch.setenv(hc.CHANGELOG_ENV, str(path))
    assert hc.build_label("eeeeeee1111aaaa") == "v0.24.0-mine.80"
    assert hc.build_label("eeeeeee") == "v0.24.0-mine.80"
    assert hc.build_label("ddddddd1111aaaa") == "ddddddd11"
    assert hc.build_label("zzzzzzz1111aaaa") == "zzzzzzz11"


def test_build_label_without_a_changelog_is_the_short_commit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """No changelog file configured: the short hash."""
    monkeypatch.delenv(hc.CHANGELOG_ENV, raising=False)
    assert hc.build_label("eeeeeee1111aaaa") == "eeeeeee11"
