#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The chief of staff's nightly hygiene scan (references/setup-tools.md, "Hygiene scan").

Seven checks and one list, printed as a report; the exit code is 0 only when there is nothing to
report and no host or repo went unreached.

    hygiene.py [--file <values>] [--home <dir>] [--today <date>] [--no-archive] [--json]
               [--pack <dir>] [--pack-repo <url>] [--installed-cmd <cmd>] [--checkouts <dir>]
               [--hosts-json <file>] [--wip | --wip-cmd <cmd> | --wip-json <file>]
               [--stale-days <n>] [--session-status-cmd <cmd>]
               [--report-file <file>] [--require-task <name or id>]... [--tasks-json <file>]

* ``board``: the board (``board``) is over 4 KB. It only reports: the board is the owner's, so the
  scan never rewrites it.
* ``retention``: a report in ``reports_dir`` older than 14 days that no registry or state file
  names (its lead was reaped) moves to ``<reports_dir>/archive/``, unless ``--no-archive``. A
  report any registry (the root's and each manager's) or state file still names is a live lead's
  and is never touched; when a registry cannot be read, nothing is archived.
* ``decisions``: a ``budget`` or ``parked`` entry past its end date or with none. The values file is the owner's, so it names each entry
  to drop and edits nothing.
* ``pack lag``: for each host of Omnigent's host registry (``GET /v1/hosts`` at the setup's ``server``, or
  ``--hosts-json``; ``omnigent_hosts.py``), each installed package whose version is behind the pack's latest
  release tag (``<package>-v<version>`` on ``--pack-repo``). ``--installed-cmd`` is run once per
  host with ``{host}`` replaced and prints ``{"<package>": "<version>"}`` or an ``apm.lock.yaml``
  (JSON or YAML), of which every package counts, transitive ones too. A host the registry shows
  offline is not reached; a setup with no ``server`` has no host to scan.
* ``restate``: a setup file (``CLAUDE.md``, ``AGENTS.md``, ``.agents/loop.md``, ``docs/coding-standards.md``) of a repo in
  ``hygiene.repos``, found at ``--checkouts/<name>``, or the ``## Standing decisions`` section of
  the board, or an ``AGENTS.md``/``CLAUDE.md`` in the folder of a ``managers`` entry's board,
  with a sentence copied from any Markdown file of a skill of the pack at ``--pack`` (role
  files included).
* ``wip`` (opt-in via ``--wip``, ``--wip-cmd`` or ``--wip-json``): per repo in ``hygiene.repos``,
  reports stalled draft PRs (not a bot's, since no lead drives one), orphaned claimed/started issues with no open PR or active lead, stale
  or closed ``In progress`` project-board items, open epics whose sub-issues are 100% closed, and
  partly done epics whose every open sub-issue is stalled. Only a closing keyword (``Closes #n``)
  links a PR to an issue. A claim whose session is archived or gone (looked up at the setup's
  ``server``, or by ``--session-status-cmd``) is reported at once, whatever its age; a lookup that
  fails leaves the claim to the age check and is named under ``not reached``.
* ``watchdog`` (opt-in): ``--report-file``, an earlier scan's report, is missing or over 36 hours
  old, and each ``--require-task`` (a standing scheduled task) that is paused or absent at the
  setup's ``server`` or in ``--tasks-json``. Run it from another schedule than the one it watches,
  since a paused scan reports nothing, not even itself.
* ``not reached``: every host and repo the scan could not read, since a skipped one looks the same
  as a clean one.

Reads ``board``, ``registry``, ``managers``, ``reports_dir``, ``server``, ``budget``, ``parked`` and
``hygiene.repos`` through ``cos_values``. The retention, the
board limit and the authors are fixed (the account the scan runs as): no key sets them.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import re
import shlex
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values
import intake_dispatcher
import omnigent_hosts
import rules

RETENTION_DAYS = 14
BOARD_MAX_KB = 4
STALE_DAYS = 3
WIP_MAX_PAGES = 10  # per connection, 100 nodes a page
REPORT_MAX_HOURS = 36  # a nightly report plus half a day's grace
LOOKUP_MAX_ERRORS = 3  # failed session lookups in a row before the server counts as down
DEFAULT_PACK_REPO = "https://github.com/kzarzycki/agent-skills"
MIN_WORDS = 10  # a sentence of fewer words is too short to be a copied rule
SETUP_FILES = ("CLAUDE.md", "AGENTS.md")
# a repo's own loop docs: its runbook and its coding standards (#4039)
REPO_DOCS = (".agents/loop.md", "docs/coding-standards.md")
CLAIMED_LABELS = frozenset(
    {"in-progress", "in progress", "status:in-progress", "claimed", "loop:claimed", "started"}
)
ISSUE_REF_RE = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?):?\s+#(\d+)", re.IGNORECASE)
TASKLIST_ISSUE_RE = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+.*?#(\d+)", re.MULTILINE)
SESSION_LINK_RE = re.compile(r"/c/([A-Za-z0-9_-]+)")
# a claim record's first line (the loop's `Assigned:`, `Handover:` and `Released:`, or a plain `Claim:`)
CLAIM_RECORD_RE = re.compile(r"[\s*_>]*(assigned|handover|released|claim(?:ed)?):", re.IGNORECASE)
SESSION_LINE_RE = re.compile(r"^\s*Session:[ \t]*(\S+)", re.MULTILINE)
CLAIM_LINK_RE = re.compile(r"\S*/c/[A-Za-z0-9_-]+")
BOARD_ITEMS_FRAGMENT = """
fragment items on ProjectV2ItemConnection {
  pageInfo { hasNextPage endCursor }
  nodes {
    fieldValueByName(name: "Status") {
      ... on ProjectV2ItemFieldSingleSelectValue { name }
    }
    session: fieldValueByName(name: "Session") {
      ... on ProjectV2ItemFieldTextValue { text }
    }
    content {
      __typename
      ... on Issue { number title state updatedAt repository { nameWithOwner } }
      ... on PullRequest { number title prState: state updatedAt repository { nameWithOwner } }
    }
  }
}
"""
WIP_GRAPHQL = (
    """
query($owner: String!, $name: String!, $prAfter: String, $issueAfter: String,
      $prs: Boolean = true, $issues: Boolean = true, $boards: Boolean = true) {
  repository(owner: $owner, name: $name) {
    pullRequests(states: OPEN, first: 100, after: $prAfter) @include(if: $prs) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title isDraft updatedAt headRefName body
        author { __typename login }
        closingIssuesReferences(first: 20) { nodes { number } }
      }
    }
    issues(states: OPEN, first: 100, after: $issueAfter) @include(if: $issues) {
      pageInfo { hasNextPage endCursor }
      nodes {
        number title updatedAt body
        labels(first: 20) { nodes { name } }
        assignees(first: 5) { nodes { login } }
        comments(last: 20) { nodes { body createdAt } }
        subIssuesSummary { total completed }
        subIssues(first: 100) {
          nodes { number state updatedAt repository { nameWithOwner } }
        }
      }
    }
    projectsV2(first: 5) @include(if: $boards) {
      pageInfo { hasNextPage }
      nodes { id items(first: 100) { ...items } }
    }
  }
}
"""
    + BOARD_ITEMS_FRAGMENT
)
BOARD_GRAPHQL = (
    """
query($id: ID!, $after: String) {
  node(id: $id) { ... on ProjectV2 { items(first: 100, after: $after) { ...items } } }
}
"""
    + BOARD_ITEMS_FRAGMENT
)


def _date(v) -> dt.date | None:
    if isinstance(v, dt.datetime):
        return v.date()
    if isinstance(v, dt.date):
        return v
    try:
        return dt.date.fromisoformat(str(v))
    except ValueError:
        return None


def _version(v: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", v))


def _words(text: str) -> str:
    return " ".join(re.sub(r"[`*_>#\-]", " ", text).lower().split())


# board -----------------------------------------------------------------------------------------


def check_board(board: Path) -> list[str]:
    if not board.is_file():
        return []
    kb = board.stat().st_size / 1024
    # ponytail: open question 7 proposed a fixed 4 KB that only reports; open question 13 (the
    # board's section names) is not settled, so the check reads no section.
    if kb <= BOARD_MAX_KB:
        return []
    return [
        f"{board} is {kb:.1f} KB, over {BOARD_MAX_KB} KB: move finished items to a dated archive"
    ]


# retention -------------------------------------------------------------------------------------


def _registries(values: cos_values.Values) -> list[Path]:
    root = values.path("registry")
    out = [root]
    for m in values.get("managers"):
        r = Path(m["registry"]).expanduser()
        out.append(r if r.is_absolute() else root.parent / r)
    return out


def _live_text(registries: list[Path]) -> str:
    """Every registry and state file's text. A registry that exists but cannot be read raises."""
    text = []
    for reg in registries:
        for f in (reg, reg.with_suffix(".state.json")):
            if f.exists():
                text.append(f.read_text())  # a directory or an unreadable file raises OSError
    return "\n".join(text)


def check_retention(
    values: cos_values.Values, today: dt.date, *, archive: bool
) -> tuple[list[str], list[str]]:
    """(findings, archived paths). A file a registry or state names is never a candidate."""
    reports = values.path("reports_dir")
    if not reports.is_dir():
        return [], []
    try:
        live = _live_text(_registries(values))
    except OSError as e:
        return [f"retention skipped, a registry cannot be read ({e}): nothing archived"], []
    skip = {values.path("board"), values.path("registry"), values.path("decisions.file")}
    if values.file:
        skip.add(values.file.resolve())
    found, moved = [], []
    for f in sorted(reports.iterdir()):
        if not f.is_file() or f in skip or f.name.startswith("."):
            continue
        if f.suffix in (".registry",) or f.name.endswith((".state.json", ".events.jsonl")):
            continue
        age = (today - dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc).date()).days
        # ponytail: a name found anywhere in a registry or state file counts as live (a few
        # reports stay that should go, none that are live is moved).
        if age <= RETENTION_DAYS or f.name in live or str(f) in live:
            continue
        if archive:
            dest = reports / "archive" / f.name
            dest.parent.mkdir(exist_ok=True)
            if dest.exists():
                dest = dest.with_name(f"{dest.stem}.{int(f.stat().st_mtime)}{dest.suffix}")
            f.rename(dest)
            moved.append(str(dest))
            found.append(f"archived {f.name} ({age} days old, no live lead names it)")
        else:
            found.append(f"{f.name} is {age} days old and no live lead names it (would archive)")
    return found, moved


# decisions -------------------------------------------------------------------------------------


def check_decisions(values: cos_values.Values, today: dt.date) -> list[str]:
    out: list[str] = []

    def judge(label: str, until) -> None:
        d = _date(until)
        if d is None:
            out.append(f"{label}: no end date (add `until`)")
        elif d < today:
            out.append(f"{label}: ended {d}, drop it from the values file")

    budget = values.get("budget")
    if budget:
        judge("budget", budget.get("until"))
    for i, item in enumerate(values.get("parked")):
        label = f"parked[{i}]" + (f" {item.get('item')}" if isinstance(item, dict) else "")
        judge(label, item.get("until") if isinstance(item, dict) else None)
    return out


# pack lag --------------------------------------------------------------------------------------


def latest_releases(pack_repo: str) -> dict[str, str]:
    r = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", pack_repo, "*-v*"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    if r.returncode:
        raise RuntimeError(f"git ls-remote {pack_repo}: {r.stderr.strip()}")
    best: dict[str, str] = {}
    for line in r.stdout.splitlines():
        m = re.search(r"refs/tags/(.+)-v(\d+(?:\.\d+)*)$", line)
        if m and (m[1] not in best or _version(m[2]) > _version(best[m[1]])):
            best[m[1]] = m[2]
    return best


def hosts_in_scope(
    values: cos_values.Values, hosts_json: str | None
) -> tuple[list[str], list[str]]:
    """(hosts to scan, hosts not reached): every host of Omnigent's host registry, an offline one not reached.

    No registry (no ``server``, no ``--hosts-json``) means no host to reach: the scan once fell back to the
    local hostname, which no installed command was ever given, so it always read "not reached"."""
    try:
        rows = omnigent_hosts.rows(values.get("server"), hosts_json)
    except omnigent_hosts.HostsError as e:
        return [], [f"hosts ({e})"]
    online, offline = [], []
    for h in rows or []:
        if h["name"]:
            (online if h["status"] == "online" else offline).append(h["name"])
    return sorted(set(online)), [
        f"{h} (offline in Omnigent's host registry)" for h in sorted(set(offline))
    ]


def installed_versions(out: str) -> dict | None:
    """``{package: version}`` from a JSON map, or from every package of an ``apm.lock.yaml``."""
    try:
        data = json.loads(out)
    except ValueError:
        import yaml

        try:
            data = yaml.safe_load(out)
        except yaml.YAMLError:
            return None
    if isinstance(data, dict) and isinstance(data.get("dependencies"), list):
        return {
            str(d["name"]): str(d["version"])
            for d in data["dependencies"]
            if isinstance(d, dict) and d.get("name") and d.get("version")
        }
    return data if isinstance(data, dict) else None


def check_pack_lag(
    hosts: list[str], installed_cmd: str | None, pack_repo: str
) -> tuple[list[str], list[str]]:
    """(findings, hosts not reached)."""
    if not hosts:
        return [], []
    if not installed_cmd:
        return [], list(hosts)
    try:
        latest = latest_releases(pack_repo)
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as e:
        return [], [f"{h} (latest releases unreadable: {e})" for h in hosts]
    found, missed = [], []
    for host in hosts:
        try:
            r = subprocess.run(
                shlex.split(installed_cmd.replace("{host}", shlex.quote(host))),
                capture_output=True,
                text=True,
                timeout=120,
                check=False,
            )
            installed = installed_versions(r.stdout) if r.returncode == 0 else None
            if not isinstance(installed, dict):
                raise TypeError(r.stderr.strip() or "no JSON object")
        except (ValueError, TypeError, OSError, subprocess.TimeoutExpired) as e:
            missed.append(f"{host} ({e})")
            continue
        for pkg, have in sorted(installed.items()):
            want = latest.get(pkg)
            if want and _version(str(have)) < _version(want):
                found.append(f"{host}: {pkg} {have} is behind the release {want}")
    return found, missed


# restate ---------------------------------------------------------------------------------------


def pack_sentences(pack: Path) -> dict[str, str]:
    """Normalized sentence -> the skill it is from, for every long enough sentence in the pack.

    Every Markdown file of a skill counts (role files and references too), not only SKILL.md.
    """
    out: dict[str, str] = {}
    for f in sorted(pack.glob("*/skills/*/**/*.md")):
        skill = f.relative_to(pack).parts[2]
        raw = f.read_text()
        text = re.sub(r"\n\s*\n", "\n", raw.split("---", 2)[-1] if raw.startswith("---") else raw)
        for s in re.split(r"(?<=[.!?])\s+|\n", text):
            n = _words(s)
            if len(n.split()) >= MIN_WORDS:
                out.setdefault(n, skill)
    return out


def standing_decisions(board: Path) -> str:
    """The text under the board's ``## Standing decisions`` heading, up to the next ``## ``."""
    if not board.is_file():
        return ""
    m = re.search(
        r"^## Standing decisions[^\n]*\n(.*?)(?=^## |\Z)",
        board.read_text(),
        re.MULTILINE | re.DOTALL,
    )
    return m[1] if m else ""


def manager_nodes(values: cos_values.Values) -> list[Path]:
    """The folder of each manager's board: a node of the tree of coordinators."""
    root = values.path("board")
    nodes = []
    for m in values.get("managers"):
        b = Path(m["board"]).expanduser()
        nodes.append((b if b.is_absolute() else root.parent / b).parent)
    return nodes


def check_nodes(nodes: list[Path], pack: Path | None) -> list[str]:
    """Findings for a manager node's setup file that copies a sentence of the pack."""
    if pack is None or not pack.is_dir():
        return []
    rules, found = pack_sentences(pack), []
    for node in dict.fromkeys(nodes):
        for n in SETUP_FILES:
            f = node / n
            if f.is_file():
                body = _words(f.read_text())
                found += [
                    f"manager node {node.name}: {n} restates the {skill} skill: “{rule[:70]}…”"
                    for rule, skill in rules.items()
                    if rule in body
                ]
    return found


def check_restate(
    repos: list[str],
    checkouts: Path | None,
    pack: Path | None,
    board: Path | None = None,
    nodes: list[Path] | None = None,
) -> tuple[list[str], list[str]]:
    """(findings, repos not reached)."""
    found, missed = [], []
    found += check_nodes(nodes or [], pack)
    if pack is not None and pack.is_dir() and board is not None:
        body = _words(standing_decisions(board))
        for rule, skill in pack_sentences(pack).items():
            if rule in body:
                found.append(f"board: Standing decisions restate the {skill} skill: “{rule[:70]}…”")
    if not repos:
        return found, []
    if checkouts is None or pack is None or not pack.is_dir():
        return found, [f"{r} (no --checkouts and --pack to read it with)" for r in repos]
    rules = pack_sentences(pack)
    for repo in repos:
        root = checkouts / repo.rsplit("/", 1)[-1]
        if not root.is_dir():
            missed.append(f"{repo} (no checkout at {root})")
            continue
        files = [root / n for n in (*SETUP_FILES, *REPO_DOCS)]
        for f in files:
            if not f.is_file():
                continue
            body = _words(f.read_text())
            for rule, skill in rules.items():
                if rule in body:
                    found.append(
                        f"{repo}: {f.relative_to(root)} restates the {skill} skill: “{rule[:70]}…”"
                    )
    return found, missed


# wip -------------------------------------------------------------------------------------------


def _iso_age_days(ts_str: str | None, today: dt.date) -> int | None:
    if not ts_str:
        return None
    try:
        parsed = dt.datetime.fromisoformat(str(ts_str).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (today - parsed.date()).days


def _active_leads(registries: list[Path]) -> tuple[set[str], str]:
    """(active session IDs, combined text of active registry entries and their state entries)."""
    sessions: set[str] = set()
    parts: list[str] = []
    for reg in registries:
        if not reg.exists():
            continue
        reg_text = reg.read_text()
        parts.append(reg_text)
        reg_sessions: set[str] = set()
        for line in reg_text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            sid = stripped.split("=", 1)[0].strip()
            if sid:
                reg_sessions.add(sid)
                sessions.add(sid)
        state_file = reg.with_suffix(".state.json")
        if state_file.exists() and reg_sessions:
            try:
                state = json.loads(state_file.read_text())
            except ValueError:
                state = None
            if isinstance(state, dict):
                active_state = {k: v for k, v in state.items() if k in reg_sessions}
                if active_state:
                    parts.append(json.dumps(active_state))
    return sessions, "\n".join(parts)


def _has_active_lead(
    sessions: set[str],
    live_text: str,
    number: int | None,
    *,
    head_ref: str = "",
    comment_bodies: list[str] | None = None,
) -> bool:
    if not sessions and not live_text:
        return False
    for body in comment_bodies or ():
        for sid in SESSION_LINK_RE.findall(body):
            if sid in sessions:
                return True
    if number is not None and re.search(
        rf"(?<!\d)#{number}(?!\d)|/(?:issues|pull)/{number}(?!\d)", live_text
    ):
        return True
    return bool(head_ref and re.search(rf"(?<![\w/-]){re.escape(head_ref)}(?![\w/-])", live_text))


def _normalize_graphql_repo(repo_data: dict) -> dict:
    """Convert raw GitHub GraphQL ``data.repository`` into the normalized WIP snapshot."""
    truncated: list[str] = []
    pr_conn = repo_data.get("pullRequests") or {}
    if (pr_conn.get("pageInfo") or {}).get("hasNextPage"):
        truncated.append("pullRequests")
    prs = []
    for node in pr_conn.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        closing = [
            c["number"]
            for c in ((node.get("closingIssuesReferences") or {}).get("nodes") or [])
            if isinstance(c, dict) and c.get("number") is not None
        ]
        prs.append(
            {
                "number": node.get("number"),
                "title": node.get("title") or "",
                "is_draft": bool(node.get("isDraft")),
                "updated_at": node.get("updatedAt"),
                "head_ref": node.get("headRefName") or "",
                "closing_issues": closing,
                "body": node.get("body") or "",
                "author": node.get("author") or {},
            }
        )
    issue_conn = repo_data.get("issues") or {}
    if (issue_conn.get("pageInfo") or {}).get("hasNextPage"):
        truncated.append("issues")
    issues = []
    for node in issue_conn.get("nodes") or []:
        if not isinstance(node, dict):
            continue
        labels = [
            lbl["name"]
            for lbl in ((node.get("labels") or {}).get("nodes") or [])
            if isinstance(lbl, dict) and lbl.get("name")
        ]
        assignees = [
            a["login"]
            for a in ((node.get("assignees") or {}).get("nodes") or [])
            if isinstance(a, dict) and a.get("login")
        ]
        comments = [
            {"body": c.get("body") or "", "created_at": c.get("createdAt")}
            for c in ((node.get("comments") or {}).get("nodes") or [])
            if isinstance(c, dict)
        ]
        sub_issues = dict(node.get("subIssuesSummary") or {})
        sub_nodes = (node.get("subIssues") or {}).get("nodes") or []
        sub_issues["open"] = [
            {
                "number": c.get("number"),
                "updated_at": c.get("updatedAt"),
                "repo": (c.get("repository") or {}).get("nameWithOwner"),
            }
            for c in sub_nodes
            if isinstance(c, dict) and c.get("state") == "OPEN"
        ]
        issues.append(
            {
                "number": node.get("number"),
                "title": node.get("title") or "",
                "updated_at": node.get("updatedAt"),
                "labels": labels,
                "assignees": assignees,
                "claim_comments": comments,
                "sub_issues": sub_issues,
                "body": node.get("body") or "",
            }
        )
    proj_conn = repo_data.get("projectsV2") or {}
    if (proj_conn.get("pageInfo") or {}).get("hasNextPage"):
        truncated.append("projectsV2")
    board_items = []
    for proj in proj_conn.get("nodes") or []:
        if not isinstance(proj, dict):
            continue
        item_conn = proj.get("items") or {}
        if (item_conn.get("pageInfo") or {}).get("hasNextPage") and "board_items" not in truncated:
            truncated.append("board_items")
        for item in item_conn.get("nodes") or []:
            if not isinstance(item, dict):
                continue
            status = (item.get("fieldValueByName") or {}).get("name") or ""
            content = item.get("content") or {}
            if not isinstance(content, dict) or content.get("number") is None:
                continue
            board_items.append(
                {
                    "number": content.get("number"),
                    "kind": (content.get("__typename") or "issue").lower(),
                    "title": content.get("title") or "",
                    "status": status,
                    "state": content.get("state") or content.get("prState") or "OPEN",
                    "updated_at": content.get("updatedAt"),
                    "repo": (content.get("repository") or {}).get("nameWithOwner"),
                    "session": (item.get("session") or {}).get("text") or "",
                }
            )
    return {
        "pull_requests": prs,
        "issues": issues,
        "board_items": board_items,
        "truncated": truncated,
    }


def _gh_graphql(query: str, **variables: str | bool) -> dict:
    """``data`` of one ``gh api graphql`` call; a failure raises."""
    cmd = ["gh", "api", "graphql", "-f", f"query={query}"]
    for name, value in variables.items():
        # -F types a boolean; -f keeps a string that looks like a number a string
        cmd += ["-F", f"{name}={str(value).lower()}"] if isinstance(value, bool) else []
        cmd += ["-f", f"{name}={value}"] if isinstance(value, str) else []
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, check=False)
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"gh api graphql exited {r.returncode}")
    data = json.loads(r.stdout).get("data")
    if not isinstance(data, dict):
        raise TypeError("missing data in GraphQL response")
    return data


def _read_pages(conn: dict, fetch: Callable[[str], dict]) -> None:
    """Append ``conn``'s later pages to its nodes, up to ``WIP_MAX_PAGES`` in all.

    ``hasNextPage`` stays true when pages are left, so the connection reads as truncated."""
    for _ in range(WIP_MAX_PAGES - 1):
        info = conn.get("pageInfo") or {}
        if not (info.get("hasNextPage") and info.get("endCursor")):
            return
        try:
            page = fetch(info["endCursor"])
        except (ValueError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            # the pages already read still count, and the connection is reported as truncated
            print(f"warning: a later page could not be read: {e}", file=sys.stderr)
            return
        conn["nodes"] = [*(conn.get("nodes") or []), *(page.get("nodes") or [])]
        conn["pageInfo"] = page.get("pageInfo") or {}


def _fetch_wip_gh(repo: str) -> dict:
    if "/" not in repo:
        raise ValueError(f"invalid repo name {repo!r}")
    owner, name = repo.split("/", 1)

    def read(**variables: str | bool) -> dict:
        node = _gh_graphql(WIP_GRAPHQL, owner=owner, name=name, **variables).get("repository")
        if not isinstance(node, dict):
            raise TypeError("missing data.repository in GraphQL response")
        return node

    def board_page(project: str, after: str) -> dict:
        node = _gh_graphql(BOARD_GRAPHQL, id=project, after=after).get("node")
        if not isinstance(node, dict) or not isinstance(node.get("items"), dict):
            raise TypeError("missing data.node.items in GraphQL response")
        return node["items"]

    data = read()
    _read_pages(
        data.get("pullRequests") or {},
        lambda c: read(prAfter=c, issues=False, boards=False)["pullRequests"],
    )
    _read_pages(
        data.get("issues") or {},
        lambda c: read(issueAfter=c, prs=False, boards=False)["issues"],
    )
    for proj in (data.get("projectsV2") or {}).get("nodes") or []:
        if isinstance(proj, dict) and proj.get("id"):
            _read_pages(proj.get("items") or {}, lambda c, pid=proj["id"]: board_page(pid, c))
    return _normalize_graphql_repo(data)


def _fetch_wip_cmd(repo: str, cmd: str) -> dict:
    r = subprocess.run(
        shlex.split(cmd.replace("{repo}", shlex.quote(repo))),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"wip-cmd exited {r.returncode}")
    data = json.loads(r.stdout)
    if not isinstance(data, dict):
        raise TypeError("wip-cmd did not print a JSON object")
    if "pullRequests" in data or "projectsV2" in data:
        return _normalize_graphql_repo(data)
    return data


class SessionLookup:
    """Session id -> state, each asked once: ``archived``, ``missing``, ``running``, ..., ``unknown``.

    ``unknown`` (no server, another server's link, a failed lookup) proves nothing, so callers fall
    back to the age check. ``errors`` holds the failed lookups."""

    def __init__(self, server: str | None, status_cmd: str | None = None) -> None:
        self.cmd = status_cmd
        self.base = (server or "").rstrip("/").split("://")[-1]
        self.adapter = intake_dispatcher.OmnigentRuntimeAdapter(server) if server else None
        self.seen: dict[str, str] = {}
        self.errors: list[str] = []
        self.failed_in_a_row = 0

    def state(self, link: str) -> str:
        m = SESSION_LINK_RE.search(link)
        if not m:
            return "unknown"
        server = link[: m.start()]  # empty for the hostless `/c/<id>` a public repo's record holds
        # a session of another server would read as missing here
        if not self.cmd and not (self.base and (not server or server.endswith(self.base))):
            return "unknown"
        sid = m[1]
        if sid not in self.seen:
            if self.failed_in_a_row >= LOOKUP_MAX_ERRORS:
                return "unknown"
            try:
                self.seen[sid] = self._ask(sid)
                self.failed_in_a_row = 0
            except (ValueError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
                self.seen[sid] = "unknown"
                self.errors.append(f"session {sid} ({e})")
                self.failed_in_a_row += 1
        # a hostless link may be another server's session, so only what this server knows of it counts
        if not server and not self.cmd and self.seen[sid] == "missing":
            return "unknown"
        return self.seen[sid]

    def _ask(self, sid: str) -> str:
        if self.cmd:
            r = subprocess.run(
                shlex.split(self.cmd.replace("{session}", shlex.quote(sid))),
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            if r.returncode or not r.stdout.strip():
                raise RuntimeError(r.stderr.strip() or f"session-status-cmd exited {r.returncode}")
            return r.stdout.strip()
        assert self.adapter
        status = self.adapter.status(sid)
        if status.error:
            raise RuntimeError(status.error)
        return status.state


def _claim_links(comment_bodies: list[str]) -> list[str]:
    """Links of the sessions holding the claim: the newest claim record's and each later ``Session:`` line's.

    A newer claim record replaces what came before it, and ``Released:`` clears it, so a claim that
    was handed over is never judged by the session that gave it up."""
    links: list[str] = []
    for body in comment_bodies:
        record = CLAIM_RECORD_RE.match(body)
        # a handover names the old session too (`From:`), so its `Session:` line comes first
        named = SESSION_LINE_RE.findall(body) or (CLAIM_LINK_RE.findall(body) if record else [])
        if record:
            links = [] if record[1].lower() == "released" else named
        else:
            links += named
    return [link for link in links if SESSION_LINK_RE.search(link)]


def _dead_claim(links: list[str], lookup: SessionLookup) -> str:
    """``session <id> archived, ...`` when every session holding the claim is archived or gone, else ""."""
    states = {SESSION_LINK_RE.search(link)[1]: lookup.state(link) for link in links}
    if not states or any(s not in ("archived", "missing") for s in states.values()):
        return ""
    return ", ".join(f"session {sid} {state}" for sid, state in states.items())


def _is_bot_author(author: object) -> bool:
    """Whether a PR's author is a bot, which no lead drives; an absent author is not one.

    GraphQL types a bot ``Bot``; ``gh pr list --json author`` spells it ``app/<name>``."""
    if not isinstance(author, dict):
        return False
    login = str(author.get("login") or "")
    return (
        author.get("__typename") == "Bot"
        or login.startswith("app/")
        or login.endswith("[bot]")
        or login in ("renovate", "dependabot")
    )


def _eval_repo_wip(
    repo: str,
    snapshot: dict,
    today: dt.date,
    stale_days: int,
    sessions: set[str],
    live_text: str,
    lookup: SessionLookup,
) -> list[str]:
    found: list[str] = []
    prs = snapshot.get("pull_requests") or []
    issues = snapshot.get("issues") or []
    board_items = snapshot.get("board_items") or []

    linked_issues: set[int] = set()
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        for n in pr.get("closing_issues") or []:
            if isinstance(n, int):
                linked_issues.add(n)
        for m in ISSUE_REF_RE.findall(pr.get("body") or ""):
            linked_issues.add(int(m))

    # 1. Stalled draft PRs
    for pr in prs:
        if not isinstance(pr, dict):
            continue
        is_draft = bool(pr.get("is_draft", pr.get("isDraft", False)))
        if not is_draft or _is_bot_author(pr.get("author")):
            continue
        num = pr.get("number")
        title = pr.get("title") or ""
        head_ref = pr.get("head_ref") or pr.get("headRefName") or ""
        age = _iso_age_days(pr.get("updated_at") or pr.get("updatedAt"), today)
        if age is None or age < stale_days:
            continue
        if _has_active_lead(sessions, live_text, num, head_ref=head_ref):
            continue
        found.append(f"{repo} PR #{num} (draft, idle {age}d, no active lead): {title}")

    comments_of: dict[int | None, list[str]] = {}
    updated_at: dict[int | None, str | None] = {}
    for issue in issues:
        if isinstance(issue, dict) and str(issue.get("state") or "OPEN").upper() == "OPEN":
            updated_at[issue.get("number")] = issue.get("updated_at") or issue.get("updatedAt")
            comments_of[issue.get("number")] = [
                c.get("body") or "" if isinstance(c, dict) else str(c)
                for c in issue.get("claim_comments") or []
            ]

    def stalled(sub: dict) -> bool:
        """An open sub-issue idle for ``stale_days`` with no closing PR and no active lead."""
        num, here = sub.get("number"), (sub.get("repo") or repo).lower() == repo.lower()
        age = _iso_age_days(sub.get("updated_at"), today)
        # ponytail: another repo's PRs are not in this snapshot, so its sub-issue is judged by age and lead
        return (
            age is not None
            and age >= stale_days
            and not (here and num in linked_issues)
            and not _has_active_lead(
                sessions,
                live_text,
                num,
                comment_bodies=comments_of.get(num) if here else None,
            )
        )

    dead_claims: set[int | None] = set()

    # 2. Orphaned claims / started issues & 4. open epics, 100% closed or partly done and stalled
    for issue in issues:
        if not isinstance(issue, dict):
            continue
        state = str(issue.get("state") or "OPEN").upper()
        if state != "OPEN":
            continue
        num = issue.get("number")
        title = issue.get("title") or ""
        labels = [str(lbl).lower() for lbl in (issue.get("labels") or [])]
        assignees = [a for a in (issue.get("assignees") or []) if a]
        comment_bodies = comments_of[num]
        has_claim_comment = any(
            re.search(r"(?i)\bclaim(?:ed)?:", b) or SESSION_LINK_RE.search(b)
            for b in comment_bodies
        )
        is_claimed = bool(assignees or (set(labels) & CLAIMED_LABELS) or has_claim_comment)
        age = _iso_age_days(issue.get("updated_at") or issue.get("updatedAt"), today)
        if (
            is_claimed
            and num not in linked_issues
            and not _has_active_lead(sessions, live_text, num, comment_bodies=comment_bodies)
        ):
            links = _claim_links(comment_bodies)
            if dead := _dead_claim(links, lookup):
                dead_claims.add(num)
                found.append(
                    f"{repo} issue #{num} (dead-session claim: {dead}, no open PR or active lead): {title}"
                )
            elif (
                age is not None
                and age >= stale_days
                and not any(lookup.state(link) == "running" for link in links)
            ):
                found.append(
                    f"{repo} issue #{num} (orphaned claim, idle {age}d, no open PR or active lead): {title}"
                )

        # Open epic: 100% closed, or partly done with every open sub-issue stalled
        sub = issue.get("sub_issues") or issue.get("subIssuesSummary") or {}
        total = int(sub.get("total") or 0) if isinstance(sub, dict) else 0
        completed = int(sub.get("completed") or 0) if isinstance(sub, dict) else 0
        open_subs = (sub.get("open") or []) if isinstance(sub, dict) else []
        if total == 0:
            checks = TASKLIST_ISSUE_RE.findall(issue.get("body") or "")
            if checks:
                total = len(checks)
                completed = sum(1 for box, _ in checks if box.lower() == "x")
                open_subs = [
                    {"number": int(n), "updated_at": updated_at.get(int(n))}
                    for box, n in checks
                    if box == " "
                ]
        if total > 0 and completed >= total:
            found.append(
                f"{repo} epic #{num} (100% of {total} sub-issues closed, still open): {title}"
            )
        # fewer open sub-issues listed than counted: one of them may be moving, so nothing is claimed
        elif 0 < completed < total <= completed + len(open_subs) and all(map(stalled, open_subs)):
            names = ", ".join(
                f"{'' if (o.get('repo') or repo).lower() == repo.lower() else o['repo']}#{o.get('number')}"
                for o in open_subs
            )
            found.append(
                f"{repo} epic #{num} ({completed} of {total} sub-issues closed, every open one idle"
                f" {stale_days}d or more with no open PR or active lead: {names}): {title}"
            )

    # 3. Stale or closed In-Progress board items
    seen_board: set[tuple[str, int | None]] = set()
    for item in board_items:
        if not isinstance(item, dict):
            continue
        if str(item.get("status") or "").strip().lower() != "in progress":
            continue
        num = item.get("number")
        kind = str(item.get("kind") or "issue").lower()
        key = (kind, num)
        if key in seen_board:
            continue
        seen_board.add(key)
        title = item.get("title") or ""
        state = str(item.get("state") or "OPEN").upper()
        if state in ("CLOSED", "MERGED"):
            found.append(
                f"{repo} board item #{num} (In progress on board, but {state.lower()}): {title}"
            )
            continue
        here = (item.get("repo") or repo).lower() == repo.lower()
        if here and num in dead_claims:
            continue  # reported above, with the session
        bodies = comments_of.get(num, []) if here and kind == "issue" else []
        if _has_active_lead(sessions, live_text, num, comment_bodies=bodies):
            continue
        # the board's own Session field is what the claim last wrote, so it wins over the comments
        links = CLAIM_LINK_RE.findall(item.get("session") or "") or _claim_links(bodies)
        # ponytail: a PR is its own open work, and another repo's PRs are not in this snapshot
        judged = here and kind == "issue" and num not in linked_issues
        if judged and (dead := _dead_claim(links, lookup)):
            found.append(
                f"{repo} board item #{num} (In progress on board, dead-session claim: {dead},"
                f" no open PR or active lead): {title}"
            )
            continue
        age = _iso_age_days(item.get("updated_at") or item.get("updatedAt"), today)
        if age is None or age < stale_days:
            continue
        if any(lookup.state(link) == "running" for link in links):
            continue
        found.append(
            f"{repo} board item #{num} (In progress on board, idle {age}d, no active lead): {title}"
        )

    return found


def check_wip(
    values: cos_values.Values,
    today: dt.date,
    *,
    enabled: bool,
    wip_cmd: str | None,
    wip_json: str | None,
    stale_days: int,
    session_status_cmd: str | None = None,
) -> tuple[list[str], list[str]]:
    """(findings, repos and sessions not reached)."""
    if not (enabled or wip_cmd or wip_json):
        return [], []
    repos = values.get("hygiene.repos")
    if not repos:
        return [], ["wip (no hygiene.repos configured)"]
    try:
        sessions, live_text = _active_leads(_registries(values))
    except OSError as e:
        return [], [f"wip skipped, a registry cannot be read ({e})"]

    preloaded: dict | None = None
    if wip_json:
        try:
            loaded = json.loads(Path(wip_json).expanduser().read_text())
            if not isinstance(loaded, dict):
                raise TypeError("wip-json must be a JSON object mapping repo -> snapshot")
            preloaded = loaded
        except (OSError, ValueError, TypeError) as e:
            return [], [f"wip ({e})"]

    lookup = SessionLookup(values.get("server"), session_status_cmd)
    found, missed = [], []
    for repo in repos:
        try:
            if preloaded is not None:
                if repo not in preloaded or not isinstance(preloaded[repo], dict):
                    missed.append(f"{repo} (missing from wip data)")
                    continue
                snap = preloaded[repo]
                if "pullRequests" in snap or "projectsV2" in snap:
                    snap = _normalize_graphql_repo(snap)
            elif wip_cmd:
                snap = _fetch_wip_cmd(repo, wip_cmd)
            else:
                snap = _fetch_wip_gh(repo)
            found += _eval_repo_wip(repo, snap, today, stale_days, sessions, live_text, lookup)
            truncated = snap.get("truncated") or []
            if truncated:
                missed.append(
                    f"{repo} (truncated: {', '.join(str(t) for t in truncated)} has more pages)"
                )
        except (ValueError, TypeError, RuntimeError, OSError, subprocess.TimeoutExpired) as e:
            missed.append(f"{repo} ({e})")
            continue
    return found, missed + lookup.errors


# watchdog --------------------------------------------------------------------------------------


def _scheduled_tasks(server: str | None, tasks_json: str | None) -> list[dict]:
    if tasks_json:
        data = json.loads(Path(tasks_json).expanduser().read_text())
    elif server:
        adapter = intake_dispatcher.OmnigentRuntimeAdapter(server)
        code, data = adapter._call("GET", "/v1/scheduled-tasks")
        if code >= 400:
            raise RuntimeError(f"HTTP {code}")
    else:
        raise ValueError("no server set and no --tasks-json")
    if isinstance(data, dict):
        data = data.get("scheduled_tasks", data.get("data"))
    if not isinstance(data, list):
        raise TypeError("no list of scheduled tasks")
    return [t for t in data if isinstance(t, dict)]


def check_watchdog(
    server: str | None,
    now: dt.datetime,
    *,
    report_file: str | None,
    required: list[str],
    tasks_json: str | None,
) -> tuple[list[str], list[str]]:
    """(findings, what was not reached). Nothing asked for is nothing checked."""
    found: list[str] = []
    if report_file:
        f = Path(report_file).expanduser()
        try:
            written = dt.datetime.fromtimestamp(f.stat().st_mtime, dt.timezone.utc)
        except OSError:
            found.append(f"{f.name}: no hygiene report there, so the scan may not be running")
        else:
            hours = (now - written).total_seconds() / 3600
            if hours > REPORT_MAX_HOURS:
                found.append(
                    f"{f.name}: the hygiene report is {hours:.0f}h old, over {REPORT_MAX_HOURS}h"
                )
    if not required:
        return found, []
    try:
        tasks = _scheduled_tasks(server, tasks_json)
    except (ValueError, TypeError, RuntimeError, OSError) as e:
        return found, [f"scheduled tasks ({e})"]
    for want in required:
        states = [str(t.get("state")) for t in tasks if want in (t.get("name"), t.get("id"))]
        if not states:
            found.append(f"required task {want!r} is not among the scheduled tasks")
        elif "active" not in states:
            found.append(f"required task {want!r} is {states[0]}")
    return found, []


# rules -----------------------------------------------------------------------------------------


def check_rules(
    values: cos_values.Values,
    now: dt.datetime,
    *,
    archive: bool,
    no_forge: bool = False,
) -> tuple[list[str], list[str], list[str]]:
    """(findings, archived paths, refs not reached). No-op when the setup has no ``rules.yml``."""
    if not rules.has_rules(values.home):
        return [], [], []
    found: list[str] = []
    archived: list[str] = []
    checked = rules.check_home(values.home, now=now)
    found.extend(f"schema: {err}" for err in checked["errors"])
    pruned = rules.prune_home(
        values.home,
        now=now,
        dry_run=not archive,
        no_forge=no_forge,
        configured_board=values.path("board"),
    )
    for item in pruned["archived"]:
        if archive:
            found.append(
                f"archived rule [{item['id']}] ({item['scope']}, {item['kind']}): {item['reason']}"
            )
        else:
            found.append(
                f"rule [{item['id']}] ({item['scope']}, {item['kind']}): {item['reason']} (would archive)"
            )
    if archive and pruned["archived"] and pruned["archive_file"]:
        archived.append(pruned["archive_file"])
    for item in pruned["stale_permanent"]:
        found.append(
            f"review permanent rule [{item['id']}] ({item['scope']}): "
            f"last confirmed {item['last_confirmed']} ({item['age_days']}d ago) — {item['rule']}"
        )
    found.extend(pruned["board_sprawl"])
    return found, archived, list(pruned["not_reached"])


# main ------------------------------------------------------------------------------------------


def scan(values: cos_values.Values, args: argparse.Namespace) -> dict:
    today = _date(args.today) if args.today else dt.datetime.now(dt.timezone.utc).date()
    if args.now:
        now = dt.datetime.fromisoformat(args.now.replace("Z", "+00:00"))
    elif args.today and today is not None:
        now = dt.datetime(today.year, today.month, today.day, 12, 0, 0, tzinfo=dt.timezone.utc)
    else:
        now = dt.datetime.now(dt.timezone.utc)
    retention, archived = check_retention(values, today, archive=not args.no_archive)
    hosts, offline = hosts_in_scope(values, args.hosts_json)
    lag, host_miss = check_pack_lag(hosts, args.installed_cmd, args.pack_repo or DEFAULT_PACK_REPO)
    host_miss = offline + host_miss
    restate, repo_miss = check_restate(
        values.get("hygiene.repos"),
        Path(args.checkouts).expanduser() if args.checkouts else None,
        Path(args.pack).expanduser() if args.pack else None,
        values.path("board"),
        manager_nodes(values),
    )
    wip, wip_miss = check_wip(
        values,
        today,
        enabled=bool(getattr(args, "wip", False)),
        wip_cmd=getattr(args, "wip_cmd", None),
        wip_json=getattr(args, "wip_json", None),
        stale_days=getattr(args, "stale_days", STALE_DAYS),
        session_status_cmd=getattr(args, "session_status_cmd", None),
    )
    watchdog, watchdog_miss = check_watchdog(
        values.get("server"),
        now,
        report_file=args.report_file,
        required=args.require_task,
        tasks_json=args.tasks_json,
    )
    rules_found, rules_archived, rules_miss = check_rules(
        values,
        now,
        archive=not args.no_archive,
        no_forge=bool(getattr(args, "no_rules_forge", False)),
    )
    return {
        "board": check_board(values.path("board")),
        "retention": retention,
        "archived": archived + rules_archived,
        "decisions": check_decisions(values, today),
        "rules": rules_found,
        "pack lag": lag,
        "restate": restate,
        "wip": wip,
        "watchdog": watchdog,
        "not reached": host_miss + repo_miss + wip_miss + watchdog_miss + rules_miss,
    }


def render(report: dict) -> str:
    out = []
    for name, items in report.items():
        if name == "archived":
            continue
        out.append(f"## {name}")
        out += [f"- {i}" for i in items] or ["- none"]
        out.append("")
    return "\n".join(out)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The chief of staff's nightly hygiene scan.")
    ap.add_argument("--file", help="the values file")
    ap.add_argument("--home", help="the setup's home folder")
    ap.add_argument("--today", help=argparse.SUPPRESS)
    ap.add_argument("--now", help=argparse.SUPPRESS)
    ap.add_argument("--no-archive", action="store_true", help="report old reports, move none")
    ap.add_argument(
        "--no-rules-forge",
        action="store_true",
        help="skip GitHub lookups for workaround until_closed rules during rules pruning",
    )
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--pack", help="a clone of the pack (its skills' sentences are the rules)")
    ap.add_argument("--pack-repo", help=f"where releases are tagged (default {DEFAULT_PACK_REPO})")
    ap.add_argument("--installed-cmd", help="prints a host's installed versions as JSON; {host}")
    ap.add_argument("--checkouts", help="folder holding each hygiene.repos repo's checkout")
    ap.add_argument(
        "--hosts-json",
        help='host registry rows ({"hosts": [...]}, as omnigent_agent.py hosts --json prints);'
        " default: read from the setup's server",
    )
    ap.add_argument(
        "--wip",
        action="store_true",
        help="fetch WIP hygiene state from GitHub via gh api graphql for each hygiene.repos entry",
    )
    ap.add_argument("--wip-cmd", help="prints a repo's WIP snapshot as JSON; {repo}")
    ap.add_argument(
        "--wip-json", help="pre-fetched WIP snapshots JSON file mapping repo -> snapshot"
    )
    ap.add_argument(
        "--stale-days",
        type=int,
        default=STALE_DAYS,
        help=f"days idle before a draft PR, claim or In progress board item is stale (default {STALE_DAYS})",
    )
    ap.add_argument(
        "--session-status-cmd",
        help="prints a session's state (archived, missing, running, idle, ...); {session};"
        " default: read from the setup's server",
    )
    ap.add_argument(
        "--report-file",
        help=f"an earlier scan's report: missing or over {REPORT_MAX_HOURS}h old is reported",
    )
    ap.add_argument(
        "--require-task",
        action="append",
        default=[],
        metavar="NAME",
        help="a standing scheduled task (name or id) that must be active; repeatable",
    )
    ap.add_argument(
        "--tasks-json",
        help='scheduled tasks ({"scheduled_tasks": [...]}); default: read from the setup\'s server',
    )
    a = ap.parse_args(argv)
    if a.stale_days < 0:
        print("error: --stale-days must be >= 0", file=sys.stderr)
        return 2
    try:
        report = scan(cos_values.load(a.file, home=a.home), a)
    except cos_values.ValuesError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(json.dumps(report, indent=2) if a.json else render(report))
    return int(any(v for k, v in report.items() if k != "archived"))


if __name__ == "__main__":
    sys.exit(main())
