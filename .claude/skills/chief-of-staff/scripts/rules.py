#!/usr/bin/env python3
# /// script
# requires-python = ">=3.11"
# dependencies = ["pyyaml"]
# ///
"""Typed rule ledger (`rules.yml`) with read-time expiry and mechanical pruning.

Manages standing rules across a coordinator root (`<home>/rules.yml`) and optional
project-scoped ledgers (`<home>/projects/<scope>/rules.yml`), inherited at read time
rather than copy-pasted across boards.

    uv run rules.py check [--home <dir>] [--now <iso>] [--max-ttl-days <n>] [--json]
    uv run rules.py active --scope <scope> [--home <dir>] [--now <iso>] [--json]
    uv run rules.py prune [--home <dir>] [--dry-run] [--now <iso>] [--archive <path>]
                          [--no-forge] [--stale-days <n>] [--board <path>] [--json]
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
import cos_values

try:
    import yaml
except ImportError:
    sys.exit(
        f"{Path(sys.argv[0]).name} needs PyYAML: run it with `uv run {sys.argv[0]}`, which installs it"
    )

FILE_NAME = "rules.yml"
RULES_LOCK_NAME = ".rules.lock"
VALID_KINDS = ("permanent", "temporary", "workaround")
MAX_TEMPORARY_TTL_DAYS = 14
DEFAULT_STALE_PERMANENT_DAYS = 60

ID_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")
SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
GH_REF_RE = re.compile(r"^([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)#([1-9]\d*)$")
UNTIL_CLOSED_STRUCTURED_RE = re.compile(r"^(check|condition)\s*:\s*(.+)$", re.IGNORECASE)
UNTIL_CLOSED_PLACEHOLDERS = frozenset(
    {
        "tbd",
        "todo",
        "n/a",
        "na",
        "none",
        "null",
        "unknown",
        "pending",
        "fixme",
        "fix",
        "?",
        "-",
        "...",
        "later",
        "soon",
    }
)
ISO_DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
EMBEDDED_DATE_RE = re.compile(r"(?<!\d)(\d{4}-\d{2}-\d{2})(?!\d)")

ALLOWED_KEYS = frozenset(
    {
        "id",
        "scope",
        "kind",
        "rule",
        "source",
        "expires",
        "until_closed",
        "supersedes",
        "confirmed_at",
        "ttl_override",
    }
)

BOARD_RULES_SECTION_RE = re.compile(
    r"^##\s+(?:Standing decisions|Standing rules|Rules)[^\n]*\n(.*?)(?=^##\s+|\Z)",
    re.MULTILINE | re.DOTALL | re.IGNORECASE,
)
BOARD_BULLET_RE = re.compile(r"^\s*[-*]\s+(.+?)\s*$")
RULES_POINTER_RE = re.compile(r"\brules\.yml\b|\brules\.py\b", re.IGNORECASE)

ForgeChecker = Callable[[str], str | None]


def _utc_now(now: dt.datetime | str | None = None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.UTC)
    if isinstance(now, dt.datetime):
        if now.tzinfo is None:
            raise ValueError("now must be timezone-aware UTC")
        return now.astimezone(dt.UTC)
    parsed = parse_utc_timestamp(now)
    if parsed is None:
        raise ValueError(f"invalid --now timestamp: {now!r}")
    return parsed


def parse_utc_timestamp(value: Any) -> dt.datetime | None:
    """Parse a full UTC ISO-8601 timestamp into a timezone-aware UTC datetime.

    Date-only values (``YYYY-MM-DD`` / ``datetime.date``) and naive datetimes
    (missing timezone / ``Z``) are rejected. Subsecond precision is preserved.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return None
        return value.astimezone(dt.UTC)
    if isinstance(value, dt.date):
        return None
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or ISO_DATE_ONLY_RE.match(raw):
        return None
    if "T" not in raw and "t" not in raw and " " not in raw:
        return None
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(dt.UTC)


def parse_utc_date(value: Any) -> dt.date | None:
    """Parse a date or UTC ISO-8601 timestamp into a UTC ``datetime.date``."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return None
        return value.astimezone(dt.UTC).date()
    if isinstance(value, dt.date):
        return value
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw:
        return None
    if ISO_DATE_ONLY_RE.match(raw):
        try:
            return dt.date.fromisoformat(raw)
        except ValueError:
            return None
    ts = parse_utc_timestamp(raw)
    return ts.date() if ts is not None else None


def extract_source_date(source: str) -> dt.date | None:
    """Extract the first YYYY-MM-DD date from a ``source`` provenance string, if any."""
    m = EMBEDDED_DATE_RE.search(source)
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def _iso_z(ts: dt.datetime) -> str:
    utc = ts.astimezone(dt.UTC)
    if utc.microsecond:
        frac = f"{utc.microsecond:06d}".rstrip("0")
        return utc.strftime("%Y-%m-%dT%H:%M:%S") + f".{frac}Z"
    return utc.strftime("%Y-%m-%dT%H:%M:%SZ")


def _normalize_source(value: Any) -> str | None:
    """Normalize provenance ``source`` (accepting unquoted YAML UTC datetimes/dates)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return None
        return _iso_z(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str):
        cleaned = value.strip()
        return cleaned or None
    return None


def _normalize_confirmed_at(value: Any) -> str | None:
    """Normalize ``confirmed_at`` to YYYY-MM-DD (for dates) or ISO-8601 UTC string (for timestamps)."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, dt.datetime):
        if value.tzinfo is None:
            return None
        return _iso_z(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, str):
        raw = value.strip()
        if not raw:
            return None
        if ISO_DATE_ONLY_RE.match(raw):
            try:
                return dt.date.fromisoformat(raw).isoformat()
            except ValueError:
                return None
        ts = parse_utc_timestamp(raw)
        return _iso_z(ts) if ts is not None else None
    return None


def validate_until_closed(value: Any) -> tuple[str | None, str | None]:
    """Validate workaround ``until_closed``: accepts ``owner/repo#N``, ``check: <cmd>``, or ``condition: <desc>``."""
    if not isinstance(value, str) or not value.strip():
        return (
            None,
            "required owner/repo#N, 'check: <cmd>', or 'condition: <description>' for workarounds",
        )
    cleaned = value.strip()
    if cleaned.lower() in UNTIL_CLOSED_PLACEHOLDERS:
        return None, f"placeholder {cleaned!r} is not a checkable condition"
    if GH_REF_RE.match(cleaned):
        return cleaned, None
    m = UNTIL_CLOSED_STRUCTURED_RE.match(cleaned)
    if m:
        prefix, body = m.group(1).lower(), m.group(2).strip()
        if not body or body.lower() in UNTIL_CLOSED_PLACEHOLDERS:
            return (
                None,
                f"'{prefix}:' condition must specify a concrete checkable target (got {body!r})",
            )
        return f"{prefix}: {body}", None
    if "#" in cleaned or "/" in cleaned:
        return (
            None,
            f"malformed GitHub ref {cleaned!r} (expected owner/repo#N, 'check: <cmd>', or 'condition: <description>')",
        )
    return (
        None,
        f"uncheckable until_closed {cleaned!r} (expected owner/repo#N, 'check: <cmd>', or 'condition: <description>')",
    )


def detect_coordinator_home(start: Path | None = None) -> Path:
    """Return coordinator root, auto-detecting ``../..`` when invoked inside ``projects/<name>``."""
    cwd = (start or Path.cwd()).resolve()
    for candidate in (cwd, *cwd.parents):
        if candidate.parent.name == "projects" and candidate.parent.parent != candidate.parent:
            root = candidate.parent.parent
            if any(
                (root / marker).is_file() for marker in (FILE_NAME, "cos.yml", "cos-values.yml")
            ):
                return root
    return cwd


def is_rule_active(rule: dict[str, Any], now: dt.datetime) -> bool:
    """Shared read-time active predicate: a rule is active iff it has not expired at *now*."""
    if "expires" in rule:
        exp_dt = parse_utc_timestamp(rule["expires"])
        if exp_dt is not None and exp_dt <= now:
            return False
    return True


def scopes_overlap(scope_a: str, scope_b: str) -> bool:
    """Return True when two rule scopes overlap (``global`` overlaps every scope)."""
    return scope_a == "global" or scope_b == "global" or scope_a == scope_b


def discover_rule_files(home: Path) -> list[tuple[Path, str | None]]:
    """Return ``[(path, expected_scope), ...]`` for root + ``projects/*/rules.yml``."""
    root = home.resolve()
    found: list[tuple[Path, str | None]] = []
    root_file = root / FILE_NAME
    if root_file.is_file():
        found.append((root_file, None))
    projects_dir = root / "projects"
    if projects_dir.is_dir():
        for candidate in sorted(projects_dir.glob(f"*/{FILE_NAME}")):
            if candidate.is_file():
                found.append((candidate, candidate.parent.name))
    return found


def has_rules(home: Path) -> bool:
    """Return True when at least one ``rules.yml`` exists under *home*."""
    return bool(discover_rule_files(home))


def _load_yaml_entries(path: Path) -> tuple[list[Any], str, dict[str, Any] | None]:
    """Load raw rule entries from *path*.

    Returns ``(entries, container_kind, wrapper_dict_or_None)`` where ``container_kind``
    is ``"dict"`` (``rules: [...]``) or ``"list"`` (bare YAML list).
    """
    raw_text = path.read_text(encoding="utf-8")
    data = yaml.safe_load(raw_text)
    if data is None:
        return [], "dict", {"rules": []}
    if isinstance(data, list):
        return data, "list", None
    if isinstance(data, dict):
        if not data:
            return [], "dict", {"rules": []}
        if "rules" not in data:
            keys = ", ".join(sorted(str(k) for k in data))
            raise ValueError(f"{path}: top-level mapping must contain 'rules:' key (got: {keys})")
        rules = data["rules"]
        if rules is None:
            return [], "dict", dict(data)
        if not isinstance(rules, list):
            raise TypeError(f"{path}: 'rules' must be a list")
        return rules, "dict", dict(data)
    raise TypeError(f"{path}: expected a mapping with 'rules:' or a YAML list")


def _atomic_write_yaml(path: Path, payload: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else 0o644
    text = yaml.safe_dump(payload, sort_keys=False, allow_unicode=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


@contextlib.contextmanager
def rules_lock(home: Path) -> Iterator[None]:
    """Acquire the shared exclusive advisory lock protecting rule ledgers under *home*."""
    lock_path = home.resolve() / RULES_LOCK_NAME
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def validate_rule(
    raw: Any,
    *,
    idx: int,
    file_label: str = FILE_NAME,
    expected_scope: str | None = None,
    now: dt.datetime | None = None,
    max_ttl_days: int = MAX_TEMPORARY_TTL_DAYS,
) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate and normalize one rule entry. Returns ``(normalized_or_None, errors)``."""
    loc = f"{file_label}:rules[{idx}]"
    if not isinstance(raw, dict):
        return None, [f"{loc}: must be a mapping"]

    errors: list[str] = []
    rid = raw.get("id")
    if not isinstance(rid, str) or not ID_RE.match(rid):
        errors.append(f"{loc}.id: must be a kebab-case string matching {ID_RE.pattern}")
        label = loc
    else:
        label = f"{file_label}:{rid}"

    unknown = sorted(str(k) for k in set(raw) - ALLOWED_KEYS)
    if unknown:
        errors.append(f"{label}: unknown key(s): {', '.join(unknown)}")

    scope = raw.get("scope")
    if not isinstance(scope, str) or not SCOPE_RE.match(scope):
        errors.append(f"{label}.scope: must be 'global' or a valid project/manager name")
    elif expected_scope is not None and scope != expected_scope:
        errors.append(f"{label}.scope: expected {expected_scope!r} in project file, got {scope!r}")

    kind = raw.get("kind")
    if not isinstance(kind, str) or kind not in VALID_KINDS:
        errors.append(f"{label}.kind: must be one of {', '.join(VALID_KINDS)} (got {kind!r})")

    rule_text = raw.get("rule")
    if not isinstance(rule_text, str) or not rule_text.strip():
        errors.append(f"{label}.rule: must be a non-empty string")

    source_norm = _normalize_source(raw.get("source"))
    if source_norm is None:
        errors.append(f"{label}.source: required provenance (non-empty string or UTC timestamp)")

    ttl_override = raw.get("ttl_override")
    if ttl_override is not None and (not isinstance(ttl_override, str) or not ttl_override.strip()):
        errors.append(f"{label}.ttl_override: must be a non-empty string")

    expires_raw = raw.get("expires")
    expires_dt: dt.datetime | None = None
    if kind == "temporary":
        if expires_raw is None:
            errors.append(f"{label}.expires: required UTC ISO-8601 timestamp for temporary rules")
        else:
            expires_dt = parse_utc_timestamp(expires_raw)
            if expires_dt is None:
                errors.append(
                    f"{label}.expires: invalid UTC ISO-8601 timestamp ({expires_raw!r}); "
                    "full UTC timestamp required (date-only values are not allowed)"
                )
            elif (
                now is not None
                and max_ttl_days > 0
                and not (isinstance(ttl_override, str) and ttl_override.strip())
                and (expires_dt - now) > dt.timedelta(days=max_ttl_days)
            ):
                days = (expires_dt - now).total_seconds() / 86400
                errors.append(
                    f"{label}.expires: TTL ({days:.1f}d) exceeds max {max_ttl_days}d for "
                    "temporary rules; shorten expires or set ttl_override"
                )
    elif expires_raw is not None:
        if kind == "permanent":
            errors.append(f"{label}.expires: permanent rules must not set expires")
        else:
            expires_dt = parse_utc_timestamp(expires_raw)
            if expires_dt is None:
                errors.append(
                    f"{label}.expires: invalid UTC ISO-8601 timestamp ({expires_raw!r}); "
                    "full UTC timestamp required (date-only values are not allowed)"
                )

    until_closed_raw = raw.get("until_closed")
    until_closed_norm: str | None = None
    if kind == "workaround":
        until_closed_norm, uc_err = validate_until_closed(until_closed_raw)
        if uc_err is not None:
            errors.append(f"{label}.until_closed: {uc_err}")
    elif until_closed_raw is not None:
        errors.append(f"{label}.until_closed: only valid on workaround rules")

    supersedes_raw = raw.get("supersedes")
    supersedes: list[str] = []
    if supersedes_raw is not None:
        if not isinstance(supersedes_raw, list) or not all(
            isinstance(x, str) and ID_RE.match(x) for x in supersedes_raw
        ):
            errors.append(f"{label}.supersedes: must be a list of kebab-case rule IDs")
        else:
            supersedes = list(supersedes_raw)
            if isinstance(rid, str) and rid in supersedes:
                errors.append(f"{label}.supersedes: rule cannot supersede itself")

    confirmed_raw = raw.get("confirmed_at")
    confirmed_norm: str | None = None
    if confirmed_raw is not None:
        confirmed_norm = _normalize_confirmed_at(confirmed_raw)
        if confirmed_norm is None:
            errors.append(f"{label}.confirmed_at: invalid UTC date/timestamp ({confirmed_raw!r})")

    if errors:
        return None, errors

    assert isinstance(rid, str)
    assert isinstance(scope, str)
    assert isinstance(kind, str)
    assert isinstance(rule_text, str)
    assert isinstance(source_norm, str)

    normalized: dict[str, Any] = {
        "id": rid,
        "scope": scope,
        "kind": kind,
        "rule": rule_text.strip(),
        "source": source_norm,
    }
    if expires_dt is not None:
        normalized["expires"] = _iso_z(expires_dt)
    if until_closed_norm is not None:
        normalized["until_closed"] = until_closed_norm
    if supersedes:
        normalized["supersedes"] = supersedes
    if confirmed_norm is not None:
        normalized["confirmed_at"] = confirmed_norm
    if isinstance(ttl_override, str) and ttl_override.strip():
        normalized["ttl_override"] = ttl_override.strip()
    return normalized, []


def find_supersedes_conflicts(
    all_rules: list[tuple[str, dict[str, Any]]],
    now: dt.datetime,
) -> list[str]:
    """Return unresolved active overlapping-scope ``supersedes`` conflict errors."""
    errors: list[str] = []
    active_by_id: dict[str, tuple[str, dict[str, Any]]] = {}
    for rel, rule in all_rules:
        if is_rule_active(rule, now) and rule["id"] not in active_by_id:
            active_by_id[rule["id"]] = (rel, rule)

    for rel, rule in all_rules:
        if not is_rule_active(rule, now):
            continue
        for old_id in rule.get("supersedes", ()):
            target = active_by_id.get(old_id)
            if target is not None:
                old_rel, old_rule = target
                if scopes_overlap(rule["scope"], old_rule["scope"]):
                    errors.append(
                        f"{rel}:{rule['id']}: unresolved supersedes conflict — "
                        f"{old_id!r} is still active in {old_rel}"
                    )
    return errors


def check_home(
    home: Path,
    *,
    now: dt.datetime | str | None = None,
    max_ttl_days: int = MAX_TEMPORARY_TTL_DAYS,
) -> dict[str, Any]:
    """Validate all root + project ``rules.yml`` files under *home*."""
    now_dt = _utc_now(now)
    root = home.resolve()
    files = discover_rule_files(root)
    errors: list[str] = []
    all_rules: list[tuple[str, dict[str, Any]]] = []
    seen_ids: dict[str, str] = {}

    for path, expected_scope in files:
        rel = str(path.relative_to(root))
        try:
            entries, _, _ = _load_yaml_entries(path)
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            errors.append(f"{rel}: failed to read YAML: {exc}")
            continue

        for idx, raw in enumerate(entries):
            norm, rule_errors = validate_rule(
                raw,
                idx=idx,
                file_label=rel,
                expected_scope=expected_scope,
                now=now_dt,
                max_ttl_days=max_ttl_days,
            )
            if rule_errors:
                errors.extend(rule_errors)
                continue
            assert norm is not None
            rid = norm["id"]
            if rid in seen_ids:
                errors.append(
                    f"{rel}:{rid}: duplicate rule id (already defined in {seen_ids[rid]})"
                )
            else:
                seen_ids[rid] = rel
            all_rules.append((rel, norm))

    errors.extend(find_supersedes_conflicts(all_rules, now_dt))

    return {
        "ok": not errors,
        "files": [str(p.relative_to(root)) for p, _ in files],
        "rules_count": len(all_rules),
        "errors": errors,
    }


def list_rules(
    home: Path,
    *,
    scope: str | None = None,
    now: dt.datetime | str | None = None,
) -> dict[str, Any]:
    """List all parsed rules under *home* (optionally filtered to *scope*) plus lint errors."""
    if scope is not None and not SCOPE_RE.match(scope):
        raise ValueError(f"invalid scope: {scope!r}")
    now_dt = _utc_now(now)
    root = home.resolve()
    files = discover_rule_files(root)
    rules_out: list[dict[str, Any]] = []
    errors: list[str] = []

    for path, expected_scope in files:
        rel = str(path.relative_to(root))
        try:
            entries, _, _ = _load_yaml_entries(path)
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            errors.append(f"{rel}: failed to read YAML: {exc}")
            continue
        for idx, raw in enumerate(entries):
            norm, rule_errors = validate_rule(
                raw, idx=idx, file_label=rel, expected_scope=expected_scope, now=now_dt
            )
            if rule_errors:
                errors.extend(rule_errors)
                continue
            assert norm is not None
            if scope is None or norm["scope"] == scope:
                rules_out.append({**norm, "file": rel, "active": is_rule_active(norm, now_dt)})

    return {
        "files": [str(p.relative_to(root)) for p, _ in files],
        "rules": rules_out,
        "errors": errors,
    }


def active_rules(
    home: Path,
    *,
    scope: str,
    now: dt.datetime | str | None = None,
) -> list[dict[str, Any]]:
    """Return inherited active rules (``global`` + *scope*) with read-time expiry filtering."""
    if not isinstance(scope, str) or not SCOPE_RE.match(scope):
        raise ValueError(f"invalid scope: {scope!r}")
    now_dt = _utc_now(now)
    root = home.resolve()

    candidates: list[tuple[Path, str | None]] = []
    root_file = root / FILE_NAME
    if root_file.is_file():
        candidates.append((root_file, None))
    if scope != "global":
        proj_file = root / "projects" / scope / FILE_NAME
        if proj_file.is_file():
            candidates.append((proj_file, scope))

    global_rules: list[dict[str, Any]] = []
    scoped_rules: list[dict[str, Any]] = []

    for path, expected_scope in candidates:
        rel = str(path.relative_to(root))
        entries, _, _ = _load_yaml_entries(path)
        for idx, raw in enumerate(entries):
            # Read-time active lookup does not enforce max_ttl_days so existing rules still read;
            # schema/TTL enforcement belongs to `check`.
            norm, rule_errors = validate_rule(
                raw, idx=idx, file_label=rel, expected_scope=expected_scope, now=None
            )
            if rule_errors or norm is None:
                continue
            r_scope = norm["scope"]
            if r_scope != "global" and r_scope != scope:
                continue
            if not is_rule_active(norm, now_dt):
                continue
            if r_scope == "global":
                global_rules.append(norm)
            else:
                scoped_rules.append(norm)

    combined = global_rules + scoped_rules
    superseded_ids = {old_id for r in combined for old_id in r.get("supersedes", ())}
    return [r for r in combined if r["id"] not in superseded_ids]


def _gh_issue_state(ref: str) -> str:
    """Query GitHub issue/PR state via ``gh api`` for an ``owner/repo#N`` reference."""
    m = GH_REF_RE.match(ref.strip())
    if not m:
        raise ValueError(f"not a GitHub ref: {ref!r}")
    repo, number = m.group(1), m.group(2)
    r = subprocess.run(
        ["gh", "api", f"repos/{repo}/issues/{number}", "--jq", ".state"],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip() or f"gh api exited {r.returncode}")
    state = r.stdout.strip().lower()
    if not state:
        raise RuntimeError(f"empty state returned for {ref}")
    return state


def check_board_sprawl(board_path: Path) -> list[str]:
    """Flag untyped standing-rule bullets creeping back into ``board.md``."""
    if not board_path.is_file():
        return []
    text = board_path.read_text(encoding="utf-8")
    findings: list[str] = []
    for match in BOARD_RULES_SECTION_RE.finditer(text):
        section_body = match.group(1)
        for line in section_body.splitlines():
            bm = BOARD_BULLET_RE.match(line)
            if not bm:
                continue
            bullet = bm.group(1).strip()
            if not bullet or bullet.lower() in ("none", "n/a", "-"):
                continue
            if RULES_POINTER_RE.search(bullet):
                continue
            preview = bullet if len(bullet) <= 80 else bullet[:77] + "..."
            findings.append(
                f"{board_path.name}: untyped standing rule on board (move to rules.yml): {preview}"
            )
    return findings


def resolve_board_path(
    home: Path,
    board: Path | None = None,
    *,
    configured_board: Path | None = None,
) -> Path | None:
    """Resolve the board path to scan for rule sprawl, falling back to ``<home>/board.md``."""
    if board is not None:
        return board.expanduser()
    if configured_board is not None:
        candidate = configured_board.expanduser()
        if candidate.is_file():
            return candidate
    else:
        try:
            values = cos_values.load(home=home)
            configured = values.path("board")
            if configured.is_file():
                return configured
        except cos_values.ValuesError:
            pass
    fallback = home / "board.md"
    return fallback if fallback.is_file() else None


def _resolve_board_path(home: Path, board: Path | None) -> Path | None:
    return resolve_board_path(home, board)


def resolve_decisions_path(
    home: Path,
    decisions_file: Path | None = None,
) -> Path | None:
    """Resolve configured ``decisions.file`` under *home*, returning None when unconfigured."""
    if decisions_file is not None:
        return decisions_file.expanduser()
    try:
        values = cos_values.load(home=home)
        if values.is_set("decisions.file"):
            return values.path("decisions.file")
    except cos_values.ValuesError:
        pass
    return None


_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")


def _sanitize_decision_text(text: str) -> str:
    """Collapse control characters and whitespace runs into single spaces for JSONL fields."""
    return " ".join(_CONTROL_CHAR_RE.sub(" ", text).split())


def emit_policy_decision(
    decisions_path: Path | None,
    *,
    scope: str,
    summary: str,
    why: str,
    undo: str,
    actor: str = "cos",
    refs: Iterable[str] = (),
    now: dt.datetime | str | None = None,
) -> Any:
    """Emit a ``kind='policy'`` decision-log entry when *decisions_path* is configured."""
    if decisions_path is None:
        return None
    import decisions as _decisions

    ts_str = _iso_z(_utc_now(now)) if now is not None else None
    clean_refs = [c for r in refs if (c := _sanitize_decision_text(str(r)))]
    return _decisions.append(
        decisions_path,
        what=_sanitize_decision_text(summary),
        why=_sanitize_decision_text(why),
        undo=_sanitize_decision_text(undo),
        actor=actor,
        scope=scope,
        kind="policy",
        refs=clean_refs,
        now=ts_str,
    )


def _load_archive_rules(archive_path: Path) -> list[dict[str, Any]]:
    """Validate an existing archive destination and return its archived rule list."""
    if archive_path.exists():
        if archive_path.is_dir():
            raise IsADirectoryError(f"{archive_path}: archive destination is a directory")
        loaded = yaml.safe_load(archive_path.read_text(encoding="utf-8"))
        if loaded is None:
            return []
        if isinstance(loaded, list):
            return list(loaded)
        if isinstance(loaded, dict):
            if not loaded:
                return []
            if "rules" not in loaded:
                keys = ", ".join(sorted(str(k) for k in loaded))
                raise ValueError(
                    f"{archive_path}: unexpected archive YAML shape (missing 'rules:' key; got: {keys})"
                )
            rules_val = loaded["rules"]
            if rules_val is None:
                return []
            if not isinstance(rules_val, list):
                raise TypeError(f"{archive_path}: archive 'rules' must be a list")
            return list(rules_val)
        raise ValueError(
            f"{archive_path}: unexpected archive YAML shape (expected mapping with 'rules:' or list)"
        )
    return []


_ARCHIVE_METADATA_KEYS = frozenset(
    {"archived_at", "archive_reason", "archived_reason", "archived_from"}
)


def _normalize_fingerprint_value(value: Any) -> Any:
    if isinstance(value, dt.datetime):
        return _iso_z(value) if value.tzinfo is not None else value.isoformat()
    if isinstance(value, dt.date):
        return value.isoformat()
    if isinstance(value, list):
        return [_normalize_fingerprint_value(v) for v in value]
    if isinstance(value, dict):
        return {str(k): _normalize_fingerprint_value(v) for k, v in sorted(value.items())}
    return value


def _archive_fingerprint(entry: Any) -> str | None:
    """Canonical fingerprint of a rule's content and provenance, ignoring archive metadata."""
    if not isinstance(entry, dict):
        return None
    filtered = {
        str(k): _normalize_fingerprint_value(v)
        for k, v in entry.items()
        if k not in _ARCHIVE_METADATA_KEYS and v is not None
    }
    return json.dumps(filtered, sort_keys=True, separators=(",", ":"))


def _append_archive(
    archive_path: Path,
    archived_entries: list[dict[str, Any]],
    *,
    home: Path,
    files: list[tuple[Path, str | None]] | None = None,
    forbidden_paths: Iterable[Path] = (),
) -> None:
    resolved_home = home.resolve(strict=False)
    live_files = files if files is not None else discover_rule_files(resolved_home)
    _assert_archive_not_live_ledger(
        archive_path, resolved_home, live_files, forbidden_paths=forbidden_paths
    )
    existing_rules = _load_archive_rules(archive_path)
    seen_fingerprints = {fp for r in existing_rules if (fp := _archive_fingerprint(r)) is not None}
    for entry in archived_entries:
        fp = _archive_fingerprint(entry)
        if fp is not None and fp in seen_fingerprints:
            continue
        existing_rules.append(entry)
        if fp is not None:
            seen_fingerprints.add(fp)
    _atomic_write_yaml(archive_path, {"rules": existing_rules})


def _assert_archive_not_live_ledger(
    archive_path: Path,
    home: Path,
    files: list[tuple[Path, str | None]],
    *,
    forbidden_paths: Iterable[Path] = (),
) -> None:
    """Refuse to write an archive over any live or reserved ``rules.yml`` ledger path."""
    resolved_home = home.resolve(strict=False)
    resolved_target = archive_path.resolve(strict=False)
    live_paths: set[Path] = {
        (resolved_home / FILE_NAME).resolve(strict=False),
        *(path.resolve(strict=False) for path, _ in files),
        *(path.resolve(strict=False) for path in forbidden_paths),
    }
    projects_dir = resolved_home / "projects"
    projects_root = projects_dir.resolve(strict=False)
    if projects_dir.is_dir():
        with os.scandir(projects_dir) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=True) or entry.is_symlink():
                    entry_path = Path(entry.path)
                    live_paths.add((entry_path / FILE_NAME).resolve(strict=False))
                    live_paths.add(entry_path.resolve(strict=False) / FILE_NAME)
    is_reserved_project_ledger = (
        resolved_target.name == FILE_NAME
        and resolved_target.parent != projects_root
        and resolved_target.parent.parent == projects_root
    )
    if resolved_target in live_paths or is_reserved_project_ledger:
        raise ValueError(
            f"{archive_path}: archive destination resolves to live rules ledger ({resolved_target})"
        )


def prune_home(
    home: Path,
    *,
    now: dt.datetime | str | None = None,
    dry_run: bool = False,
    archive_path: Path | None = None,
    no_forge: bool = False,
    forge_checker: ForgeChecker | None = None,
    stale_days: int = DEFAULT_STALE_PERMANENT_DAYS,
    board: Path | None = None,
    configured_board: Path | None = None,
    decisions_file: Path | None = None,
    actor: str = "cos",
) -> dict[str, Any]:
    """Archive expired temporary rules and closed workarounds; surface stale permanent rules and board sprawl."""
    now_dt = _utc_now(now)
    root = home.resolve()
    initial_files = discover_rule_files(root)
    checker = forge_checker or _gh_issue_state
    forge_cache: dict[str, str] = {}
    forge_errors: list[str] = []

    target_archive = (
        archive_path.expanduser()
        if archive_path is not None
        else root / "archive" / f"rules-{now_dt.date().isoformat()}.yml"
    )
    _assert_archive_not_live_ledger(
        target_archive,
        root,
        initial_files,
        forbidden_paths=(path for path, _ in initial_files),
    )

    # Phase 1: perform any forge lookups outside the lock so concurrent writers are not blocked
    # on network I/O and cannot deadlock if a callback invokes cos_rules_update.
    if not no_forge:
        for path, expected_scope in initial_files:
            rel = str(path.relative_to(root))
            try:
                entries, _, _ = _load_yaml_entries(path)
            except (OSError, ValueError, TypeError, yaml.YAMLError):
                continue
            for idx, raw in enumerate(entries):
                norm, rule_errors = validate_rule(
                    raw, idx=idx, file_label=rel, expected_scope=expected_scope, now=None
                )
                if rule_errors or norm is None or norm["kind"] != "workaround":
                    continue
                if "expires" in norm and not is_rule_active(norm, now_dt):
                    continue
                until_closed = norm.get("until_closed", "")
                if GH_REF_RE.match(until_closed) and until_closed not in forge_cache:
                    try:
                        state = checker(until_closed)
                        forge_cache[until_closed] = (state or "").strip().lower()
                    except (
                        RuntimeError,
                        OSError,
                        ValueError,
                        subprocess.TimeoutExpired,
                    ) as exc:
                        forge_errors.append(f"{until_closed} ({exc})")
                        forge_cache[until_closed] = ""

    def _evaluate_files(
        current_files: list[tuple[Path, str | None]],
    ) -> tuple[
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[dict[str, Any]],
        list[str],
        list[tuple[Path, str, dict[str, Any] | None, list[Any]]],
    ]:
        archived_summary: list[dict[str, Any]] = []
        archived_records: list[dict[str, Any]] = []
        stale_permanent: list[dict[str, Any]] = []
        read_errors: list[str] = []
        pending_writes: list[tuple[Path, str, dict[str, Any] | None, list[Any]]] = []

        for path, expected_scope in current_files:
            rel = str(path.relative_to(root))
            try:
                entries, container_kind, wrapper = _load_yaml_entries(path)
            except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
                read_errors.append(f"{rel} ({exc})")
                continue

            kept: list[Any] = []
            changed = False

            for idx, raw in enumerate(entries):
                norm, rule_errors = validate_rule(
                    raw, idx=idx, file_label=rel, expected_scope=expected_scope, now=None
                )
                if rule_errors or norm is None:
                    kept.append(raw)
                    continue

                kind = norm["kind"]
                archive_reason: str | None = None

                if kind == "temporary" and "expires" in norm:
                    if not is_rule_active(norm, now_dt):
                        archive_reason = f"expired ({norm['expires']})"
                elif kind == "workaround":
                    until_closed = norm.get("until_closed", "")
                    if "expires" in norm and not is_rule_active(norm, now_dt):
                        archive_reason = f"expired ({norm['expires']})"
                    if (
                        archive_reason is None
                        and not no_forge
                        and GH_REF_RE.match(until_closed)
                        and forge_cache.get(until_closed) in ("closed", "merged")
                    ):
                        archive_reason = (
                            f"until_closed resolved ({until_closed} is {forge_cache[until_closed]})"
                        )
                elif kind == "permanent":
                    ref_date = parse_utc_date(norm.get("confirmed_at")) or extract_source_date(
                        norm.get("source", "")
                    )
                    if ref_date is not None:
                        age_days = (now_dt.date() - ref_date).days
                        if age_days >= stale_days:
                            stale_permanent.append(
                                {
                                    "id": norm["id"],
                                    "scope": norm["scope"],
                                    "age_days": age_days,
                                    "last_confirmed": ref_date.isoformat(),
                                    "rule": norm["rule"],
                                    "file": rel,
                                }
                            )

                if archive_reason is not None:
                    changed = True
                    archived_summary.append(
                        {
                            "id": norm["id"],
                            "scope": norm["scope"],
                            "kind": kind,
                            "reason": archive_reason,
                            "file": rel,
                        }
                    )
                    archived_records.append(
                        {
                            **norm,
                            "archived_at": _iso_z(now_dt),
                            "archive_reason": archive_reason,
                            "archived_from": rel,
                        }
                    )
                else:
                    kept.append(raw)

            if changed:
                pending_writes.append((path, container_kind, wrapper, kept))

        return archived_summary, archived_records, stale_permanent, read_errors, pending_writes

    # Phase 2: under the shared lock, re-discover, re-read, and re-validate live ledgers before
    # persisting the archive and updated ledgers so concurrent cos_rules_update writes survive.
    if dry_run:
        archived_summary, archived_records, stale_permanent, read_errors, _ = _evaluate_files(
            initial_files
        )
    else:
        with rules_lock(root):
            fresh_files = discover_rule_files(root)
            _assert_archive_not_live_ledger(
                target_archive,
                root,
                fresh_files,
                forbidden_paths=(path for path, _ in fresh_files),
            )
            (
                archived_summary,
                archived_records,
                stale_permanent,
                read_errors,
                pending_writes,
            ) = _evaluate_files(fresh_files)
            if archived_records:
                # Persist the archive atomically BEFORE removing any rules from live ledgers so a
                # bad archive destination or malformed archive YAML can never destroy the only copy.
                _append_archive(
                    target_archive,
                    archived_records,
                    home=root,
                    files=fresh_files,
                    forbidden_paths=(path for path, _, _, _ in pending_writes),
                )
                for path, container_kind, wrapper, kept in pending_writes:
                    if container_kind == "list":
                        _atomic_write_yaml(path, kept)
                    else:
                        payload = dict(wrapper or {})
                        payload["rules"] = kept
                        _atomic_write_yaml(path, payload)

    if not dry_run and archived_records:
        dec_path = resolve_decisions_path(root, decisions_file)
        if dec_path is not None:
            try:
                archive_ref = str(target_archive.resolve().relative_to(root))
            except ValueError:
                archive_ref = str(target_archive)
            for rec in archived_records:
                refs = [f"{rec['archived_from']}#{rec['id']}", archive_ref]
                uc = rec.get("until_closed")
                if isinstance(uc, str) and GH_REF_RE.match(uc):
                    refs.append(uc)
                emit_policy_decision(
                    dec_path,
                    scope=rec["scope"],
                    summary=f"Pruned rule {rec['id']} ({rec['kind']})",
                    why=rec["archive_reason"],
                    undo=f"Restore rule {rec['id']} from {archive_ref} to {rec['archived_from']}",
                    actor=actor,
                    refs=refs,
                    now=now_dt,
                )

    not_reached = [*forge_errors, *read_errors]
    board_path = resolve_board_path(root, board, configured_board=configured_board)
    board_sprawl = check_board_sprawl(board_path) if board_path is not None else []

    return {
        "dry_run": dry_run,
        "archive_file": str(target_archive) if archived_records else None,
        "archived": archived_summary,
        "stale_permanent": stale_permanent,
        "board_sprawl": board_sprawl,
        "not_reached": not_reached,
    }


# CLI -------------------------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    shared = argparse.ArgumentParser(add_help=False)
    shared.add_argument(
        "--home",
        default=argparse.SUPPRESS,
        help="coordinator home directory holding rules.yml (default: auto-detect from CWD)",
    )
    shared.add_argument(
        "--now",
        default=argparse.SUPPRESS,
        help="override current UTC ISO-8601 time (for deterministic checks/tests)",
    )
    shared.add_argument(
        "--json", action="store_true", default=argparse.SUPPRESS, help="output JSON"
    )

    ap = argparse.ArgumentParser(
        description="Typed rule ledger (rules.yml) linter, reader, and pruner."
    )
    ap.add_argument("--home", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--now", default=None, help=argparse.SUPPRESS)
    ap.add_argument("--json", action="store_true", default=False, help=argparse.SUPPRESS)

    sub = ap.add_subparsers(dest="cmd", required=True)

    p_check = sub.add_parser(
        "check", parents=[shared], help="validate root + project rules.yml schema and conflicts"
    )
    p_check.add_argument(
        "--max-ttl-days",
        type=int,
        default=MAX_TEMPORARY_TTL_DAYS,
        help=f"maximum TTL in days for temporary rules without ttl_override (default {MAX_TEMPORARY_TTL_DAYS})",
    )

    p_active = sub.add_parser(
        "active",
        parents=[shared],
        help="show inherited active rules (global + scope) with read-time expiry filtering",
    )
    p_active.add_argument("--scope", required=True, help="project/manager scope or 'global'")

    p_prune = sub.add_parser(
        "prune",
        parents=[shared],
        help="archive expired temporary rules and closed workarounds; flag stale permanent rules and board sprawl",
    )
    p_prune.add_argument("--dry-run", action="store_true", help="report changes without writing")
    p_prune.add_argument(
        "--archive",
        default=None,
        help="archive file path (default: <home>/archive/rules-<UTC-date>.yml)",
    )
    p_prune.add_argument(
        "--no-forge",
        action="store_true",
        help="skip GitHub issue/PR lookups for workaround until_closed refs",
    )
    p_prune.add_argument(
        "--stale-days",
        type=int,
        default=DEFAULT_STALE_PERMANENT_DAYS,
        help=f"days before a permanent rule is surfaced for review (default {DEFAULT_STALE_PERMANENT_DAYS})",
    )
    p_prune.add_argument(
        "--board",
        default=None,
        help="board.md path to check for untyped standing-rule sprawl",
    )
    p_prune.add_argument(
        "--decisions-file",
        default=None,
        help="optional decisions log path to emit kind=policy entries on prune (default: configured decisions.file if set)",
    )
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    home = Path(args.home).expanduser() if args.home else detect_coordinator_home()

    try:
        now_dt = _utc_now(args.now)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    if args.cmd == "check":
        res = check_home(home, now=now_dt, max_ttl_days=args.max_ttl_days)
        if args.json:
            print(json.dumps(res, indent=2))
        elif res["ok"]:
            if not res["files"]:
                print("ok: no rules.yml found")
            else:
                print(f"ok: {res['rules_count']} rule(s) across {len(res['files'])} file(s)")
        else:
            for err in res["errors"]:
                print(f"error: {err}", file=sys.stderr)
        return 0 if res["ok"] else 1

    if args.cmd == "active":
        try:
            rules = active_rules(home, scope=args.scope, now=now_dt)
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps({"scope": args.scope, "rules": rules}, indent=2))
        elif not rules:
            print(f"no active rules for scope {args.scope!r}")
        else:
            for r in rules:
                meta = [r["scope"], r["kind"]]
                if "expires" in r:
                    meta.append(f"expires {r['expires']}")
                if "until_closed" in r:
                    meta.append(f"until_closed {r['until_closed']}")
                print(f"- [{r['id']}] ({', '.join(meta)}): {r['rule']}")
        return 0

    if args.cmd == "prune":
        try:
            res = prune_home(
                home,
                now=now_dt,
                dry_run=args.dry_run,
                archive_path=Path(args.archive) if args.archive else None,
                no_forge=args.no_forge,
                stale_days=args.stale_days,
                board=Path(args.board) if args.board else None,
                decisions_file=Path(args.decisions_file) if args.decisions_file else None,
            )
        except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        if args.json:
            print(json.dumps(res, indent=2))
        else:
            verb = "would archive" if res["dry_run"] else "archived"
            for item in res["archived"]:
                print(f"{verb} [{item['id']}] ({item['scope']}, {item['kind']}): {item['reason']}")
            for item in res["stale_permanent"]:
                print(
                    f"review permanent [{item['id']}] ({item['scope']}): "
                    f"last confirmed {item['last_confirmed']} ({item['age_days']}d ago) — {item['rule']}"
                )
            for item in res["board_sprawl"]:
                print(f"sprawl: {item}")
            for item in res["not_reached"]:
                print(f"not reached: {item}")
            if not (
                res["archived"]
                or res["stale_permanent"]
                or res["board_sprawl"]
                or res["not_reached"]
            ):
                print("ok: nothing to prune")
        return 0

    return 2


if __name__ == "__main__":
    sys.exit(main())
