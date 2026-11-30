#!/usr/bin/env python3
"""Compute and format automated `-next` and `stable` releases on `mine`.

Tag format:
  - Pre-release (`-next`): ``v<upstream_base>-mine.<N>-next``
  - Stable release:        ``v<upstream_base>-mine.<N>``

The upstream base version (``MAJOR.MINOR.PATCH``) is derived directly from
``pyproject.toml`` (for example ``0.23.0.dev0`` -> ``0.23.0``) so release
automation never edits ``pyproject.toml`` or introduces sync conflicts.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tomllib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

UPSTREAM_BASE_RE = re.compile(
    r"^v?(?P<base>\d+\.\d+\.\d+)(?:[.\-+]?(?:a|b|rc|dev|post)\d*|\+[A-Za-z0-9.\-]+)?$"
)
MINE_TAG_RE = re.compile(r"^v(?P<base>\d+\.\d+\.\d+)-mine\.(?P<num>[1-9]\d*)(?P<next>-next)?$")

DEFAULT_MAX_COMMITS = 200
INITIAL_RELEASE_COMMIT_LIMIT = 20


@dataclass(frozen=True)
class MineTag:
    """Parsed representation of a `mine` release tag."""

    upstream_base: str
    number: int
    is_next: bool

    @property
    def name(self) -> str:
        suffix = "-next" if self.is_next else ""
        return f"v{self.upstream_base}-mine.{self.number}{suffix}"

    @property
    def stable_name(self) -> str:
        return f"v{self.upstream_base}-mine.{self.number}"

    @property
    def next_name(self) -> str:
        return f"v{self.upstream_base}-mine.{self.number}-next"


@dataclass(frozen=True)
class NextPlan:
    """Planned `-next` pre-release tag for a commit on `mine`."""

    upstream_base: str
    tag: str
    previous_tag: str | None
    already_tagged: bool


@dataclass(frozen=True)
class PromotionPlan:
    """Planned `stable` promotion for a green nightly commit on `mine`."""

    status: Literal["promote", "already_promoted", "no_next_tag"]
    upstream_base: str | None
    next_tag: str | None
    stable_tag: str | None
    previous_stable_tag: str | None


def parse_upstream_base_version(version: str) -> str:
    """Extract ``MAJOR.MINOR.PATCH`` from a PEP 440 version string."""
    match = UPSTREAM_BASE_RE.match(version.strip())
    if not match:
        raise ValueError(f"Cannot parse upstream base version from {version!r}")
    return match.group("base")


def read_upstream_base_version(pyproject_path: Path) -> str:
    """Read ``[project].version`` from ``pyproject.toml`` and return its base version."""
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    project = data.get("project")
    if not isinstance(project, dict):
        raise ValueError(f"Missing [project] table in {pyproject_path}")
    raw_version = project.get("version")
    if not isinstance(raw_version, str):
        raise ValueError(f"Missing string [project].version in {pyproject_path}")
    return parse_upstream_base_version(raw_version)


def parse_mine_tag(tag: str) -> MineTag | None:
    """Parse a `v<upstream_base>-mine.<N>[-next]` tag, or return None if unrelated."""
    match = MINE_TAG_RE.match(tag.strip())
    if not match:
        return None
    return MineTag(
        upstream_base=match.group("base"),
        number=int(match.group("num")),
        is_next=match.group("next") is not None,
    )


def mine_tag_sort_key(tag: MineTag) -> tuple[tuple[int, int, int], int, int]:
    """Return a total ordering key for `MineTag` values."""
    major, minor, patch = (int(part) for part in tag.upstream_base.split("."))
    # Sort `-next` before its corresponding stable tag.
    return ((major, minor, patch), tag.number, 0 if tag.is_next else 1)


def compute_next_tag(
    upstream_base: str,
    existing_tags: Iterable[str],
    tags_on_commit: Iterable[str] = (),
) -> NextPlan:
    """Compute the next `v<upstream_base>-mine.<N>-next` tag.

    If ``tags_on_commit`` already contains a `-next` tag, returns that tag with
    ``already_tagged=True`` so callers can skip creating a duplicate release.
    When ``upstream_base`` has no existing tags yet, ``N`` starts at ``1``.
    """
    normalized_base = parse_upstream_base_version(upstream_base)

    parsed_existing = [
        parsed for raw in existing_tags if (parsed := parse_mine_tag(raw)) is not None
    ]
    existing_next_tags = [tag for tag in parsed_existing if tag.is_next]

    commit_next_tags = [
        parsed
        for raw in tags_on_commit
        if (parsed := parse_mine_tag(raw)) is not None and parsed.is_next
    ]
    if commit_next_tags:
        current = max(commit_next_tags, key=mine_tag_sort_key)
        earlier = [
            tag
            for tag in existing_next_tags
            if mine_tag_sort_key(tag) < mine_tag_sort_key(current)
        ]
        previous = max(earlier, key=mine_tag_sort_key).name if earlier else None
        return NextPlan(
            upstream_base=current.upstream_base,
            tag=current.name,
            previous_tag=previous,
            already_tagged=True,
        )

    # Consider both `-next` and stable tags for this upstream base so N never collides.
    same_base_numbers = [
        tag.number for tag in parsed_existing if tag.upstream_base == normalized_base
    ]
    next_number = max(same_base_numbers, default=0) + 1
    new_tag = MineTag(upstream_base=normalized_base, number=next_number, is_next=True)

    earlier_next = [
        tag for tag in existing_next_tags if mine_tag_sort_key(tag) < mine_tag_sort_key(new_tag)
    ]
    previous_tag = max(earlier_next, key=mine_tag_sort_key).name if earlier_next else None

    return NextPlan(
        upstream_base=normalized_base,
        tag=new_tag.name,
        previous_tag=previous_tag,
        already_tagged=False,
    )


def resolve_stable_promotion(
    commit_tags: Iterable[str],
    ancestor_tags: Iterable[str],
    existing_tags: Iterable[str],
) -> PromotionPlan:
    """Resolve the `stable` tag to promote for a green nightly commit.

    Prefers a `-next` tag directly on the tested commit; otherwise falls back to
    the highest `-next` tag reachable in the commit's ancestry. Idempotent when
    the corresponding stable tag already exists.
    """
    existing_set = {raw.strip() for raw in existing_tags if raw.strip()}
    existing_stable = [
        parsed
        for raw in existing_set
        if (parsed := parse_mine_tag(raw)) is not None and not parsed.is_next
    ]

    direct_next = [
        parsed
        for raw in commit_tags
        if (parsed := parse_mine_tag(raw)) is not None and parsed.is_next
    ]
    candidate_pool = direct_next
    if not candidate_pool:
        candidate_pool = [
            parsed
            for raw in ancestor_tags
            if (parsed := parse_mine_tag(raw)) is not None and parsed.is_next
        ]

    if not candidate_pool:
        return PromotionPlan(
            status="no_next_tag",
            upstream_base=None,
            next_tag=None,
            stable_tag=None,
            previous_stable_tag=None,
        )

    chosen = max(candidate_pool, key=mine_tag_sort_key)
    target_stable = MineTag(
        upstream_base=chosen.upstream_base,
        number=chosen.number,
        is_next=False,
    )
    earlier_stable = [
        tag for tag in existing_stable if mine_tag_sort_key(tag) < mine_tag_sort_key(target_stable)
    ]
    previous_stable = max(earlier_stable, key=mine_tag_sort_key).name if earlier_stable else None

    status: Literal["promote", "already_promoted"] = (
        "already_promoted" if target_stable.name in existing_set else "promote"
    )
    return PromotionPlan(
        status=status,
        upstream_base=chosen.upstream_base,
        next_tag=chosen.name,
        stable_tag=target_stable.name,
        previous_stable_tag=previous_stable,
    )


def format_release_notes(
    *,
    tag: str,
    upstream_base: str,
    commit_sha: str,
    commits: Sequence[str],
    previous_tag: str | None = None,
    is_prerelease: bool = False,
    promoted_from: str | None = None,
    run_url: str | None = None,
    repo: str | None = None,
    max_commits: int = DEFAULT_MAX_COMMITS,
) -> str:
    """Format concise Markdown release notes for a `mine` release."""
    stream_label = "Pre-release (`-next`)" if is_prerelease else "Stable release"
    short_sha = commit_sha[:12]

    lines = [
        f"## {tag}",
        "",
        f"- **Stream:** {stream_label}",
        f"- **Upstream base version:** `{upstream_base}`",
        f"- **Commit:** `{short_sha}` (`{commit_sha}`)",
    ]
    if promoted_from:
        lines.append(f"- **Promoted from:** `{promoted_from}`")
    if run_url:
        lines.append(f"- **Nightly CI run:** {run_url}")

    heading = f"### Changes since `{previous_tag}`" if previous_tag else "### Changes"
    lines.extend(["", heading, ""])

    if commits:
        shown = commits[:max_commits]
        for subject in shown:
            lines.append(f"- {subject}")
        omitted = len(commits) - len(shown)
        if omitted > 0:
            lines.append(f"- ... and {omitted} more commit(s)")
    else:
        lines.append("- No new commits since the previous tag.")

    if repo and previous_tag:
        lines.extend(
            [
                "",
                f"**Full Changelog:** https://github.com/{repo}/compare/{previous_tag}...{tag}",
            ]
        )

    return "\n".join(lines) + "\n"


def _run_git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def list_git_tags(
    repo_root: Path,
    *,
    points_at: str | None = None,
    merged: str | None = None,
) -> list[str]:
    """List git tags in ``repo_root`` with optional commit filters."""
    args = ["tag", "--list"]
    if points_at is not None:
        args.extend(["--points-at", points_at])
    if merged is not None:
        args.extend(["--merged", merged])
    output = _run_git(repo_root, *args)
    return [line for line in output.splitlines() if line.strip()]


def resolve_commit_sha(repo_root: Path, rev: str) -> str:
    """Resolve a git revision or tag to its full commit SHA."""
    return _run_git(repo_root, "rev-list", "-n", "1", rev)


def collect_commit_subjects(
    repo_root: Path,
    commit_sha: str,
    previous_tag: str | None,
) -> list[str]:
    """Collect first-parent commit subjects between ``previous_tag`` and ``commit_sha``."""
    if previous_tag:
        args = ["log", "--first-parent", "--format=%s", f"{previous_tag}..{commit_sha}"]
    else:
        args = [
            "log",
            "--first-parent",
            f"-n{INITIAL_RELEASE_COMMIT_LIMIT}",
            "--format=%s",
            commit_sha,
        ]
    output = _run_git(repo_root, *args)
    return [line for line in output.splitlines() if line.strip()]


def write_github_outputs(path: Path, values: Mapping[str, str]) -> None:
    """Append single-line ``key=value`` pairs to a GitHub Actions output file."""
    with path.open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            if "\n" in value or "\r" in value:
                raise ValueError(f"Multiline value not supported for output {key!r}")
            handle.write(f"{key}={value}\n")


def _cmd_upstream_base(args: argparse.Namespace) -> int:
    print(read_upstream_base_version(Path(args.pyproject)))
    return 0


def _cmd_plan_next(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    pyproject_path = (
        Path(args.pyproject) if Path(args.pyproject).is_absolute() else repo_root / args.pyproject
    )
    commit_sha = resolve_commit_sha(repo_root, args.commit)
    upstream_base = read_upstream_base_version(pyproject_path)
    existing_tags = list_git_tags(repo_root)
    tags_on_commit = list_git_tags(repo_root, points_at=commit_sha)

    plan = compute_next_tag(
        upstream_base=upstream_base,
        existing_tags=existing_tags,
        tags_on_commit=tags_on_commit,
    )

    if args.notes_file:
        commits = collect_commit_subjects(repo_root, commit_sha, plan.previous_tag)
        notes = format_release_notes(
            tag=plan.tag,
            upstream_base=plan.upstream_base,
            commit_sha=commit_sha,
            commits=commits,
            previous_tag=plan.previous_tag,
            is_prerelease=True,
            repo=args.repo,
        )
        Path(args.notes_file).write_text(notes, encoding="utf-8")

    payload = {**asdict(plan), "commit": commit_sha}
    if args.github_output:
        write_github_outputs(
            Path(args.github_output),
            {
                "upstream_base": plan.upstream_base,
                "tag": plan.tag,
                "previous_tag": plan.previous_tag or "",
                "already_tagged": "true" if plan.already_tagged else "false",
                "commit": commit_sha,
            },
        )

    print(json.dumps(payload, sort_keys=True))
    return 0


def _cmd_plan_stable(args: argparse.Namespace) -> int:
    repo_root = Path(args.repo_root).resolve()
    commit_sha = resolve_commit_sha(repo_root, args.commit)
    existing_tags = list_git_tags(repo_root)
    commit_tags = list_git_tags(repo_root, points_at=commit_sha)
    ancestor_tags = list_git_tags(repo_root, merged=commit_sha)

    plan = resolve_stable_promotion(
        commit_tags=commit_tags,
        ancestor_tags=ancestor_tags,
        existing_tags=existing_tags,
    )

    target_commit = resolve_commit_sha(repo_root, plan.next_tag) if plan.next_tag else None

    if args.notes_file and plan.stable_tag and plan.upstream_base and target_commit:
        commits = collect_commit_subjects(repo_root, target_commit, plan.previous_stable_tag)
        notes = format_release_notes(
            tag=plan.stable_tag,
            upstream_base=plan.upstream_base,
            commit_sha=target_commit,
            commits=commits,
            previous_tag=plan.previous_stable_tag,
            is_prerelease=False,
            promoted_from=plan.next_tag,
            run_url=args.run_url,
            repo=args.repo,
        )
        Path(args.notes_file).write_text(notes, encoding="utf-8")

    payload = {**asdict(plan), "tested_commit": commit_sha, "target_commit": target_commit}
    if args.github_output:
        write_github_outputs(
            Path(args.github_output),
            {
                "status": plan.status,
                "upstream_base": plan.upstream_base or "",
                "next_tag": plan.next_tag or "",
                "stable_tag": plan.stable_tag or "",
                "previous_stable_tag": plan.previous_stable_tag or "",
                "tested_commit": commit_sha,
                "target_commit": target_commit or "",
            },
        )

    print(json.dumps(payload, sort_keys=True))
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Compute and format automated `-next` and `stable` releases on `mine`."
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    base_parser = subparsers.add_parser(
        "upstream-base", help="Print the upstream base version from pyproject.toml."
    )
    base_parser.add_argument(
        "--pyproject", default="pyproject.toml", help="Path to pyproject.toml."
    )
    base_parser.set_defaults(func=_cmd_upstream_base)

    next_parser = subparsers.add_parser(
        "plan-next", help="Compute the next `-next` tag for a commit."
    )
    next_parser.add_argument("--repo-root", default=".", help="Git repository root.")
    next_parser.add_argument(
        "--pyproject", default="pyproject.toml", help="Path to pyproject.toml."
    )
    next_parser.add_argument("--commit", default="HEAD", help="Target git revision.")
    next_parser.add_argument(
        "--repo", default=None, help="GitHub owner/repo for changelog compare links."
    )
    next_parser.add_argument(
        "--notes-file", default=None, help="Optional path to write Markdown release notes."
    )
    next_parser.add_argument(
        "--github-output",
        default=None,
        help="Optional $GITHUB_OUTPUT file to append step outputs to.",
    )
    next_parser.set_defaults(func=_cmd_plan_next)

    stable_parser = subparsers.add_parser(
        "plan-stable", help="Resolve the stable tag to promote for a green nightly commit."
    )
    stable_parser.add_argument("--repo-root", default=".", help="Git repository root.")
    stable_parser.add_argument("--commit", default="HEAD", help="Green nightly git revision.")
    stable_parser.add_argument(
        "--repo", default=None, help="GitHub owner/repo for changelog compare links."
    )
    stable_parser.add_argument("--run-url", default=None, help="URL of the green nightly CI run.")
    stable_parser.add_argument(
        "--notes-file", default=None, help="Optional path to write Markdown release notes."
    )
    stable_parser.add_argument(
        "--github-output",
        default=None,
        help="Optional $GITHUB_OUTPUT file to append step outputs to.",
    )
    stable_parser.set_defaults(func=_cmd_plan_stable)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
