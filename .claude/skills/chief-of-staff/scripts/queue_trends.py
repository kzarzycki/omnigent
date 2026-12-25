#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml>=6"]
# ///
"""Report a merge queue's flake and rejection trends over the last 7 days, per repository (#2085, #4290).

    uv run scripts/queue_trends.py [--repo <owner/name>]... [--home <setup>] [--json]

It reads Mergify's status comments and the failing jobs' logs through ``gh``, once per run, and keeps nothing: run it
from a scheduled task, daily say. Without ``--repo`` it reads the values file's ``queue_duty``, else ``hygiene.repos``.
For each repository it prints:

* a **flake**: a test that failed the queue runs of two or more different PRs, so it is no one PR's fault;
* the **rejections**: failed-check dequeues with a failing test that is no known flake, and their share of the queue's
  entries, once over 20% of at least 5 entries.

Exit 0 with nothing to report, 1 with a flake or too many rejections, 2 when a repository could not be read (its
trends are then unknown, never clean). A repository on GitHub's own merge queue has no such comments and reads as no
entries. ``--json`` prints each repository's counts instead of lines."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from types import ModuleType
from urllib.parse import quote

sys.dont_write_bytecode = True  # no __pycache__ beside the skill's scripts


def _load(name: str, path: Path) -> ModuleType:
    """The module at ``path``, loaded once under a name of this module's."""
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


_HERE = Path(__file__).resolve()
_BACKEND = _load(f"{__name__}_installed", _HERE.with_name("_installed.py")).installed(
    "omnigent-agents"
)
OA = _load(f"{__name__}_omnigent_agent", _BACKEND / "omnigent_agent.py")
MERGIFY = _load(f"{__name__}_queue_failure", _BACKEND / "queue_failure.py")

WINDOW = 7 * 86400.0  # how far back the queue's entries count
SHARE = 0.2  # rejections over this share of the window's entries are reported
FLOOR = 5  # the fewest entries a share is judged on


def read(repo: str, now: float) -> dict[str, dict]:
    """The queue's final entries of ``repo`` in the window, by comment id: Mergify's ``merged`` and ``dequeued``
    comments, each failed-check dequeue with the failing tests its jobs' logs name. A log that can't be read leaves the
    check's name to stand for it; a failed listing raises."""
    since = datetime.fromtimestamp(now - WINDOW, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    path = f"repos/{repo}/issues/comments?since={quote(since, safe=':')}&sort=updated&direction=asc"
    entries = {}
    for comment in OA.rest_pages(path):
        entry = MERGIFY.queue_comment(comment)
        if not entry or entry["state"] not in ("merged", "dequeued"):
            continue
        if entry["left_at"] < now - WINDOW:
            continue  # an old entry edited since
        entry["tests"] = []
        if entry["state"] == "dequeued" and entry["code"].startswith("CHECKS_"):
            for name, _, job in entry["checks"]:
                try:
                    log = OA.gh("api", f"repos/{repo}/actions/jobs/{job}/logs")
                except OA.RateLimited:
                    raise
                except OA.Fail as e:
                    print(f"{repo}: job {job} ({name}) log not read: {e}", file=sys.stderr)
                    continue
                entry["tests"] += [t for t in MERGIFY.failed_tests(log) if t not in entry["tests"]]
        entries[str(comment.get("id"))] = entry
    return entries


def counts_of(entries: dict, now: float | None = None) -> dict:
    """The window's queue outcomes from ``entries`` (``read``'s): ``entries`` (merged and dequeued),
    ``flakes`` (each test id that failed dequeues of two or more different PRs, to those PRs), ``rejected`` (the
    comment ids of the ``CHECKS_*`` dequeues not all of whose failing tests are known flakes: one with no test, its
    check alone, is a rejection) and ``share`` (rejections over entries, 0 with none)."""
    now = time.time() if now is None else now
    kept = {c: e for c, e in entries.items() if e["left_at"] >= now - WINDOW}
    failing = {
        c: e
        for c, e in kept.items()
        if e["state"] == "dequeued" and e["code"].startswith("CHECKS_")
    }
    by_test: dict[str, set[int]] = {}
    for e in failing.values():
        for test in e.get("tests") or []:
            by_test.setdefault(test, set()).add(e["pr"])
    flakes = {t: sorted(prs) for t, prs in by_test.items() if len(prs) >= 2}
    rejected = [
        c
        for c, e in failing.items()
        if not e.get("tests") or any(t not in flakes for t in e["tests"])
    ]
    n = len(kept)
    return {
        "entries": n,
        "flakes": flakes,
        "rejected": rejected,
        "share": len(rejected) / n if n else 0.0,
    }


def report(repo: str, entries: dict, now: float) -> list[str]:
    """One line per flake, and one when the rejections are over ``SHARE``."""
    counts = counts_of(entries, now)
    lines = [
        f"{repo}: flake: `{test}` failed merge-queue runs of {', '.join(f'#{n}' for n in prs)}: not those PRs' fault,"
        " skip it with its issue linked"
        for test, prs in sorted(counts["flakes"].items())
    ]
    if counts["entries"] >= FLOOR and counts["share"] > SHARE:
        rejected = "; ".join(
            f"#{e['pr']} ({', '.join(e['tests'] or [c[0] for c in e['checks']] or [e['code']])})"
            for e in sorted((entries[c] for c in counts["rejected"]), key=lambda e: e["left_at"])
        )
        lines.append(
            f"{repo}: the merge queue rejected {len(counts['rejected'])} of {counts['entries']} entries in"
            f" {WINDOW / 86400:.0f} days ({counts['share']:.0%}, over {SHARE:.0%}): {rejected}"
        )
    return lines


def configured(home: Path | None) -> list[str]:
    """The values file's ``queue_duty`` repositories, else its ``hygiene.repos``."""
    values = _load(f"{__name__}_cos_values", _HERE.with_name("cos_values.py")).load(home=home)
    return list(values.get("queue_duty") or values.get("hygiene.repos") or [])


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument(
        "--repo", action="append", metavar="OWNER/NAME", help="default: the values file's"
    )
    p.add_argument("--home", type=Path, help="the setup's home folder, which holds cos.yml")
    p.add_argument("--json", action="store_true", help="print each repository's counts")
    a = p.parse_args(argv)
    try:
        repos = a.repo or configured(a.home)
    except ValueError as e:  # a values file that does not load
        print(e, file=sys.stderr)
        return 2
    if not repos:
        print("no repository: pass --repo or set queue_duty in cos.yml", file=sys.stderr)
        return 2
    now, said, unread = time.time(), 0, 0
    found = {}
    for repo in repos:
        try:
            entries = read(repo, now)
        except (OA.Fail, ValueError) as e:
            print(f"{repo}: queue not read: {e}", file=sys.stderr)
            unread += 1
            continue
        lines = report(repo, entries, now)
        said += len(lines)
        found[repo] = {**counts_of(entries, now), "lines": lines}
        if not a.json:
            print("\n".join(lines or [f"{repo}: no flake, rejections within bounds"]))
    if a.json:
        print(json.dumps(found, indent=1))
    return 2 if unread else 1 if said else 0


if __name__ == "__main__":
    sys.exit(main())
