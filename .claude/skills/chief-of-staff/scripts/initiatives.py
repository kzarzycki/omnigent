#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Manage the Factory Dashboard's optional structured initiatives manifest (`initiatives.yml`).

    uv run initiatives.py [--home <setup>] validate
    uv run initiatives.py [--home <setup>] list
    uv run initiatives.py [--home <setup>] upsert --id <slug> --title <title> [--owner <tag>] \\
        [--summary <text>] [--label <tag>] [--epic owner/repo#N ...] [--issue owner/repo#N ...] \\
        [--pr owner/repo#N ...] [--session <id> ...] [--progress <0-100> | --clear-progress]
    uv run initiatives.py [--home <setup>] pause --id <slug> --reason <text>
    uv run initiatives.py [--home <setup>] resume --id <slug>
    uv run initiatives.py [--home <setup>] remove --id <slug>
    uv run initiatives.py [--home <setup>] prune --done-ids <id1,id2,...>

Schema-validated and atomic (writes `.part` then renames), so coordinators never leave corrupt YAML.
`factory.py` overlays live GitHub and Omnigent state onto every entry; missing files are ignored. A changing command locks `<manifest>.lock`, so parallel writers lose no
update. See ../references/factory-dashboard.md for how the dashboard reads the manifest.
"""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import json
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cos_values

try:
    import yaml
except ImportError:
    sys.exit(
        f"{Path(sys.argv[0]).name} needs PyYAML: run it with `uv run {sys.argv[0]}`, which installs it"
    )

SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
GH_REF = re.compile(r"^[\w.-]+/[\w.-]+#\d+$")
ALLOWED_KEYS = {
    "id",
    "title",
    "owner",
    "summary",
    "label",
    "epics",
    "issues",
    "prs",
    "sessions",
    "paused",
    "progress_override",
}


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _check_str_list(
    val: Any, field: str, entry_id: str, pattern: re.Pattern | None = None
) -> list[str]:
    if val is None:
        return []
    if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
        return [f"{entry_id}.{field}: must be a list of non-empty strings"]
    if pattern:
        bad = [x for x in val if not pattern.match(x.strip())]
        if bad:
            return [f"{entry_id}.{field}: invalid ref(s): {', '.join(bad)}"]
    return []


def validate_entry(raw: Any, idx: int) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate and normalize one initiative manifest entry. Returns (normalized_or_None, errors)."""
    tag = f"initiatives[{idx}]"
    if not isinstance(raw, dict):
        return None, [f"{tag}: must be a mapping"]
    errors: list[str] = []
    eid = raw.get("id")
    if not isinstance(eid, str) or not SLUG.match(eid):
        errors.append(f"{tag}.id: must match {SLUG.pattern}")
        eid_label = tag
    else:
        eid_label = eid
    unknown = sorted(str(k) for k in set(raw) - ALLOWED_KEYS)
    if unknown:
        errors.append(f"{eid_label}: unknown key(s): {', '.join(unknown)}")
    title = raw.get("title")
    if not isinstance(title, str) or not title.strip():
        errors.append(f"{eid_label}.title: must be a non-empty string")
    for opt in ("owner", "summary", "label", "paused"):
        v = raw.get(opt)
        if v is not None and not isinstance(v, str):
            errors.append(f"{eid_label}.{opt}: must be a string or null")
    for ref_field in ("epics", "issues", "prs"):
        errors.extend(_check_str_list(raw.get(ref_field), ref_field, eid_label, GH_REF))
    errors.extend(_check_str_list(raw.get("sessions"), "sessions", eid_label))
    po = raw.get("progress_override")
    norm_po: dict[str, Any] | None = None
    if po is not None:
        if not isinstance(po, dict):
            errors.append(
                f"{eid_label}.progress_override: must be a mapping with pct and updated_at"
            )
        else:
            pct = po.get("pct")
            uat = po.get("updated_at")
            if isinstance(pct, bool) or not isinstance(pct, int) or not (0 <= pct <= 100):
                errors.append(f"{eid_label}.progress_override.pct: must be an integer 0..100")
            if not isinstance(uat, str) or not uat.strip():
                errors.append(f"{eid_label}.progress_override.updated_at: must be an ISO timestamp")
            else:
                try:
                    dt.datetime.fromisoformat(uat.replace("Z", "+00:00"))
                except ValueError:
                    errors.append(
                        f"{eid_label}.progress_override.updated_at: invalid ISO timestamp"
                    )
            if not errors:
                norm_po = {"pct": pct, "updated_at": uat.strip()}
    if errors:
        return None, errors
    return (
        {
            "id": eid,
            "title": title.strip(),
            "owner": (raw.get("owner") or "").strip() or None,
            "summary": (raw.get("summary") or "").strip() or None,
            "label": (raw.get("label") or "").strip() or None,
            "epics": [x.strip() for x in (raw.get("epics") or [])],
            "issues": [x.strip() for x in (raw.get("issues") or [])],
            "prs": [x.strip() for x in (raw.get("prs") or [])],
            "sessions": [x.strip() for x in (raw.get("sessions") or [])],
            "paused": (raw.get("paused") or "").strip() or None,
            "progress_override": norm_po,
        },
        [],
    )


def load_manifest(path: Path) -> tuple[list[dict[str, Any]], list[str]]:
    """Load and validate an initiatives manifest. Missing file returns ([], [])."""
    try:
        if not path.exists():
            return [], []
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    # ValueError covers bad UTF-8 and impossible YAML dates.
    except (OSError, ValueError, RecursionError, yaml.YAMLError) as e:
        return [], [f"{path.name}: {e}"]
    if raw is None:
        return [], []
    if not isinstance(raw, dict) or not isinstance(raw.get("initiatives"), list):
        return [], [f"{path.name}: top-level `initiatives` list required"]
    entries: list[dict[str, Any]] = []
    warnings: list[str] = []
    seen: set[str] = set()
    for idx, item in enumerate(raw["initiatives"]):
        norm, errs = validate_entry(item, idx)
        if errs:
            warnings.extend(errs)
            continue
        assert norm is not None
        if norm["id"] in seen:
            warnings.append(f"{norm['id']}: duplicate initiative id (keeping first)")
            continue
        seen.add(norm["id"])
        entries.append(norm)
    return entries, warnings


def save_manifest(path: Path, entries: list[dict[str, Any]]) -> None:
    """Atomically write the initiatives manifest."""
    path.parent.mkdir(parents=True, exist_ok=True)
    clean_entries = []
    for e in entries:
        out: dict[str, Any] = {"id": e["id"], "title": e["title"]}
        for k in ("owner", "summary", "label", "paused", "progress_override"):
            if e.get(k) is not None:
                out[k] = e[k]
        for k in ("epics", "issues", "prs", "sessions"):
            if e.get(k):
                out[k] = list(dict.fromkeys(e[k]))
        clean_entries.append(out)
    text = yaml.safe_dump({"initiatives": clean_entries}, sort_keys=False, allow_unicode=True)
    part = path.with_name(path.name + ".part")
    part.write_text(text, encoding="utf-8")
    part.replace(path)


def _merge_unique(existing: list[str], added: list[str] | None, replace: bool) -> list[str]:
    if added is None:
        return list(existing)
    return list(dict.fromkeys(added if replace else [*existing, *added]))


def upsert_entry(
    entries: list[dict[str, Any]],
    *,
    entry_id: str,
    title: str | None = None,
    owner: str | None = None,
    summary: str | None = None,
    label: str | None = None,
    epics: list[str] | None = None,
    issues: list[str] | None = None,
    prs: list[str] | None = None,
    sessions: list[str] | None = None,
    replace_refs: bool = False,
    progress: int | None = None,
    clear_progress: bool = False,
    now_iso: str | None = None,
) -> tuple[list[dict[str, Any]], list[str]]:
    cur = next((dict(e) for e in entries if e["id"] == entry_id), None)
    if cur is None:
        if not title:
            return entries, [f"{entry_id}: --title is required when creating a new initiative"]
        cur = {
            "id": entry_id,
            "title": title,
            "owner": owner,
            "summary": summary,
            "label": label,
            "epics": [],
            "issues": [],
            "prs": [],
            "sessions": [],
            "paused": None,
            "progress_override": None,
        }
    else:
        if title is not None:
            cur["title"] = title
        if owner is not None:
            cur["owner"] = owner or None
        if summary is not None:
            cur["summary"] = summary or None
        if label is not None:
            cur["label"] = label or None
    cur["epics"] = _merge_unique(cur.get("epics") or [], epics, replace_refs)
    cur["issues"] = _merge_unique(cur.get("issues") or [], issues, replace_refs)
    cur["prs"] = _merge_unique(cur.get("prs") or [], prs, replace_refs)
    cur["sessions"] = _merge_unique(cur.get("sessions") or [], sessions, replace_refs)
    if clear_progress:
        cur["progress_override"] = None
    elif progress is not None:
        cur["progress_override"] = {"pct": progress, "updated_at": now_iso or _now_iso()}
    norm, errs = validate_entry(cur, 0)
    if errs:
        return entries, errs
    assert norm is not None
    updated = [norm if e["id"] == entry_id else e for e in entries]
    if all(e["id"] != entry_id for e in entries):
        updated.append(norm)
    return updated, []


def _done_ids_from_factory(source: str) -> set[str]:
    if source.startswith(("http://", "https://")):
        with urllib.request.urlopen(source, timeout=15) as r:
            data = json.load(r)
    else:
        data = json.loads(Path(source).read_text())
    work = data.get("work") or {}
    return {
        str(row["id"])
        for row in [*(work.get("main") or []), *(work.get("parked") or [])]
        if row.get("source") == "manifest" and row.get("finished")
    }


def _resolve_path(args: argparse.Namespace) -> Path:
    if args.manifest:
        return Path(args.manifest).expanduser().resolve()
    values = cos_values.load(args.values, home=args.home)
    return values.path("dashboard.initiatives")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Manage the Factory Dashboard's initiatives.yml manifest."
    )
    p.add_argument("--home", help="Setup home directory (default: current directory)")
    p.add_argument("--values", help="Values file path (default: $COS_VALUES or cos.yml in --home)")
    p.add_argument(
        "--manifest", help="Explicit initiatives.yml path (overrides dashboard.initiatives)"
    )
    sub = p.add_subparsers(dest="cmd", required=True)

    sub.add_parser("validate", help="Validate initiatives.yml schema")
    sub.add_parser("list", help="List initiatives in the manifest")

    up = sub.add_parser("upsert", help="Create or update an initiative entry")
    up.add_argument("--id", required=True)
    up.add_argument("--title")
    up.add_argument("--owner")
    up.add_argument("--summary")
    up.add_argument("--label")
    up.add_argument("--epic", action="append", dest="epics")
    up.add_argument("--issue", action="append", dest="issues")
    up.add_argument("--pr", action="append", dest="prs")
    up.add_argument("--session", action="append", dest="sessions")
    up.add_argument("--replace-refs", action="store_true", help="Replace refs instead of appending")
    up.add_argument("--progress", type=int, help="Manual progress override (0-100)")
    up.add_argument("--clear-progress", action="store_true", help="Remove manual progress override")

    pa = sub.add_parser("pause", help="Mark an initiative paused with a reason")
    pa.add_argument("--id", required=True)
    pa.add_argument("--reason", required=True)

    re_ = sub.add_parser("resume", help="Clear pause reason on an initiative")
    re_.add_argument("--id", required=True)

    rm = sub.add_parser("remove", help="Remove an initiative by id")
    rm.add_argument("--id", required=True)

    pr = sub.add_parser("prune", help="Remove done initiatives by id or from factory data.json")
    pr.add_argument("--done-ids", default="", help="Comma-separated initiative ids to remove")
    pr.add_argument(
        "--factory-json",
        help="Path or URL to factory data.json to prune the entries whose work is all closed",
    )

    args = p.parse_args(argv)
    try:
        path = _resolve_path(args)
    except cos_values.ValuesError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    if args.cmd in ("validate", "list"):
        return _run(args, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(path.name + ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        return _run(args, path)


def _run(args: argparse.Namespace, path: Path) -> int:
    entries, warnings = load_manifest(path)
    if args.cmd == "validate":
        if warnings:
            for w in warnings:
                print(w, file=sys.stderr)
            return 1
        print(f"ok ({len(entries)} initiatives in {path})")
        return 0
    if args.cmd == "list":
        for w in warnings:
            print(f"warn: {w}", file=sys.stderr)
        for e in entries:
            paused = f" [paused: {e['paused']}]" if e.get("paused") else ""
            owner = f" ({e['owner']})" if e.get("owner") else ""
            print(f"{e['id']}{owner}: {e['title']}{paused}")
        return 0
    if warnings:
        for w in warnings:
            print(f"error: {w}", file=sys.stderr)
        return 1
    if args.cmd == "upsert":
        updated, errs = upsert_entry(
            entries,
            entry_id=args.id,
            title=args.title,
            owner=args.owner,
            summary=args.summary,
            label=args.label,
            epics=args.epics,
            issues=args.issues,
            prs=args.prs,
            sessions=args.sessions,
            replace_refs=args.replace_refs,
            progress=args.progress,
            clear_progress=args.clear_progress,
        )
        if errs:
            for err in errs:
                print(f"error: {err}", file=sys.stderr)
            return 1
        save_manifest(path, updated)
        print(f"saved {args.id} ({len(updated)} initiatives)")
        return 0
    if args.cmd == "pause":
        if not any(e["id"] == args.id for e in entries):
            print(f"error: unknown initiative id: {args.id}", file=sys.stderr)
            return 1
        for e in entries:
            if e["id"] == args.id:
                e["paused"] = args.reason.strip()
        save_manifest(path, entries)
        print(f"paused {args.id}")
        return 0
    if args.cmd == "resume":
        if not any(e["id"] == args.id for e in entries):
            print(f"error: unknown initiative id: {args.id}", file=sys.stderr)
            return 1
        for e in entries:
            if e["id"] == args.id:
                e["paused"] = None
        save_manifest(path, entries)
        print(f"resumed {args.id}")
        return 0
    if args.cmd == "remove":
        kept = [e for e in entries if e["id"] != args.id]
        if len(kept) == len(entries):
            print(f"error: unknown initiative id: {args.id}", file=sys.stderr)
            return 1
        save_manifest(path, kept)
        print(f"removed {args.id}")
        return 0
    if args.cmd == "prune":
        drop = {x.strip() for x in args.done_ids.split(",") if x.strip()}
        if args.factory_json:
            try:
                drop |= _done_ids_from_factory(args.factory_json)
            except Exception as e:  # noqa: BLE001
                print(f"error: {e}", file=sys.stderr)
                return 1
        kept = [e for e in entries if e["id"] not in drop]
        removed = len(entries) - len(kept)
        if removed:
            save_manifest(path, kept)
        print(f"pruned {removed} initiative(s)")
        return 0
    return 1


if __name__ == "__main__":
    sys.exit(main())
