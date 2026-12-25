#!/usr/bin/env python3
"""Keep a chief of staff's portfolio state: what each followed lead is doing, for the page, the console and cos-ops.

    portfolio.py --registry <file> [--adopt] [--server <url>] [--every <seconds>] [--once]

Optional, and read-only towards every session: it wakes, nudges, revives, starts and archives none. A lead reaches its
starter by Omnigent's own session subscription and its PRs by ``sys_pr_watch``; an engineering loop needs neither this
script nor anything it writes (#4290).

Every ``--every`` seconds (default 60) it reads each lead of ``--registry`` (its ``<session>=<report>``, tab,
``follow`` lines, which cos-ops' ``cos_registry_update`` or an editor keeps) through ``omnigent_agent.py``'s client.
With ``--adopt`` (the root node's) it also reads each of the caller's live top-level sessions labelled
``omni.role=lead`` that no ``*.registry`` file beside it names, so a lead started with no line is shown all the same.
Beside the registry it writes:

* ``<stem>.state.json`` (schema ``cos-state/1``), replaced whole: ``written_at``; ``leads``, by session id, each with
  ``title``, ``host``, ``report``, ``state`` (``running``, ``idle``, ``blocked``, ``failed``, ``archived``),
  ``ending``, ``wait``, ``last_line``, ``progress_at``, ``turn`` and ``label`` (``line``, ``at``); ``cards``, each open question
  card's first sight by ``<session>:<card>``; and ``attention``, one entry per lead that waits on its owner (``route`` ``owner``) or has sat quiet (``act``).
* ``<stem>.events.jsonl``, one line appended when a lead ends a turn, blocks on a prompt, fails or is archived, or
  sits ``quiet``: idle 2 hours on the same ``STILL WORKING`` with no child running, no card open and no named time still
  ahead, so whatever it waits on may never wake it. The first sight of a lead is no event.

A lead it cannot read keeps its last entry, and why goes to stderr. An archived one is told once and stays
``archived`` while its registry line does, which is its keeper's to drop. ``--once`` polls once and exits, 1 when Omnigent could not be read.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path
from types import ModuleType

sys.dont_write_bytecode = True  # no __pycache__ beside the skill's scripts


def _load(name: str, path: Path) -> ModuleType:
    """The module at ``path``, loaded once under a name of this module's, since another skill's copy may be loaded."""
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, path)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module
        spec.loader.exec_module(module)
    return sys.modules[name]


_installed = _load(f"{__name__}_installed", Path(__file__).resolve().with_name("_installed.py"))
OA = _load(
    f"{__name__}_omnigent_agent", _installed.installed("omnigent-agents") / "omnigent_agent.py"
)

SCHEMA = "cos-state/1"
EVERY = 60.0
QUIET_SECONDS = (
    7200.0  # a lead idle this long on one ``STILL WORKING`` is flagged: its wait may never wake it
)
# What a session waits on, as its last message's prose names it.
WAIT = re.compile(
    r"STILL WORKING\b\W*(?:.*?\b(?:on|for)\s+)?(?:[\w'-]+\s+)?((?i:verifier|worker|lead|merge)|CI|[0-9a-f]{32}|b(?=[a-z]{0,7}[0-9])[a-z0-9]{8})s?\b",
    re.DOTALL,
)
REF = r"(?:[\w.-]+/[\w.-]+)?#\d+"
CARD_REF = re.compile(r"(?<![0-9A-Za-z_])(" + OA.CARD_ID + r"[0-9a-f]{32})(?![0-9A-Za-z_])")
NAMED = re.compile(
    r"STILL WORKING\b.*?\b(?i:wait(?:s|ing)?\s+(?:on|for)\s+(?:(?:the|an?|your|my|our|their|its)\s+)?`?)"
    rf"(?:(?=\[?{REF})|(?!(?i:it|this|that|these|those|them|me|you|the|an?|your|my|our|their|its)\b))"
    rf"(?:\[(?={REF}\]))?({REF}|[\w'-]+)",
    re.DOTALL,
)
TIMED = re.compile(r"\b(\d{4}-\d\d-\d\d)[T ](\d\d:\d\d)(:\d\d)?\s*(?:Z|UTC)\b")
WAIT_WORD = re.compile(r"\bwait(?:s|ing|ed)?\b", re.IGNORECASE)
MODEL_SECONDS = 20.0
MODEL_CHARS = 4000  # a message is cut to this for the small model
# The small model's answer, through CLAUDE_CODE_MAX_OUTPUT_TOKENS: claude -p has no flag for it. It is one short line,
# so this only bounds a runaway.
MODEL_TOKENS = 1000


def waits(wait: str) -> str:
    """A named wait as words: ``waits until <time>`` or ``waits on <wait>``."""
    return f"waits {wait}" if wait.startswith("until ") else f"waits on {wait}"


def named_of(text: str) -> list[str]:
    """The full session ids (32 hex, in a link or bare) a message's ``STILL WORKING`` text names:
    the paragraph it opens, so "waiting on cloud session <id>" names it as "on <id>" does."""
    start = OA.still_start(text)
    if start < 0:
        return []
    para = re.split(r"\n\s*\n", text[start:], maxsplit=1)[0]
    return list(dict.fromkeys(re.findall(r"(?<![0-9A-Za-z_])[0-9a-f]{32}(?![0-9A-Za-z_])", para)))


def wait_of(text: str, at: float | None = None) -> str:
    """What a session's message says it waits on: ``parked``, the wait its ``STILL WORKING`` names
    (``until <UTC time>`` for a timed one, ``TIMED`` says which, ``at`` being when the message was
    written), else ``unknown``."""
    if OA.ending_of(text) == "PARKED":
        return "parked"
    if (start := OA.still_start(text)) >= 0:
        times = []  # (said with a wait, the time, as written)
        for sentence in re.split(r"(?<=[.!?])\s+|\n", text[start:]):
            for m in TIMED.finditer(sentence):
                due = f"{m.group(1)}T{m.group(2)}{m.group(3) or ''}Z"
                try:
                    times.append(
                        (bool(WAIT_WORD.search(sentence)), datetime.fromisoformat(due), due)
                    )
                except ValueError:
                    pass  # a mistyped date names no time: the wait word, if any, decides
        waited = [x for x in times if x[0]]
        times.sort(key=lambda x: x[1])
        try:
            written = float(at) if at is not None else None
        except (TypeError, ValueError):
            written = None  # an odd created_at: the earliest decides
        ahead = [x for x in times if written is not None and x[1].timestamp() > written]
        if pick := (waited or ahead or times)[:1]:
            return f"until {pick[0][2]}"
    if (
        start := OA.still_start(text)
    ) < 0:  # the phrase only quoted: the turn names no wait (#2629)
        return "unknown"
    text = text[start:]  # what the turn's own STILL WORKING says, not an earlier quote
    if len(ids := named_of(text)) == 1:  # a child's id anywhere in the wait, not only after "on"
        return ids[0]
    if m := CARD_REF.search(text):
        return (
            f"card {m.group(1)}"  # an Omnigent card id: the lead waits on the owner, not a session
        )
    if m := WAIT.search(text):
        return m.group(1) if m.group(1) == "CI" else m.group(1).lower()
    if m := NAMED.search(text):
        return m.group(1).lower()
    return "unknown"


def triage(event: str, decisions: str, prompt: str) -> tuple[str, str]:
    """The small model's route for ``event`` (``none``, ``act`` or ``owner``) and why, under the
    standing ``decisions``; ``prompt`` is its system prompt, with a ``{decisions}`` slot. One headless call with no tools, settings or MCP servers, the event
    on stdin; an answer other than one JSON line naming a route, a missing ``claude``, a non-zero
    exit or ``MODEL_SECONDS`` passing is ``unsure``."""
    helper = OA.resolve(OA.agent_config(os.getcwd()), "helper", dict)
    cmd = ["claude", "-p", *OA.helper_flags(helper)]
    cmd += [
        "--tools",
        "",
        "--setting-sources",
        "",
        "--strict-mcp-config",
        "--no-session-persistence",
    ]
    cmd += ["--system-prompt", prompt.format(decisions=decisions.strip() or "(none)")]
    env = {**os.environ, "CLAUDE_CODE_MAX_OUTPUT_TOKENS": str(MODEL_TOKENS)}
    try:
        out = subprocess.run(
            cmd,
            input=event[:MODEL_CHARS],
            capture_output=True,
            text=True,
            timeout=MODEL_SECONDS,
            env=env,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return "unsure", f"small model: {type(e).__name__}"
    if out.returncode:  # claude -p prints its API error on stdout
        said = next(iter((out.stdout.strip() or out.stderr.strip()).splitlines()), "")
        return "unsure", f"small model: exit {out.returncode}{': ' * bool(said)}{said}"[:200]
    for line in out.stdout.splitlines():
        try:
            answer = json.loads(line)
        except ValueError:
            continue
        if isinstance(answer, dict) and answer.get("route") in ("none", "act", "owner"):
            return answer["route"], str(answer.get("why") or "")[:200]
    return "unsure", "small model: no route in its answer"


def standing(path: Path | None) -> str:
    """The standing decisions in ``path``: the section under a ``## Standing decisions`` heading,
    else the whole file; none without a file, or when it can't be read. A project manager's board,
    ``<root>/projects/<repo>/board.md``, adds the root ``board.md``'s first, since the chief of
    staff's decisions pass down to its managers."""
    try:
        text = path.read_text() if path else ""
    except OSError as e:
        print(f"{path}: {OA.reason(e)}; no standing decisions", file=sys.stderr)
        text = ""
    text = re.sub(rf"^{OA.COS_DECISIONS}\b.*?(?=^## |\Z)", "", text, flags=re.MULTILINE | re.DOTALL)
    m = re.search(r"^## Standing decisions\b.*?\n(.*?)(?=^## |\Z)", text, re.MULTILINE | re.DOTALL)
    own = (m.group(1) if m else text).strip()
    node = path.resolve().parent if path and path.name == "board.md" else None
    if node and node.parent.name == "projects" and (node.parent.parent / "board.md").is_file():
        return "\n\n".join(x for x in (standing(node.parent.parent / "board.md"), own) if x)
    return own


def registered(path: Path) -> dict[str, str]:
    """Each followed session of the registry and its report path; none when the file does not exist."""
    try:
        lines = path.read_text().splitlines()
    except FileNotFoundError:
        return {}
    out = {}
    for line in lines:
        head, *fields = line.strip().split("\t")
        sid, eq, report = head.partition("=")
        if eq and not sid.startswith("#") and "follow" in fields:
            out[sid] = report
    return out


def adopted(og: object, registry: Path) -> list[str]:
    """The caller's live top-level leads (``omni.role=lead``) that no registry beside ``registry`` names."""
    held = {sid for f in registry.resolve().parent.glob("*.registry") for sid in registered(f)}
    # ponytail: one page of the 1000 newest; page with `after` once a setup keeps more live
    page = og.call(
        "GET",
        "/v1/sessions?kind=default&visibility=mine&sort_by=updated_at&order=desc&limit=1000",
    )
    return [
        str(s["id"])
        for s in page.get("data", [])
        if (s.get("labels") or {}).get("omni.role") == "lead"
        and not s.get("archived")
        and str(s["id"]) not in held
    ]


def lead_of(info: dict, items: list[dict], report: str, host: str) -> dict:
    """One lead's entry in the state file, from its session record and history."""
    said = [i for i in items if i.get("type") == "message" and i.get("role") == "assistant"]
    text = OA.text_of(said[-1]).strip() if said else ""
    turn_at = float(said[-1].get("created_at") or 0) if said else 0.0
    status = str(info.get("status"))
    error = info.get("last_task_error") or {}
    state = (
        "archived"
        if info.get("archived")
        else "blocked"
        if OA.prompts_of(info)
        else "failed"
        if status == "failed"
        else "running"
        if status in OA.RUNNING and not OA.ended_on_monitor(info, items)
        else "idle"
    )
    lead = {
        "title": info.get("title") or "",
        "host": host,
        "report": report,
        "state": state,
        "ending": OA.ending_of(text),
        "wait": wait_of(text, turn_at or None),
        "still": OA.still_start(text) >= 0,
        "last_line": text.splitlines()[0][:200] if text else "",
        "progress_at": OA.agent_progress_at(items) or float(info.get("created_at") or 0),
        "turn": str(said[-1].get("id") or turn_at) if said else "",
        "turn_at": turn_at,
    }
    if state == "failed":
        lead["last_line"] = str(error.get("message") or error.get("title") or "no error recorded")
    return lead


def status_line(lead: dict) -> str:
    """The lead's state in one line of under 200 characters."""
    state, last = lead["state"], lead["last_line"]
    if state == "blocked":
        line = "blocked on a prompt"
    elif state == "failed":
        line = f"failed: {last}"
    else:
        line = "turn ended" if state == "idle" else state
        if lead["wait"] not in ("unknown", "parked"):
            line += f" · {waits(lead['wait'])}"
        if state == "idle" and last:
            line += f": {last}"
    return line if len(line) < 200 else line[:198] + "…"


def news(was: dict, lead: dict) -> str:
    """What happened to a lead between two reads: ``ended``, ``blocked``, ``failed``, ``archived``, or nothing."""
    if lead["state"] == "idle":
        # a new last message, or a running turn that stopped, is a turn's end
        return "ended" if (was["state"], was["turn"]) != ("idle", lead["turn"]) else ""
    return lead["state"] if lead["state"] != "running" and lead["state"] != was["state"] else ""


def quiet(og: object, sid: str, lead: dict, carded: bool, now: float) -> bool:
    """Whether a lead has sat idle ``QUIET_SECONDS`` on a ``STILL WORKING`` that nothing visible moves."""
    if lead["state"] != "idle" or lead["ending"] or carded or not lead["still"]:
        return False
    due = lead["turn_at"]
    if lead["wait"].startswith("until "):
        due = max(due, datetime.fromisoformat(lead["wait"][6:]).timestamp())
    return now - due >= QUIET_SECONDS and not OA._session_active_children(og, sid)


def poll(
    og: object, registry: Path, state: dict, adopt: bool = False, now: float | None = None
) -> tuple[dict, list[dict]]:
    """The next state after reading every followed lead, and the events between ``state`` and it."""
    now = time.time() if now is None else now
    before, seen = state.get("leads") or {}, state.get("cards") or {}
    follow = registered(registry)
    hosts = og.hosts()
    for sid in adopted(og, registry) if adopt else []:
        follow.setdefault(sid, "")
    if adopt:  # an adopted lead that just left the listing is read once more, so its end is told
        for sid, lead in before.items():
            if not lead.get("report") and lead.get("state") != "archived":
                follow.setdefault(sid, "")
    leads, cards, attention, events = {}, {}, [], []
    for sid, report in follow.items():
        was = before.get(sid)
        try:
            info = og.info(sid)
            lead = lead_of(info, og.items(sid), report, hosts.get(info.get("host_id")) or "")
        except Exception as e:  # noqa: BLE001 - one unreadable lead keeps its last entry, never ends the round
            print(f"{sid}: not read: {OA.reason(e)}", file=sys.stderr, flush=True)
            if was:
                leads[sid] = was
                cards.update({k: at for k, at in seen.items() if k.startswith(f"{sid}:")})
            continue
        line = status_line(lead)
        label = (was or {}).get("label") or {}
        lead["label"] = label if label.get("line") == line else {"line": line, "at": str(int(now))}
        kind = news(was, lead) if was else ""
        leads[sid] = lead
        if kind:
            event = {"at": int(now), "session": sid, "kind": kind}
            events.append({**event, "line": f"{lead['title'] or sid[:8]}: {line}"})
        if lead["state"] == "archived":
            continue
        for card in info.get("pending_elicitations") or []:
            name = str(card.get("elicitation_id") or "") if isinstance(card, dict) else ""
            if name.startswith(OA.CARD_ID):
                cards[f"{sid}:{name}"] = seen.get(f"{sid}:{name}") or int(now)
        carded = any(k.startswith(f"{sid}:") for k in cards)
        why = (
            "blocked on a prompt"
            if lead["state"] == "blocked"
            else "a question card is open"
            if carded
            else "it ends USER NEEDED"
            if lead["state"] == "idle" and lead["ending"] == "USER NEEDED"
            else ""
        )
        route = "owner"
        if not why and quiet(og, sid, lead, carded, now):
            why, route = f"quiet {int(now - lead['turn_at']) // 3600} h on one wait", "act"
            lead["quiet"] = lead["turn"]
            if was and was.get("quiet") != lead["turn"]:
                said = f"{lead['title'] or sid[:8]}: {why}: {line}"
                events.append({"at": int(now), "session": sid, "kind": "quiet", "line": said})
        if why:
            attention.append(
                {"id": f"{sid}:{lead['turn']}", "session": sid, "route": route}
                | {"line": line, "why": why, "at": int(now)}
            )
    new = {"schema": SCHEMA, "written_at": now, "leads": leads}
    return {**new, "cards": cards, "attention": attention}, events


def load(path: Path) -> dict:
    """The state file, or an empty state when it is missing, unreadable or not of this shape. A field another writer
    left out of a lead reads as unknown, so its first poll tells no event for it."""
    try:
        state = json.loads(path.read_text())
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as e:
        print(f"{path}: {e}; starting a new state", file=sys.stderr, flush=True)
        return {}
    if not isinstance(state, dict) or state.get("schema") != SCHEMA:
        return {}
    leads = state.get("leads") if isinstance(state.get("leads"), dict) else {}
    cards = state.get("cards") if isinstance(state.get("cards"), dict) else {}
    whole = {s: v for s, v in leads.items() if isinstance(v, dict) and {"state", "turn"} <= set(v)}
    return {"leads": whole, "cards": {k: v for k, v in cards.items() if v}}


def save(registry: Path, state: dict, events: list[dict]) -> None:
    """Append the events, then replace the state in one rename, so a reader never sees half a file and a stop between
    the two tells an event twice, never not at all."""
    if events:
        with registry.with_suffix(".events.jsonl").open("a") as log:
            log.writelines(json.dumps(e) + "\n" for e in events)
    path = registry.with_suffix(".state.json")
    part = path.with_name(path.name + ".part")
    part.write_text(json.dumps(state, indent=1))
    part.replace(path)


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    p.add_argument("--registry", type=Path, required=True)
    p.add_argument("--adopt", action="store_true", help="also show every unlisted lead of yours")
    p.add_argument("--server", default="", help="Omnigent server URL (default: the one login)")
    p.add_argument("--every", type=float, default=EVERY, help="seconds between polls")
    p.add_argument("--once", action="store_true", help="poll once and exit")
    a = p.parse_args(argv)
    og, state = None, load(a.registry.with_suffix(".state.json"))
    while True:
        failed = False
        try:
            og = og or OA.Omnigent(a.server)
            state, events = poll(og, a.registry, state, a.adopt)
            save(a.registry, state, events)
        except Exception as e:  # noqa: BLE001 - Omnigent down: the state's age says so to its readers
            failed = True
            print(f"not polled: {OA.reason(e)}", file=sys.stderr, flush=True)
        if a.once:
            return int(failed)
        time.sleep(a.every)


if __name__ == "__main__":
    sys.exit(main())
