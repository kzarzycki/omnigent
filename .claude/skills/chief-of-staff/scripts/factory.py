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

Sources, each read-only: the Omnigent API (live sessions, the newest 1,000 with archived ones, hosts, question
cards, the circuit breaker's status, usage totals) every 60 s; GitHub GraphQL
(issues, PRs, checks, tags of dashboard.repos; about 12 points a repo) every 5 min while someone has the page open, hourly
otherwise; Prometheus (Omnigent's spend by attribute and per PR, burn rate, breaker events and rate limits, when
dashboard.prometheus is set) every 60 s; board.md's "Needs the owner" on each pass.
"""

import datetime as dt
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
import initiatives as init_mod

# Set from the setup's values by configure(); the pack holds no repo, project or private word of its own.
SERVER, LINK, PROM, BOARD = "", "/c/", None, Path("board.md")
INIT_FILE, STALE_HOURS, MANAGER_BOARDS = Path("initiatives.yml"), 24, []
REPOS, PROJECTS, ALIASES = {}, {}, {}
PRIVATE = None  # words a setup keeps off the page (dashboard.redact)
STAGES = ["Idea", "Spec approved", "Building", "Verifying", "Queued", "Shipped"]
INIT_STAGES = ["Brainstorm", "Spec", "Build", "Verify", "Merge", "Done"]
GH_TO_INIT_STAGE = {
    "Idea": "Brainstorm",
    "Spec approved": "Spec",
    "Building": "Build",
    "Verifying": "Verify",
    "Queued": "Merge",
    "Shipped": "Done",
}
INIT_STAGE_PCT = {
    "Brainstorm": 10,
    "Spec": 25,
    "Build": 50,
    "Verify": 75,
    "Merge": 90,
    "Done": 100,
}
SPEC_OK = {"approved:spec", "spec:paths", "approved:plan"}
QUEUE_LABELS = {"queued", "loop:queued", "queue"}
GH_FAST, GH_SLOW, VIEWED = 300, 3600, 1800
FIRST_SEEN_CARDS: dict[str, float] = {}
LAST_ENDED_IDS: list[set[str]] = [set()]
WAKE = (
    threading.Event()
)  # a view of stale GitHub data wakes the collector instead of waiting for its next pass
# Token-looking strings never reach the page.
SECRET = re.compile(r"\b(gh[pousr]_|github_pat_|sk-|xox[bpa]-|eyJ|AKIA)[A-Za-z0-9_\-.]{8,}")


def configure(values):
    """Read the setup's `server`, `board` and `dashboard.*` values (cos.yml) into the module."""
    global SERVER, LINK, PROM, BOARD, INIT_FILE, STALE_HOURS, MANAGER_BOARDS
    global REPOS, PROJECTS, ALIASES, PRIVATE
    SERVER = (values.get("server") or os.environ.get("RUNNER_SERVER_URL") or "").rstrip("/")
    PROM = (values.get("dashboard.prometheus") or "").rstrip("/") or None
    LINK, BOARD = SERVER + "/c/", values.path("board")
    INIT_FILE = values.path("dashboard.initiatives")
    STALE_HOURS = values.get("dashboard.stale_hours") or 24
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


def address(values):
    """Where the page serves: `dashboard.bind` (127.0.0.1 unless the setup opens it) and `dashboard.port`."""
    return values.get("dashboard.bind"), values.get("dashboard.port")


def clean(text, n=160):
    t = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text or "")
    t = SECRET.sub("[redacted]", " ".join(t.split()))
    t = PRIVATE.sub("[private]", t) if PRIVATE else t
    return t if len(t) <= n else t[: n - 1] + "…"


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else 0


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


def roll_up(own, children):
    """An epic is as far along as its least advanced open story; with none open, its own stage."""
    return min(children, key=STAGES.index) if children else own


def next_step(children):
    """What an epic's open stories wait on before anyone can build them, e.g. '2 stories need a spec'."""
    idea, ready = children.count("Idea"), children.count("Spec approved")
    return " · ".join(
        ([f"{idea} {'story needs' if idea == 1 else 'stories need'} a spec"] if idea else [])
        + ([f"{ready} ready to build"] if ready else [])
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
# The newest 100 open issues, plus every open epic and approved spec however old (`tracked`): a repo with
# hundreds of open ideas would otherwise push a quiet epic or a backlog item off the page.
ISSUE = "number title url updatedAt issueFieldValues(first:5){nodes{... on IssueFieldTextValue{value field{... on IssueFieldText{name}}}}} labels(first:20){nodes{name}} parent{number} subIssuesSummary{total completed} closedByPullRequestsReferences(first:5, includeClosedPrs:false){nodes{number}}"
GQL = """query($o:String!,$n:String!,$q:String!){
 tracked: search(type:ISSUE, query:$q, first:100){ nodes{ ... on Issue{ @ISSUE@ } } }
 repository(owner:$o,name:$n){
 issues(states:OPEN, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ @ISSUE@ } }
 open: pullRequests(states:OPEN, first:60, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url isDraft createdAt updatedAt reviewDecision comments(last:30){nodes{body}} labels(first:20){nodes{name}} closingIssuesReferences(first:5){nodes{number}} commits(last:1){nodes{commit{statusCheckRollup{state contexts(first:40){nodes{__typename ... on CheckRun{name status conclusion} ... on StatusContext{context state}}}}}}} } }
 done: issues(states:CLOSED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url closedAt stateReason labels(first:20){nodes{name}} subIssuesSummary{total} } }
 merged: pullRequests(states:MERGED, first:100, orderBy:{field:UPDATED_AT,direction:DESC}){ nodes{ number title url mergedAt labels(first:5){nodes{name}} closingIssuesReferences(first:5){nodes{number}} } }
 refs(refPrefix:"refs/tags/", first:10, orderBy:{field:TAG_COMMIT_DATE,direction:DESC}){ nodes{ name target{ ... on Tag{tagger{date}} ... on Commit{committedDate} } } }
}}""".replace("@ISSUE@", ISSUE)


def gh_repo(full):
    o, n = full.split("/")
    q = f"repo:{full} is:issue is:open label:{','.join(sorted(SPEC_OK))},epic"
    out = subprocess.run(
        [
            "gh",
            "api",
            "graphql",
            "-f",
            "query=" + GQL,
            "-F",
            f"o={o}",
            "-F",
            f"n={n}",
            "-f",
            f"q={q}",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )
    if out.returncode:
        raise RuntimeError(out.stderr.strip()[:200])
    data = json.loads(out.stdout)["data"]
    return {**data["repository"], "tracked": data["tracked"]}


SESSION_ID = re.compile(r"/c/([0-9a-f]{32})\b")


def lead_of(texts):
    """The lead session a GitHub record names: the issue's `Session` field, or a PR's last `Owner: <link>` comment,
    which engineering-loop's `loop.py claim` and `claim --pr` write in every environment, cloud VMs included."""
    ids = [m.group(1) for t in texts if (m := SESSION_ID.search(t or ""))]
    return ids[-1] if ids else None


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
                "updated": p["updatedAt"],
                "issues": [i["number"] for i in p["closingIssuesReferences"]["nodes"]],
                "sessions": sess,
                "claim": claim(sess),
            }
        )
    issues = {}
    for i in r["issues"]["nodes"] + [t for t in (r.get("tracked") or {}).get("nodes", []) if t]:
        if i["number"] in issues:
            continue
        labels = [l["name"] for l in i["labels"]["nodes"]]
        issues[i["number"]] = {
            "number": i["number"],
            "title": red(i["title"]),
            "url": i["url"],
            "labels": labels,
            "epic": "epic" in labels or i["subIssuesSummary"]["total"] > 0,
            "parent": (i["parent"] or {}).get("number"),
            "stage": issue_stage(i, pr_stages),
            "progress": [i["subIssuesSummary"]["completed"], i["subIssuesSummary"]["total"]],
            "prs": [
                p["number"]
                for p in i["closedByPullRequestsReferences"]["nodes"]
                if p["number"] in pr_stages
            ],
            "needs_owner": "needs-owner" in labels,
            "updated": i["updatedAt"],
            "children": [],
            "sessions": with_team(
                sessions_by_pr.get(
                    (full, i["number"]), []
                ),  # issue and PR numbers share one sequence
                sessions_by_pr.get(
                    (
                        "team",
                        lead_of(
                            v.get("value")
                            for v in (i.get("issueFieldValues") or {}).get("nodes", [])
                            if (v.get("field") or {}).get("name") == "Session"
                        ),
                    ),
                    [],
                ),
            ),
        }
    for i in issues.values():
        if i["parent"] in issues:
            issues[i["parent"]]["children"].append(i["number"])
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
        ]:  # every story closed, or its open ones past the newest 100: shipped ones still count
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
        "merged": merged,
        "completed": completed,
        "closed_numbers": closed_numbers,
        "tags": tags,
        "issues_capped": len(r["issues"]["nodes"]) >= 100,
    }


# ---- Omnigent ----------------------------------------------------------------------------------------------
def omnigent():
    from cos_page import OA  # the installed omnigent-agents client: token refresh and retries

    return OA.Omnigent(SERVER), OA._asks


def repo_of(s):
    if s.get("project_id") in PROJECTS:
        return PROJECTS[s["project_id"]]
    base = (s.get("workspace") or "").rstrip("/").rsplit("/", 1)[-1]
    name = next((n for n in [*REPOS.values(), *ALIASES] if n in base), None)
    return ALIASES.get(name, name)


def role_of(s):
    lab, t = (s.get("labels") or {}).get("omni.role"), (s.get("title") or "").lower()
    if lab in ("pm", "cos"):
        return "manager"
    if lab:
        return lab
    if "verif" in t:
        return "verifier"
    if re.search(r"\b(worker|finish\w*)\b|^(fix|build)\b", t):
        return "worker"
    return "lead" if re.search(r"\blead\b", t) else "other"


def pr_of(s, repo):
    """(owner/repo, number) a session works on: its omni.pr label, else a PR number in its title."""
    lab = (s.get("labels") or {}).get("omni.pr", "")
    m = re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", lab)
    if m:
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


def items_of(s, repo):
    """Every (owner/repo, number) a session works on. Recorded first: its `inherit.work_items` label
    (space-separated refs, inherited from the session that started it), the PR Omnigent links to it, and its
    omni.pr label. ponytail: falls back to pr_of's title guess while sessions predate the label; drop the
    fallback once leads and the gatekeeper write it."""
    labels, found = s.get("labels") or {}, []
    refs = labels.get("inherit.work_items", "").split() + [labels.get("omni.pr", "")]
    if pr := s.get("pull_request"):
        refs.append(f"{pr.get('repository')}#{pr.get('number')}")
    for ref in refs:
        if m := re.match(r"([\w.-]+/[\w.-]+)#(\d+)$", ref):
            item = (ALIASES.get(m.group(1), m.group(1)), int(m.group(2)))
            if item not in found:
                found.append(item)
    return found or [p for p in [pr_of(s, repo)] if p]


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


def extract_elicitation(e, row, asks, now):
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
    raw_at = e.get("created_at") if isinstance(e, dict) else None
    if isinstance(raw_at, (int, float)) and raw_at > 0:
        created_at = float(raw_at)
    elif isinstance(raw_at, str) and raw_at.strip():
        try:
            created_at = ts(raw_at.strip())
        except ValueError:
            created_at = 0.0
    else:
        created_at = 0.0
    if not created_at:
        key = f"{row['id']}:{eid or question[:40]}"
        created_at = FIRST_SEEN_CARDS.setdefault(key, float(row.get("updated") or now))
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
        "created_at": created_at,
        "source": "inbox",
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
    for s in sessions + ended:
        labels = s.get("labels") or {}
        repo = repo_of(s)
        items = items_of(s, repo)
        role = role_of(s)
        line = clean(labels.get("status.line", ""), 140)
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
            "keep": str(labels.get("omni.keep") or "").lower() in ("1", "true", "yes"),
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
                    cards.append(extract_elicitation(e, row, asks, now))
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
    worker or verifier shows wherever its lead's GitHub record puts the lead."""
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
        todo, seen = list(under.get(lead, [])), {lead}
        while todo:
            n = todo.pop(0)
            if n in seen or n not in row:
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


# ---- Action queue & Initiatives (pure; --check and test_factory cover them) --------------------------------
# The whole title, never a word in it: a lead called "PM export bug" is work, not a coordinator.
COORDINATOR_TITLE = re.compile(r"\s*(chief of staff|cos|pm|project manager)\s*", re.IGNORECASE)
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
STATE_ORDER = {"needs_you": 0, "stale": 1, "active": 2, "paused": 3, "done": 4}
OVERRIDE_MAX_AGE = 48 * 3600


def is_coordinator(s):
    return s.get("role") == "manager" or bool(COORDINATOR_TITLE.fullmatch(s.get("title") or ""))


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


def _slug(text):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return s[:48] or "item"


def compute_progress(
    item_stages,
    completed_count,
    has_cards,
    status_progress,
    progress_override,
    latest_live_at,
    now,
):
    """Deterministic 6-stage % progress with optional fresh label/manifest override."""
    if item_stages or completed_count:
        total = completed_count + len(item_stages)
        score = completed_count * 100 + sum(
            15 if (st == "Brainstorm" and has_cards) else INIT_STAGE_PCT[st] for st in item_stages
        )
        auto_pct = round(score / total) if total else 10
        if item_stages:
            # Show the most advanced active stage if anything is in flight, else the least advanced.
            in_flight = [st for st in item_stages if st in ("Build", "Verify", "Merge")]
            stage = (
                max(in_flight, key=INIT_STAGES.index)
                if in_flight
                else min(item_stages, key=INIT_STAGES.index)
            )
        else:
            stage = "Done"
        counts = {}
        if completed_count:
            counts["done"] = completed_count
        for st in INIT_STAGES:
            n = item_stages.count(st)
            if n:
                counts[st.lower()] = n
        detail = f"{completed_count}/{total} done · " if completed_count else ""
        detail += ", ".join(f"{n} {k}" for k, n in counts.items() if k != "done")
        detail = detail.removesuffix(" · ")
    else:
        stage = "Brainstorm"
        auto_pct = 15 if has_cards else 10
        detail = "brainstorm · cards waiting" if has_cards else "brainstorm"

    pct, pct_source, override_stale = auto_pct, "auto", False
    if status_progress is not None:
        pct, pct_source = status_progress, "label"
    elif isinstance(progress_override, dict):
        try:
            oat = ts(progress_override.get("updated_at"))
        except ValueError:
            oat = 0
        fresh = oat > 0 and (now - oat) < OVERRIDE_MAX_AGE and oat >= (latest_live_at - 300)
        if fresh:
            pct, pct_source = int(progress_override["pct"]), "manifest"
        else:
            override_stale = True
    return pct, stage, detail, pct_source, override_stale


def build_initiatives(manifest_entries, repos, sessions, cards, now):
    """2-layer hybrid Initiatives: optional manifest overlay + deterministic zero-drop auto-discovery."""
    issue_by_ref = {}
    pr_by_ref = {}
    repo_by_full = {r["full"]: r for r in repos}
    for r in repos:
        full = r["full"]
        for i in r.get("issues") or []:
            issue_by_ref[(full, i["number"])] = (r, i)
        for p in r.get("prs") or []:
            pr_by_ref[(full, p["number"])] = (r, p)

    sess_by_id = {s["id"]: s for s in sessions}
    kids_of: dict[str, list[str]] = {}
    for s in sessions:
        if s.get("parent") and s["parent"] in sess_by_id:
            kids_of.setdefault(s["parent"], []).append(s["id"])
    cards_by_sess: dict[str, list[dict]] = {}
    for c in cards:
        cards_by_sess.setdefault(c["session"], []).append(c)

    def expand_sessions(seed_ids):
        out, todo, seen = [], list(seed_ids), set()
        while todo:
            sid = todo.pop(0)
            if sid in seen:
                continue
            seen.add(sid)
            if sid in sess_by_id:
                out.append(sid)
                todo.extend(k for k in kids_of.get(sid, []) if not is_coordinator(sess_by_id[k]))
        return out

    def expand_epic_issues(epic_refs):
        i_refs, p_refs, seen = [], [], set()
        todo = list(epic_refs)
        while todo:
            ref = todo.pop(0)
            if ref in seen or ref not in issue_by_ref:
                continue
            seen.add(ref)
            i_refs.append(ref)
            r, iss = issue_by_ref[ref]
            for pn in iss.get("prs") or []:
                if (r["full"], pn) in pr_by_ref and (r["full"], pn) not in p_refs:
                    p_refs.append((r["full"], pn))
            for cn in iss.get("children") or []:
                todo.append((r["full"], cn))
        return i_refs, p_refs

    def parse_ref(raw):
        m = re.match(r"^([\w.-]+/[\w.-]+)#(\d+)$", raw or "")
        if not m:
            return None
        return ALIASES.get(m.group(1), m.group(1)), int(m.group(2))

    used_issues, used_prs, used_sessions = set(), set(), set()
    initiatives = []
    ref_to_init: dict[str, str] = {}
    stale_secs = STALE_HOURS * 3600

    def assemble(
        *,
        init_id,
        title,
        source,
        owner=None,
        summary=None,
        paused=None,
        progress_override=None,
        epic_refs=(),
        issue_refs=(),
        pr_refs=(),
        session_ids=(),
    ):
        init_id = clean(init_id, 80)
        all_i, all_p = expand_epic_issues(epic_refs)
        for ref in issue_refs:
            if ref not in all_i:
                all_i.append(ref)
            if ref in issue_by_ref:
                r, iss = issue_by_ref[ref]
                for pn in iss.get("prs") or []:
                    if (r["full"], pn) in pr_by_ref and (r["full"], pn) not in all_p:
                        all_p.append((r["full"], pn))
        for ref in pr_refs:
            if ref not in all_p:
                all_p.append(ref)
        # Pull in live sessions linked to any of those issues/PRs.
        seed_s = list(session_ids)
        for ref in all_i:
            if ref in issue_by_ref:
                for s in issue_by_ref[ref][1].get("sessions") or []:
                    if s["id"] in sess_by_id and not is_coordinator(sess_by_id[s["id"]]):
                        seed_s.append(s["id"])
        for ref in all_p:
            if ref in pr_by_ref:
                for s in pr_by_ref[ref][1].get("sessions") or []:
                    if s["id"] in sess_by_id and not is_coordinator(sess_by_id[s["id"]]):
                        seed_s.append(s["id"])
        all_s = expand_sessions(seed_s)
        # Also pull in open PRs/issues named by those sessions.
        for sid in all_s:
            for item_str in sess_by_id[sid].get("items") or []:
                ref = parse_ref(item_str)
                if not ref:
                    continue
                if ref in pr_by_ref and ref not in all_p:
                    all_p.append(ref)
                elif ref in issue_by_ref and ref not in all_i:
                    all_i.append(ref)

        open_issues = [issue_by_ref[ref] for ref in all_i if ref in issue_by_ref]
        open_prs = [pr_by_ref[ref] for ref in all_p if ref in pr_by_ref]
        live_sess = [sess_by_id[sid] for sid in all_s if sid in sess_by_id]

        # Compute item stages & completed count (epics carry subIssuesSummary completed).
        completed = 0
        leaf_stages = []
        pr_in_issues = {(r["full"], pn) for r, i in open_issues for pn in (i.get("prs") or [])}
        for r, iss in open_issues:
            if iss.get("epic"):
                completed += (iss.get("progress") or [0, 0])[0]
                if not iss.get("children"):
                    # Epic whose open stories aren't listed separately
                    rem = max(
                        0, (iss.get("progress") or [0, 0])[1] - (iss.get("progress") or [0, 0])[0]
                    )
                    if rem:
                        st = GH_TO_INIT_STAGE.get(iss["stage"], "Brainstorm")
                        leaf_stages.extend([st] * rem)
            else:
                leaf_stages.append(GH_TO_INIT_STAGE.get(iss["stage"], "Brainstorm"))
        for r, pr in open_prs:
            if (r["full"], pr["number"]) not in pr_in_issues:
                leaf_stages.append(GH_TO_INIT_STAGE.get(pr.get("stage", "Building"), "Build"))
        # Count closed refs from manifest when all/some listed refs are closed in GitHub.
        unresolved = 0
        for ref in dict.fromkeys([*epic_refs, *issue_refs, *pr_refs]):
            if ref not in issue_by_ref and ref not in pr_by_ref:
                repo_obj = repo_by_full.get(ref[0])
                if repo_obj and ref[1] in (repo_obj.get("closed_numbers") or []):
                    completed += 1
                else:  # untracked repo or unknown number: not proof the work is finished
                    unresolved += 1
        leaf_stages.extend(["Brainstorm"] * unresolved)

        init_cards = [c for sid in all_s for c in cards_by_sess.get(sid, [])]
        has_needs_owner = any(i.get("needs_owner") for _, i in open_issues) or any(
            p.get("needs_owner")
            or (p.get("risk_high") and p.get("ci") == "pass" and not p.get("draft"))
            for _, p in open_prs
        )
        has_cards = bool(init_cards)
        timestamps = (
            [float(s.get("updated") or 0) for s in live_sess]
            + [ts(p.get("updated")) for _, p in open_prs]
            + [ts(i.get("updated")) for _, i in open_issues]
        )
        latest_live_at = max(timestamps) if timestamps else 0.0
        status_prog = next(
            (
                s["progress_label"]
                for s in sorted(live_sess, key=lambda x: -(x.get("updated") or 0))
                if s.get("progress_label") is not None
            ),
            None,
        )
        pct, stage, detail, pct_source, override_stale = compute_progress(
            leaf_stages,
            completed,
            has_cards,
            status_prog,
            progress_override,
            latest_live_at,
            now,
        )
        running_n = sum(1 for s in live_sess if s.get("status") == "running")
        oldest_card = min((c.get("created_at") or now for c in init_cards), default=None)
        eff_paused = paused or (
            "parked" if live_sess and all(s.get("paused_ending") for s in live_sess) else None
        )
        # Done needs finished work: an entry with nothing resolved is not done, since `prune` deletes done ones.
        is_done = (
            not open_issues and not open_prs and not live_sess and not unresolved and completed > 0
        )
        if is_done:
            state, stage, pct = "done", "Done", 100
        elif eff_paused:
            state = "paused"
        elif has_cards or has_needs_owner:
            state = "needs_you"
        elif running_n > 0:
            state = "active"
        elif latest_live_at and (now - latest_live_at) >= stale_secs:
            state = "stale"
        else:
            state = "active"
        if state == "needs_you" and oldest_card and (now - oldest_card) >= stale_secs:
            card_stale = True
        else:
            card_stale = False

        # Pick best summary & primary link.
        auto_summary = ""
        for _, iss in open_issues:
            if iss.get("next"):
                auto_summary = iss["next"]
                break
        if not auto_summary:
            auto_summary = next(
                (
                    s["line"]
                    for s in sorted(live_sess, key=lambda x: -(x.get("updated") or 0))
                    if s.get("line")
                ),
                "",
            )
        if not auto_summary and eff_paused:
            auto_summary = f"Paused: {eff_paused}"
        elif not auto_summary and has_cards:
            auto_summary = f"{len(init_cards)} question card{'s' if len(init_cards) != 1 else ''} waiting for your input"

        primary_link = (
            open_issues[0][1].get("url", "")
            if open_issues
            else open_prs[0][1].get("url", "")
            if open_prs
            else live_sess[0].get("link", "")
            if live_sess
            else ""
        )
        repo_names = sorted(
            {r.get("repo") or r["full"] for r, _ in open_issues}
            | {r.get("repo") or r["full"] for r, _ in open_prs}
            | {s["repo"] for s in live_sess if s.get("repo")}
        )
        used_issues.update(all_i)
        used_prs.update(all_p)
        used_sessions.update(all_s)
        for ref in [*all_i, *all_p]:
            ref_to_init[f"{ref[0]}#{ref[1]}"] = init_id
        for sid in all_s:
            ref_to_init[sid] = init_id

        initiatives.append(
            {
                "id": init_id,
                "title": clean(title, 120),
                "source": source,
                "owner": clean(owner or "", 40) or None,
                "state": state,
                "stage": stage,
                "pct": pct,
                "pct_source": pct_source,
                "override_stale": override_stale,
                "progress_detail": clean(detail, 140),
                "summary": clean(summary or auto_summary, 180),
                "paused": clean(eff_paused or "", 120) or None,
                "repos": repo_names,
                "link": primary_link,
                "running": running_n,
                "cards": len(init_cards),
                "card_stale": card_stale,
                "updated": latest_live_at,
                "prs": [
                    {
                        "repo": r.get("repo") or r["full"],
                        "number": p["number"],
                        "title": p.get("title", ""),
                        "url": p.get("url", ""),
                        "stage": p.get("stage", "Building"),
                        "ci": p.get("ci"),
                        "draft": p.get("draft", False),
                        "hold": p.get("hold", False),
                        "cost": p.get("cost"),
                    }
                    for r, p in open_prs
                ],
                "issues": [
                    {
                        "repo": r.get("repo") or r["full"],
                        "number": i["number"],
                        "title": i.get("title", ""),
                        "url": i.get("url", ""),
                        "stage": i.get("stage", "Idea"),
                        "epic": i.get("epic", False),
                        "progress": i.get("progress", [0, 0]),
                        "needs_owner": i.get("needs_owner", False),
                    }
                    for r, i in open_issues
                ],
                "sessions": [
                    {
                        "id": s["id"],
                        "link": s.get("link", ""),
                        "title": s.get("title", ""),
                        "role": s.get("role", "other"),
                        "status": s.get("status", "idle"),
                        "host": s.get("host", "?"),
                        "cards": s.get("cards", 0),
                        "updated": s.get("updated"),
                    }
                    for s in sorted(live_sess, key=lambda x: -(x.get("updated") or 0))
                ],
            }
        )

    # Pass 1: Manifest entries (explicit cross-repo / curated initiatives).
    for entry in manifest_entries:
        e_refs = [r for x in entry.get("epics") or [] if (r := parse_ref(x))]
        i_refs = [r for x in entry.get("issues") or [] if (r := parse_ref(x))]
        p_refs = [r for x in entry.get("prs") or [] if (r := parse_ref(x))]
        s_ids = [
            sid
            for prefix in (entry.get("sessions") or [])
            for sid in sess_by_id
            if sid.startswith(prefix)
        ]
        if lbl := entry.get("label"):
            s_ids.extend(
                s["id"]
                for s in sessions
                if (s.get("initiative") or "").lower() == lbl.lower() and not is_coordinator(s)
            )
        assemble(
            init_id=entry["id"],
            title=entry["title"],
            source="manifest",
            owner=entry.get("owner"),
            summary=entry.get("summary"),
            paused=entry.get("paused"),
            progress_override=entry.get("progress_override"),
            epic_refs=e_refs,
            issue_refs=i_refs,
            pr_refs=p_refs,
            session_ids=s_ids,
        )

    # Pass 2: Unclaimed `inherit.initiative` / `omni.initiative` label groups.
    by_label: dict[str, list[dict]] = {}
    for s in sessions:
        if s["id"] not in used_sessions and s.get("initiative") and not is_coordinator(s):
            by_label.setdefault(s["initiative"], []).append(s)
    for lbl, grp in sorted(by_label.items()):
        assemble(
            init_id=f"lbl-{_slug(lbl)}",
            title=lbl,
            source="label",
            session_ids=[s["id"] for s in grp],
        )

    # Pass 3: Unclaimed active GitHub Epics.
    for r in repos:
        for iss in r.get("issues") or []:
            ref = (r["full"], iss["number"])
            if ref in used_issues or not iss.get("epic"):
                continue
            if iss.get("parent") and (r["full"], iss["parent"]) in issue_by_ref:
                continue  # sub-epic rolls up under its parent epic
            is_active_epic = (
                bool(iss.get("status"))
                or bool(iss.get("prs"))
                or any(s["status"] != "archived" for s in iss.get("sessions") or [])
                or iss.get("needs_owner")
            )
            if is_active_epic:
                assemble(
                    init_id=f"epic-{r['repo']}-{iss['number']}",
                    title=f"{iss['title']} ({r['repo']}#{iss['number']})",
                    source="epic",
                    epic_refs=[ref],
                )

    # Pass 4: Unclaimed owner-interactive / `--direct` sessions (including CoS-launched brainstorms).
    direct_roots = []
    for s in sorted(sessions, key=lambda x: -(x.get("updated") or 0)):
        if s["id"] in used_sessions or is_coordinator(s) or s.get("scheduled"):
            continue
        is_direct_cand = (
            s.get("keep")
            or s.get("direct")
            or bool(cards_by_sess.get(s["id"]))
            or (s.get("mine") and (now - float(s.get("updated") or 0)) < 7 * 86400)
        )
        if not is_direct_cand:
            continue
        # Walk up to topmost non-coordinator live parent so sub-sessions stay grouped.
        cur = s
        seen_up = {cur["id"]}
        while (
            cur.get("parent")
            and cur["parent"] in sess_by_id
            and not is_coordinator(sess_by_id[cur["parent"]])
            and cur["parent"] not in seen_up
        ):
            cur = sess_by_id[cur["parent"]]
            seen_up.add(cur["id"])
        if cur["id"] not in direct_roots and cur["id"] not in used_sessions:
            direct_roots.append(cur["id"])
    for sid in direct_roots:
        if sid in used_sessions:
            continue
        s = sess_by_id[sid]
        assemble(
            init_id=f"sess-{sid[:8]}",
            title=s["title"],
            source="direct",
            session_ids=[sid],
        )

    # Pass 5: Remaining active leads & unattached in-flight PRs (zero-drop catch-all).
    for s in sorted(sessions, key=lambda x: -(x.get("updated") or 0)):
        if s["id"] in used_sessions or is_coordinator(s) or s.get("scheduled"):
            continue
        if s.get("status") == "running" or (
            s.get("role") == "lead" and (now - float(s.get("updated") or 0)) < 72 * 3600
        ):
            assemble(
                init_id=f"lead-{s['id'][:8]}",
                title=s["title"],
                source="auto",
                session_ids=[s["id"]],
            )
    for r in repos:
        rname = r.get("repo") or r["full"]
        for pr in r.get("prs") or []:
            ref = (r["full"], pr["number"])
            if ref in used_prs:
                continue
            assemble(
                init_id=f"pr-{rname}-{pr['number']}",
                title=f"{rname}#{pr['number']}: {pr.get('title', '')}",
                source="auto",
                pr_refs=[ref],
            )

    initiatives.sort(key=lambda x: (STATE_ORDER.get(x["state"], 9), -(x.get("updated") or 0)))
    return initiatives, ref_to_init


def build_action_queue(cards, repos, sessions, board_bullets, ref_to_init, now):
    """Unclogged Needs You payload: quick approvals, grouped question cards, and parked board reminders."""
    sess_by_id = {s["id"]: s for s in sessions}
    approvals = []
    grouped_raw: dict[str, list[dict]] = {}
    covered_refs: set[tuple[str, int]] = set()
    cards_per_sess: dict[str, int] = {}
    for c in cards:
        cards_per_sess[c["session"]] = cards_per_sess.get(c["session"], 0) + 1

    for c in cards:
        sess = sess_by_id.get(c["session"])
        text = f"{c.get('header', '')} {c.get('question', '')} {c.get('ask', '')}"
        refs = _extract_refs_from_text(text)
        init_id = ref_to_init.get(c["session"]) or next(
            (ref_to_init.get(f"{f}#{n}") for f, n in refs if f"{f}#{n}" in ref_to_init), None
        )
        is_approval = bool(c.get("blocking"))
        kind = "approval"
        if not is_approval:
            if APPROVAL_MERGE_RE.search(text):
                is_approval, kind = True, "merge"
            elif APPROVAL_SPEC_RE.search(text):
                is_approval, kind = True, "spec"
            elif (
                sess
                and is_coordinator(sess)
                and cards_per_sess.get(c["session"], 0) <= 2
                and APPROVAL_COORD_RE.search(text)
            ):
                is_approval, kind = True, "approval"
        if is_approval:
            covered_refs.update(refs)
            gh_url = ""
            if refs:
                f, n = refs[0]
                gh_url = f"https://github.com/{f}/{'pull' if kind == 'merge' else 'issues'}/{n}"
            approvals.append(
                {
                    "kind": kind,
                    "source": "card",
                    "id": c.get("id") or "",
                    "repo": c.get("repo") or (REPOS.get(refs[0][0]) if refs else None),
                    "title": c.get("header") or c.get("title") or "Approval needed",
                    "question": c.get("question") or c.get("ask") or "",
                    "recommended": c.get("recommended") or "",
                    "url": gh_url or c["link"],
                    "session_link": c["link"],
                    "session_title": c.get("title") or "",
                    "created_at": c.get("created_at") or now,
                    "initiative_id": init_id,
                }
            )
        else:
            grouped_raw.setdefault(c["session"], []).append({**c, "initiative_id": init_id})

    # Add GitHub merge/owner gates not already covered by an open card.
    for r in repos:
        rname = r.get("repo") or r["full"]
        for p in r.get("prs") or []:
            ref = (r["full"], p["number"])
            if ref in covered_refs:
                continue
            if p.get("needs_owner") or (
                p.get("risk_high") and p.get("ci") == "pass" and not p.get("draft")
            ):
                covered_refs.add(ref)
                approvals.append(
                    {
                        "kind": "merge",
                        "source": "github",
                        "id": f"pr-{rname}-{p['number']}",
                        "repo": rname,
                        "title": f"PR #{p['number']} {p.get('title', '')}",
                        "question": "High-risk PR ready for merge approval"
                        if p.get("risk_high")
                        else "PR labelled needs-owner",
                        "recommended": "Review & approve merge" if p.get("ci") == "pass" else "",
                        "url": p.get("url", ""),
                        "session_link": (p.get("sessions") or [{}])[0].get("link", ""),
                        "session_title": "",
                        "created_at": ts(p.get("updated")) or now,
                        "initiative_id": ref_to_init.get(f"{r['full']}#{p['number']}"),
                    }
                )
        for i in r.get("issues") or []:
            ref = (r["full"], i["number"])
            if not i.get("needs_owner") or ref in covered_refs:
                continue
            approvals.append(
                {
                    "kind": "spec" if i.get("stage") == "Idea" else "issue",
                    "source": "github",
                    "id": f"issue-{rname}-{i['number']}",
                    "repo": rname,
                    "title": f"#{i['number']} {i.get('title', '')}",
                    "question": "Issue labelled needs-owner",
                    "recommended": "",
                    "url": i.get("url", ""),
                    "session_link": (i.get("sessions") or [{}])[0].get("link", ""),
                    "session_title": "",
                    "created_at": ts(i.get("updated")) or now,
                    "initiative_id": ref_to_init.get(f"{r['full']}#{i['number']}"),
                }
            )

    approvals.sort(
        key=lambda a: (0 if a.get("source") == "card" else 1, a.get("created_at") or now)
    )

    card_groups = []
    for sid, clist in grouped_raw.items():
        sess = sess_by_id.get(sid) or {}
        oldest = min((c.get("created_at") or now for c in clist), default=now)
        card_groups.append(
            {
                "session": sid,
                "link": clist[0]["link"],
                "title": clist[0]["title"],
                "repo": clist[0].get("repo"),
                "host": sess.get("host") or "",
                "initiative_id": clist[0].get("initiative_id"),
                "count": len(clist),
                "oldest_at": oldest,
                "cards": [
                    {
                        "id": c.get("id") or "",
                        "header": c.get("header") or "",
                        "question": c.get("question") or c.get("ask") or "",
                        "recommended": c.get("recommended") or "",
                        "created_at": c.get("created_at") or oldest,
                    }
                    for c in sorted(clist, key=lambda x: x.get("created_at") or oldest)
                ],
            }
        )
    card_groups.sort(key=lambda g: g.get("oldest_at") or now)

    parked_active = [b for b in board_bullets if not b.get("stale")]
    parked_stale = [b for b in board_bullets if b.get("stale")]
    return {
        "approvals": approvals,
        "card_groups": card_groups,
        "parked": {"active": parked_active, "stale": parked_stale},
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


def collect(og, asks, gh_cache, now):
    errors = {}
    try:
        sessions, cards, by_pr, hosts = collect_omnigent(og, asks, now)
    except Exception as e:  # noqa: BLE001 — keep the last good Omnigent view, cards and PR links included
        errors["omnigent"] = clean(str(e), 200)
        sessions, hosts = STATE.get("sessions", []), STATE.get("hosts", [])
        cards, by_pr = [n for n in STATE.get("needs", []) if n["source"] == "inbox"], LAST_BY_PR[0]
    LAST_BY_PR[0] = by_pr
    guard = limits(og, errors)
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
    try:
        manifest_entries, manifest_warnings = init_mod.load_manifest(INIT_FILE)
    except Exception as e:  # noqa: BLE001 — the manifest is optional: discovery must go on without it
        manifest_entries, manifest_warnings = [], [f"{INIT_FILE.name}: {e}"]
    if manifest_warnings:
        errors["initiatives"] = clean("; ".join(manifest_warnings[:3]), 200)
        print("initiatives", errors["initiatives"], file=sys.stderr)
    initiatives_list, ref_to_init = build_initiatives(manifest_entries, repos, sessions, cards, now)
    bullets = board_items(repos, sessions, LAST_ENDED_IDS[0])
    action_queue = build_action_queue(cards, repos, sessions, bullets, ref_to_init, now)
    return {
        "asof": now,
        "github_asof": gh_cache.get("at"),
        "server": SERVER,
        "stages": STAGES,
        "needs": cards + board_needs(),
        "action_queue": action_queue,
        "initiatives": initiatives_list,
        "stale_hours": STALE_HOURS,
        "sessions": sessions,
        "hosts": hosts,
        "spend": money,
        "prometheus": bool(PROM),  # unset: the page shows no Prometheus panels at all
        **guard,
        "repos": repos,
        "errors": errors,
    }


def loop(interval=60):
    client, gh_cache = None, {}
    while True:
        try:
            client = (
                client or omnigent()
            )  # retried each pass: a missing login must show, not kill the thread
            snap = collect(*client, gh_cache, time.time())
            with LOCK:
                STATE.clear()
                STATE.update(snap)
        except Exception as e:  # noqa: BLE001 — keep serving the last good snapshot, and say why it is stale
            print("collect", e, file=sys.stderr)
            with LOCK:
                STATE.setdefault("errors", {})["collector"] = clean(str(e), 200)
        WAKE.wait(interval)
        WAKE.clear()


def route(raw):
    """What a request path serves: "data", "page" or None (404); GET and HEAD share it."""
    path = urllib.parse.urlsplit(raw).path.rstrip("/") or "/"
    last = path.rsplit("/", 1)[-1]
    return (
        "data"
        if last == "data.json"
        else "page"
        if last == "index.html" or "." not in last
        else None
    )


class Page(BaseHTTPRequestHandler):
    def do_GET(self):
        what = route(self.path)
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
        self.send_response(404 if route(self.path) is None else 200)
        self.end_headers()

    def log_message(self, *a):
        pass


def check():
    assert (
        "search(type:ISSUE," in GQL and GQL.count("closedByPullRequestsReferences") == 2
    )  # both issue lists ask the issue fields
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
        == "2 stories need a spec · 1 ready to build"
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
    }  # an old epic the newest 100 missed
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
