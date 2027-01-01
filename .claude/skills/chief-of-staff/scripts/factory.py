#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Factory Dashboard: one page for what runs across the factory, kept fresh by this process alone (no LLM).

    uv run factory.py [--home <setup>]          # serve on dashboard.bind:dashboard.port (127.0.0.1:8765)
    uv run factory.py [--home <setup>] --once   # collect once, print the JSON
    uv run factory.py --check                   # offline self-check of the stage rules

The setup's cos.yml names the Omnigent `server`, the `board` and the `dashboard.*` keys: the repos and
their short names, older names and Omnigent project ids that map to them, words kept off the page, Prometheus
(optional) and the address it binds. A setup whose titles name private repos keeps the default 127.0.0.1.

Sources: the Omnigent API (live sessions, the newest 1,000 with archived ones, hosts, question
cards, scheduled tasks, the circuit breaker's status, usage totals) every 60 s; GitHub GraphQL
(issues, PRs, checks, tags of dashboard.repos; about 12 points a repo) every 5 min while someone has the page open, hourly
otherwise; Prometheus (Omnigent's spend by attribute and per PR, burn rate, breaker events and rate limits, when
dashboard.prometheus is set) every 60 s; board.md's "Needs the owner" on each pass; the open asks (factory_asks.py)
every 60 s. factory_work.py sorts it all into Active Initiatives. Its one write is closing an ask that is over, in the served page alone, never with `--once`.
"""

import json
import os
import re
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cos_values
import factory_asks
import factory_sessions
import factory_work
import initiatives as init_mod
from factory_work import compute_progress, ts

# Set from the setup's values by configure(); the pack holds no repo, project or private word of its own.
SERVER, LINK, PROM, BOARD = "", "/c/", None, Path("board.md")
REPORTS_DIR = Path("tmp/loop")
INIT_FILE, MANAGER_BOARDS = Path("initiatives.yml"), []
COORDINATORS = set()  # the configured session ids of the chief of staff and the managers
MANAGER_REPOS = {}  # a manager's session id and its folder -> its repo
EPIC_DAYS, STANDALONE_DAYS = 14, 5  # how long a closed story or merged PR keeps work "moving"
REPOS, PROJECTS, ALIASES = {}, {}, {}
PRIVATE = None  # words a setup keeps off the page (dashboard.redact)
HOME = Path()  # the setup's folder, whose loop config picks the ask store
LAST_GITHUB_ASKS: dict[str, list] = {}
STAGES = ["Idea", "Spec approved", "Building", "Verifying", "Queued", "Shipped"]
SPEC_OK = {"approved:spec", "spec:paths", "approved:plan"}
QUEUE_LABELS = {"queued", "loop:queued", "queue"}
GH_FAST, GH_SLOW, VIEWED = 300, 3600, 1800
LAST_ENDED_IDS: list[set[str]] = [set()]
WAKE = (
    threading.Event()
)  # a view of stale GitHub data wakes the collector instead of waiting for its next pass
# Token-looking strings never reach the page.
SECRET = re.compile(r"\b(gh[pousr]_|github_pat_|sk-|xox[bpa]-|eyJ|AKIA)[A-Za-z0-9_\-.]{8,}")
DIGEST_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.html$")


def configure(values):
    """Read the setup's `server`, `board` and `dashboard.*` values (cos.yml) into the module."""
    global SERVER, LINK, PROM, BOARD, REPORTS_DIR, INIT_FILE, EPIC_DAYS, STANDALONE_DAYS
    global MANAGER_BOARDS, HOME, REPOS, PROJECTS, ALIASES, PRIVATE, MANAGER_REPOS, COORDINATORS
    SERVER = (values.get("server") or os.environ.get("RUNNER_SERVER_URL") or "").rstrip("/")
    PROM = (values.get("dashboard.prometheus") or "").rstrip("/") or None
    LINK, BOARD = SERVER + "/c/", values.path("board")
    REPORTS_DIR = values.path("reports_dir")
    HOME = Path(values.home)
    INIT_FILE = values.path("dashboard.initiatives")
    EPIC_DAYS = values.get("dashboard.epic_moving_days")
    STANDALONE_DAYS = values.get("dashboard.standalone_moving_days")
    mboards, seen_b = [], {BOARD.resolve()}
    for m in values.get("managers") or []:
        bp = m.get("board")
        if not bp:
            continue
        p = Path(bp)
        resolved = p.resolve() if p.is_absolute() else (values.home / p).resolve()
        if resolved not in seen_b:
            seen_b.add(resolved)
            mboards.append((resolved, list(m.get("scope") or [])))
    MANAGER_BOARDS = mboards
    REPOS, PROJECTS, ALIASES = (
        values.get("dashboard.repos"),
        values.get("dashboard.projects"),
        values.get("dashboard.aliases"),
    )
    words = values.get("dashboard.redact")
    PRIVATE = re.compile(r"\b(" + "|".join(words) + r")\b", re.IGNORECASE) if words else None
    MANAGER_REPOS = manager_repos(values.get("managers") or [])
    COORDINATORS = {m["session"] for m in values.get("managers") or [] if m.get("session")}
    COORDINATORS |= {values.get("cos_session")} - {None, ""}


def manager_repos(managers):
    """{session id or folder: repo} of the setup's managers. A manager's folder is its board's; one that also holds
    the root board or another manager's names no single project, so it maps nothing. ponytail: a manager of several
    repos shows under the first of its scope."""
    out, shared = {}, {HOME.resolve(), BOARD.resolve().parent}
    for m in managers:
        if not m["scope"]:
            continue
        name = ALIASES.get(m["scope"][0], m["scope"][0])
        short = name.rsplit("/", 1)[-1]
        repo = next((n for f, n in REPOS.items() if name in (f, f.rsplit("/", 1)[-1], n)), None)
        repo = repo or clean(short, 60)  # not a repo of the page, so its name may be a private word
        if m.get("session"):
            out[m["session"]] = repo
        folder = (HOME / m["board"]).resolve().parent
        if folder in out:
            shared.add(folder)
        out[folder] = repo
    return {k: v for k, v in out.items() if k not in shared}


def address(values):
    """Where the page serves: `dashboard.bind` (127.0.0.1 unless the setup opens it) and `dashboard.port`."""
    return values.get("dashboard.bind"), values.get("dashboard.port")


def clean(text, n=160):
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    t = SECRET.sub("[redacted]", " ".join(t.split()))
    t = PRIVATE.sub("[private]", t) if PRIVATE else t
    return t if len(t) <= n else t[: n - 1] + "…"


# ---- stage rules (pure; --check covers them) -----------------------------------------------------------
def pr_stage(pr, verifying=False):
    """Stage of an open or merged PR from what GitHub shows, plus the CI state and a hold flag."""
    labels = {l["name"] for l in pr["labels"]["nodes"]}
    roll = ((pr.get("commits") or {}).get("nodes") or [{}])[0].get("commit", {}).get(
        "statusCheckRollup"
    ) or {}
    checks = (roll.get("contexts") or {}).get("nodes") or []
    in_queue = any(
        c.get("name") == "Mergify Merge Queue" and c.get("status") in ("QUEUED", "IN_PROGRESS")
        for c in checks
    )
    ci = {
        "SUCCESS": "pass",
        "FAILURE": "fail",
        "ERROR": "fail",
        "PENDING": "running",
        "EXPECTED": "running",
    }.get(roll.get("state"), "none")
    if pr.get("mergedAt"):
        stage = "Shipped"
    elif (
        labels & QUEUE_LABELS
        or in_queue
        or "approved:merge" in labels
        or pr.get("reviewDecision") == "APPROVED"
    ):
        stage = "Queued"
    elif verifying or not pr.get("isDraft"):
        stage = "Verifying"
    else:
        stage = "Building"
    return stage, ci, "loop:hold" in labels


def issue_stage(issue, pr_stages):
    """An issue sits at its most advanced open PR's stage; without one, at its spec state."""
    linked = [
        pr_stages[n]
        for n in (p["number"] for p in issue["closedByPullRequestsReferences"]["nodes"])
        if n in pr_stages
    ]
    if linked:
        return max(linked, key=STAGES.index)
    return "Spec approved" if {l["name"] for l in issue["labels"]["nodes"]} & SPEC_OK else "Idea"


def is_idea(issue):
    """Whether an issue carries the `idea` label (case-insensitive)."""
    return any(str(label).lower() == "idea" for label in (issue.get("labels") or []))


def approved_at(issue):
    """When the issue's spec was approved: the last time `approved:spec` was added, else the last approval label it
    carries. None when it carries none, or GitHub's answer has no such event."""
    on = {l["name"] for l in issue["labels"]["nodes"]} & SPEC_OK
    on = on & {"approved:spec"} or on
    return max(
        (
            e["createdAt"]
            for e in (issue.get("approvals") or {}).get("nodes", [])
            if (e.get("label") or {}).get("name") in on
        ),
        default=None,
    )


def roll_up(own, children):
    """An epic is as far along as its least advanced open story; with none open, its own stage."""
    return min(children, key=STAGES.index) if children else own


def next_step(children):
    """Where an epic's open stories with no PR stand, e.g. '2 stories need a spec · 1 with an approved spec'."""
    idea, ready = children.count("Idea"), children.count("Spec approved")
    return " · ".join(
        ([f"{idea} {'story needs' if idea == 1 else 'stories need'} a spec"] if idea else [])
        + ([f"{ready} with an approved spec"] if ready else [])
    )


def epic_status(kids, done):
    """Whether anyone moves an epic: "Needs owner" when an open story waits on the owner, "Active" when one is being
    built, verified or landed or has a running session, "Waiting" when stories shipped but nobody works on the rest.
    None (show the stage) for an epic nothing has started. A sub-epic passes its own status up."""
    if any(k["needs_owner"] or k.get("status") == "Needs owner" for k in kids):
        return "Needs owner"
    if any(
        STAGES.index(k["stage"]) in (2, 3, 4)
        or k.get("status") == "Active"
        or any(s["status"] == "running" for s in k["sessions"])
        for k in kids
    ):
        return "Active"
    return "Waiting" if done or any(k.get("status") == "Waiting" for k in kids) else None


RECENT = 2 * 86400  # "recently completed": the last 48 h


# ---- GitHub ------------------------------------------------------------------------------------------------
# Every open issue and open PR, read in pages small enough for GitHub's resource limits. MAX_PAGES bounds a runaway
# repo, and the page names a repo that hits it. Epics and approved specs (`tracked`) are searched for as well, so
# they stay on the page even then.
PAGE_SIZE, MAX_PAGES = 50, 20
COMMIT_PAGE_SIZE, COMMIT_BACKFILL_SIZE, MAX_COMMIT_PAGES = 10, 25, 10
ISSUE = "number title url createdAt updatedAt issueFieldValues(first:5){nodes{... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}} labels(first:20){nodes{name}} parent{number repository{nameWithOwner}} subIssuesSummary{total completed} subIssues(first:100){nodes{number closedAt repository{nameWithOwner}}} approvals: timelineItems(last:50, itemTypes:[LABELED_EVENT]){nodes{... on LabeledEvent{createdAt label{name}}}} landed: closedByPullRequestsReferences(last:10, includeClosedPrs:true){nodes{number mergedAt repository{nameWithOwner}}} closedByPullRequestsReferences(first:5, includeClosedPrs:false){nodes{number repository{nameWithOwner}}} blockedBy(first:50){nodes{number state repository{nameWithOwner}}}"
GQL_ISSUES = """query($o:String!,$n:String!,$q:String!,$h:String!,$cursor:String,$first:Boolean=true){
 tracked: search(type:ISSUE, query:$q, first:100) @include(if:$first){ nodes{ ... on Issue{ @ISSUE@ } } }
 held: search(type:ISSUE, query:$h, first:100) @include(if:$first){ nodes{ ... on Issue{ @ISSUE@ } } }
 repository(owner:$o,name:$n){
 issues(states:OPEN, first:@PAGE@, after:$cursor, orderBy:{field:CREATED_AT,direction:DESC}){ pageInfo{hasNextPage endCursor} nodes{ @ISSUE@ } }
}}""".replace("@ISSUE@", ISSUE).replace("@PAGE@", str(PAGE_SIZE))
GQL_OPEN_PRS = """query($o:String!,$n:String!,$cursor:String){
 repository(owner:$o,name:$n){
 open: pullRequests(states:OPEN, first:@PAGE@, after:$cursor, orderBy:{field:CREATED_AT,direction:DESC}){ pageInfo{hasNextPage endCursor} nodes{ number title url body isDraft headRefName baseRefName isCrossRepository author{login} createdAt updatedAt reviewDecision comments(last:30){nodes{body}} labels(first:20){nodes{name}} closingIssuesReferences(first:5){nodes{number repository{nameWithOwner}}} commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:40){nodes{__typename ... on CheckRun{name status conclusion} ... on StatusContext{context state}}}}}}} recentCommits: commits(last:@COMMITS@){pageInfo{hasPreviousPage startCursor} nodes{commit{authoredDate committedDate parents{totalCount}}}} } }
}}""".replace("@PAGE@", str(PAGE_SIZE)).replace("@COMMITS@", str(COMMIT_PAGE_SIZE))
GQL_PR_COMMITS = """query($o:String!,$n:String!,$pr:Int!,$before:String){
 repository(owner:$o,name:$n){
 pullRequest(number:$pr){ commits(last:@COMMITS@, before:$before){ pageInfo{hasPreviousPage startCursor} nodes{ commit{ authoredDate committedDate parents{totalCount} } } } }
}}""".replace("@COMMITS@", str(COMMIT_BACKFILL_SIZE))
GQL_HISTORY = """query($o:String!,$n:String!){
 repository(owner:$o,name:$n){
 done: issues(states:CLOSED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url closedAt stateReason labels(first:20){nodes{name}} subIssuesSummary{total} } }
 merged: pullRequests(states:MERGED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url body mergedAt labels(first:5){nodes{name}} closingIssuesReferences(first:5){nodes{number repository{nameWithOwner}}} } }
 refs(refPrefix:"refs/tags/", first:10, orderBy:{field:TAG_COMMIT_DATE,direction:DESC}){ nodes{ name target{ ... on Tag{tagger{date}} ... on Commit{committedDate} } } }
}}"""
GQL_QUERIES = (GQL_ISSUES, GQL_OPEN_PRS, GQL_HISTORY)
GQL = "\n".join(GQL_QUERIES)


def _gh_graphql(query, variables):
    cmd = ["gh", "api", "graphql", "-f", "query=" + query]
    for flag, k, v in variables:
        cmd.extend([flag, f"{k}={v}"])
    out = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if out.returncode:
        raise RuntimeError((out.stderr.strip() or out.stdout.strip())[:200])
    payload = json.loads(out.stdout)
    data = payload.get("data")
    if not isinstance(data, dict) or data.get("repository") is None:
        errs = payload.get("errors") or []
        msg = "; ".join(
            e.get("message", "") for e in errs if isinstance(e, dict) and e.get("message")
        )
        raise RuntimeError((msg or out.stdout.strip())[:200])
    return data


def _gh_pages(query, variables, key, later=()):
    """The first response of `query`, its `key` connection holding the nodes of every page, newest update first; `later`
    are the variables pages after the first add. Pages are read by creation time, which never changes, so an item
    updated mid-read can't jump behind the cursor. `capped` on the connection says MAX_PAGES ran out with pages left."""
    first = data = _gh_graphql(query, variables)
    nodes, pages = {}, 1
    while True:
        page = data["repository"][key]
        # by number: an item opened between two pages pushes another onto the next page
        nodes.update((n["number"], n) for n in page["nodes"])
        info = page.get("pageInfo") or {}
        if not info.get("hasNextPage") or pages >= MAX_PAGES:
            break
        data = _gh_graphql(query, [*variables, *later, ("-f", "cursor", info["endCursor"])])
        pages += 1
    first["repository"][key] = {
        "nodes": sorted(nodes.values(), key=lambda n: n.get("updatedAt", ""), reverse=True),
        "capped": bool(info.get("hasNextPage")),
    }
    return first


def commit_at(commit):
    """Effective ISO timestamp of a non-merge commit (`min(authoredDate, committedDate)`), or None for merge commits
    (parent count > 1) or missing data."""
    if not isinstance(commit, dict):
        return None
    parents = (commit.get("parents") or {}).get("totalCount")
    if parents is None or parents > 1:
        return None
    dates = [commit[k] for k in ("authoredDate", "committedDate") if commit.get(k)]
    return min(dates, key=ts) if dates else None


def latest_non_merge_commit(pr):
    """ISO timestamp of the latest non-merge commit on `pr`, else None."""
    nodes = ((pr.get("recentCommits") or pr.get("commits") or {}).get("nodes")) or []
    dates = [at for n in nodes if (at := commit_at((n or {}).get("commit")))]
    return max(dates, key=ts) if dates else None


def _backfill_pr_commits(repo_vars, pr, cutoff):
    """When the fetched tail of `pr`'s commits are all merge commits and a non-merge commit after `cutoff` cannot be
    ruled out, read earlier pages until a non-merge commit is found, history passes `cutoff`, or history ends."""
    rc = pr.get("recentCommits")
    if not isinstance(rc, dict) or latest_non_merge_commit(pr) is not None:
        return
    nodes = list(rc.get("nodes") or [])
    info = rc.get("pageInfo") or {}
    pages = 0
    while info.get("hasPreviousPage") and info.get("startCursor") and pages < MAX_COMMIT_PAGES:
        committed = [
            ts(c["committedDate"])
            for n in nodes
            if isinstance(c := (n or {}).get("commit"), dict) and c.get("committedDate")
        ]
        if committed and min(committed) <= cutoff:
            break
        data = _gh_graphql(
            GQL_PR_COMMITS,
            [*repo_vars, ("-F", "pr", str(pr["number"])), ("-f", "before", info["startCursor"])],
        )
        page = ((data["repository"].get("pullRequest") or {}).get("commits")) or {}
        older = page.get("nodes") or []
        if not older:
            break
        nodes = [*older, *nodes]
        pr["recentCommits"] = {"nodes": nodes, "pageInfo": page.get("pageInfo") or {}}
        if latest_non_merge_commit(pr) is not None:
            break
        info = page.get("pageInfo") or {}
        pages += 1


def gh_repo(full, now=None):
    o, n = full.split("/")
    q = f"repo:{full} is:issue is:open label:{','.join(sorted(SPEC_OK))},epic"
    h = f'repo:{full} is:issue is:open label:"loop:hold"'
    repo_vars = [("-F", "o", o), ("-F", "n", n)]
    issues = _gh_pages(
        GQL_ISSUES,
        [*repo_vars, ("-f", "q", q), ("-f", "h", h)],
        "issues",
        later=[("-F", "first", "false")],
    )
    open_prs = _gh_pages(GQL_OPEN_PRS, repo_vars, "open")
    cutoff = (time.time() if now is None else now) - factory_work.COMMIT_WINDOW
    for pr in open_prs["repository"]["open"]["nodes"]:
        _backfill_pr_commits(repo_vars, pr, cutoff)
    history = _gh_graphql(GQL_HISTORY, repo_vars)
    return {
        **issues["repository"],
        **open_prs["repository"],
        **history["repository"],
        "tracked": issues["tracked"],
        "held": issues["held"],
    }


SESSION_ID = re.compile(r"/c/([0-9a-f]{32})\b")


def lead_of(texts):
    """The lead session a GitHub record names: the issue's `Session` field, or a PR's last `Owner: <link>` comment,
    which engineering-loop's `loop.py claim` and `claim --pr` write in every environment, cloud VMs included."""
    ids = [m.group(1) for t in texts if (m := SESSION_ID.search(t or ""))]
    return ids[-1] if ids else None


def in_repo(item, default):
    """The owner/name of the repo a linked issue or PR is in, which may be another one than the item's."""
    full = (item.get("repository") or {}).get("nameWithOwner") or default
    return ALIASES.get(full, full)


def works_on(pr, full):
    """What a PR works on: `issues`, the numbers it closes in its own repo, and `refs`, every "owner/repo#N" it closes
    or its body declares (`factory_work.declared_refs`)."""
    closes = [(in_repo(i, full), i["number"]) for i in pr["closingIssuesReferences"]["nodes"]]
    said = [(ALIASES.get(f, f), n) for f, n in factory_work.declared_refs(pr.get("body"), full)]
    return {
        "issues": [n for f, n in closes if f == full],
        "refs": [f"{f}#{n}" for f, n in dict.fromkeys(closes + said)],
    }


def with_team(own, team):
    """The sessions on an item: those linked to it, then its lead and every session under the lead, once each."""
    seen = {s["id"] for s in own}
    return own + [s for s in team if s["id"] not in seen]


def shape_repo(full, r, sessions_by_pr, now):
    """One repo's PRs, issues (epics with their stories) and shipped items, each with its stage. `sessions_by_pr` maps
    (repo, number) to the sessions linked to an item and ("team", lead id) to a lead's session tree."""
    name, red = REPOS[full], (lambda t: clean(t, 140))
    prs, pr_stages, pr_sessions = [], {}, {}
    for p in r["open"]["nodes"]:
        owner = lead_of(
            c["body"]
            for c in p.get("comments", {}).get("nodes", [])
            if c["body"].startswith("Owner: ")
        )
        sess = with_team(
            sessions_by_pr.get((full, p["number"]), []), sessions_by_pr.get(("team", owner), [])
        )
        pr_labels = {l["name"] for l in p["labels"]["nodes"]}
        stage, ci, hold = pr_stage(
            p, any(s["role"] == "verifier" and s["status"] == "running" for s in sess)
        )
        pr_stages[p["number"]], pr_sessions[p["number"]] = stage, sess
        prs.append(
            {
                "number": p["number"],
                "title": red(p["title"]),
                "url": p["url"],
                "stage": stage,
                "ci": ci,
                "hold": hold,
                "draft": p["isDraft"],
                "risk_high": "risk:high" in pr_labels,
                "needs_owner": "needs-owner" in pr_labels,
                "approved_merge": "approved:merge" in pr_labels,
                "age_h": round((now - ts(p["createdAt"])) / 3600, 1),
                "dependency": factory_work.is_dependency(
                    (p.get("author") or {}).get("login"), p.get("headRefName"), pr_labels
                ),
                # a fork's branch is no base here, though it may share a name (`main`) with one that is
                "head": None if p.get("isCrossRepository") else p.get("headRefName"),
                "base": p.get("baseRefName"),
                "created": p["createdAt"],
                "updated": p["updatedAt"],
                "last_commit_at": latest_non_merge_commit(p),
                **works_on(p, full),
                "lead": owner,
                "sessions": sess,
                "claim": claim(sess),
            }
        )
    issues, ideas = {}, {}
    searched = [t for key in ("tracked", "held") for t in (r.get(key) or {}).get("nodes", []) if t]
    for i in r["issues"]["nodes"] + searched:
        if i["number"] in issues or i["number"] in ideas:
            continue
        labels = [l["name"] for l in i["labels"]["nodes"]]
        if is_idea({"labels": labels}):
            ideas[i["number"]] = {
                "number": i["number"],
                "title": red(i["title"]),
                "url": i["url"],
                "labels": labels,
                "created": i.get("createdAt"),
                "updated": i["updatedAt"],
            }
            continue
        # numbers repeat across repos: another repo's PR says itself what it closes
        here = [p for p in i["closedByPullRequestsReferences"]["nodes"] if in_repo(p, full) == full]
        i = {**i, "closedByPullRequestsReferences": {"nodes": here}}
        lead = lead_of(
            v.get("value")
            for v in (i.get("issueFieldValues") or {}).get("nodes", [])
            if (v.get("field") or {}).get("name") == "Session"
        )
        issues[i["number"]] = {
            "number": i["number"],
            "title": red(i["title"]),
            "url": i["url"],
            "labels": labels,
            "epic": "epic" in labels or i["subIssuesSummary"]["total"] > 0,
            "parent": i["parent"]["number"]
            if i["parent"] and in_repo(i["parent"], full) == full
            else None,  # an epic of another repo lists it in its own `stories`
            "stage": issue_stage(i, pr_stages),
            "progress": [i["subIssuesSummary"]["completed"], i["subIssuesSummary"]["total"]],
            "prs": [p["number"] for p in here if p["number"] in pr_stages],
            "needs_owner": "needs-owner" in labels,
            "stories": [
                {
                    "repo": in_repo(s, full),
                    "number": s["number"],
                    "closed_at": s["closedAt"],
                }
                for s in (i.get("subIssues") or {}).get("nodes", [])
            ],
            "landed": [
                {"repo": in_repo(p, full), "number": p["number"], "at": p["mergedAt"]}
                for p in (i.get("landed") or {}).get("nodes", [])
                if p["mergedAt"]
            ],
            "blocked_by": [
                f"{in_repo(b, full)}#{b['number']}"
                for b in (i.get("blockedBy") or {}).get("nodes", [])
                if b and b["state"] == "OPEN"
            ],
            "created": i.get("createdAt"),
            "approved_at": approved_at(i),
            "updated": i["updatedAt"],
            "children": [],
            "lead": lead,
            "sessions": with_team(
                sessions_by_pr.get(
                    (full, i["number"]), []
                ),  # issue and PR numbers share one sequence
                sessions_by_pr.get(("team", lead), []),
            ),
        }
    for i in issues.values():
        if i["parent"] in issues:
            issues[i["parent"]]["children"].append(i["number"])
        kept, dropped_open, dropped_closed = [], 0, 0
        for s in i["stories"]:
            if s["repo"] == full and s["number"] in ideas:
                if s.get("closed_at"):
                    dropped_closed += 1
                else:
                    dropped_open += 1
            else:
                kept.append(s)
        if dropped_open or dropped_closed:
            i["stories"] = kept
            done, total = i["progress"]
            i["progress"] = [
                max(0, done - dropped_closed),
                max(0, total - dropped_open - dropped_closed),
            ]
        for n in i["prs"]:  # the sessions on an issue's open PRs work on the issue too
            i["sessions"] = with_team(i["sessions"], pr_sessions[n])
        i["claim"] = claim(i["sessions"])
    settled = set()

    def settle(
        n, seen=()
    ):  # post-order, so a sub-epic is rolled up before its parent reads it; once each,
        i = issues[n]  # since a second pass would read the rolled-up stage as the epic's own
        if n in settled or n in seen:
            return i
        settled.add(n)
        own = {
            "stage": i["stage"],
            "needs_owner": i["needs_owner"],
            "sessions": i["sessions"],
        }  # the epic's own PR, label, sessions
        if i["children"]:
            kids = [settle(c, (*seen, n)) for c in i["children"]]
            stages = [k["stage"] for k in kids]
            i["stage"], i["next"] = roll_up(i["stage"], stages), next_step(stages)
            i["status"] = epic_status([own, *kids], i["progress"][0])
        elif i[
            "epic"
        ]:  # every story closed, or its open ones past the page bound: shipped ones still count
            i["status"] = epic_status([own], i["progress"][0])
        return i

    for n in issues:
        settle(n)
    merged = [
        {
            "repo": name,
            "number": p["number"],
            "title": red(p["title"]),
            "url": p["url"],
            "at": p["mergedAt"],
        }
        for p in r["merged"]["nodes"]
        if now - ts(p["mergedAt"]) < RECENT
    ]
    completed = [
        {
            "repo": name,
            "number": i["number"],
            "title": red(i["title"]),
            "url": i["url"],
            "at": i["closedAt"],
            "epic": "epic" in [l["name"] for l in i["labels"]["nodes"]]
            or i["subIssuesSummary"]["total"] > 0,
        }
        for i in (r.get("done") or {}).get("nodes", [])
        if i["stateReason"] == "COMPLETED" and now - ts(i["closedAt"]) < RECENT
    ]
    tags = []
    for t in r["refs"]["nodes"]:
        at = (t["target"].get("tagger") or {}).get("date") or t["target"].get("committedDate")
        if at and now - ts(at) < 86400:
            tags.append(
                {
                    "repo": name,
                    "name": clean(t["name"], 80),
                    "at": at,
                    "url": f"https://github.com/{full}/releases/tag/{t['name']}",
                }
            )
    closed_numbers = sorted(
        {p["number"] for p in r["merged"]["nodes"]}
        | {i["number"] for i in (r.get("done") or {}).get("nodes", [])}
    )
    return {
        "repo": name,
        "full": full,
        "prs": prs,
        "issues": list(issues.values()),
        "ideas": list(ideas.values()),
        "merged": merged,
        "completed": completed,
        "closed_numbers": closed_numbers,
        "closed_at": {i["number"]: i["closedAt"] for i in (r.get("done") or {}).get("nodes", [])},
        "landed": [
            {
                "number": p["number"],
                "at": p["mergedAt"],
                **works_on(p, full),
            }
            for p in r["merged"]["nodes"]
        ],
        "tags": tags,
        "issues_capped": bool(r["issues"].get("capped")),
        "prs_capped": bool(r["open"].get("capped")),
    }


# ---- Omnigent ----------------------------------------------------------------------------------------------
def omnigent():
    from cos_page import OA  # the installed omnigent-agents client: token refresh and retries

    return OA.Omnigent(SERVER), OA._asks


def repo_of(s):
    # A manager first: its session sits in the chief of staff's Omnigent project and home, which name another repo.
    folder = Path(s["workspace"]).resolve() if s.get("workspace") else None
    if repo := MANAGER_REPOS.get(s.get("id")) or MANAGER_REPOS.get(folder):
        return repo
    if s.get("project_id") in PROJECTS:
        return PROJECTS[s["project_id"]]
    base = (s.get("workspace") or "").rstrip("/").rsplit("/", 1)[-1]
    name = next((n for n in [*REPOS.values(), *ALIASES] if n in base), None)
    return ALIASES.get(name, name)


def role_of(s):
    lab, t = (s.get("labels") or {}).get("omni.role"), (s.get("title") or "").lower()
    if lab in ("pm", "cos") or s.get("id") in COORDINATORS:
        return "manager"
    if lab:
        return lab
    if "verif" in t:
        return "verifier"
    if re.search(r"\b(worker|finish\w*)\b|^(fix|build)\b", t):
        return "worker"
    return "lead" if re.search(r"\blead\b", t) else "other"


def pr_refs(s):
    """The `owner/repo#N` entries of a session's omni.pr label: one, or several joined by commas."""
    return [r.strip() for r in (s.get("labels") or {}).get("omni.pr", "").split(",") if r.strip()]


def pr_of(s, repo):
    """(owner/repo, number) a session works on: its omni.pr label's first PR, else a PR number in its title."""
    for ref in pr_refs(s):
        if m := re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", ref):
            return ALIASES.get(m.group(1), m.group(1)), int(m.group(2))
    title = s.get("title") or ""
    for m in re.finditer(r"([\w.-]+/)?([\w.-]+)#(\d+)\b", title):
        named = ALIASES.get(m.group(2), m.group(2))
        full = next(
            (f for f, n in REPOS.items() if n == named or f == (m.group(1) or "") + m.group(2)),
            None,
        )
        if full:
            return full, int(m.group(3))
    full = next((f for f, n in REPOS.items() if n == repo), None)
    m = full and re.search(r"(?:PR\s*#?|#)(\d{2,5})\b", s.get("title") or "")
    return (full, int(m.group(1))) if m else None


def is_coordinator(s):
    return factory_work.is_coordinator({"role": role_of(s), "title": s.get("title")})


def handed_down(s, by_id):
    """Whether a session's `inherit.work_items` label is only a coordinator's own, copied to all it started: it says
    what the coordinator looks after, not what this session works on."""
    mine, up, seen = (s.get("labels") or {}).get("inherit.work_items"), up_of(s), {s["id"]}
    while mine and up in by_id and up not in seen:
        seen.add(up)
        above = by_id[up]
        if is_coordinator(above) and (above.get("labels") or {}).get("inherit.work_items") == mine:
            return True
        up = up_of(above)
    return False


def items_of(s, repo, inherited=False):
    """Every (owner/repo, number) a session works on. Recorded first: its `inherit.work_items` label
    (space-separated refs, inherited from the session that started it), the PR Omnigent links to it, and every PR of
    its omni.pr label. `inherited` leaves the first out (`handed_down`). ponytail: a lead, worker or verifier falls
    back to pr_of's title guess while sessions predate the label; drop the fallback once leads and the gatekeeper
    write it. Any other session's title, an alert's too, only mentions what it names."""
    labels, found = s.get("labels") or {}, []
    refs = [] if inherited else labels.get("inherit.work_items", "").split()
    refs += pr_refs(s)
    if pr := s.get("pull_request"):
        refs.append(f"{pr.get('repository')}#{pr.get('number')}")
    for ref in refs:
        if m := re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", ref):
            item = (ALIASES.get(m.group(1), m.group(1)), int(m.group(2)))
            if item not in found:
                found.append(item)
    guess = role_of(s) in ("lead", "worker", "verifier") and not factory_work.is_one_off(s)
    return found or [p for p in [guess and pr_of(s, repo)] if p]


def up_of(s):
    """The session that started this one: Omnigent's parent, else the creator its launcher recorded."""
    labels = s.get("labels") or {}
    up = (
        s.get("parent_session_id")
        or labels.get("omnigent.created_by_session_id")
        or labels.get("omni.created_by")
    )
    return up if up != s["id"] else None


def claim(sessions):
    """Who holds an item: claimed while a live session works on it, orphaned when only archived ones did, else
    unclaimed."""
    if any(s["status"] != "archived" for s in sessions):
        return "claimed"
    return "orphaned" if sessions else "unclaimed"


def parse_progress_label(val):
    """Parse an integer 0..100 from a `status.progress` session label (e.g. '45' or '45%'), else None."""
    if val is None:
        return None
    m = re.match(r"^\s*(\d{1,3})\s*%?\s*$", str(val))
    if not m:
        return None
    n = int(m.group(1))
    return n if 0 <= n <= 100 else None


def is_blocking_elicitation(e):
    """True for prompts that block the session (tool approvals, parked prompts); False for async question cards."""
    if not isinstance(e, dict):
        return True
    eid = str(e.get("elicitation_id") or "")
    if eid.startswith("elicit_question_"):  # a harness's own parked question holds input
        return True
    params = e.get("params") if isinstance(e.get("params"), dict) else {}
    return not (eid.startswith("question_") or params.get("policy_name") == "ask_user_question")


def opened_at(at):
    """When a card or ask was opened (epoch seconds or ISO), else None (unknown): an older server sends no time."""
    try:
        return (ts(at.strip()) if isinstance(at, str) else float(at or 0)) or None
    except (TypeError, ValueError):
        return None


def extract_elicitation(e, row, asks):
    """Structured representation of one pending elicitation (all text redacted via `clean`)."""
    params = e.get("params") if isinstance(e.get("params"), dict) else {}
    ask_obj = (
        params.get("ask_user_question") if isinstance(params.get("ask_user_question"), dict) else {}
    )
    qs = ask_obj.get("questions") if isinstance(ask_obj.get("questions"), list) else []
    q0 = qs[0] if qs and isinstance(qs[0], dict) else {}
    opts = q0.get("options") if isinstance(q0.get("options"), list) else []
    rec = clean(opts[0].get("label", ""), 100) if opts and isinstance(opts[0], dict) else ""
    eid = str(e.get("elicitation_id") or "")
    raw_ask = clean(re.sub(r"^\w+: ", "", asks(e)), 220)
    header = clean(q0.get("header") or "", 60)
    question = clean(q0.get("question") or raw_ask, 220)
    return {
        "id": eid,
        "session": row["id"],
        "link": row["link"],
        "title": row["title"],
        "repo": row["repo"],
        "ask": raw_ask,
        "header": header,
        "question": question,
        "recommended": rec,
        "blocking": is_blocking_elicitation(e),
        "created_at": opened_at(e.get("created_at")),
        "source": "inbox",
        "record": factory_asks.adapter().card_ask(row["id"], e)
        if factory_asks.adapter_path()
        else None,
    }


def collect_omnigent(og, asks, now):
    sessions = og.call("GET", "/v1/sessions?kind=any&include_archived=false&limit=1000")["data"]
    live = {s["id"] for s in sessions}
    try:  # the newest 1000 with archived ones (about 3 days): who last worked on an item whose sessions ended
        recent = og.call("GET", "/v1/sessions?kind=any&include_archived=true&limit=1000")["data"]
    except Exception as e:  # noqa: BLE001 — live sessions still fill the page; only orphan detection waits
        print("archived", str(e)[:80], file=sys.stderr)
        recent = []
    ended = [s for s in recent if s["id"] not in live and s.get("archived")]
    LAST_ENDED_IDS[0] = {s["id"] for s in ended}
    hosts = og.call("GET", "/v1/hosts")["hosts"]
    hname = {h["host_id"]: h["name"] for h in hosts}
    rows, cards, by_pr, gone = [], [], {}, []
    by_id = {s["id"]: s for s in sessions + ended}
    for s in sessions + ended:
        labels = s.get("labels") or {}
        repo = repo_of(s)
        items = items_of(s, repo, handed_down(s, by_id))
        role = role_of(s)
        line = clean(labels.get("status.line", ""), 140)
        keep_reason = clean(labels.get("omnigent.keep"))
        row = {
            "id": s["id"],
            "link": LINK + s["id"],
            "title": clean(s.get("title") or "(untitled)", 100),
            "repo": repo,
            "role": role,
            "status": "archived" if s["id"] not in live else s.get("status"),
            "parent": up_of(s),
            "items": [f"{full}#{n}" for full, n in items],
            "harness": s.get("harness"),
            "host": hname.get(s.get("host_id"), "?"),
            "updated": s.get("updated_at"),
            "created": s.get("created_at"),
            "line": line,
            "mine": not (
                labels.get("omni.created_by")
                or labels.get("omnigent.created_by_session_id")
                or labels.get("omnigent.scheduled_task_origin")
            ),
            "keep": bool(keep_reason)
            or str(labels.get("omni.keep") or "").lower() in ("1", "true", "yes"),
            "keep_reason": keep_reason or None,
            "direct": role == "direct" or labels.get("omni.role") == "direct",
            "initiative": clean(
                labels.get("inherit.initiative") or labels.get("omni.initiative") or "", 80
            )
            or None,
            "progress_label": parse_progress_label(labels.get("status.progress")),
            "paused_ending": "PARKED" in line.upper(),
            "scheduled": bool(labels.get("omnigent.scheduled_task_origin")),
            "cards": s.get("pending_elicitations_count") or 0,
            "model": None,
        }
        if row["status"] == "running" or (row["cards"] and row["status"] != "archived"):
            try:
                d = og.info(s["id"])
                row["model"] = d.get("llm_model") or d.get("model_override")
                for e in d.get("pending_elicitations") or []:
                    cards.append(extract_elicitation(e, row, asks))
            except Exception as e:  # noqa: BLE001 — one unreadable session must not stop the page
                print("info", s["id"][:8], str(e)[:80], file=sys.stderr)
        for item in items:
            by_pr.setdefault(item, []).append(
                {k: row[k] for k in ("id", "link", "role", "status", "title")}
            )
        (gone if row["status"] == "archived" else rows).append(row)
    hosts_out = [
        {
            "name": h["name"],
            "status": h.get("status"),
            "running": sum(1 for r in rows if r["host"] == h["name"] and r["status"] == "running"),
        }
        for h in hosts
    ]
    by_pr.update(teams(sessions + ended, rows + gone))
    return rows, cards, by_pr, hosts_out


def teams(sessions, rows):
    """("team", id) -> that session as lead, then every session started under it (its parent or its creator), so a
    worker or verifier shows wherever its lead's GitHub record puts the lead. A coordinator's is itself alone, and none
    reaches below one: what it starts has nothing else in common."""
    under, row = {}, {r["id"]: r for r in rows}
    for s in sessions:
        if up := up_of(s):
            under.setdefault(up, []).append(s["id"])
    pick = lambda r, role=None: {
        "id": r["id"],
        "link": r["link"],
        "role": role or r["role"],
        "status": r["status"],
        "title": r["title"],
    }
    out = {}
    for lead in (
        set(row) | set(under)
    ):  # a lead older than the archived sessions read is not in rows, but its live workers still are
        team = (
            [pick(row[lead], "lead" if row[lead]["role"] == "other" else None)]
            if lead in row
            else []
        )
        alone = lead in COORDINATORS or factory_work.is_coordinator(row.get(lead) or {})
        todo, seen = [] if alone else list(under.get(lead, [])), {lead}
        while todo:
            n = todo.pop(0)
            if n in seen or n not in row or factory_work.is_coordinator(row[n]):
                continue
            seen.add(n)
            team.append(pick(row[n]))
            todo += under.get(n, [])
        out[("team", lead)] = team
    return out


def board_needs():
    """The board's "Needs the owner" bullets, 🔴 first."""
    if not BOARD.exists():
        return []
    m = re.search(
        r"^## Needs the owner\n(.*?)(?=^## |\Z)", BOARD.read_text(), re.DOTALL | re.MULTILINE
    )
    out = []
    for line in (m.group(1) if m else "").splitlines():
        if line.startswith("- "):
            red = "🔴" in line[:6]
            text = re.sub(r"^- [🔴🟡🟢]?\s*", "", line)
            out.append(
                {"source": "board", "urgent": red, "ask": clean(text.replace("**", ""), 260)}
            )
    return sorted(out, key=lambda c: not c["urgent"])


# ---- Action queue & Active Initiatives (pure; --check and test_factory cover them) --------------------------------
APPROVAL_MERGE_RE = re.compile(
    r"\b(merge\b.*\bpr\b|\bpr\s*#?\d+.*\bmerge\b|\bmerge\s+pr\b|\brisk:high\b|\bapproved:merge\b)",
    re.IGNORECASE,
)
APPROVAL_SPEC_RE = re.compile(
    r"\b(approve\b.*\bspec\b|\bspec\s+approval\b|\bapprove\s+(?:the\s+)?plan\b)",
    re.IGNORECASE,
)
APPROVAL_COORD_RE = re.compile(r"\b(approve|merge|deploy|confirm)\b", re.IGNORECASE)
GH_URL_RE = re.compile(r"https://github\.com/([\w.-]+/[\w.-]+)/(?:issues|pull)/(\d+)")
SHORT_HEX_RE = re.compile(r"(?<![0-9a-fA-F])([0-9a-f]{8}(?:[0-9a-f]{24})?)(?![0-9a-fA-F])")


def _extract_refs_from_text(text, scope_repos=()):
    """Extract (owner/repo, number) pairs referenced in markdown text."""
    found = []
    short_to_full = {short.lower(): full for full, short in REPOS.items()}
    for alias, target in ALIASES.items():
        if target in short_to_full:
            short_to_full[alias.lower()] = short_to_full[target]
        elif target in REPOS:
            short_to_full[alias.lower()] = target

    def add(full, num):
        full = ALIASES.get(full, full)
        if full in REPOS and (full, num) not in found:
            found.append((full, num))

    for m in GH_URL_RE.finditer(text or ""):
        add(m.group(1), int(m.group(2)))
    for m in re.finditer(r"([\w.-]+/)?([\w.-]+)#(\d+)\b", text or ""):
        if m.group(1):
            add(m.group(1) + m.group(2), int(m.group(3)))
        elif (full := short_to_full.get(m.group(2).lower())) is not None:
            add(full, int(m.group(3)))
    # Bare `#N` when bullet names one tracked repo (or manager board scope has one tracked repo).
    low = (text or "").lower()
    named = [
        full for short, full in short_to_full.items() if re.search(rf"\b{re.escape(short)}\b", low)
    ]
    if not named and scope_repos:
        named = [short_to_full[s.lower()] for s in scope_repos if s.lower() in short_to_full]
    named = list(dict.fromkeys(named))
    if len(named) == 1:
        for m in re.finditer(r"(?:PR\s*#?|#)(\d{2,6})\b", text or ""):
            add(named[0], int(m.group(1)))
    return found


def board_items(repos, sessions, ended_ids):
    """Read `## Needs the owner` from root + manager boards and flag bullets whose refs are closed/archived."""
    open_nums = {
        r["full"]: {p["number"] for p in r.get("prs") or []}
        | {i["number"] for i in r.get("issues") or []}
        for r in repos
    }
    closed_nums = {r["full"]: set(r.get("closed_numbers") or []) for r in repos}
    live_ids = {s["id"] for s in sessions}
    boards = [(BOARD, "board", ())] + [(p, p.parent.name, tuple(sc)) for p, sc in MANAGER_BOARDS]
    out = []
    for path, board_name, scope in boards:
        if not path.exists():
            continue
        try:
            text = path.read_text()
        except OSError:
            continue
        m = re.search(r"^## Needs the owner\n(.*?)(?=^## |\Z)", text, re.DOTALL | re.MULTILINE)
        for line in (m.group(1) if m else "").splitlines():
            if not line.startswith("- "):
                continue
            red = "🔴" in line[:6]
            raw = re.sub(r"^- [🔴🟡🟢]?\s*", "", line)
            refs = _extract_refs_from_text(raw, scope)
            stale, reason = False, ""
            if refs:
                closed_hits = [
                    f"{REPOS.get(f, f)}#{n}"
                    for f, n in refs
                    if n in closed_nums.get(f, set()) and n not in open_nums.get(f, set())
                ]
                open_hits = [f"{f}#{n}" for f, n in refs if n in open_nums.get(f, set())]
                if closed_hits and not open_hits and len(closed_hits) == len(refs):
                    stale = True
                    reason = "closed/merged: " + ", ".join(closed_hits[:3])
            if not stale and ended_ids:
                sids = SHORT_HEX_RE.findall(raw)
                matched_live = [x for x in sids if any(lid.startswith(x) for lid in live_ids)]
                matched_ended = [x for x in sids if any(eid.startswith(x) for eid in ended_ids)]
                if matched_ended and not matched_live:
                    stale = True
                    reason = f"session {matched_ended[0][:8]} archived"
            out.append(
                {
                    "source": "board",
                    "board": clean(board_name, 60),
                    "urgent": red,
                    "ask": clean(raw.replace("**", ""), 260),
                    "stale": stale,
                    "stale_reason": reason,
                }
            )
    return sorted(out, key=lambda c: (c["stale"], not c["urgent"]))


def partition_work(manifest, repos, sessions, asks, now):
    """Active Initiatives: ({main, parked, other_work, caps, ready, unstarted_epics, unstarted}, ask id
    -> row id), with every open PR and every live session but a coordinator's in exactly one row, and every idle
    approved issue in `ready` instead (factory_work.py has the rules).
    `asks` are `shape_asks`'s rows."""
    return factory_work.partition(
        manifest,
        repos,
        sessions,
        asks,
        now,
        clean=clean,
        aliases=ALIASES,
        epic_days=EPIC_DAYS,
        standalone_days=STANDALONE_DAYS,
    )


def owner_backlog(repos):
    """Parked for the owner, outside the Needs You Now count: open issues on `loop:hold`, and a held PR only when it
    closes no issue and its sessions are all archived (where an archived session's ask lands). A held PR otherwise is
    a stop order, never backlog."""
    out = []
    for r in repos:
        rname = r.get("repo") or r["full"]
        held = [
            ("issue", i)
            for i in r.get("issues") or []
            if "loop:hold" in i.get("labels", []) and not is_idea(i)
        ]
        held += [
            ("pr", p)
            for p in r.get("prs") or []
            if p.get("hold") and not p.get("issues") and p.get("claim") == "orphaned"
        ]
        out += [
            {
                "kind": kind,
                "repo": rname,
                "number": x["number"],
                "title": x["title"],
                "url": x.get("url", ""),
                "updated": x.get("updated"),
            }
            for kind, x in held
        ]
    return sorted(out, key=lambda x: x.get("updated") or "", reverse=True)


def shape_asks(asks, repos):
    """The Needs You Now rows: every open ask, urgent first, then the longest waiting, unknown times last. An
    approval (or a wait for a PR to close) on a PR already merged is dropped at once, before the done check closes
    it. `links`, the items the raw question links, places the ask and never leaves the collector: it can name a repo
    the page redacts."""
    by_name = {r["full"]: r for r in repos}
    out = []
    for ask in asks:
        card = ask.get("card") or {}
        # the one that asks, not a session above it whose copy of the card was read
        asker = ask.get("session") or card.get("session")
        full, _, number = str(ask.get("blocked_ref") or "").partition("#")
        r = by_name.get(ALIASES.get(full, full)) or {}
        number = int(number) if number.isdigit() else None
        moot = ask["kind"] == "approval" or ask.get("done_check") == "github_pr_closed"
        if moot and number in {p["number"] for p in r.get("merged") or []}:
            continue
        item = next(
            (x for k in ("prs", "issues") for x in r.get(k) or [] if x["number"] == number), None
        )
        url = (item or {}).get("url") or (
            f"https://github.com/{full}/issues/{number}" if number else ""
        )
        link = card.get("link") or ((item or {}).get("sessions") or [{}])[0].get("link", "")
        title = (
            f"#{number} {item['title']}" if item else card.get("title") or ask.get("blocked_ref")
        )
        out.append(
            {
                "id": ask["id"],
                "kind": ask["kind"],
                "urgency": ask.get("urgency") or "normal",
                "ref": ask.get("blocked_ref") or "",
                "repo": r.get("repo") or card.get("repo"),
                "title": clean(title, 140),
                "question": clean(ask.get("question") or card.get("question") or "", 220),
                "recommended": card.get("recommended") or "",
                "url": url or link,
                "session": asker,
                "session_link": link,
                "created_at": opened_at(ask.get("opened")) or card.get("created_at"),
                "links": [f"{m[1]}#{m[2]}" for m in GH_URL_RE.finditer(ask.get("question") or "")],
            }
        )
    return sorted(out, key=lambda a: (a["urgency"] != "urgent", a["created_at"] or float("inf")))


def build_action_queue(cards, repos, asks, board_bullets, ask_to_init):
    """The Needs You Now payload: the open asks, the Owner backlog outside their count, prompts that hold a session
    but are no ask (tool approvals), and the board's parked reminders."""
    held = [
        {k: c.get(k) for k in ("id", "title", "question", "link", "repo", "created_at")}
        for c in cards
        if c.get("blocking") and not c.get("record")
    ]
    return {
        "asks": [
            {k: v for k, v in a.items() if k != "links"}
            | {"initiative_id": ask_to_init.get(a["id"])}
            for a in shape_asks(asks, repos)
        ],
        "backlog": owner_backlog(repos),
        "held_prompts": held,
        "parked": {
            "active": [b for b in board_bullets if not b.get("stale")],
            "stale": [b for b in board_bullets if b.get("stale")],
        },
    }


# ---- Prometheus --------------------------------------------------------------------------------------------
# The attributes Omnigent's usage metrics carry, as the page names them.
ATTRS = {
    "harness": "omnigent_harness",
    "model": "model",
    "host": "omnigent_host_name",
    "project": "omnigent_project_name",
    "role": "omnigent_role",
}
REF = re.compile(r"[\w.-]+/[\w.-]+#\d+$")


def prom(expr):
    url = f"{PROM}/query?" + urllib.parse.urlencode({"query": expr})
    with urllib.request.urlopen(url, timeout=15) as r:
        return [(s["metric"], float(s["value"][1])) for s in json.load(r)["data"]["result"]]


def spend():
    """Omnigent's spend from Prometheus: cost and tokens per harness, model, host, project and role (24 h and 7 d),
    cost per PR (7 d), burn rate per harness now, circuit-breaker events (24 h) and rate-limit use. None with no
    `dashboard.prometheus` or when it is not reachable."""
    if not PROM:
        return None
    by, keys = ",".join(ATTRS.values()), tuple(ATTRS.values())
    try:
        rows = {}
        for key, expr in (
            ("cost", f"sum by ({by})(increase(omnigent_usage_cost_USD_total[24h]))"),
            ("tokens", f"sum by ({by})(increase(omnigent_usage_tokens_total[24h]))"),
            ("cost7d", f"sum by ({by})(increase(omnigent_usage_cost_USD_total[7d]))"),
        ):
            for m, v in prom(expr):
                row = rows.setdefault(
                    tuple(m.get(k, "?") for k in keys), {"cost": 0, "tokens": 0, "cost7d": 0}
                )
                row[key] = round(v, 4)
        burn = {}
        for (
            key,
            expr,
        ) in (  # per harness: the last 15 minutes of spend; "all": the breaker's own gauges
            ("usd_min", "sum by (omnigent_harness)(rate(omnigent_usage_cost_USD_total[15m]))*60"),
            ("tok_min", "sum by (omnigent_harness)(rate(omnigent_usage_tokens_total[15m]))*60"),
            ("usd_min", 'omnigent_burn_rate_cost_per_minute_USD_per_min{scope="user"}'),
            (
                "tok_min",
                'omnigent_burn_rate_tokens_per_minute_per_min{scope="user",token_mode="weighted"}',
            ),
            (
                "raw_min",
                'omnigent_burn_rate_tokens_per_minute_per_min{scope="user",token_mode="raw"}',
            ),
            (
                "top_session_usd_min",
                'max by (omnigent_harness)(omnigent_burn_rate_cost_per_minute_USD_per_min{scope="session"})',
            ),
        ):
            for m, v in prom(expr):
                burn.setdefault(m.get("omnigent_harness", "?"), {})[key] = round(v, 4)
        prs = {}
        for m, v in prom("sum by (omnigent_pr)(increase(omnigent_usage_cost_USD_total[7d])) > 0"):
            # ponytail: a session on several PRs splits its cost evenly, and Omnigent truncates long lists, whose
            # cut-off last ref is dropped; exact per-PR cost needs Omnigent to emit one series per PR
            refs = [x for x in m.get("omnigent_pr", "").split(",") if REF.match(x)]
            for ref in refs:
                ref = ALIASES.get(ref.split("#")[0], ref.split("#")[0]) + "#" + ref.split("#")[1]
                prs[ref] = round(prs.get(ref, 0) + v / len(refs), 4)
        events = [
            {
                "action": m.get("action"),
                "scope": m.get("scope"),
                "signal": m.get("signal"),
                "n": round(v),
            }
            for m, v in prom(
                "sum by (action,scope,signal)(increase(omnigent_circuit_breaker_events_total[24h]))"
            )
            if round(v)
        ]
        limits = [
            {
                "labels": {
                    k: x
                    for k, x in m.items()
                    if k.startswith(("omnigent_", "model", "window", "limit"))
                },
                "used": round(v, 1),
            }
            for m, v in prom("omnigent_rate_limit_used_percent")
        ]
    except (OSError, ValueError, KeyError, IndexError):
        return None
    return {
        "attrs": list(ATTRS),
        "rows": [{**dict(zip(ATTRS, k)), **v} for k, v in rows.items()],
        "burn": [{"harness": h, **v} for h, v in sorted(burn.items())],
        "prs": prs,
        "events": events,
        "limits": limits,
    }


def limits(og, errors):
    """The circuit breaker's mode, thresholds, trips and snoozes, and today's, 7 days' and 30 days' cost, from
    Omnigent itself. Each keeps its last good value, with its error shown, when its call fails."""
    out = {}
    for key, path in (("breaker", "/v1/circuit-breaker/status"), ("usage", "/v1/usage")):
        try:
            got = og.call("GET", path)
            out[key] = (
                {
                    k: round(got.get(k) or 0, 2)
                    for k in ("cost_today", "cost_last_7d", "cost_last_30d")
                }
                if key == "usage"
                else got
            )
        except Exception as e:  # noqa: BLE001 — the rest of the page does not wait on either
            errors[key], out[key] = clean(str(e), 200), STATE.get(key)
    return out


# ---- the loop ----------------------------------------------------------------------------------------------
STATE = {"asof": None, "errors": {}}
LOCK = threading.Lock()
LAST_VIEW = [0.0]
LAST_BY_PR = [{}]


def collect(og, asks, gh_cache, now, reconcile=False):
    errors = {}
    try:
        sessions, cards, by_pr, hosts = collect_omnigent(og, asks, now)
    except Exception as e:  # noqa: BLE001 — keep the last good Omnigent view, cards and PR links included
        errors["omnigent"] = clean(str(e), 200)
        sessions, hosts = STATE.get("sessions", []), STATE.get("hosts", [])
        cards, by_pr = [n for n in STATE.get("needs", []) if n["source"] == "inbox"], LAST_BY_PR[0]
    LAST_BY_PR[0] = by_pr
    guard = limits(og, errors)
    try:
        failing = factory_sessions.failing_tasks(og, LINK, clean)
    except Exception as e:  # noqa: BLE001 — keep the last list and say why it is stale
        errors["scheduled tasks"], failing = clean(str(e), 200), STATE.get("failing_tasks", [])
    due = now - gh_cache.get("at", 0) >= (GH_FAST if now - LAST_VIEW[0] < VIEWED else GH_SLOW)
    if due:  # stamped even when a repo fails: a failing repo is retried on the normal cadence, not every pass
        gh_cache["at"], gh_cache["errors"] = now, {}
        for full in REPOS:
            try:
                gh_cache[full] = gh_repo(full)
            except Exception as e:  # noqa: BLE001 — that repo keeps its last good data and shows its error until it next succeeds
                gh_cache["errors"][f"github {full}"] = clean(str(e), 200)
    errors.update(gh_cache.get("errors", {}))
    repos = [shape_repo(f, gh_cache[f], by_pr, now) for f in REPOS if f in gh_cache]
    money = spend()
    for r in repos:  # each PR's cost, from the sessions Omnigent links to it
        for p in r["prs"]:
            p["cost"] = (money or {}).get("prs", {}).get(f"{r['full']}#{p['number']}")
        r["pr_costs"] = {  # merged ones too, which an epic's or a session's cost counts
            int(ref.partition("#")[2]): cost
            for ref, cost in (money or {}).get("prs", {}).items()
            if ref.partition("#")[0] == r["full"]
        }
    try:
        manifest_entries, manifest_warnings = init_mod.load_manifest(INIT_FILE)
    except Exception as e:  # noqa: BLE001 — the manifest is optional: discovery must go on without it
        manifest_entries, manifest_warnings = [], [f"{INIT_FILE.name}: {e}"]
    if manifest_warnings:
        errors["initiatives"] = clean("; ".join(manifest_warnings[:3]), 200)
        print("initiatives", errors["initiatives"], file=sys.stderr)
    bullets = board_items(repos, sessions, LAST_ENDED_IDS[0])
    asking, store = STATE.get("asking", []), STATE.get("ask_store")
    try:
        store = factory_asks.store(HOME)
        if store == factory_asks.CARDS:
            asking, closed = factory_asks.card_asks(cards, og, now, reconcile)
            cards = [c for c in cards if c["id"] not in closed]
        else:
            found = {}
            asking = factory_asks.github_asks(REPOS, HOME, now, reconcile, LAST_GITHUB_ASKS, found)
            errors.update({k: clean(v, 200) for k, v in found.items()})
    except Exception as e:  # noqa: BLE001 — keep the last asks and say why they are stale
        errors["asks"] = clean(str(e), 200)
    work, ask_to_init = partition_work(
        manifest_entries, repos, sessions, shape_asks(asking, repos), now
    )
    action_queue = build_action_queue(cards, repos, asking, bullets, ask_to_init)
    return {
        "asof": now,
        "github_asof": gh_cache.get("at"),
        "server": SERVER,
        "stages": STAGES,
        "needs": cards + board_needs(),
        "action_queue": action_queue,
        "asking": asking,
        "ask_store": store,
        "work": work,
        "sessions": sessions,
        "hosts": hosts,
        "failing_tasks": failing,
        "spend": money,
        "prometheus": bool(PROM),  # unset: the page shows no Prometheus panels at all
        "digest_available": resolve_digest_path("morning-digest.html") is not None,
        **guard,
        "repos": repos,
        "ideas": sorted(
            [
                {**i, "repo": r.get("repo") or r["full"]}
                for r in repos
                for i in r.get("ideas") or []
            ],
            key=lambda x: x.get("updated") or "",
            reverse=True,
        ),
        "errors": errors,
    }


def loop(interval=60):
    client, gh_cache = None, {}
    while True:
        try:
            client = (
                client or omnigent()
            )  # retried each pass: a missing login must show, not kill the thread
            snap = collect(*client, gh_cache, time.time(), reconcile=True)
            with LOCK:
                STATE.clear()
                STATE.update(snap)
        except Exception as e:  # noqa: BLE001 — keep serving the last good snapshot, and say why it is stale
            print("collect", e, file=sys.stderr)
            with LOCK:
                STATE.setdefault("errors", {})["collector"] = clean(str(e), 200)
        WAKE.wait(interval)
        WAKE.clear()


def scrub_html(text: str) -> str:
    """Scrub served HTML content with SECRET and dashboard.redact regexes without altering markup layout."""
    t = SECRET.sub("[redacted]", text or "")
    return PRIVATE.sub("[private]", t) if PRIVATE else t


def resolve_digest_path(name, reports_dir=None):
    """Resolve a validated digest HTML filename inside reports_dir; None if invalid, escaped, or missing."""
    if (
        not name
        or "/" in name
        or "\\" in name
        or ".." in name
        or not DIGEST_NAME_RE.fullmatch(name)
    ):
        return None
    base = (reports_dir if reports_dir is not None else REPORTS_DIR).resolve()
    target = (base / name).resolve()
    if target.parent != base or not target.is_relative_to(base):
        return None
    return target if target.is_file() else None


def _valid_digest_segment(segment):
    unquoted = urllib.parse.unquote(segment)
    if (
        segment == unquoted
        and "/" not in unquoted
        and "\\" not in unquoted
        and ".." not in unquoted
        and DIGEST_NAME_RE.fullmatch(unquoted)
    ):
        return unquoted
    return None


def route(raw):
    """What a request path serves: "data", "page", ("digest", filename), or None (404); GET and HEAD share it."""
    url_path = urllib.parse.urlsplit(raw).path
    if url_path in ("/digest", "/digest/"):
        return ("digest", "morning-digest.html")
    if url_path.startswith("/digest/"):
        name = _valid_digest_segment(url_path[len("/digest/") :])
        return ("digest", name) if name else None
    parts = [p for p in url_path.split("/") if p]
    if len(parts) >= 2 and parts[1] == "digest" and ".." not in parts:
        if len(parts) == 2:
            return ("digest", "morning-digest.html")
        if len(parts) == 3:
            name = _valid_digest_segment(parts[2])
            return ("digest", name) if name else None
        return None
    path = url_path.rstrip("/") or "/"
    last = path.rsplit("/", 1)[-1]
    return (
        "data"
        if last == "data.json"
        else "page"
        if last == "index.html" or "." not in last
        else None
    )


class Page(BaseHTTPRequestHandler):
    def _serve_digest(self, filename: str, *, send_body: bool) -> None:
        target = resolve_digest_path(filename)
        if target is None:
            if send_body:
                self.send_error(404)
            else:
                self.send_response(404)
                self.end_headers()
            return
        body = scrub_html(target.read_text(encoding="utf-8", errors="replace")).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if send_body:
            self.wfile.write(body)

    def do_GET(self):
        what = route(self.path)
        if isinstance(what, tuple) and what[0] == "digest":
            return self._serve_digest(what[1], send_body=True)
        if what == "data":
            now = LAST_VIEW[0] = time.time()
            with LOCK:
                if (
                    now - (STATE.get("github_asof") or 0) >= GH_FAST
                ):  # opened after a quiet spell: refresh now
                    WAKE.set()
                body, kind = json.dumps(STATE, separators=(",", ":")).encode(), "application/json"
        elif what == "page":
            body, kind = (HERE / "factory.html").read_bytes(), "text/html; charset=utf-8"
        else:
            return self.send_error(404)
        self.send_response(200)
        self.send_header("Content-Type", kind)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_HEAD(self):
        what = route(self.path)
        if isinstance(what, tuple) and what[0] == "digest":
            return self._serve_digest(what[1], send_body=False)
        self.send_response(404 if what is None else 200)
        self.end_headers()

    def log_message(self, *a):
        pass


def check():
    assert (
        "search(type:ISSUE," in GQL and GQL.count("closedByPullRequestsReferences") == 6
    )  # every issue list asks the issue fields
    assert (
        len(GQL_QUERIES) == 3
        and "pullRequests(states:OPEN" not in GQL_ISSUES
        and "search(type:ISSUE," not in GQL_OPEN_PRS
        and "pullRequests(states:OPEN" not in GQL_HISTORY
    )  # split into independent queries to stay under GitHub's GraphQL resource limits
    configure(
        cos_values.Values(
            {
                "server": "https://agents.example.invalid",
                "dashboard.repos": {
                    "owner-a/app": "app",
                    "owner-a/skills": "skills",
                    "owner-b/product": "product",
                    "owner-a/infra": "infra",
                },
                "dashboard.aliases": {"old": "product", "owner-c/old": "owner-b/product"},
                "dashboard.redact": ["secretplan\\w*"],
            },
            None,
            HERE,
        )
    )
    assert (
        clean("ship secretplan_v2 now") == "ship [private] now" and spend() is None
    )  # no Prometheus configured
    pr = lambda **k: {
        "labels": {"nodes": [{"name": n} for n in k.pop("labels", [])]},
        "isDraft": True,
        **k,
    }
    assert pr_stage(pr())[0] == "Building"
    assert [
        route(p) for p in ("/factory/", "/factory/index.html", "/factory/data.json", "/x.css")
    ] == ["page", "page", "data", None]
    assert pr_stage(pr(isDraft=False))[0] == "Verifying"
    assert pr_stage(pr(), verifying=True)[0] == "Verifying"
    assert pr_stage(pr(labels=["loop:queued"]))[0] == "Queued"
    assert pr_stage(pr(labels=["loop:hold"]))[2] is True
    assert pr_stage(pr(mergedAt="2026-01-01T00:00:00Z"))[0] == "Shipped"
    roll = {
        "nodes": [
            {
                "commit": {
                    "statusCheckRollup": {
                        "state": "FAILURE",
                        "contexts": {
                            "nodes": [{"name": "Mergify Merge Queue", "status": "QUEUED"}]
                        },
                    }
                }
            }
        ]
    }
    assert pr_stage(pr(commits=roll)) == ("Queued", "fail", False)
    iss = lambda labels=(), prs=(): {
        "labels": {"nodes": [{"name": n} for n in labels]},
        "closedByPullRequestsReferences": {"nodes": [{"number": n} for n in prs]},
    }
    assert issue_stage(iss(), {}) == "Idea"
    assert issue_stage(iss(["approved:spec"]), {}) == "Spec approved"
    assert issue_stage(iss(["approved:spec"], [1, 2]), {1: "Building", 2: "Queued"}) == "Queued"
    assert (
        roll_up("Spec approved", ["Queued", "Building"]) == "Building"
        and roll_up("Idea", []) == "Idea"
    )
    assert (
        next_step(["Idea", "Idea", "Spec approved", "Building"])
        == "2 stories need a spec · 1 with an approved spec"
    )
    assert next_step(["Idea"]) == "1 story needs a spec" and next_step(["Building"]) == ""
    assert clean("secretplan spx ghp_abcdefghijkl") == "[private] spx [redacted]"
    assert pr_of({"labels": {"omni.pr": "owner-c/old#12"}}, None) == ("owner-b/product", 12)
    assert items_of(
        {
            "title": "Build app#1",
            "labels": {"inherit.work_items": "owner-a/app#7 owner-c/old#3"},
            "pull_request": {"repository": "owner-a/app", "number": 9},
        },
        None,
    ) == [("owner-a/app", 7), ("owner-b/product", 3), ("owner-a/app", 9)]
    assert items_of({"title": "Build app#1", "labels": {}}, None) == [("owner-a/app", 1)]
    assert items_of(
        {
            "title": "x",
            "labels": {
                "omni.pr": "owner-c/old#4",
                "inherit.work_items": "owner-b/product#3 owner-c/old#3",
            },
            "pull_request": {"repository": "owner-a/app", "number": 9},
        },
        None,
    ) == [
        ("owner-b/product", 3),
        ("owner-b/product", 4),
        ("owner-a/app", 9),
    ]  # omni.pr read beside a PR link; alias and canonical are one item
    assert items_of({"title": "no number", "labels": {}}, None) == []
    assert pr_of({"title": "verify PR 1611", "labels": {}}, "skills") == ("owner-a/skills", 1611)
    assert (
        role_of({"title": "w1 worker", "labels": {}}) == "worker"
        and role_of({"labels": {"omni.role": "pm"}}) == "manager"
    )
    assert roll_up("Idea", [roll_up("Spec approved", ["Spec approved"])]) == "Spec approved"
    assert pr_of({"title": "Build skills#2493 x", "labels": {}}, "app") == ("owner-a/skills", 2493)
    assert pr_of({"title": "Build app#2389", "labels": {}}, None) == ("owner-a/app", 2389)
    i = lambda n, **k: {
        "number": n,
        "title": "t",
        "url": "u",
        "updatedAt": None,
        "labels": {"nodes": []},
        "parent": None,
        "subIssuesSummary": {"total": 0, "completed": 0},
        "closedByPullRequestsReferences": {"nodes": []},
        **k,
    }
    k = lambda stage, run=False, owner=False, status=None: {
        "stage": stage,
        "needs_owner": owner,
        "status": status,
        "sessions": [{"status": "running" if run else "idle"}],
    }
    assert (
        epic_status([k("Idea"), k("Idea")], 2) == "Waiting" and epic_status([k("Idea")], 0) is None
    )
    assert (
        epic_status([k("Idea"), k("Building")], 2) == "Active"
        and epic_status([k("Idea", run=True)], 0) == "Active"
    )
    assert epic_status([k("Building"), k("Idea", owner=True)], 1) == "Needs owner"
    assert (
        epic_status([k("Idea", status="Active")], 0) == "Active"
        and epic_status([k("Idea", status="Waiting")], 0) == "Waiting"
    )
    assert [
        c["number"]
        for c in shape_repo(
            "owner-a/infra",
            {
                "open": {"nodes": []},
                "merged": {"nodes": []},
                "refs": {"nodes": []},
                "issues": {"nodes": []},
                "done": {
                    "nodes": [
                        {
                            "number": n,
                            "title": "t",
                            "url": "u",
                            "closedAt": at,
                            "stateReason": why,
                            "labels": {"nodes": []},
                            "subIssuesSummary": {"total": 0},
                        }
                        for n, at, why in (
                            (1, "1970-01-02T00:00:00Z", "COMPLETED"),
                            (2, "1970-01-02T00:00:00Z", "NOT_PLANNED"),
                            (3, "1970-01-01T00:00:00Z", "COMPLETED"),
                        )
                    ]
                },
            },
            {},
            2 * 86400 + 3600,
        )["completed"]
    ] == [1]  # completed in 48 h; not planned and older are left out
    r = {
        "open": {"nodes": []},
        "merged": {"nodes": []},
        "refs": {"nodes": []},
        "issues": {"nodes": [i(1)]},
        "tracked": {"nodes": [i(1), i(2, labels={"nodes": [{"name": "epic"}]}), {}]},
    }  # an old epic the open list missed
    shaped = shape_repo("owner-a/infra", r, {}, 0)["issues"]
    assert [(x["number"], x["epic"]) for x in shaped] == [(1, False), (2, True)]
    lead, worker = "a" * 32, "b" * 32
    t = teams(
        [
            {"id": lead, "labels": {}},
            {
                "id": worker,
                "parent_session_id": None,
                "labels": {"omnigent.created_by_session_id": lead},
            },
            {"id": "c" * 32, "labels": {"omni.created_by": worker}},
        ],
        [
            {"id": x, "link": x, "role": r, "status": "idle", "title": x}
            for x, r in ((lead, "other"), (worker, "worker"), ("c" * 32, "verifier"))
        ],
    )
    assert [(s["id"][0], s["role"]) for s in t[("team", lead)]] == [
        ("a", "lead"),
        ("b", "worker"),
        ("c", "verifier"),
    ]
    assert (
        lead_of(["Owner: https://h/c/" + "d" * 32, "Owner: https://h/c/" + lead]) == lead
        and lead_of(["x"]) is None
    )
    assert [s["id"] for s in with_team([{"id": worker}], t[("team", lead)])] == [
        worker,
        lead,
        "c" * 32,
    ]
    gone = teams(
        [
            {"id": worker, "parent_session_id": "e" * 32},
            {"id": lead, "parent_session_id": worker},
            {"id": "e" * 32, "parent_session_id": lead},
        ],
        [
            {"id": x, "link": x, "role": "worker", "status": "idle", "title": x}
            for x in (worker, lead)
        ],
    )
    assert [s["id"] for s in gone[("team", "e" * 32)]] == [
        worker,
        lead,
    ]  # archived lead keeps its live team; the cycle ends
    shaped = shape_repo(
        "owner-a/skills",
        {
            **r,
            "issues": {
                "nodes": [
                    i(
                        9,
                        issueFieldValues={
                            "nodes": [
                                {"value": "https://h/c/" + lead, "field": {"name": "Session"}},
                                {"value": "https://h/c/" + worker, "field": {"name": "Notes"}},
                            ]
                        },
                    )
                ]
            },
            "open": {
                "nodes": [
                    {
                        "number": 5,
                        "title": "t",
                        "url": "u",
                        "isDraft": True,
                        "createdAt": "2026-01-01T00:00:00Z",
                        "updatedAt": None,
                        "reviewDecision": None,
                        "labels": {"nodes": []},
                        "closingIssuesReferences": {"nodes": []},
                        "commits": {"nodes": []},
                        "comments": {
                            "nodes": [
                                {"body": "Owner: https://h/c/" + lead},
                                {"body": "see https://h/c/" + worker},
                            ]
                        },
                    }
                ]
            },
        },
        {**t, **gone},
        0,
    )
    assert [s["id"] for x in shaped["issues"] if x["number"] == 9 for s in x["sessions"]][:1] == [
        lead
    ]  # Session field only
    assert [s["id"] for p in shaped["prs"] for s in p["sessions"]][:1] == [
        lead
    ]  # the Owner: comment, not any link
    assert (
        "issueFieldValues" in ISSUE and "comments(last:30)" in GQL
    )  # the records reach the collector
    loop_ = teams(
        [{"id": lead, "parent_session_id": worker}, {"id": worker, "parent_session_id": lead}],
        [
            {"id": x, "link": x, "role": "worker", "status": "idle", "title": x}
            for x in (lead, worker)
        ],
    )
    assert [s["id"] for s in loop_[("team", lead)]] == [
        lead,
        worker,
    ]  # a cycle among live sessions ends

    class Og:
        def call(self, method, path):
            return (
                {
                    "data": [
                        {"id": lead, "labels": {}, "title": "x"},
                        {"id": worker, "parent_session_id": lead, "labels": {}, "title": "y"},
                    ]
                }
                if path.startswith("/v1/sessions")
                else {"hosts": []}
            )

    assert [s["id"] for s in collect_omnigent(Og(), str, 0)[2][("team", lead)]] == [lead, worker]
    r["issues"]["nodes"].append(
        i(3, parent={"number": 2})
    )  # an open story under the epic: settle() names its next step
    epic = next(x for x in shape_repo("owner-a/infra", r, {}, 0)["issues"] if x["number"] == 2)
    assert (epic["stage"], epic["next"]) == ("Idea", "1 story needs a spec")
    assert (
        "done: issues(states:CLOSED, first:100" in GQL
        and "merged: pullRequests(states:MERGED, first:100" in GQL
    )  # 48 h on a busy repo
    assert epic_status([k("Verifying")], 0) == epic_status([k("Queued")], 0) == "Active"
    assert epic_status([k("Idea", status="Needs owner")], 0) == "Needs owner"
    # settle() wires the status onto epics and passes a sub-epic's up; an epic with only shipped stories reads Waiting
    tree = {
        **r,
        "issues": {
            "nodes": [
                i(
                    10,
                    labels={"nodes": [{"name": "epic"}]},
                    subIssuesSummary={"total": 3, "completed": 1},
                ),
                i(11, parent={"number": 10}, labels={"nodes": [{"name": "epic"}]}),
                i(12, parent={"number": 11}, labels={"nodes": [{"name": "needs-owner"}]}),
                i(
                    13,
                    labels={"nodes": [{"name": "epic"}]},
                    subIssuesSummary={"total": 2, "completed": 2},
                ),
            ]
        },
    }
    st = {x["number"]: x.get("status") for x in shape_repo("owner-a/infra", tree, {}, 0)["issues"]}
    assert (st[10], st[11], st[13]) == ("Needs owner", "Needs owner", "Waiting")
    done_epic = lambda n, **x: i(n, subIssuesSummary={"total": 2, "completed": 2}, **x)
    st = {
        x["number"]: x.get("status")
        for x in shape_repo(
            "owner-a/infra",
            {
                **r,
                "issues": {
                    "nodes": [
                        done_epic(
                            20, labels={"nodes": [{"name": "epic"}, {"name": "needs-owner"}]}
                        ),
                        done_epic(21, labels={"nodes": [{"name": "epic"}]}),
                        i(
                            22,
                            labels={"nodes": [{"name": "epic"}]},
                            subIssuesSummary={"total": 2, "completed": 1},
                        ),
                        i(23, parent={"number": 22}),
                    ]
                },
            },
            {
                ("owner-a/infra", 21): [{"id": "x", "status": "running"}],
                ("owner-a/infra", 22): [{"id": "y", "status": "running"}],
            },
            0,
        )["issues"]
    }
    assert (st[20], st[21], st[22]) == (
        "Needs owner",
        "Active",
        "Active",
    )  # the epic's own label and sessions count, with or without open stories
    pr5 = {
        "number": 5,
        "title": "t",
        "url": "u",
        "isDraft": True,
        "createdAt": "1970-01-01T00:00:00Z",
        "updatedAt": None,
        "reviewDecision": None,
        "labels": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
        "commits": {"nodes": []},
        "comments": {"nodes": []},
    }
    closes5 = {"closedByPullRequestsReferences": {"nodes": [{"number": 5}]}}
    st = {
        x["number"]: (x["stage"], x.get("status"))
        for x in shape_repo(
            "owner-a/infra",
            {
                **r,
                "open": {"nodes": [pr5]},
                "issues": {
                    "nodes": [
                        done_epic(40, labels={"nodes": [{"name": "epic"}]}, **closes5),
                        i(30, labels={"nodes": [{"name": "epic"}]}),
                        i(
                            31,
                            parent={"number": 30},
                            labels={"nodes": [{"name": "epic"}]},
                            **closes5,
                        ),
                        i(32, parent={"number": 31}),
                    ]
                },
            },
            {},
            0,
        )["issues"]
    }
    assert (
        st[40][1] == "Active" and st[31] == ("Idea", "Active") and st[30][1] == "Active"
    )  # the epic's own open PR; settled once, not clobbered
    old = lambda h: {
        "number": h,
        "title": "t",
        "url": "u",
        "mergedAt": f"1970-01-0{1 + h // 24}T{h % 24:02d}:00:00Z",
        "labels": {"nodes": []},
        "closingIssuesReferences": {"nodes": []},
    }
    shaped = shape_repo(
        "owner-a/infra",
        {
            **r,
            "merged": {"nodes": [old(0), old(20)]},
            "done": {
                "nodes": [
                    {
                        "number": 5,
                        "title": "t",
                        "url": "u",
                        "closedAt": "1970-01-02T00:00:00Z",
                        "stateReason": "COMPLETED",
                        "labels": {"nodes": [{"name": "epic"}]},
                        "subIssuesSummary": {"total": 1},
                    }
                ]
            },
        },
        {},
        2 * 86400 + 3600,
    )
    assert [p["number"] for p in shaped["merged"]] == [20] and shaped["completed"][0][
        "epic"
    ]  # 48 h, not 24 h
    # Deterministic progress rubric & stale override decay
    assert compute_progress([], 0, False, None, None, 0, 1000)[:2] == (10, "Brainstorm")
    assert compute_progress([], 0, True, None, None, 0, 1000)[:2] == (15, "Brainstorm")
    assert compute_progress(["Build", "Verify"], 2, False, None, None, 0, 1000)[:2] == (
        81,
        "Verify",
    )
    assert compute_progress(["Build"], 0, False, 65, None, 0, 1000)[:4] == (
        65,
        "Build",
        "1 build",
        "label",
    )
    fresh_ov = {"pct": 42, "updated_at": "1970-01-01T00:10:00Z"}
    assert compute_progress(["Build"], 0, False, None, fresh_ov, 500, 1000)[0::3] == (
        42,
        "manifest",
    )
    stale_ov = {"pct": 42, "updated_at": "1970-01-01T00:00:00Z"}
    assert compute_progress(["Build"], 0, False, None, stale_ov, 1000, 200000)[4] is True
    assert parse_progress_label("45%") == 45 and parse_progress_label("105") is None
    assert "recentCommits: commits(last:" in GQL_OPEN_PRS
    assert (
        commit_at(
            {
                "authoredDate": "2026-01-01T00:00:00Z",
                "committedDate": "2026-01-05T00:00:00Z",
                "parents": {"totalCount": 1},
            }
        )
        == "2026-01-01T00:00:00Z"
    )
    assert (
        commit_at(
            {
                "authoredDate": "2026-01-05T00:00:00Z",
                "committedDate": "2026-01-05T00:00:00Z",
                "parents": {"totalCount": 2},
            }
        )
        is None
    )
    print("ok")


def main(argv=None):
    import argparse

    p = argparse.ArgumentParser(
        description="Factory Dashboard: serve the page, collect once, or run the offline self-check."
    )
    p.add_argument("--file", help="the values file (default: $COS_VALUES, else cos.yml in --home)")
    p.add_argument("--home", help="the setup's home folder (default: the current folder)")
    p.add_argument("--once", action="store_true", help="collect once and print the JSON")
    p.add_argument("--check", action="store_true", help="offline self-check of the stage rules")
    a = p.parse_args(argv)
    if a.check:
        return check()
    try:
        values = cos_values.load(a.file, home=a.home)
    except cos_values.ValuesError as e:
        sys.exit(f"error: {e}")
    configure(values)
    if not SERVER or not REPOS:
        sys.exit("factory.py needs `server` and `dashboard.repos` in the setup's cos.yml")
    # a missing omnigent-agents skill exits here with its message, not later inside the collector thread,
    # where the SystemExit would end the thread silently and leave an empty page
    import cos_page  # noqa: F401

    if a.once:
        og, asks = omnigent()
        print(json.dumps(collect(og, asks, {}, time.time()), indent=1))
        return
    threading.Thread(target=loop, daemon=True).start()
    addr = address(values)
    print(f"factory dashboard on http://{addr[0]}:{addr[1]}", file=sys.stderr)
    ThreadingHTTPServer(addr, Page).serve_forever()


if __name__ == "__main__":
    main()
