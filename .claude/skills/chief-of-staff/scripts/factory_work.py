"""What `factory.py` lists under Active Initiatives: a pure split of the collected work, and each row's state.

`partition` puts every open PR and every live session but a coordinator's in exactly one row of `main` (started epics
and standalone work), `parked` (the same, on `loop:hold` or paused in the manifest) or `other_work` (the folded
groups, the owner's idle chats among them). A row's state comes from open asks, holds, running sessions, closed stories,
merged PRs, recent non-merge commits on open PRs and the open PRs and issues its own wait on, never from GitHub's
`updatedAt`, which a comment or a bot edit moves. An approved issue nobody works on is in no row: it is in `ready`, and
its epic's row counts it. It reads and writes nothing."""

from __future__ import annotations

import datetime as dt
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

Ref = tuple[str, int]  # ("owner/repo", number): issues and PRs share one sequence
DAY = 86400
COMMIT_WINDOW = DAY  # non-merge commit on an open PR keeps work "moving" for 24 h
INF = float("inf")
HOLD = "loop:hold"
# the default order
STATES = ["needs_you", "moving", "all_stories_done", "stalled", "waiting", "parked"]
CLOSE_PROMPT = "Check for remaining work, then close or add a story."
GROUPS = {
    "prs": "PRs without issue/epic",
    "dependencies": "Dependency updates",
    "chats": "Your idle chats",
    "helpers": "Idle workers & verifiers",
    "other": "Alerts, one-offs & other",
}
# The whole title, never a word in it: a lead called "PM export bug" is work, not a coordinator.
COORDINATOR_TITLE = re.compile(r"\s*(chief of staff|cos|pm|project manager)\s*", re.IGNORECASE)
# An alert or a one-off run, by the prefix its starter titles it with; one the scheduler starts may carry no other mark.
ONE_OFF_TITLE = re.compile(r"\s*(alert|job|one-off|scheduled|triage)\s*:", re.IGNORECASE)
# What a harness, a plugin or Omnigent said to a session, never what the session says of its work.
INTERNAL_TEXT = re.compile(
    r"\s*(\[System\b|<(system-reminder|task-notification|command-|local-command)|self-compact prompt\b"
    r"|the [\w-]+ plugin sent a message|this session is being continued from a previous)",
    re.IGNORECASE,
)
# A PR's own word on what it works on: a line that opens with it, never a mention.
DECLARES = re.compile(
    r"(?<![\w-])(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?|part\s+of)\b:?\s+\[?"
    r"(?:https://github\.com/([\w.-]+/[\w.-]+)/issues/|([\w.-]+/[\w.-]+)?#)(\d+)\b",
    re.IGNORECASE,
)
NOT_SAID = re.compile(r"<!--.*?(?:-->|\Z)|^\s*(```|~~~).*?(?:^\s*\1|\Z)", re.DOTALL | re.MULTILINE)
DEPENDENCY_BOT = re.compile(r"(^|[/-])(renovate|dependabot)\b", re.IGNORECASE)
DEPENDENCY_BRANCH = re.compile(r"(renovate|dependabot)/")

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
OVERRIDE_MAX_AGE = 48 * 3600


def ts(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() if s else 0


def is_coordinator(s: dict) -> bool:
    return s.get("role") == "manager" or bool(COORDINATOR_TITLE.fullmatch(s.get("title") or ""))


def is_one_off(s: dict) -> bool:
    """An alert or a scheduled or one-off run."""
    return bool(s.get("scheduled") or ONE_OFF_TITLE.match(s.get("title") or ""))


def declared_refs(body: str | None, repo: str) -> list[Ref]:
    """The issues a PR body declares: its lines that open with `Closes`, `Fixes`, `Resolves` or `Part of` and a ref. A
    plain `#N`, a quote, a comment and a code block declare nothing."""
    found: list[Ref] = []
    for line in NOT_SAID.sub("", body or "").splitlines():
        line = re.sub(r"^\s*(?:[-*+]\s+)?[*_]{0,2}", "", line)
        if DECLARES.match(line):
            found += [(m[1] or m[2] or repo, int(m[3])) for m in DECLARES.finditer(line)]
    return list(dict.fromkeys(found))


def is_dependency(author: str | None, branch: str | None, labels: Iterable[str]) -> bool:
    """A dependency-update PR, by its bot author, its branch or its label."""
    return bool(
        DEPENDENCY_BOT.search(author or "")
        or DEPENDENCY_BRANCH.match(branch or "")
        or "dependencies" in labels
    )


def kind_of(s: dict) -> str:
    """lead, direct (the owner's own brainstorm or direct session), helper (worker, verifier) or other, where an
    alert, a scheduled run and every kind this page does not know land."""
    role = s.get("role") or "other"
    if is_one_off(s):
        return "other"
    if role == "lead":
        return "lead"
    if role in ("worker", "verifier"):
        return "helper"
    if role in ("brainstorm", "direct") or s.get("direct"):
        return "direct"
    # role "other" is a session with no role label: the owner's own when nothing but the owner started it
    return "direct" if role == "other" and (s.get("mine") or s.get("keep")) else "other"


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


@dataclass(eq=False)
class Row:
    """One line of the page. `issues`, `prs` and `sessions` are the ones it shows, each in this row alone; the
    `linked_*` ones also count toward its state when another row shows them."""

    id: str
    title: str
    source: str
    epic: bool = False
    entry: dict = field(default_factory=dict)
    roots: list[Ref] = field(default_factory=list)
    issues: list[Ref] = field(default_factory=list)
    stories: set[Ref] = field(default_factory=set)
    prs: list[Ref] = field(default_factory=list)
    sessions: list[str] = field(default_factory=list)
    linked_prs: set[Ref] = field(default_factory=set)
    linked_sessions: set[str] = field(default_factory=set)


class Work:
    """The collected repos and sessions, indexed by what links to what, and the rows they are placed in."""

    def __init__(self, repos: list[dict], sessions: list[dict], aliases: dict) -> None:
        self.aliases = aliases
        self.repos = {r["full"]: r for r in repos}
        self.issues = {
            (r["full"], i["number"]): i
            for r in repos
            for i in r.get("issues") or []
            if not any(str(label).lower() == "idea" for label in (i.get("labels") or []))
        }
        self.ideas = {(r["full"], i["number"]) for r in repos for i in r.get("ideas") or []} | {
            (r["full"], i["number"])
            for r in repos
            for i in r.get("issues") or []
            if any(str(label).lower() == "idea" for label in (i.get("labels") or []))
        }
        self.prs = {(r["full"], p["number"]): p for r in repos for p in r.get("prs") or []}
        self.sessions = {s["id"]: s for s in sessions if not is_coordinator(s)}
        self.started: dict[
            str | None, list[dict]
        ] = {}  # a session -> all it started, coordinators too
        for s in sessions:
            self.started.setdefault(s.get("parent"), []).append(s)
        self.closed = {
            (r["full"], n): ts(at)
            for r in repos
            for n, at in [
                *(r.get("closed_at") or {}).items(),
                *((p["number"], p["at"]) for p in r.get("landed") or []),
            ]
        }
        self.landed: dict[Ref, set[Ref]] = {}  # an issue -> the merged PRs linked to it
        self.prs_of: dict[Ref, set[Ref]] = {}  # an issue -> its open PRs
        for r in repos:
            for p in r.get("landed") or []:
                for ref in self.declared(r["full"], p):
                    self.landed.setdefault(ref, set()).add((r["full"], p["number"]))
        for (full, n), i in self.issues.items():
            for p in i.get("landed") or []:
                merged = (p.get("repo") or full, p["number"])
                self.closed.setdefault(merged, ts(p["at"]))
                self.landed.setdefault((full, n), set()).add(merged)
            self.prs_of[(full, n)] = {
                (full, p) for p in i.get("prs") or [] if (full, p) in self.prs
            }
        for (full, n), p in self.prs.items():
            for ref in self.declared(full, p):
                self.prs_of.setdefault(ref, set()).add((full, n))
        self.works_on: dict[Ref, set[Ref]] = {}  # an open or merged PR -> the issues it declares
        for r in repos:
            for p in [*(r.get("prs") or []), *(r.get("landed") or [])]:
                self.works_on[(r["full"], p["number"])] = set()
        for issue_prs in (self.prs_of, self.landed):
            for ref, prs in issue_prs.items():
                for pr in prs:
                    self.works_on.setdefault(pr, set()).add(ref)
        # a session, a coordinator too -> what it claims: the refs it records, and the items whose record names it
        self.claims: dict[str, set[Ref]] = {
            s["id"]: {ref for x in s.get("items") or [] if (ref := self.ref(x))} for s in sessions
        }
        for ref, x in [*self.issues.items(), *self.prs.items()]:
            if x.get("lead") in self.claims:
                self.claims[x["lead"]].add(ref)
        self.items: dict[str, list[Ref]] = {}
        self.on: dict[Ref, set[str]] = {}  # an issue or PR -> the live sessions linked to it
        for sid, s in self.sessions.items():
            self.items[sid] = [ref for x in s.get("items") or [] if (ref := self.ref(x))]
            for ref in self.items[sid]:
                self.on.setdefault(ref, set()).add(sid)
        for ref, x in [*self.issues.items(), *self.prs.items()]:
            for s in x.get("sessions") or []:
                # a lead's record brings all it started, those it put on other work too
                if s["id"] in self.sessions and not self.astray(s["id"], {ref}):
                    self.on.setdefault(ref, set()).add(s["id"])
        self.waits_on = self.waits()
        self.rows: list[Row] = []
        self.issue_row: dict[Ref, Row] = {}
        self.pr_row: dict[Ref, Row] = {}
        self.session_row: dict[str, Row] = {}

    def waits(self) -> dict[Ref, list[Ref]]:
        """An open PR -> the open PRs whose head is its base; an open issue -> the open issues that block it. One that
        waits in turn for the item is left out: neither can move, so the item is stuck, not queued."""
        heads: dict[tuple[str, str | None], list[Ref]] = {}
        for ref, p in self.prs.items():
            heads.setdefault((ref[0], p.get("head")), []).append(ref)
        raw = {ref: heads.get((ref[0], p.get("base")), []) for ref, p in self.prs.items()}
        for ref, i in self.issues.items():
            raw[ref] = [b for x in i.get("blocked_by") or [] if (b := self.ref(x))]
        # An issue is done only once its PRs merge, and a PR's work is held by what blocks its issue.
        after = {ref: [*found, *self.prs_of.get(ref, ())] for ref, found in raw.items()}
        for ref in self.prs:
            after[ref] += [b for i in self.works_on[ref] for b in raw.get(i, [])]

        def reaches(start: Ref, goals: set[Ref]) -> bool:
            todo, seen = [start], set()
            while todo:
                ref = todo.pop()
                if ref in goals:
                    return True
                if ref not in seen:
                    seen.add(ref)
                    todo += after.get(ref, [])
            return False

        # a PR that does both the issue and its blocker is no cycle
        prs = self.prs_of
        return {
            ref: [
                b for b in found if not reaches(b, {ref} | prs.get(ref, set()) - prs.get(b, set()))
            ]
            for ref, found in raw.items()
        }

    def waiting_for(self, row: Row) -> list[Ref]:
        """The open PRs and issues of other rows this one is queued behind: every open PR of it is stacked, or every
        open issue it is about is blocked. What it waits for inside itself is its own work."""
        roots = [ref for ref in row.roots if ref in self.issues]
        found = [
            b
            for own in (sorted(row.linked_prs), roots)
            if all(self.waits_on.get(ref) for ref in own)
            for ref in own
            for b in self.waits_on[ref]
        ]
        inside = {*row.linked_prs, *row.issues}
        return [b for b in dict.fromkeys(found) if b not in inside]

    def name(self, ref: Ref) -> str:
        return self.repos[ref[0]].get("repo") or ref[0]

    def declared(self, full: str, pr: dict) -> set[Ref]:
        """The issues a PR closes or is part of."""
        named = {ref for x in pr.get("refs") or [] if (ref := self.ref(x))}
        return named | {(full, n) for n in pr.get("issues") or []}

    def astray(self, sid: str, refs: set[Ref]) -> bool:
        """Whether the session is on other work than these items: it, else the nearest session above it that claims any,
        claims none of them, no PR on them and, unless it is a lead, no PR that declares no issue. Then only its claims
        place it, never who started it."""
        up, seen = sid, set()
        while up in self.sessions and not self.claims[up] and up not in seen:
            seen.add(up)
            up = self.sessions[up].get("parent")
        if not (claims := self.claims[up] if up in self.sessions else set()):
            return False
        leads = (
            kind_of(self.sessions[up]) == "lead"
        )  # its PR that declares no issue is work of its own
        return not any(
            ref in refs
            or self.works_on.get(ref, set()) & refs
            or (ref in self.works_on and not self.works_on[ref] and not leads)
            for ref in claims
        )

    def ref(self, raw: str | None) -> Ref | None:
        m = re.fullmatch(r"([\w.-]+/[\w.-]+)#(\d+)", raw or "")
        return (self.aliases.get(m[1], m[1]), int(m[2])) if m else None

    def tree(self, roots: Iterable[Ref]) -> tuple[list[Ref], set[Ref]]:
        """(the open issues, every story open or closed) under these issues, sub-epics included."""
        issues: list[Ref] = []
        stories: set[Ref] = set()
        todo = list(roots)
        while todo:
            ref = todo.pop(0)
            if ref in issues or ref not in self.issues:
                continue
            issues.append(ref)
            i = self.issues[ref]
            below = [(ref[0], n) for n in i.get("children") or []]
            below += [(s["repo"], s["number"]) for s in i.get("stories") or []]
            below = [b for b in below if b not in self.ideas]
            stories.update(below)
            todo += below
        return issues, stories

    def link(self, row: Row) -> Row:
        """Fill the row's tree and all that links to it, placing nothing yet."""
        row.issues, row.stories = self.tree(row.roots)
        refs = {*row.roots, *row.issues, *row.stories}
        row.linked_prs |= {pr for ref in refs for pr in self.prs_of.get(ref, ())}
        row.linked_sessions |= {
            sid for ref in refs | row.linked_prs for sid in self.on.get(ref, ())
        }
        return row

    def place(self, row: Row) -> Row:
        """Show in the row what no earlier row shows."""
        if row not in self.rows:
            self.rows.append(row)
        row.issues = [ref for ref in row.issues if self.issue_row.setdefault(ref, row) is row]
        row.prs = [ref for ref in sorted(row.linked_prs) if self.pr_row.setdefault(ref, row) is row]
        row.sessions = [
            sid
            for sid in sorted(row.linked_sessions)
            if self.session_row.setdefault(sid, row) is row
        ]
        return row

    def descend(self) -> None:
        """Put each session left over in the row of the nearest session above it that has one, unless it is astray
        from that row, or an alert or a one-off run."""
        for sid, s in self.sessions.items():
            if is_one_off(s):
                continue
            up, seen = sid, set()
            while up in self.sessions and up not in self.session_row and up not in seen:
                seen.add(up)
                up = self.sessions[up].get("parent")
            row = self.session_row.get(up) if up != sid else None
            if not row:
                continue
            refs = {*row.roots, *row.issues, *row.stories, *row.linked_prs, *self.claims[up]}
            if not refs or not self.astray(sid, refs):
                row.linked_sessions.add(sid)
                self.place(row)

    def left(self, kind: str) -> list[str]:
        return [
            sid
            for sid, s in self.sessions.items()
            if sid not in self.session_row and kind_of(s) == kind
        ]

    def with_below(self, sids: Iterable[str]) -> list[dict]:
        """These sessions and every live one under them, whichever row shows it."""
        found: dict[str, dict] = {}
        todo = [self.sessions[sid] for sid in sids]
        while todo:
            s = todo.pop()
            if s["id"] not in found:
                found[s["id"]] = s
                todo += self.started.get(s["id"], [])
        return list(found.values())

    def on_it(self, ref: Ref) -> bool:
        """Whether a session works on the issue: a live lead, direct session, worker or verifier, or a running
        session of a kind this page does not know; an alert that names it does not."""
        found = {ref} | self.prs_of.get(ref, set())
        return any(
            kind_of(s) != "other" or (s.get("status") == "running" and not is_one_off(s))
            for f in found
            for s in (self.sessions[sid] for sid in self.on.get(f, ()))
        )


def split(work: Work, manifest: list[dict]) -> tuple[dict[str, list[Row]], list[dict]]:
    """Place all work: (the Other work groups' rows, the manifest entries nothing has started). The main and parked
    rows are the ones left in `work.rows`."""
    unstarted = []
    for entry in manifest:
        listed = {
            key: [r for x in entry.get(key) or [] if (r := work.ref(x))]
            for key in ("epics", "issues", "prs")
        }
        label = (entry.get("label") or "").lower()
        named = {
            sid
            for sid, s in work.sessions.items()
            if any(sid.startswith(p) for p in entry.get("sessions") or [])
            or (label and (s.get("initiative") or "").lower() == label)
        }
        row = Row(entry["id"], entry["title"], "manifest", True, entry)
        row.roots = [*listed["epics"], *listed["issues"]]
        row.linked_prs = {ref for ref in listed["prs"] if ref in work.prs}
        row.linked_sessions = named
        work.link(row)
        # An epic with no story yet starts nothing; one that is closed or cannot be read may have.
        story = row.stories or any(ref not in work.issues for ref in listed["epics"])
        if listed["issues"] or listed["prs"] or story or row.linked_prs or row.linked_sessions:
            work.place(row)
        else:
            unstarted.append(entry)

    epics = [ref for ref, i in work.issues.items() if i.get("epic")]
    nested = {story for ref in epics for story in work.tree([ref])[1] if story != ref}
    top = [ref for ref in epics if ref not in nested]
    for ref in [*top, *epics]:  # epics again: a sub-epic whose parent's row did not take it
        i = work.issues[ref]
        if ref in work.issue_row:
            continue
        name = work.name(ref)
        row = Row(f"epic-{name}-{ref[1]}", f"{i['title']} ({name}#{ref[1]})", "epic", True)
        row.roots = [ref]
        work.link(row)
        if (i.get("progress") or [0, 0])[1] or row.stories or row.linked_prs or row.linked_sessions:
            work.place(row)

    for ref, i in work.issues.items():
        if ref in work.issue_row or i.get("epic") or not (work.prs_of[ref] or work.on_it(ref)):
            continue
        name = work.name(ref)
        row = Row(f"issue-{name}-{ref[1]}", f"{i['title']} ({name}#{ref[1]})", "issue")
        row.roots = [ref]
        work.place(work.link(row))

    work.descend()
    # A PR that closes no issue goes where the session that works on it is.
    for row in list(work.rows):
        mine = {ref for sid in row.sessions for ref in work.items[sid] if ref in work.prs}
        row.linked_prs |= {
            ref
            for ref in mine
            if ref not in work.pr_row
            and not work.works_on[ref]
            and not work.prs[ref].get("dependency")
        }
        row.linked_sessions |= {sid for ref in row.linked_prs for sid in work.on.get(ref, ())}
        work.place(row)
    work.descend()

    def solo(sid: str, source: str) -> Row:
        row = Row(f"sess-{sid[:12]}", work.sessions[sid]["title"], source, linked_sessions={sid})
        return work.place(row)

    for sid in work.left("lead"):
        solo(sid, "lead")
    work.descend()
    while direct := work.left("direct"):
        # one below another direct session shows in that one's row
        roots = [s for s in direct if not below(work, s, set(direct))] or direct[:1]
        for sid in roots:
            solo(sid, "direct")
        work.descend()

    shown = list(work.rows)
    groups: dict[str, list[Row]] = {key: [] for key in GROUPS}
    for ref, p in work.prs.items():
        if ref in work.pr_row:
            continue
        name = work.name(ref)
        row = Row(f"pr-{name}-{ref[1]}", f"{name}#{ref[1]} {p.get('title', '')}", "pr")
        row.linked_prs = {ref}
        work.place(row)
        row.linked_sessions |= work.on.get(ref, set())  # they count, and keep rows of their own
        groups["dependencies" if p.get("dependency") else "prs"].append(row)
    for sid, s in work.sessions.items():
        if sid not in work.session_row:
            idle = kind_of(s) == "helper" and s.get("status") != "running"
            groups["helpers" if idle else "other"].append(solo(sid, s.get("role") or "other"))
    work.rows = shown
    return groups, unstarted


def below(work: Work, sid: str, others: set[str]) -> bool:
    up, seen = work.sessions[sid].get("parent"), {sid}
    while up in work.sessions and up not in seen:
        if up in others:
            return True
        seen.add(up)
        up = work.sessions[up].get("parent")
    return False


def last_used(work: Work, row: Row) -> float | None:
    """When a row of the owner's own chat, or any session under it, was last used; None when one's time is unknown."""
    times = [s.get("updated") or s.get("created") for s in work.with_below(row.sessions)]
    return max(map(float, times)) if all(times) else None


def is_idle_chat(work: Work, row: Row, asking: set[str | None], now: float, window: float) -> bool:
    """A standalone brainstorm or direct session of the owner's, unused for the window, with nothing running or
    waiting for the owner on it or under it."""
    if row.source != "direct":
        return False
    if any(
        s.get("status") == "running" or s.get("cards") or s["id"] in asking
        for s in work.with_below(row.sessions)
    ):
        return False
    used = last_used(work, row)
    return used is not None and now - used >= window


def story_count(work: Work, row: Row) -> tuple[int, int, int]:
    """(stories done, stories in all, refs that could not be read) of an epic or a manifest entry."""
    if not row.epic:
        return 0, 0, 0
    done = total = unknown = 0
    inside = work.tree(r for r in row.roots if (work.issues.get(r) or {}).get("epic"))[1]
    listed = [r for x in row.entry.get("prs") or [] if (r := work.ref(x))]
    for ref in dict.fromkeys([*row.roots, *listed]):
        i = work.issues.get(ref)
        if ref in inside:
            continue
        if i and i.get("epic"):
            c, t = i.get("progress") or [0, 0]
            done, total = done + c, total + t
            continue
        total += 1
        if i or ref in work.prs:
            continue
        r = work.repos.get(ref[0])
        if r and (ref in work.closed or ref[1] in (r.get("closed_numbers") or [])):
            done += 1
        else:  # untracked repo or unknown number: not proof the work is finished
            unknown += 1
    return done, total, unknown


def shape(
    work: Work,
    row: Row,
    asks: list[dict],
    ready: set[Ref],
    now: float,
    days: dict,
    clean: Callable,
) -> dict:
    """The row as the page reads it, with its state, last progress and sort values. Its issues in `ready` count toward
    all of these, and are listed in the Ready to build tab instead."""
    refs = {*row.roots, *row.issues, *row.stories}
    refs |= {ref for sid in row.sessions for ref in work.items[sid]}
    refs |= {r for x in row.entry.get("prs") or [] if (r := work.ref(x))}
    landed = {pr for ref in refs for pr in work.landed.get(ref, ())}
    closed_times = [work.closed.get(ref) or 0 for ref in refs | landed]
    closed_times += [
        ts(s.get("closed_at"))
        for ref in row.issues
        for s in work.issues[ref].get("stories") or []
        if s.get("closed_at")
    ]
    commit_times = [
        ts(p.get("last_commit_at"))
        for ref in row.linked_prs
        if (p := work.prs.get(ref)) and p.get("last_commit_at")
    ]
    live = [work.sessions[sid] for sid in row.linked_sessions]
    running = sum(1 for s in live if s.get("status") == "running")
    closed_last = max(closed_times, default=0) or None
    commit_last = max(commit_times, default=0) or None
    last = now if running else max([*closed_times, *commit_times], default=0) or None
    issues = [(ref, work.issues[ref]) for ref in row.issues]
    prs = [(ref, work.prs[ref]) for ref in row.prs]
    mine = sorted(
        (work.sessions[sid] for sid in row.sessions), key=lambda s: -(s.get("updated") or 0)
    )

    done, total, unknown = story_count(work, row)
    window = days["epic" if row.epic else "standalone"] * DAY
    roots = [work.issues[ref] for ref in row.roots if ref in work.issues] + (
        [work.prs[ref] for ref in row.prs] if row.source == "pr" else []
    )
    held = roots and all(HOLD in (x.get("labels") or []) or x.get("hold") for x in roots)
    paused = row.entry.get("paused") or (HOLD if held else None)
    blockers = work.waiting_for(row)
    if asks:
        state = "needs_you"
    elif paused:
        state = "parked"
    elif total and done >= total and not row.linked_prs:
        state = "all_stories_done"
    elif (
        running
        or (closed_last and now - closed_last < window)
        or (commit_last and now - commit_last < COMMIT_WINDOW)
    ):
        state = "moving"
    else:
        state = "waiting" if blockers else "stalled"

    leaves = []
    for _, i in issues:
        if not i.get("epic"):
            leaves.append(GH_TO_INIT_STAGE.get(i.get("stage"), "Brainstorm"))
        elif not i.get("children"):  # its open stories are not listed one by one
            c, t = i.get("progress") or [0, 0]
            leaves += [GH_TO_INIT_STAGE.get(i.get("stage"), "Brainstorm")] * max(0, t - c)
    closing = {pr for ref in row.issues for pr in work.prs_of.get(ref, ())}
    leaves += [
        GH_TO_INIT_STAGE.get(p.get("stage"), "Build") for ref, p in prs if ref not in closing
    ]
    leaves += ["Brainstorm"] * unknown
    touched = [float(s.get("updated") or 0) for s in mine]
    touched += [ts(x.get("updated")) for _, x in [*issues, *prs]]
    label = next((s["progress_label"] for s in mine if s.get("progress_label") is not None), None)
    pct, stage, detail, pct_source, override_stale = compute_progress(
        leaves,
        done,
        bool(asks),
        label,
        row.entry.get("progress_override"),
        max(touched, default=0.0),
        now,
    )

    opened = [ts(x.get("created")) for _, x in [*issues, *prs] if x.get("created")]
    if row.roots and not row.entry:  # an epic is as old as itself, not as a story moved into it
        opened = [ts(x["created"]) for x in roots if x.get("created")]
    if not opened:
        opened = [float(s["created"]) for s in mine if s.get("created")]
    costs = [
        c
        for full, n in refs | landed | row.linked_prs
        if (c := ((work.repos.get(full) or {}).get("pr_costs") or {}).get(n)) is not None
    ]
    names = {work.name(ref) for ref, _ in [*issues, *prs]}
    names |= {s["repo"] for s in mine if s.get("repo")}
    said = next((s["line"] for s in mine if s.get("line")), "")
    summary = (
        row.entry.get("summary")
        or next((i["next"] for _, i in issues if i.get("next")), "")
        or ("" if INTERNAL_TEXT.match(said) else said)
    )
    link = next((x["url"] for _, x in [*issues, *prs] if x.get("url")), "") or next(
        (s["link"] for s in mine if s.get("link")), ""
    )
    return {
        "id": clean(row.id, 80),
        "title": clean(row.title, 120),
        "source": row.source,
        "owner": clean(row.entry.get("owner") or "", 40) or None,
        "state": state,
        "waiting_for": [
            {
                "repo": clean(work.name(ref) if ref[0] in work.repos else ref[0].split("/")[1], 80),
                "number": ref[1],
                "url": f"https://github.com/{ref[0]}/issues/{ref[1]}",
            }
            for ref in (blockers if state == "waiting" else [])
        ],
        "prompt": CLOSE_PROMPT if state == "all_stories_done" else "",
        "finished": bool(done and done == total and not (issues or row.linked_prs or live)),
        "stage": stage,
        "pct": pct,
        "pct_source": pct_source,
        "override_stale": override_stale,
        "progress_detail": clean(detail, 140),
        "summary": clean(summary, 180),
        "paused": clean(paused or "", 120) or None,
        "link": link,
        "running": running,
        "asks": len(asks),
        "urgent": any(a["urgency"] == "urgent" for a in asks),
        "asked_at": min((a["created_at"] for a in asks if a["created_at"]), default=None),
        "stories": [done, total],
        "ready": sum(1 for ref in row.issues if ref in ready),
        "progress_ratio": done / total if total else None,
        "last_progress_at": last,
        "created_at": min(opened, default=None),
        "repos": sorted(names),
        "repo": min(names, default=None),
        "cost": round(sum(costs), 4) if costs else None,
        "ci": prs[0][1].get("ci") if row.source == "pr" else None,
        "status": mine[0].get("status") if mine else None,
        "prs": [
            {
                "repo": work.name(ref),
                "number": ref[1],
                "title": p.get("title", ""),
                "url": p.get("url", ""),
                "stage": p.get("stage", "Building"),
                "ci": p.get("ci"),
                "draft": p.get("draft", False),
                "hold": p.get("hold", False),
                "cost": p.get("cost"),
            }
            for ref, p in prs
        ],
        "issues": [
            {
                "repo": work.name(ref),
                "number": ref[1],
                "title": i.get("title", ""),
                "url": i.get("url", ""),
                "stage": i.get("stage", "Idea"),
                "epic": i.get("epic", False),
                "progress": i.get("progress", [0, 0]),
                "needs_owner": i.get("needs_owner", False),
            }
            for ref, i in issues
            if ref not in ready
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
            for s in mine
        ],
    }


def default_order(row: dict) -> tuple:
    """needs_you (urgent, then longest waiting, unknown times last), moving (running, then latest progress), then the rest by state, the
    oldest progress first."""
    last, opened = row["last_progress_at"] or INF, row["created_at"] or INF
    rank = STATES.index(row["state"])
    if row["state"] == "needs_you":
        return rank, not row["urgent"], row["asked_at"] or INF, row["id"]
    if row["state"] == "moving":
        return rank, -last, row["id"]  # a running session's last progress is now
    return rank, last, opened, row["id"]


def ordered(rows: list[dict], key: Callable[[dict], tuple] = default_order) -> list[dict]:
    """In this order, each with its place in it (`order`), which the page sorts `state` by."""
    return [{**r, "order": n} for n, r in enumerate(sorted(rows, key=key))]


def is_ready(work: Work, ref: Ref) -> bool:
    """An approved issue nobody works on: no open PR, no session on it, not on hold. An epic is one only while it has
    no row, since a started one is work in progress itself."""
    i = work.issues[ref]
    return (
        i.get("stage") == "Spec approved"
        and HOLD not in (i.get("labels") or [])
        and not work.prs_of[ref]
        and not work.on_it(ref)
        and not (i.get("epic") and ref in work.issue_row)
    )


def listed(work: Work, ref: Ref) -> dict:
    i = work.issues[ref]
    keys = ("number", "title", "url", "stage", "status", "epic", "updated")
    return {
        "repo": work.name(ref),
        **{k: i.get(k) for k in keys},
        "bug": "kind:bug" in (i.get("labels") or []),
        "approved_at": ts(i.get("approved_at")) or None,
    }


def ready_groups(work: Work, ready: set[Ref], shown: list[dict]) -> list[dict]:
    """The Ready to build tab: one group per epic or manifest entry, in the order of its rows, then the standalone
    issues. In a group bugs come first, then the longest wait since approval."""
    by_row: dict[int, list[Ref]] = {}
    for ref in ready:
        by_row.setdefault(id(work.issue_row.get(ref)), []).append(ref)
    groups = [
        {"id": s["id"], "title": s["title"], "link": s["link"], "parked": s["state"] == "parked"}
        | {"items": by_row[id(row)]}
        for row, s in zip(work.rows, shown, strict=True)
        if id(row) in by_row
    ]
    if alone := by_row.get(id(None)):
        groups.append(
            {"id": None, "title": "Standalone", "link": "", "parked": False, "items": alone}
        )
    for g in groups:
        items = [listed(work, ref) for ref in g["items"]]
        items.sort(key=lambda i: (not i["bug"], i["approved_at"] or INF, i["repo"], i["number"]))
        g["items"] = [{**i, "order": n} for n, i in enumerate(items)]
    return groups


def unstarted_epics(work: Work, ready: set[Ref]) -> list[dict]:
    """The epics nobody has started that no approved spec covers and nobody holds. A held one is in the Owner backlog."""
    return [
        listed(work, ref)
        for ref, i in work.issues.items()
        if i.get("epic")
        and ref not in work.issue_row
        and ref not in ready
        and HOLD not in (i.get("labels") or [])
    ]


def partition(
    manifest: list[dict],
    repos: list[dict],
    sessions: list[dict],
    asks: list[dict],
    now: float,
    *,
    clean: Callable,
    aliases: dict,
    epic_days: int,
    standalone_days: int,
) -> tuple[dict, dict[str, str]]:
    """({main, parked, other_work, caps, ready, unstarted_epics, unstarted}, ask id -> the id of the row it is on).
    `asks` are the open ones as the page counts them: `id`, `ref`, `links` (the issues and PRs its question links),
    `session`, `urgency` and `created_at`."""
    work = Work(repos, sessions, aliases)
    groups, unstarted = split(work, manifest)
    everything = [*work.rows, *(row for rows in groups.values() for row in rows)]
    by_ref: dict[Ref, Row] = {}
    for row in everything:
        for ref in [*row.issues, *row.prs, *row.roots, *sorted(row.stories)]:
            by_ref.setdefault(ref, row)

    def one(found: Iterable[Row | None]) -> Row | None:
        """The row, when all of these are the same one."""
        rows = {id(r): r for r in found}
        return next(iter(rows.values())) if len(rows) == 1 else None

    def row_at(ref: Ref | None) -> Row | None:
        """The item's row; a merged PR, which no row lists, is in the one row of the issues it declares."""
        if ref in by_ref:
            return by_ref[ref]
        return one(by_ref.get(i) for i in work.works_on.get(ref, ())) if ref else None

    def row_of(ask: dict) -> Row | None:
        """The row of the item the ask names. An ask that names none is on the epic, issue or manifest entry its
        session works on, else on the one row everything its question links is in. With no such row it is on its
        session's own; a coordinator has none, and stands for the one row all it claims is in unless the question
        links something."""
        sid = ask.get("session")
        own = work.session_row.get(sid)
        if ref := work.ref(ask.get("ref")):
            return row_at(ref) or own
        if own and (own.roots or own.entry):
            return own
        links = ask.get("links") or []
        if row := one(row_at(work.ref(x)) for x in links):
            return row
        if own or links:
            return own
        return one(r for ref in work.claims.get(sid or "", ()) if (r := by_ref.get(ref)))

    waiting: dict[int, list[dict]] = {}
    asked_on: dict[str, str] = {}
    for ask in asks:
        if row := row_of(ask):
            waiting.setdefault(id(row), []).append(ask)
            asked_on[ask.get("id")] = clean(row.id, 80)
    ready = {ref for ref in work.issues if is_ready(work, ref)}
    days = {"epic": epic_days, "standalone": standalone_days}

    asking = {ask.get("session") for ask in asks}
    for row in list(work.rows):
        if is_idle_chat(work, row, asking, now, standalone_days * DAY):
            work.rows.remove(row)
            groups["chats"].append(row)

    def shaped(rows: list[Row]) -> list[dict]:
        return [shape(work, row, waiting.get(id(row), []), ready, now, days, clean) for row in rows]

    shown = shaped(work.rows)
    other = []
    for key, title in GROUPS.items():
        rows = shaped(groups[key])
        if key == "chats":  # oldest first, by use: a chat closes no story
            rows = [
                {**r, "last_used_at": last_used(work, row)}
                for r, row in zip(rows, groups[key], strict=True)
            ]
            rows = ordered(rows, lambda r: (r["last_used_at"], r["id"]))
        else:
            rows = ordered(rows)
        failing = sum(1 for r in rows if r["ci"] == "fail")
        other.append({"key": key, "title": title, "failing_ci": failing, "rows": rows})
    return {
        "main": ordered([r for r in shown if r["state"] != "parked"]),
        "parked": ordered([r for r in shown if r["state"] == "parked"]),
        "other_work": other,
        "caps": [
            {"repo": r.get("repo") or r["full"], "issues": issues, "prs": prs}
            for r in repos
            if (issues := bool(r.get("issues_capped"))) | (prs := bool(r.get("prs_capped")))
        ],
        "ready": ready_groups(work, ready, shown),
        "unstarted_epics": unstarted_epics(work, ready),
        "unstarted": [
            {k: clean(e.get(k) or "", 160) for k in ("id", "title", "summary", "paused")}
            for e in unstarted
        ],
    }, asked_on
