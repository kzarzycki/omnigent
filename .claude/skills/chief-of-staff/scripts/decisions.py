#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""The chief of staff's decision log and morning digest (roles/pm.md, "A tree of coordinators").

While the owner is away, high-signal decisions taken for them (policy/rule changes, deploys/restarts,
host config/cache ops, delegated high-risk/critical approvals, and exceptions) go in the decision log
with how to undo them. The morning digest is drafted from that log and the board's ``## Needs the owner``,
and the owner is sent it by hand, never by a scheduled send: this script has no way to send anything.
It only writes the log and prints a draft.

    decisions.py log --what <text> --why <text> --undo <text>
                     [--actor cos|pm|lead|owner] [--by <who>]
                     [--scope global|<project>] [--kind policy|ops|delegated_go|exception]
                     [--ref <link>]... [--diff <file|->]
    decisions.py digest [--all] [--html | --format markdown|html]
    decisions.py sent --via <where>

Reads ``decisions.file`` (whose parent directory holds the monthly JSONL files
``decisions-YYYY-MM.jsonl``, alongside any legacy ``decisions.md``) and ``cos_session``
through ``cos_values``, and the board's path from ``board``. Common options: ``--file`` (the
values file), ``--home`` (the setup's home folder).

Each decision is appended atomically as one JSON object per line to ``<stem>-YYYY-MM.jsonl``:
``{"ts", "actor", "scope", "kind", "summary", "why", "undo", "refs"}`` (plus optional ``"diff"``).
``sent`` appends a ``{"ts", "event": "sent", "via"}`` marker line to the month's JSONL file so the
next digest covers only what came after the last ``sent`` marker.

Digests read monthly JSONL files directly across month boundaries, grouping entries by ``kind``
and ``scope``, with read-only fallback to legacy ``decisions.md`` for pre-cutover dates without
JSONL coverage.

A `--diff` is stored on its entry as a fenced `diff` block, cut at 80 lines with `… N more lines`
and where the whole diff is kept (`<log name>-diffs/`, beside the log). `read` keeps the block
intact and `digest` prints it under the entry.
"""

from __future__ import annotations

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cos_values

HEADER = "# Decision log\n\nEach decision taken for the owner, with how to undo it.\n"
SENT = re.compile(r"^## sent (\S+) via (.+)$")
NO_UNDO = "NO UNDO LINE (add one to the log before sending)"
DIFF_MAX = 80  # lines of a diff kept in the log; the rest sits in a file beside it
FENCE = re.compile(r"^(`{3,})diff$")

VALID_ACTORS = ("cos", "pm", "lead", "owner")
VALID_KINDS = ("policy", "ops", "delegated_go", "exception")
DEFAULT_ACTOR = "cos"
DEFAULT_KIND = "ops"
DEFAULT_SCOPE = "global"

KIND_ORDER = ("policy", "delegated_go", "exception", "ops")
KIND_LABELS = {
    "policy": "Policy",
    "delegated_go": "Delegated Go",
    "exception": "Exceptions",
    "ops": "Ops",
}

SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MONTHLY_STEM_RE = re.compile(r"^(.+)-\d{4}-\d{2}$")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


class LogError(ValueError):
    """A refused write or an unreadable log."""


@dataclass
class Entry:
    time: str
    what: str
    why: str = ""
    undo: str = ""
    by: str = ""
    ref: str = ""
    diff: str = ""  # the fenced ```diff block as written, fences included
    actor: str = DEFAULT_ACTOR
    scope: str = DEFAULT_SCOPE
    kind: str = DEFAULT_KIND
    refs: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        if self.by and self.actor == DEFAULT_ACTOR and self.by.strip().lower() in VALID_ACTORS:
            self.actor = self.by.strip().lower()
        elif not self.by and self.actor:
            self.by = self.actor
        if self.refs:
            self.refs = [str(r) for r in self.refs if str(r).strip()]
            if not self.ref and self.refs:
                self.ref = self.refs[0]
        elif self.ref:
            self.refs = [self.ref]

    @property
    def ts(self) -> str:
        return self.time

    @property
    def summary(self) -> str:
        return self.what


def _parse_utc_iso(ts: str) -> datetime:
    if not isinstance(ts, str) or not ts.strip():
        raise LogError(f"invalid timestamp: {ts!r}")
    if CONTROL_CHAR_RE.search(ts):
        raise LogError("timestamp contains control characters")
    raw = ts.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    if "T" not in raw and "t" not in raw:
        raise LogError(f"invalid UTC ISO-8601 timestamp: {ts!r}")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise LogError(f"invalid UTC ISO-8601 timestamp: {ts!r}") from exc
    if dt.tzinfo is None:
        raise LogError(f"timestamp must include timezone (e.g. Z): {ts!r}")
    return dt.astimezone(UTC)


def _now(now: str | None) -> str:
    if now is None:
        return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    _parse_utc_iso(now)
    return now.strip()


def _check_no_control_chars(label: str, text: str) -> None:
    if CONTROL_CHAR_RE.search(text):
        raise LogError(f"{label} contains control characters")


def _one_line(label: str, text: str | None) -> str:
    if text is not None:
        _check_no_control_chars(label, text)
    cleaned = " ".join((text or "").split())
    if not cleaned:
        raise LogError(f"{label} is required: each decision carries what, why and how to undo it")
    return cleaned


def _validate_actor(actor: str | None, by: str = "") -> str:
    if actor is not None:
        _check_no_control_chars("--actor", actor)
    if by:
        _check_no_control_chars("--by", by)
    clean_actor = (actor or "").strip().lower()
    clean_by = (by or "").strip().lower()
    if clean_actor and clean_by and clean_actor != clean_by:
        raise LogError(
            f"conflicting --actor ({actor!r}) and --by ({by!r}); specify one or matching values"
        )
    resolved = clean_actor or clean_by or DEFAULT_ACTOR
    if resolved not in VALID_ACTORS:
        raise LogError(f"--actor must be one of {', '.join(VALID_ACTORS)} (got {resolved!r})")
    return resolved


def _validate_kind(kind: str | None) -> str:
    if kind is not None:
        _check_no_control_chars("--kind", kind)
    resolved = (kind or "").strip().lower() or DEFAULT_KIND
    if resolved not in VALID_KINDS:
        raise LogError(f"--kind must be one of {', '.join(VALID_KINDS)} (got {resolved!r})")
    return resolved


def _validate_scope(scope: str | None) -> str:
    if scope is not None:
        _check_no_control_chars("--scope", scope)
    resolved = (scope or "").strip() or DEFAULT_SCOPE
    if ".." in resolved or "/" in resolved or "\\" in resolved or not SCOPE_RE.match(resolved):
        raise LogError(
            f"--scope must be 'global' or a valid project name matching {SCOPE_RE.pattern} (got {resolved!r})"
        )
    return resolved


def _validate_refs(ref: str = "", refs: Sequence[str] | None = None) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    raw_items: list[str] = []
    if ref:
        raw_items.append(ref)
    if refs is not None:
        if isinstance(refs, str):
            raw_items.append(refs)
        else:
            for item in refs:
                if not isinstance(item, str):
                    raise LogError(f"--ref must be a string (got {type(item).__name__})")
                raw_items.append(item)
    for raw in raw_items:
        _check_no_control_chars("--ref", raw)
        cleaned = " ".join(raw.split())
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return out


def _base_stem(path: Path) -> str:
    if path.suffix == ".jsonl" and (m := MONTHLY_STEM_RE.match(path.stem)):
        return m.group(1)
    return path.stem or "decisions"


def monthly_path(path: Path, ts: str) -> Path:
    """Return ``<parent>/<stem>-YYYY-MM.jsonl`` for timestamp *ts*."""
    dt = _parse_utc_iso(ts)
    stem = _base_stem(path)
    return path.parent / f"{stem}-{dt.strftime('%Y-%m')}.jsonl"


def discover_monthly_files(path: Path) -> list[Path]:
    """Return existing monthly JSONL files beside *path*, sorted chronologically by ``YYYY-MM``."""
    parent = path.parent
    if not parent.is_dir():
        return []
    stem = _base_stem(path)
    pattern = re.compile(rf"^{re.escape(stem)}-(\d{{4}}-\d{{2}})\.jsonl$")
    matched: list[tuple[str, Path]] = []
    for candidate in parent.iterdir():
        if candidate.is_file() and (m := pattern.match(candidate.name)):
            matched.append((m.group(1), candidate))
    matched.sort(key=lambda item: item[0])
    files = [p for _, p in matched]
    if path.suffix == ".jsonl" and path.is_file() and path not in files:
        files.append(path)
    return files


@contextlib.contextmanager
def _log_lock(path: Path) -> Iterator[None]:
    """Exclusive advisory lock protecting newline-safe JSONL appends under *path.parent*."""
    stem = _base_stem(path)
    lock_path = path.parent / f".{stem}.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _append_jsonl_record(base_path: Path, target: Path, record: dict[str, object]) -> None:
    """Atomically append one serialized JSON line to *target* with newline safety."""
    line = json.dumps(record, ensure_ascii=False)
    if "\n" in line or "\r" in line:
        raise LogError("serialized JSONL record unexpectedly contains a newline")
    payload = (line + "\n").encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    with _log_lock(base_path):
        prefix = b""
        if target.exists() and target.stat().st_size > 0:
            with target.open("rb") as rf:
                rf.seek(-1, os.SEEK_END)
                if rf.read(1) != b"\n":
                    prefix = b"\n"
        fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644)
        try:
            view = memoryview(prefix + payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("short write: os.write returned 0 bytes")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)


def _diff_block(path: Path, diff: str, stamp: str) -> str:
    """The fenced block for a diff. Over DIFF_MAX lines it is cut there, followed by
    `… N more lines` and where the whole diff is kept (a file beside the log)."""
    if "\x00" in diff:
        raise LogError("--diff contains NUL byte")
    lines = diff.rstrip("\n").splitlines()
    if len(lines) > DIFF_MAX:
        digest = hashlib.sha1(diff.encode()).hexdigest()[:8]
        name = re.sub(r"\W", "", stamp) + "-" + digest + ".diff"
        keep = path.parent / f"{_base_stem(path)}-diffs" / name
        keep.parent.mkdir(parents=True, exist_ok=True)
        keep.write_text("\n".join(lines) + "\n", encoding="utf-8")
        rel = keep.relative_to(path.parent)
        lines = lines[:DIFF_MAX] + [f"… {len(lines) - DIFF_MAX} more lines (full diff: {rel})"]
    ticks = max([3] + [len(m.group(1)) + 1 for ln in lines if (m := re.match(r" {0,3}(`+)", ln))])
    fence = "`" * ticks
    return "\n".join([f"{fence}diff", *lines, fence])


def append(
    path: Path,
    what: str,
    why: str,
    undo: str,
    *,
    by: str = "",
    actor: str | None = None,
    scope: str | None = None,
    kind: str | None = None,
    ref: str = "",
    refs: Sequence[str] | None = None,
    diff: str = "",
    now: str | None = None,
) -> Entry:
    """Append a structured decision record to ``<stem>-YYYY-MM.jsonl`` beside *path*.

    An entry without what, why, or undo is refused, since the skill's rule is
    "with how to undo it".
    """
    ts = _now(now)
    summary = _one_line("--what", what)
    why_clean = _one_line("--why", why)
    undo_clean = _one_line("--undo", undo)
    actor_clean = _validate_actor(actor, by)
    scope_clean = _validate_scope(scope)
    kind_clean = _validate_kind(kind)
    refs_clean = _validate_refs(ref, refs)

    e = Entry(
        time=ts,
        what=summary,
        why=why_clean,
        undo=undo_clean,
        by=actor_clean,
        ref=refs_clean[0] if refs_clean else "",
        actor=actor_clean,
        scope=scope_clean,
        kind=kind_clean,
        refs=refs_clean,
    )
    if diff.strip():
        e.diff = _diff_block(path, diff, e.time)

    record: dict[str, object] = {
        "ts": e.time,
        "actor": e.actor,
        "scope": e.scope,
        "kind": e.kind,
        "summary": e.what,
        "why": e.why,
        "undo": e.undo,
        "refs": e.refs,
    }
    if e.diff:
        record["diff"] = e.diff

    target = monthly_path(path, e.time)
    _append_jsonl_record(path, target, record)
    return e


def read_legacy_markdown(path: Path) -> tuple[list[Entry], list[Entry], str | None]:
    """Read-only fallback parser for pre-cutover legacy ``decisions.md`` files."""
    if not path.is_file() or path.suffix == ".jsonl":
        return [], [], None
    allx: list[Entry] = []
    since: list[Entry] = []
    last_sent: str | None = None
    cur: Entry | None = None
    fence = ""  # the closing fence while inside a diff block
    for line in path.read_text(encoding="utf-8").splitlines():
        if fence:
            assert cur is not None
            cur.diff += "\n" + line
            fence = "" if line == fence else fence
            continue
        if cur and not cur.diff and (m := FENCE.match(line)):
            cur.diff, fence = line, m.group(1)
        elif m := SENT.match(line):
            since, cur, last_sent = [], None, m.group(1)
        elif line.startswith("## "):
            time, _, what = line[3:].partition(" ")
            cur = Entry(time, what.strip())
            allx.append(cur)
            since.append(cur)
        elif cur and (m := re.match(r"^- (Why|Undo|By|Ref): (.*)$", line)):
            field_name = m.group(1).lower()
            val = m.group(2).strip()
            setattr(cur, field_name, val)
            if field_name == "by" and val.lower() in VALID_ACTORS:
                cur.actor = val.lower()
            elif field_name == "ref" and val:
                cur.refs = [val]
    return allx, since, last_sent


def _read_jsonl_files(
    files: list[Path],
) -> tuple[list[Entry], list[Entry], str | None, set[str], bool]:
    allx: list[Entry] = []
    since: list[Entry] = []
    last_sent: str | None = None
    dates: set[str] = set()
    had_sent = False

    for fpath in files:
        for lineno, raw_line in enumerate(fpath.read_text(encoding="utf-8").splitlines(), start=1):
            stripped = raw_line.strip()
            if not stripped:
                continue
            try:
                rec = json.loads(stripped)
            except json.JSONDecodeError as exc:
                raise LogError(f"{fpath.name}:{lineno}: malformed JSONL record: {exc}") from exc
            if not isinstance(rec, dict):
                raise LogError(f"{fpath.name}:{lineno}: JSONL record must be an object")

            if rec.get("event") == "sent":
                since = []
                last_sent = str(rec.get("ts") or "") or last_sent
                had_sent = True
                continue

            ts = str(rec.get("ts") or "")
            summary = str(rec.get("summary") or rec.get("what") or "")
            why = str(rec.get("why") or "")
            undo = str(rec.get("undo") or "")
            actor = str(rec.get("actor") or rec.get("by") or DEFAULT_ACTOR)
            scope = str(rec.get("scope") or DEFAULT_SCOPE)
            kind = str(rec.get("kind") or DEFAULT_KIND)
            diff = str(rec.get("diff") or "")

            raw_refs = rec.get("refs")
            if isinstance(raw_refs, list):
                refs = [str(r).strip() for r in raw_refs if str(r).strip()]
            elif isinstance(rec.get("ref"), str) and rec["ref"].strip():
                refs = [rec["ref"].strip()]
            else:
                refs = []

            if len(ts) >= 10:
                dates.add(ts[:10])

            e = Entry(
                time=ts,
                what=summary,
                why=why,
                undo=undo,
                by=actor,
                ref=refs[0] if refs else "",
                diff=diff,
                actor=actor,
                scope=scope,
                kind=kind,
                refs=refs,
            )
            allx.append(e)
            since.append(e)

    return allx, since, last_sent, dates, had_sent


def read(path: Path) -> tuple[list[Entry], list[Entry], str | None]:
    """Every entry, the entries after the last ``sent`` marker, and that marker's time.

    Reads monthly ``<stem>-YYYY-MM.jsonl`` files chronologically, with read-only fallback to
    legacy ``decisions.md`` for pre-cutover dates without JSONL coverage.
    """
    jsonl_files = discover_monthly_files(path)
    j_all, j_since, j_sent, j_dates, j_had_sent = _read_jsonl_files(jsonl_files)
    l_all, l_since, l_sent = read_legacy_markdown(path)

    l_all_kept = [e for e in l_all if e.time[:10] not in j_dates]
    l_since_kept = [e for e in l_since if e.time[:10] not in j_dates]

    allx = l_all_kept + j_all
    if j_had_sent:
        since = j_since
        last_sent = j_sent
    else:
        since = l_since_kept + j_since
        last_sent = l_sent
    return allx, since, last_sent


def group_entries(entries: Sequence[Entry]) -> list[tuple[str, list[tuple[str, list[Entry]]]]]:
    """Group entries by ``kind`` (canonical order) then ``scope`` (``global`` first, then A–Z)."""
    by_kind: dict[str, dict[str, list[Entry]]] = {}
    for e in entries:
        k = (getattr(e, "kind", "") or DEFAULT_KIND).strip().lower()
        s = (getattr(e, "scope", "") or DEFAULT_SCOPE).strip()
        by_kind.setdefault(k, {}).setdefault(s, []).append(e)

    ordered_kinds = [k for k in KIND_ORDER if k in by_kind] + sorted(
        k for k in by_kind if k not in KIND_ORDER
    )
    grouped: list[tuple[str, list[tuple[str, list[Entry]]]]] = []
    for k in ordered_kinds:
        scopes_map = by_kind[k]
        ordered_scopes = (["global"] if "global" in scopes_map else []) + sorted(
            (s for s in scopes_map if s != "global"), key=str.lower
        )
        grouped.append((k, [(s, scopes_map[s]) for s in ordered_scopes]))
    return grouped


def needs_the_owner(board: Path) -> list[str]:
    """The top-level bullets of the board's ``## Needs the owner`` (none when there is no board)."""
    if not board.is_file():
        return []
    m = re.search(
        r"^## Needs the owner\n(.*?)(?=^## |\Z)",
        board.read_text(encoding="utf-8"),
        re.MULTILINE | re.DOTALL,
    )
    return [ln[2:].strip() for ln in (m.group(1) if m else "").splitlines() if ln.startswith("- ")]


def digest(values: cos_values.Values, *, include_sent: bool = False) -> str:
    log = values.path("decisions.file")
    every, entries, last_sent = read(log)
    if include_sent:
        entries = every
    waiting = needs_the_owner(values.path("board"))
    session = values.get("cos_session")
    out = ["# Morning digest (DRAFT, not sent)", ""]
    out.append(
        f"Reply in session {session}." if session else "Reply to the chief of staff's own session."
    )
    out += ["", "## Decide first", ""]
    out += [f"- {w}" for w in waiting] or ["- Nothing waits for you."]
    out += ["", "## Decisions taken", ""]
    if last_sent and not include_sent:
        out += [f"Since the digest sent {last_sent}.", ""]
    if not entries:
        out.append("- No decision was taken for you.")
    else:
        for kind, scope_groups in group_entries(entries):
            kind_label = KIND_LABELS.get(kind, kind.replace("_", " ").title())
            out += [f"### {kind_label}", ""]
            for scope, items in scope_groups:
                out += [f"#### {scope}", ""]
                for e in items:
                    actor = e.actor or e.by
                    out.append(f"- {e.what} ({e.time}" + (f", by {actor}" if actor else "") + ")")
                    out.append(f"  - Why: {e.why or '(none)'}")
                    out.append(f"  - Undo: {e.undo or NO_UNDO}")
                    refs = e.refs or ([e.ref] if e.ref else [])
                    if len(refs) == 1:
                        out.append(f"  - Ref: {refs[0]}")
                    elif len(refs) > 1:
                        out.append(f"  - Refs: {', '.join(refs)}")
                    if e.diff:
                        out += [""] + [f"  {ln}" if ln else "" for ln in e.diff.splitlines()] + [""]
                if out[-1] != "":
                    out.append("")
        while out and out[-1] == "":
            out.pop()
    out += [
        "",
        (
            "Not sent. Send it by hand, then run `decisions.py sent --via <where>`; "
            "a scheduled send is never used."
        ),
    ]
    return "\n".join(out) + "\n"


def digest_as_html(
    values: cos_values.Values,
    *,
    include_sent: bool = False,
    forks: list | None = None,
    fork_fetcher=None,
    now: datetime | None = None,
) -> str:
    """Render the draft morning digest as a self-contained interactive HTML page."""
    import digest_html

    log = values.path("decisions.file")
    every, entries, last_sent = read(log)
    if include_sent:
        entries = every
    waiting = needs_the_owner(values.path("board"))
    fork_health = (
        forks
        if forks is not None
        else digest_html.collect_forks_health(
            values.get("digest.forks"), fetcher=fork_fetcher, now=now
        )
    )
    return digest_html.render_html(
        waiting=waiting,
        entries=entries,
        last_sent=last_sent,
        include_sent=include_sent,
        cos_session=values.get("cos_session"),
        forks=fork_health,
        repos_map=values.get("dashboard.repos"),
        redact_patterns=values.get("dashboard.redact"),
        no_undo_text=NO_UNDO,
        generated_at=now.strftime("%Y-%m-%d %H:%M UTC") if now else None,
    )


def mark_sent(path: Path, via: str, *, now: str | None = None) -> str:
    """Record that the owner was sent the digest, by hand. Nothing is sent here."""
    via_clean = _one_line("--via", via)
    has_jsonl = bool(discover_monthly_files(path))
    has_legacy = path.is_file()
    if not has_jsonl and not has_legacy:
        raise LogError(f"{path}: no decision log, so there is no digest to mark as sent")
    t = _now(now)
    target = monthly_path(path, t)
    _append_jsonl_record(path, target, {"ts": t, "event": "sent", "via": via_clean})
    return t


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="The decision log and the morning digest.")
    ap.add_argument("--file", help="the values file")
    ap.add_argument("--home", help="the setup's home folder")
    ap.add_argument("--now", help=argparse.SUPPRESS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("log", help="append a decision with how to undo it")
    g.add_argument("--what")
    g.add_argument("--why")
    g.add_argument("--undo")
    g.add_argument("--actor", default=None, help="actor: cos|pm|lead|owner (default: cos)")
    g.add_argument("--by", default="", help="legacy alias for --actor")
    g.add_argument("--scope", default=None, help="scope: global|<project> (default: global)")
    g.add_argument(
        "--kind",
        default=None,
        help="kind: policy|ops|delegated_go|exception (default: ops)",
    )
    g.add_argument(
        "--ref",
        action="append",
        default=[],
        help="reference link or identifier (repeatable)",
    )
    g.add_argument("--diff", help="a unified diff of the change: a file, or - for stdin")
    d = sub.add_parser("digest", help="print the draft digest; it sends nothing")
    d.add_argument("--all", action="store_true", help="include decisions already sent")
    d.add_argument(
        "--html",
        action="store_true",
        help="output a self-contained interactive HTML report (alias for --format html)",
    )
    d.add_argument(
        "--format",
        choices=("markdown", "html"),
        default="markdown",
        help="output format (default: markdown)",
    )
    s = sub.add_parser("sent", help="record that you sent the digest by hand")
    s.add_argument("--via")
    a = ap.parse_args(argv)
    try:
        v = cos_values.load(a.file, home=a.home)
        path = v.path("decisions.file")
        if a.cmd == "log":
            diff = ""
            if a.diff is not None:
                try:
                    if not a.diff:
                        raise LogError(
                            "--diff is empty: give a unified diff or leave the option out"
                        )
                    diff = sys.stdin.read() if a.diff == "-" else Path(a.diff).read_text()
                except OSError as err:
                    raise LogError(f"--diff: {err}") from err
                if not diff.strip():
                    raise LogError("--diff is empty: give a unified diff or leave the option out")
            e = append(
                path,
                a.what,
                a.why,
                a.undo,
                by=a.by,
                actor=a.actor,
                scope=a.scope,
                kind=a.kind,
                refs=a.ref,
                diff=diff,
                now=a.now,
            )
            print(f"logged: {e.what} (undo: {e.undo})")
        elif a.cmd == "digest":
            if a.html or a.format == "html":
                sys.stdout.write(digest_as_html(v, include_sent=a.all))
            else:
                sys.stdout.write(digest(v, include_sent=a.all))
        else:
            print(f"marked sent {mark_sent(path, a.via, now=a.now)}")
    except (LogError, cos_values.ValuesError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
