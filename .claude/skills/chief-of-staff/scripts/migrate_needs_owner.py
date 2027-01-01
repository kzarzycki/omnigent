#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Move what `needs-owner` marks today to asks and `loop:hold` (#5282): once per setup, safe to run again.

    migrate_needs_owner.py [--home <dir>] [--file <cos.yml>] [--server <url>] [--repo <owner/name> ...]
                           [--dry-run] [--json]             # the default: writes nothing
    migrate_needs_owner.py [--home <dir>] ... --apply <plan.json>   # only what that dry run listed

Every open issue and PR carrying `needs-owner` in the setup's repos (cos.yml's `dashboard.repos`, `queue_duty`,
`hygiene.repos` and the managers' scopes, unless `--repo` names them) gets one action:

* `ask`: live work waits on it (an open PR, or an issue with a live session or an open PR that names it as its work):
  an ask is opened. Where asks are Omnigent cards, the card goes to the owning session, else the repo's manager or
  `cos_session`; the label then comes off, and a PR first gets `loop:hold`, since a card holds no merge in CI. In the
  GitHub store the label is the ask's own and stays.
* `asked`: an open ask names it already, or names no item (`blocked_ref: session`) and is its session's: as `ask`, with
  none opened. A manager's or `cos_session`'s own card counts for the items it names only.
* `park`: an issue nothing waits on: `loop:hold` is added, then `needs-owner` comes off, so no moment leaves it
  dispatchable. It shows in the Owner backlog.
* `left`: the item stays as it is, with the reason: a session that can't be read, or nobody to put the ask to.

`--dry-run --json > plan.json` is the report to approve. `--apply plan.json` works the state out again and touches only
the items whose action is still the one approved; the others are listed as changed. Exit 0 done, 1 a repo or item
failed or changed, 2 wrong usage or setup.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from collections.abc import Set as AbstractSet
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values
import factory_asks
import intake_dispatcher as intake

LABEL, HOLD = "needs-owner", "loop:hold"
OWNER_STEP = "Owner step:"
# who may word the card's question: anyone can comment on a public repo
TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}
QUESTION_LIMIT = 500
SECTIONS = (
    ("ask", "Open an ask (live work waits on the owner)"),
    ("asked", "Already an open ask"),
    ("park", "Move to loop:hold (parked, nothing waits on it)"),
    ("left", "Left as it is, to settle by hand"),
)
Item = dict[str, Any]
Status = Callable[[str], str]


def gh(*args: str) -> Any:
    said = subprocess.run(
        ["gh", "api", *args], capture_output=True, text=True, timeout=60, check=False
    )
    if said.returncode:
        raise RuntimeError(said.stderr.strip()[-200:] or f"gh api exited {said.returncode}")
    return json.loads(said.stdout) if said.stdout.strip() else None


# ---- the plan: reads only ---------------------------------------------------------------------


def worked_issues(pr: Item, repo: str) -> set[int]:
    """The issues an open PR works on: its closing references and its `Closes`, `Implements` and `Part of` lines. A
    plain mention is not work."""
    named = {
        int(found[2])
        for found in intake.ISSUE_REF_RE.finditer(pr["body"])
        if found[2] and (found[1] or repo).lower() == repo.lower()
    }
    return named | set(pr["closing_issues"])


def question(repo: str, item: Item) -> tuple[str, str]:
    """(kind, question) of the ask: the newest `Owner step:` comment by someone with a role in the repo, else what to
    do next."""
    page, step = 1, ""
    while True:
        notes = gh(f"repos/{repo}/issues/{item['number']}/comments?per_page=100&page={page}")
        for note in notes:
            first = (note.get("body") or "").strip().split("\n", 1)[0]
            if note.get("author_association") in TRUSTED and first.startswith(OWNER_STEP):
                step = first.removeprefix(OWNER_STEP).strip()
        if len(notes) < 100:
            break
        page += 1
    about = f"[{repo}#{item['number']}]({item['url']})"
    if step:
        return "owner_step", f"{about}: {step}"[:QUESTION_LIMIT]
    return (
        "decision",
        f"{about} ({item['title']}) is marked as waiting for you. What should happen next?"[
            :QUESTION_LIMIT
        ],
    )


def plan_repo(
    repo: str,
    snapshot: Item,
    *,
    cards: bool,
    asked: set[str],
    status: Status,
    route: str | None,
    asking: AbstractSet[str],
) -> list[Item]:
    """One action per open item of `repo` carrying the label. `status` gives a session's state (`unknown` when it can't
    be read), `route` the session that takes an ask whose own session is gone, `asking` the sessions with an open ask
    that names no item."""
    prs, issues = snapshot["pull_requests"], snapshot["issues"]
    claims = {i["number"]: sid for i in issues if (sid := intake.extract_issue_session(i))}
    owners = {p["number"]: intake.extract_pr_session(p, claims, repo) for p in prs}
    working: dict[int, list[int]] = {}
    for pr in prs:
        for number in worked_issues(pr, repo):
            working.setdefault(number, []).append(pr["number"])

    def judged(item: Item, is_pr: bool) -> Item:
        number = item["number"]
        out = {
            "repo": repo,
            "number": number,
            "type": "pr" if is_pr else "issue",
            "title": item["title"],
            "url": item["url"],
            "session": None,
        }
        if f"{repo}#{number}".lower() in asked:
            return out | {"action": "asked", "why": "an open ask names it"}
        claim = owners[number] if is_pr else claims.get(number)
        builds = working.get(number, []) if not is_pr else []
        if asking & {claim, *(owners[n] for n in builds)}:
            return out | {"action": "asked", "why": "its session has an open ask"}
        state = status(claim) if claim else "none"
        if is_pr:
            why = "an open PR"
        elif builds:
            why = f"open PR {', '.join(f'#{n}' for n in builds)} works on it"
        elif state in ("running", "idle"):
            why = f"its session is {state}"
        elif state == "unknown":
            if cards:
                return out | {"action": "left", "why": f"its session {claim} can't be read"}
            why = "a session claims it"
        else:
            return out | {"action": "park", "why": "no live session and no open PR"}
        out |= {"action": "ask", "why": why}
        if cards:
            # whom the card goes to: a stopped session still wakes on an answer, an archived one never does
            for sid in [claim, *(owners[n] for n in builds)]:
                state = status(sid) if sid else "none"
                if state == "unknown":
                    return out | {"action": "left", "why": f"its session {sid} can't be read"}
                if state in ("running", "idle", "stopped"):
                    out["session"] = sid
                    break
            else:
                out["session"] = route
            if not out["session"]:
                return out | {"action": "left", "why": f"{why}, but no session or manager to ask"}
        out["kind"], out["question"] = question(repo, item)
        if is_pr and cards:
            out["question"] += (
                f" The PR is held (`{HOLD}`) until its lead has acted on your answer."
            )
        return out

    marked = [(pr, True) for pr in prs] + [(issue, False) for issue in issues]
    found = [judged(item, is_pr) for item, is_pr in marked if LABEL in item["labels"]]
    for item in found:
        item["steps"] = steps(item, cards)
    return sorted(found, key=lambda item: item["number"])


def steps(item: Item, cards: bool) -> list[str]:
    """What applying the item does, in order."""
    drop = f"remove {LABEL}"
    if item["action"] == "park":
        return [f"add {HOLD}", drop]
    if item["action"] not in ("ask", "asked"):
        return []
    ask = ["open ask"] if item["action"] == "ask" else []
    if not cards:
        return ask
    return [f"add {HOLD}"] * (item["type"] == "pr") + ask + [drop]


# ---- applying ---------------------------------------------------------------------------------


def apply_item(item: Item, cards: bool, home: Path) -> None:
    """The item's steps in order. Each raises on failure, so `needs-owner` comes off only once what replaces it is on."""
    repo, number = item["repo"], item["number"]
    path = f"repos/{repo}/issues/{number}/labels"
    for step in item["steps"]:
        if step == f"add {HOLD}":
            now = gh("-X", "POST", path, "-f", f"labels[]={HOLD}")
            if HOLD not in {label["name"] for label in now}:
                raise RuntimeError(f"GitHub did not add {HOLD}")
        elif step == "open ask":
            args = ["open", "--kind", item["kind"], "--ref", f"{repo}#{number}"]
            args += ["--question", item["question"]] + ([] if cards else ["--repo", repo])
            script = (
                factory_asks.adapter_path()
                if cards
                else factory_asks.script("gatekeeper", "ask.py")
            )
            # the adapter posts the card on the session this names
            env = {"OMNIGENT_SESSION_ID": item["session"]} if cards else None
            factory_asks.run(script, args, home, env)
        else:
            gh("-X", "DELETE", f"{path}/{LABEL}")


def approved(item: Item) -> tuple:
    """What the owner approved about an item: a different value now is another change."""
    return tuple(item.get(key) for key in ("repo", "number", "type", "action", "session"))


# ---- the report -------------------------------------------------------------------------------


def make_report(
    repos: list[str],
    *,
    cards: bool,
    asks: Callable[[str], set[str]],
    status: Status,
    route: Callable[[str], str | None],
    fetch: Callable[[str], Item],
    asking: Callable[[], AbstractSet[str]],
) -> Item:
    items, errors, states = [], [], {}

    def state(sid: str) -> str:
        if sid not in states:
            states[sid] = status(sid)
        return states[sid]

    for repo in repos:
        try:
            snapshot = fetch(repo)
            if cut := snapshot["truncated"]:
                raise RuntimeError(f"more {' and '.join(cut)} than one read returns")
            items += plan_repo(
                repo,
                snapshot,
                cards=cards,
                asked=asks(repo),
                status=state,
                route=route(repo),
                asking=asking(),
            )
        except Exception as exc:  # noqa: BLE001 - one unreadable repo is reported, never half planned
            errors.append({"repo": repo, "error": str(exc)})
    store = "omnigent cards" if cards else "github"
    return {"store": store, "repos": repos, "items": items, "errors": errors}


def render(report: Item, live: bool) -> str:
    items = report["items"]
    lines = [
        (
            f"{'Migration' if live else 'Dry run, nothing written'}: {len(items)} open item(s) carry {LABEL} in"
            f" {len(report['repos'])} repo(s); asks live in the {report['store']} store"
        )
    ]

    def line(item: Item) -> str:
        to = f" -> session {item['session']}" if item["session"] else ""
        result = f" [{item['result']}]" if "result" in item else ""
        return f"- {item['repo']}#{item['number']} ({item['type']}) {item['title']}{to}: {item['why']}{result}"

    for action, title in SECTIONS:
        held = [item for item in items if item["action"] == action]
        lines += ["", f"{title}: {len(held)}", *map(line, held)]
    for step, title in (
        (f"remove {LABEL}", f"{LABEL} removed from"),
        (f"add {HOLD}", f"{HOLD} added to"),
    ):
        # a live run counts only what it finished; a failed item says so on its own line
        did = [i for i in items if step in i["steps"] and (not live or i["result"] == "done")]
        refs = [f"{i['repo']}#{i['number']}" for i in did]
        lines += ["", f"{title}: {len(refs)}", *([f"  {', '.join(refs)}"] if refs else [])]
    if report["errors"]:
        lines += ["", "Not read:", *(f"- {e['repo']}: {e['error']}" for e in report["errors"])]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(
        description="Move `needs-owner` items to asks and `loop:hold` (dry run unless --apply)."
    )
    ap.add_argument("--file", help="path to cos.yml")
    ap.add_argument("--home", help="coordinator home folder holding cos.yml")
    ap.add_argument("--repo", action="append", dest="repos", help="owner/name (repeatable)")
    ap.add_argument("--server", help="Omnigent server URL (default: cos.yml's `server`)")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="the default: write nothing")
    mode.add_argument("--apply", type=Path, metavar="PLAN", help="the approved dry run's --json")
    ap.add_argument("--json", action="store_true", help="print the report as JSON")
    args = ap.parse_args(argv)

    plan = None
    try:
        values = cos_values.load(args.file, home=args.home)
        cards = factory_asks.store(values.home) == factory_asks.CARDS
        if args.apply:
            plan = json.loads(args.apply.read_text())
            wanted = {approved(item) for item in plan["items"]}
    except (cos_values.ValuesError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    repos = plan["repos"] if plan else intake._configured_repos(values, args.repos)
    if not args.repos and not plan:
        repos = list(dict.fromkeys([*repos, *values.get("dashboard.repos")]))
    server = args.server or values.get("server") or os.environ.get("RUNNER_SERVER_URL")
    if not repos or (cards and not server):
        missing = "a repo (--repo or cos.yml)" if not repos else "the server (--server or cos.yml)"
        print(f"error: name {missing}", file=sys.stderr)
        return 2

    runtime = intake.OmnigentRuntimeAdapter(server) if cards else None
    carded: list[Item] | None = None

    def open_cards() -> list[Item]:
        nonlocal carded
        if carded is None:
            carded = factory_asks.open_cards(values.home)
        return carded

    def asking() -> set[str]:
        """The sessions whose open card names no item. A coordinator's says nothing of one item it holds."""
        holds = {m.get("session") for m in values.get("managers") or []}
        holds.add(values.get("cos_session"))
        named = intake.ISSUE_REF_RE.fullmatch
        found = {a.get("session") for a in open_cards() if not named(a["blocked_ref"])}
        return found - holds - {None}

    def asks(repo: str) -> set[str]:
        if not cards:
            return {
                a["blocked_ref"].lower() for a in factory_asks.ask_py("list", repo, values.home)
            }
        return {a["blocked_ref"].lower() for a in open_cards()}

    def route(repo: str) -> str | None:
        """The repo's manager or `cos_session`, unless that session is gone too."""
        sid = intake.resolve_repo_route(
            repo, values.get("managers"), {}, values.get("cos_session")
        ).session_id
        live = sid and runtime and runtime.status(sid).state in ("running", "idle", "stopped")
        return sid if live else None

    report = make_report(
        repos,
        cards=cards,
        asks=asks,
        status=lambda sid: runtime.status(sid).state if runtime else "unknown",
        route=route,
        fetch=intake.fetch_repo_gh,
        asking=asking,
    )
    failed = bool(report["errors"])
    if plan:
        if plan["store"] != report["store"]:
            print(f"error: the plan is for the {plan['store']} store", file=sys.stderr)
            return 2
        for item in report["items"]:
            if not item["steps"]:
                item["result"] = "left"
            elif approved(item) not in wanted:
                item |= {"result": "changed since the plan: not touched", "steps": []}
                failed = True
            else:
                try:
                    apply_item(item, cards, values.home)
                    item["result"] = "done"
                except Exception as exc:  # noqa: BLE001 - the next item doesn't depend on this one
                    item["result"] = f"failed: {exc}"
                    failed = True
    print(json.dumps(report, indent=2) if args.json else render(report, bool(plan)))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
