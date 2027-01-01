#!/usr/bin/env python3
"""Backend-agnostic role routing directory and atomic takeover for coordinators.

Stores a lightweight, Git-friendly mapping of logical roles (e.g. ``cos``,
``project-a-pm``, ``project-b-pm``) to their active backend routing targets::

    {
      "schema_version": 1,
      "roles": {
        "cos": {
          "backend": "omnigent",
          "target_id": "sess-new",
          "previous_id": "sess-old",
          "updated_at": "2026-12-27T09:00:00Z"
        }
      }
    }

Works independently of Omnigent so coordinators stay functional across unstable
session IDs or alternate backends. Uses standard library only (JSON default;
optional YAML read/write when ``--file`` ends with ``.yml``/``.yaml`` and PyYAML
is installed).

CLI commands::

    role_directory.py get <role> [--file PATH] [--json]
    role_directory.py list [--file PATH] [--json]
    role_directory.py set <role> --target ID [--backend NAME] [--previous ID]
                          [--reason TEXT] [--expected-etag ETAG] [--file PATH] [--json]
    role_directory.py resolve <role:name|name> [--file PATH] [--backend NAME] [--json]
    role_directory.py takeover <role> --target NEW_ID [--backend NAME] [--board PATH | --no-board]
                               [--server URL] [--reason TEXT] [--expected-etag ETAG]
                               [--skip-rebind] [--file PATH] [--json]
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
import tempfile
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_FILE_NAME = "roles.json"
ENV_FILE_VARS = ("ROLE_DIRECTORY_FILE", "COS_ROLES_FILE")
ROLE_PREFIX = "role:"
DEFAULT_BACKEND = "omnigent"
_ROLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_NATIVE_ROLE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_UNSUPPORTED_REBIND_STATUSES = (405, 501)


def _is_native_role_slug(role_name: str) -> bool:
    """Whether *role_name* matches Omnigent's native ``role:<slug>`` validator."""
    return bool(_NATIVE_ROLE_SLUG_RE.fullmatch(role_name))


def _is_absent_rebind_route(status_code: int, body: dict[str, Any] | str) -> bool:
    """Whether an HTTP response indicates the rebind route itself is absent.

    Distinguishes a missing FastAPI route (404 with ``{"detail": "Not Found"}`` or
    plain/empty body, or 405/501) from a structured Omnigent domain rejection such as
    404 ``{"error": {"code": "not_found", "message": "Session not found"}}``.
    """
    if status_code in _UNSUPPORTED_REBIND_STATUSES:
        return True
    if status_code != 404:
        return False
    parsed: Any = body
    if isinstance(body, str):
        stripped = body.strip()
        if stripped:
            with contextlib.suppress(json.JSONDecodeError, ValueError):
                parsed = json.loads(stripped)
    if isinstance(parsed, dict):
        if parsed.get("error"):
            return False
        detail = parsed.get("detail")
        if isinstance(detail, str):
            return "session" not in detail.lower()
        return not ("code" in parsed or "session" in json.dumps(parsed).lower())
    if isinstance(parsed, str):
        lowered = parsed.lower()
        return not ("session" in lowered or ('"error"' in lowered and '"code"' in lowered))
    return False


class RoleDirectoryError(ValueError):
    """Base error for role directory operations."""


class RoleNotFoundError(RoleDirectoryError):
    """Raised when a role has no entry in the directory."""


class RoleConflictError(RoleDirectoryError):
    """Raised when optimistic etag locking fails on a role directory update."""


def _now_iso() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def normalize_role_name(raw: str) -> str:
    """Strip an optional ``role:`` prefix and validate the logical role name."""
    cleaned = raw.strip()
    if cleaned.startswith(ROLE_PREFIX):
        cleaned = cleaned[len(ROLE_PREFIX) :].strip()
    if not cleaned or not _ROLE_NAME_RE.match(cleaned) or ".." in cleaned:
        raise RoleDirectoryError(
            f"Invalid role name {raw!r} (expected alphanumeric/._-, 1-64 chars)."
        )
    return cleaned


def _validate_single_line(value: str, field: str) -> str:
    if any(ch in value for ch in ("\n", "\r", "\t")):
        raise RoleDirectoryError(f"Invalid {field}: control characters are not allowed.")
    cleaned = value.strip()
    if not cleaned:
        raise RoleDirectoryError(f"{field} must be non-empty.")
    return cleaned


def default_roles_path(start: Path | None = None) -> Path:
    """Resolve the role directory path from env vars or ``roles.json`` in *start*/cwd."""
    for env_var in ENV_FILE_VARS:
        configured = os.environ.get(env_var, "").strip()
        if configured:
            return Path(configured).expanduser().resolve()
    base = (start or Path.cwd()).resolve()
    for candidate_name in (DEFAULT_FILE_NAME, "roles.yml", "roles.yaml"):
        candidate = base / candidate_name
        if candidate.is_file():
            return candidate
    return base / DEFAULT_FILE_NAME


def _lock_path_for(target: Path) -> Path:
    candidate = f".{target.name}.lock"
    if len(candidate.encode("utf-8")) <= 255:
        return target.with_name(candidate)
    digest = hashlib.sha256(target.name.encode("utf-8")).hexdigest()[:24]
    return target.with_name(f".{digest}.lock")


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _stage_temp_text(target: Path, content: str, *, prefix: str = ".tmp.") -> Path:
    """Write and fsync *content* into a short-named temp file in *target*'s directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f"{prefix}{os.getpid()}.", dir=str(target.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise
    return tmp_path


def _cleanup_staged(*paths: Path | None) -> None:
    for path in paths:
        if path is not None:
            with contextlib.suppress(OSError):
                path.unlink()


def _atomic_write_text(target: Path, content: str, *, prefix: str = ".tmp.") -> None:
    tmp_path = _stage_temp_text(target, content, prefix=prefix)
    try:
        os.replace(tmp_path, target)
    except Exception:
        _cleanup_staged(tmp_path)
        raise


def _is_yaml_path(path: Path) -> bool:
    return path.suffix.lower() in (".yml", ".yaml")


def _parse_directory_text(raw: str, path: Path) -> dict[str, Any]:
    if not raw.strip():
        return {"schema_version": SCHEMA_VERSION, "roles": {}}
    if _is_yaml_path(path):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RoleDirectoryError(
                f"{path} is YAML, which requires PyYAML (or use a .json roles file)."
            ) from exc
        try:
            loaded = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise RoleDirectoryError(f"Malformed YAML in {path}: {exc}") from exc
    else:
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RoleDirectoryError(f"Malformed JSON in {path}: {exc}") from exc
    if loaded is None:
        return {"schema_version": SCHEMA_VERSION, "roles": {}}
    if not isinstance(loaded, dict):
        raise RoleDirectoryError(f"Role directory {path} must be a mapping.")
    raw_version = loaded.get("schema_version", SCHEMA_VERSION)
    if isinstance(raw_version, bool) or not isinstance(raw_version, int):
        raise RoleDirectoryError(
            f"Role directory {path}: invalid schema_version {raw_version!r} (expected integer)."
        )
    schema_version = raw_version
    roles = loaded.get("roles")
    if roles is None:
        # Support flat {role_name: {backend, target_id, ...}} mappings as well.
        roles = {k: v for k, v in loaded.items() if k != "schema_version" and isinstance(v, dict)}
    if not isinstance(roles, dict):
        raise RoleDirectoryError(f"Role directory {path}: 'roles' must be a mapping.")
    return {
        "schema_version": schema_version,
        "roles": dict(roles),
    }


def _serialize_directory(data: dict[str, Any], path: Path) -> str:
    payload = {
        "schema_version": SCHEMA_VERSION,
        "roles": dict(sorted(data.get("roles", {}).items())),
    }
    if _is_yaml_path(path):
        try:
            import yaml  # type: ignore[import-untyped]
        except ImportError as exc:
            raise RoleDirectoryError(
                f"{path} is YAML, which requires PyYAML (or use a .json roles file)."
            ) from exc
        return yaml.safe_dump(payload, sort_keys=True)
    return json.dumps(payload, indent=2, sort_keys=True) + "\n"


def _normalize_entry(role_name: str, entry: Any, path: Path) -> dict[str, Any]:
    if not isinstance(entry, dict):
        raise RoleDirectoryError(f"Role {role_name!r} in {path} must be a mapping.")
    raw_backend = entry.get("backend", DEFAULT_BACKEND)
    if not isinstance(raw_backend, str) or not raw_backend.strip():
        raise RoleDirectoryError(
            f"Role {role_name!r} in {path}: 'backend' must be a non-empty string."
        )
    backend = _validate_single_line(raw_backend, "backend")

    raw_target = entry.get("target_id")
    if not isinstance(raw_target, str) or not raw_target.strip():
        raise RoleDirectoryError(
            f"Role {role_name!r} in {path}: 'target_id' must be a non-empty string."
        )
    target_id = _validate_single_line(raw_target, "target_id")

    raw_prev = entry.get("previous_id")
    if raw_prev is None:
        previous_id: str | None = None
    elif isinstance(raw_prev, str) and raw_prev.strip():
        previous_id = _validate_single_line(raw_prev, "previous_id")
    else:
        raise RoleDirectoryError(
            f"Role {role_name!r} in {path}: 'previous_id' must be null or a non-empty string."
        )

    out: dict[str, Any] = {
        "backend": backend,
        "target_id": target_id,
        "previous_id": previous_id,
        "updated_at": entry.get("updated_at"),
    }
    if entry.get("reason"):
        out["reason"] = str(entry["reason"])
    return out


def _validate_roles_mapping(raw_roles: dict[Any, Any], path: Path) -> dict[str, dict[str, Any]]:
    roles: dict[str, dict[str, Any]] = {}
    for raw_k, v in raw_roles.items():
        k = str(raw_k)
        if not isinstance(raw_k, str) or not _ROLE_NAME_RE.match(k) or ".." in k:
            raise RoleDirectoryError(
                f"Invalid role name {raw_k!r} in {path} (expected alphanumeric/._-, 1-64 chars)."
            )
        roles[k] = _normalize_entry(k, v, path)
    return roles


def _safe_optional_single_line(value: Any, field: str) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        return _validate_single_line(value, field)
    except RoleDirectoryError:
        return None


def load_directory(path: Path | None = None) -> dict[str, Any]:
    """Read the role directory file, returning ``{exists, path, etag, roles}``."""
    target = (path or default_roles_path()).expanduser().resolve()
    raw = target.read_text(encoding="utf-8") if target.exists() else ""
    parsed = _parse_directory_text(raw, target)
    roles = _validate_roles_mapping(parsed["roles"], target)
    return {
        "exists": target.exists(),
        "path": str(target),
        "etag": _sha256_text(raw),
        "schema_version": parsed["schema_version"],
        "roles": roles,
    }


def get_role(role: str, *, path: Path | None = None) -> dict[str, Any]:
    """Read a single role's routing entry; raises ``RoleNotFoundError`` if absent."""
    name = normalize_role_name(role)
    directory = load_directory(path)
    entry = directory["roles"].get(name)
    if entry is None:
        raise RoleNotFoundError(f"Role {name!r} is not registered in {directory['path']}.")
    return {
        "role": name,
        "etag": directory["etag"],
        "path": directory["path"],
        **entry,
    }


def list_roles(*, path: Path | None = None) -> dict[str, Any]:
    """Return every registered role and the directory metadata."""
    return load_directory(path)


def _prepare_role_update(
    current_raw: str,
    target_path: Path,
    name: str,
    *,
    cleaned_target: str,
    cleaned_backend: str,
    cleaned_prev: str | None,
    cleaned_reason: str,
    expected_etag: str | None,
) -> tuple[dict[str, Any], str, str]:
    """Validate etag, compute the updated role entry, validate the full mapping, and serialize."""
    current_etag = _sha256_text(current_raw)
    if expected_etag is not None and expected_etag != current_etag:
        raise RoleConflictError(
            f"role directory etag mismatch: expected {expected_etag!r}, "
            f"current is {current_etag!r}. Re-read before retrying."
        )
    parsed = _parse_directory_text(current_raw, target_path)
    existing = parsed["roles"].get(name)
    resolved_prev = cleaned_prev
    if resolved_prev is None and isinstance(existing, dict):
        old_target = _safe_optional_single_line(existing.get("target_id"), "target_id")
        if old_target is not None and old_target != cleaned_target:
            resolved_prev = old_target
        else:
            resolved_prev = _safe_optional_single_line(existing.get("previous_id"), "previous_id")

    entry: dict[str, Any] = {
        "backend": cleaned_backend,
        "target_id": cleaned_target,
        "previous_id": resolved_prev,
        "updated_at": _now_iso(),
    }
    if cleaned_reason:
        entry["reason"] = cleaned_reason
    parsed["roles"][name] = entry
    _validate_roles_mapping(parsed["roles"], target_path)
    serialized = _serialize_directory(parsed, target_path)
    new_etag = _sha256_text(serialized)
    return entry, serialized, new_etag


def set_role(
    role: str,
    *,
    target_id: str,
    backend: str = DEFAULT_BACKEND,
    previous_id: str | None = None,
    reason: str = "",
    expected_etag: str | None = None,
    path: Path | None = None,
) -> dict[str, Any]:
    """Atomically create or update a role's routing entry under an exclusive lock.

    When *previous_id* is omitted and *role* already points to a different
    ``target_id``, the prior ``target_id`` is automatically preserved as
    ``previous_id``.
    """
    name = normalize_role_name(role)
    cleaned_target = _validate_single_line(target_id, "target_id")
    cleaned_backend = _validate_single_line(backend, "backend")
    cleaned_prev: str | None = None
    if previous_id is not None and previous_id.strip():
        cleaned_prev = _validate_single_line(previous_id, "previous_id")
    cleaned_reason = " ".join(reason.split())

    target_path = (path or default_roles_path()).expanduser().resolve()
    lock_path = _lock_path_for(target_path)
    with _file_lock(lock_path):
        current_raw = target_path.read_text(encoding="utf-8") if target_path.exists() else ""
        entry, serialized, new_etag = _prepare_role_update(
            current_raw,
            target_path,
            name,
            cleaned_target=cleaned_target,
            cleaned_backend=cleaned_backend,
            cleaned_prev=cleaned_prev,
            cleaned_reason=cleaned_reason,
            expected_etag=expected_etag,
        )
        _atomic_write_text(target_path, serialized, prefix=".roles.tmp.")

    return {
        "updated": True,
        "role": name,
        "etag": new_etag,
        "path": str(target_path),
        **entry,
    }


def resolve_role(
    target: str,
    *,
    path: Path | None = None,
    backend: str | None = None,
) -> dict[str, Any]:
    """Resolve ``role:<name>`` (or bare ``<name>``) through the file-based role directory."""
    name = normalize_role_name(target)
    entry = get_role(name, path=path)
    if backend and entry["backend"] != backend:
        raise RoleDirectoryError(
            f"Role {name!r} is bound to backend {entry['backend']!r}, not {backend!r}."
        )
    if not isinstance(entry.get("target_id"), str) or not entry["target_id"].strip():
        raise RoleNotFoundError(f"Role {name!r} has no active target_id in {entry['path']}.")
    return entry


# ── Board update helper for atomic takeover ──────────────────────────────────


def _prepare_board_update(
    content: str,
    *,
    role: str,
    backend: str,
    target_id: str,
    previous_id: str | None,
    updated_at: str,
) -> tuple[str, str, str]:
    """Compute the updated ``board.md`` text, scoping replacement to ``## Owner contact``."""
    prev_display = previous_id or "none"
    pointer_line = (
        f"- Role `{role}`: `{target_id}` (backend: `{backend}`, "
        f"previous: `{prev_display}`, updated: {updated_at})"
    )
    role_line_re = re.compile(rf"^- Role `{re.escape(role)}`:.*$", re.MULTILINE)
    heading_re = re.compile(r"^##\s+Owner contact\s*$", re.MULTILINE | re.IGNORECASE)
    next_heading_re = re.compile(r"^#{1,2}\s+", re.MULTILINE)

    if match := heading_re.search(content):
        section_start = match.end()
        next_match = next_heading_re.search(content, section_start)
        section_end = next_match.start() if next_match else len(content)
        before_section = content[:section_start]
        section_body = content[section_start:section_end]
        after_section = content[section_end:]
        if role_line_re.search(section_body):
            new_section_body = role_line_re.sub(lambda _m: pointer_line, section_body, count=1)
        elif section_body.startswith("\n"):
            new_section_body = f"\n{pointer_line}{section_body}"
        else:
            new_section_body = f"\n{pointer_line}\n{section_body}"
        new_content = f"{before_section}{new_section_body}{after_section}"
    else:
        sep = "\n\n" if content and not content.endswith("\n\n") else ""
        if content and not content.endswith("\n"):
            sep = "\n\n"
        elif content.endswith("\n") and not content.endswith("\n\n"):
            sep = "\n"
        new_content = f"{content}{sep}## Owner contact\n\n{pointer_line}\n"
    if not new_content.endswith("\n"):
        new_content += "\n"
    return new_content, _sha256_text(new_content), pointer_line


def _find_board_path(
    roles_path: Path, explicit_board: Path | None, *, no_board: bool = False
) -> Path | None:
    if no_board:
        if explicit_board is not None:
            raise RoleDirectoryError("Cannot combine --board with --no-board.")
        return None
    if explicit_board is not None:
        return explicit_board.expanduser().resolve()
    for name in ("board.md", "chief-of-staff.md"):
        candidate = roles_path.parent / name
        if candidate.is_file():
            return candidate
    return (roles_path.parent / "board.md").resolve()


def _restore_file(target: Path, existed: bool, content: str) -> None:
    if existed:
        _atomic_write_text(target, content)
    else:
        with contextlib.suppress(FileNotFoundError):
            target.unlink()


# ── Omnigent atomic rebind helper (with graceful fallback) ───────────────────


def _validate_server_url(server: str) -> str:
    cleaned = _validate_single_line(server, "server URL")
    if any(ch.isspace() for ch in cleaned):
        raise RoleDirectoryError(
            f"Invalid Omnigent server URL {server!r}: whitespace is not allowed."
        )
    try:
        parsed = urllib.parse.urlparse(cleaned)
        _ = parsed.port
    except ValueError as exc:
        raise RoleDirectoryError(f"Invalid Omnigent server URL {server!r}: {exc}") from exc
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise RoleDirectoryError(
            f"Invalid Omnigent server URL {server!r}: expected an http:// or https:// URL with a host."
        )
    if "?" in cleaned or "#" in cleaned or parsed.query or parsed.fragment:
        raise RoleDirectoryError(
            f"Invalid Omnigent server URL {server!r}: query strings and fragments are not allowed."
        )
    return cleaned


def _discover_omnigent_server(explicit_server: str | None = None) -> str:
    """Resolve the Omnigent server URL: explicit flag, ``$RUNNER_SERVER_URL``,
    else the single login in ``~/.omnigent/auth_tokens.json`` (matching
    ``omnigent_agent._logged_in_server``)."""
    if explicit_server and explicit_server.strip():
        return explicit_server.strip()
    env_server = os.environ.get("RUNNER_SERVER_URL", "").strip()
    if env_server:
        return env_server
    auth_file = Path.home() / ".omnigent" / "auth_tokens.json"
    try:
        data = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError):
        return ""
    if isinstance(data, dict) and len(data) == 1:
        sole = next(iter(data.keys()))
        return sole.strip() if isinstance(sole, str) else ""
    return ""


def _load_omnigent_token(server: str) -> str:
    for env_var in ("OMNIGENT_TOKEN", "OMNIGENT_API_TOKEN", "OMNIGENT_RUNNER_TOKEN"):
        val = os.environ.get(env_var, "").strip()
        if val:
            return val
    auth_file = Path.home() / ".omnigent" / "auth_tokens.json"
    if not auth_file.is_file():
        return ""
    try:
        data = json.loads(auth_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return ""
    if not isinstance(data, dict):
        return ""
    base = server.rstrip("/")
    entry = data.get(base) or data.get(f"{base}/")
    if isinstance(entry, dict):
        tok = entry.get("access_token") or entry.get("token")
        if isinstance(tok, str):
            return tok.strip()
    return ""


def _default_rebind_request(
    server: str,
    role: str,
    payload: dict[str, Any],
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any] | str]:
    """POST ``/v1/session-aliases/role:{role}/rebind`` on the Omnigent server."""
    validated_server = _validate_server_url(server)
    url = (
        f"{validated_server.rstrip('/')}/v1/session-aliases/"
        f"role:{urllib.parse.quote(role, safe='')}/rebind"
    )
    headers = {"Content-Type": "application/json", "Accept": "application/json"}
    token = _load_omnigent_token(validated_server)
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        req = urllib.request.Request(
            url,
            data=json.dumps(payload).encode("utf-8"),
            headers=headers,
            method="POST",
        )
    except ValueError as exc:
        raise RoleDirectoryError(f"Invalid Omnigent rebind request URL: {exc}") from exc
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            try:
                return int(resp.status), json.loads(raw) if raw.strip() else {}
            except json.JSONDecodeError:
                return int(resp.status), raw
    except urllib.error.HTTPError as exc:
        body = ""
        with contextlib.suppress(Exception):
            body = exc.read().decode("utf-8", errors="replace")[:2048]
        return int(exc.code), body


def takeover(
    role: str,
    *,
    target_id: str,
    backend: str = DEFAULT_BACKEND,
    path: Path | None = None,
    board_path: Path | None = None,
    no_board: bool = False,
    server: str | None = None,
    reason: str = "",
    expected_etag: str | None = None,
    skip_rebind: bool = False,
    rebind_fn: Callable[[str, str, dict[str, Any]], tuple[int, dict[str, Any] | str]] | None = None,
) -> dict[str, Any]:
    """Single-step atomic takeover: update role directory, ``board.md``, and Omnigent ``rebind``.

    Acquires locks in a consistent order (directory lock then board lock), validates
    ``expected_etag`` and the Omnigent server URL, prepares and stages both outputs in
    temp files, and performs Omnigent's ``rebind`` BEFORE publishing ``roles.json`` and
    ``board.md`` to disk so concurrent readers never observe tentative or rejected
    targets. If board replacement fails after a local/fallback takeover, rolls back
    ``roles.json``; if it fails after an HTTP 2xx Omnigent ``rebind``, ``roles.json``
    stays on the new target and recovery uses ``--skip-rebind`` to reconcile.

    When ``board_path`` is omitted and no existing ``board.md``/``chief-of-staff.md``
    is found beside the role directory, defaults to creating ``<roles_dir>/board.md``
    unless ``no_board=True`` is explicitly passed.

    When ``backend == "omnigent"`` and *skip_rebind* is false, calls Omnigent's
    atomic ``POST /v1/session-aliases/role:<role>/rebind`` endpoint (transferring
    subscriptions and replaying pending prompts). If the server does not yet expose
    ``rebind`` (HTTP 404/405/501) or no server URL is configured, falls back gracefully
    to the file-only update without failing the takeover.
    """
    name = normalize_role_name(role)
    cleaned_target = _validate_single_line(target_id, "target_id")
    cleaned_backend = _validate_single_line(backend, "backend")
    cleaned_reason = " ".join(reason.split())

    roles_path = (path or default_roles_path()).expanduser().resolve()
    resolved_board = _find_board_path(roles_path, board_path, no_board=no_board)
    if resolved_board is not None and resolved_board == roles_path:
        raise RoleDirectoryError("Board path must differ from the role directory path.")

    resolved_server = ""
    if cleaned_backend == "omnigent" and not skip_rebind:
        resolved_server = _discover_omnigent_server(server)
        if resolved_server:
            resolved_server = _validate_server_url(resolved_server)

    roles_lock = _lock_path_for(roles_path)
    board_lock = _lock_path_for(resolved_board) if resolved_board is not None else None

    board_result: dict[str, Any] | None = None
    rebind_status = "skipped"
    rebind_detail: Any = None

    with contextlib.ExitStack() as stack:
        stack.enter_context(_file_lock(roles_lock))
        if board_lock is not None and board_lock != roles_lock:
            stack.enter_context(_file_lock(board_lock))

        roles_existed = roles_path.exists()
        prev_roles_raw = roles_path.read_text(encoding="utf-8") if roles_existed else ""
        entry, new_roles_serialized, new_roles_etag = _prepare_role_update(
            prev_roles_raw,
            roles_path,
            name,
            cleaned_target=cleaned_target,
            cleaned_backend=cleaned_backend,
            cleaned_prev=None,
            cleaned_reason=cleaned_reason,
            expected_etag=expected_etag,
        )

        new_board_content = ""
        new_board_etag = ""
        pointer_line = ""
        if resolved_board is not None:
            board_existed = resolved_board.exists()
            prev_board_raw = resolved_board.read_text(encoding="utf-8") if board_existed else ""
            new_board_content, new_board_etag, pointer_line = _prepare_board_update(
                prev_board_raw,
                role=name,
                backend=entry["backend"],
                target_id=entry["target_id"],
                previous_id=entry["previous_id"],
                updated_at=entry["updated_at"],
            )

        staged_roles: Path | None = None
        staged_board: Path | None = None
        try:
            # Stage and fsync both temp files BEFORE calling Omnigent rebind so disk/name
            # errors fail before mutating server state, and readers never see tentative files.
            staged_roles = _stage_temp_text(roles_path, new_roles_serialized, prefix=".roles.tmp.")
            if resolved_board is not None:
                staged_board = _stage_temp_text(
                    resolved_board, new_board_content, prefix=".board.tmp."
                )

            # Perform Omnigent rebind BEFORE replacing live files so readers never observe
            # tentative or rejected targets while the HTTP request is in flight.
            if entry["backend"] == "omnigent" and not skip_rebind:
                if not _is_native_role_slug(name):
                    rebind_status = "fallback"
                    rebind_detail = (
                        f"role name {name!r} is not an Omnigent native alias slug; "
                        "completed file-only takeover."
                    )
                elif not resolved_server:
                    rebind_status = "fallback"
                    rebind_detail = (
                        "no Omnigent server configured; completed file-only takeover. "
                        "Note: if native GET role alias resolution is bound on the server, "
                        "it still takes precedence over the file directory."
                    )
                else:
                    payload: dict[str, Any] = {"new_session_id": entry["target_id"]}
                    if entry["previous_id"]:
                        payload["previous_session_id"] = entry["previous_id"]
                    caller = rebind_fn or _default_rebind_request
                    try:
                        status_code, body = caller(resolved_server, name, payload)
                    except (OSError, urllib.error.URLError) as exc:
                        rebind_status = "fallback"
                        rebind_detail = (
                            f"Omnigent server unreachable ({exc}); completed file-only takeover. "
                            "Note: if native GET role alias resolution is bound on the server, "
                            "it still takes precedence over the file directory."
                        )
                    else:
                        if 200 <= status_code < 300:
                            rebind_status = "rebound"
                            rebind_detail = body
                        elif _is_absent_rebind_route(status_code, body):
                            rebind_status = "fallback"
                            rebind_detail = (
                                f"Omnigent rebind endpoint unavailable (HTTP {status_code}); "
                                "completed file-only takeover. Note: if native GET role alias "
                                "resolution is bound on the server, it still takes precedence "
                                "over the file directory."
                            )
                        else:
                            raise RoleDirectoryError(
                                f"Omnigent rebind failed with HTTP {status_code}: {body}"
                            )

            # Atomically replace directory, then board; report server split if rebind already
            # succeeded, or roll back directory when board replace fails on a local-only takeover.
            try:
                os.replace(staged_roles, roles_path)
                staged_roles = None
            except OSError as exc:
                if rebind_status == "rebound":
                    raise RoleDirectoryError(
                        f"server already rebound role:{name} to {entry['target_id']}; "
                        f"local file {roles_path} failed to replace: {exc}; "
                        "re-run takeover --skip-rebind to reconcile"
                    ) from exc
                raise

            if resolved_board is not None and staged_board is not None:
                try:
                    os.replace(staged_board, resolved_board)
                    staged_board = None
                except OSError as exc:
                    if rebind_status == "rebound":
                        raise RoleDirectoryError(
                            f"server already rebound role:{name} to {entry['target_id']}; "
                            f"local file {resolved_board} failed to replace: {exc}; "
                            "re-run takeover --skip-rebind to reconcile"
                        ) from exc
                    _restore_file(roles_path, roles_existed, prev_roles_raw)
                    raise
                board_result = {
                    "updated": True,
                    "path": str(resolved_board),
                    "etag": new_board_etag,
                    "line": pointer_line,
                }
        finally:
            _cleanup_staged(staged_roles, staged_board)

    return {
        "role": name,
        "backend": entry["backend"],
        "target_id": entry["target_id"],
        "previous_id": entry["previous_id"],
        "updated_at": entry["updated_at"],
        "etag": new_roles_etag,
        "path": str(roles_path),
        "board": board_result,
        "rebind_status": rebind_status,
        "rebind_detail": rebind_detail,
    }


# ── CLI ──────────────────────────────────────────────────────────────────────


def _add_file_flags(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--file",
        dest="roles_file",
        type=Path,
        default=argparse.SUPPRESS,
        help=(
            "Path to role directory file "
            f"(default: $ROLE_DIRECTORY_FILE, $COS_ROLES_FILE, or ./{DEFAULT_FILE_NAME})"
        ),
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        default=argparse.SUPPRESS,
        help="Emit machine-readable JSON output",
    )


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    _add_file_flags(common)

    parser = argparse.ArgumentParser(
        description="Backend-agnostic role routing directory and atomic takeover.",
        parents=[common],
    )
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_get = sub.add_parser("get", parents=[common], help="Get one role's routing entry")
    p_get.add_argument("role", help="Logical role name (e.g. cos or role:cos)")

    sub.add_parser("list", parents=[common], help="List all registered roles")

    p_set = sub.add_parser("set", parents=[common], help="Set or update a role's routing entry")
    p_set.add_argument("role", help="Logical role name (e.g. cos, project-a-pm)")
    p_set.add_argument("--target", required=True, help="Active target/session ID for the role")
    p_set.add_argument(
        "--backend", default=DEFAULT_BACKEND, help="Backend name (default: omnigent)"
    )
    p_set.add_argument("--previous", default=None, help="Explicit previous_id override")
    p_set.add_argument("--reason", default="", help="Optional reason for the change")
    p_set.add_argument("--expected-etag", default=None, help="Optimistic lock sha256 etag")

    p_res = sub.add_parser("resolve", parents=[common], help="Resolve role:<name> to its target_id")
    p_res.add_argument("target", help="Role reference (role:<name> or <name>)")
    p_res.add_argument("--backend", default=None, help="Optional required backend name")

    p_take = sub.add_parser(
        "takeover",
        parents=[common],
        help="Atomically update role directory, board.md, and Omnigent rebind (with fallback)",
    )
    p_take.add_argument("role", help="Logical role name (e.g. cos, project-a-pm)")
    p_take.add_argument("--target", required=True, help="New active target/session ID")
    p_take.add_argument(
        "--backend", default=DEFAULT_BACKEND, help="Backend name (default: omnigent)"
    )
    p_take.add_argument(
        "--board",
        type=Path,
        default=None,
        help="Path to board.md to update (defaults to existing board.md/chief-of-staff.md or creates <roles_dir>/board.md)",
    )
    p_take.add_argument(
        "--no-board",
        action="store_true",
        help="Skip updating board.md (directory-only takeover)",
    )
    p_take.add_argument("--server", default=None, help="Omnigent server URL for atomic rebind")
    p_take.add_argument("--reason", default="", help="Optional handover/takeover reason")
    p_take.add_argument("--expected-etag", default=None, help="Optimistic lock sha256 etag")
    p_take.add_argument(
        "--skip-rebind", action="store_true", help="Skip Omnigent rebind call (file-only update)"
    )

    args = parser.parse_args(argv)
    roles_file: Path | None = getattr(args, "roles_file", None)
    as_json: bool = getattr(args, "as_json", False)

    try:
        if args.cmd == "get":
            result = get_role(args.role, path=roles_file)
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                prev = result["previous_id"] or "-"
                print(
                    f"{result['role']}\t{result['backend']}\t{result['target_id']}"
                    f"\tprev={prev}\tupdated={result['updated_at']}"
                )
            return 0

        if args.cmd == "list":
            result = list_roles(path=roles_file)
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                for rname, entry in sorted(result["roles"].items()):
                    prev = entry.get("previous_id") or "-"
                    print(
                        f"{rname}\t{entry['backend']}\t{entry['target_id']}"
                        f"\tprev={prev}\tupdated={entry.get('updated_at') or '-'}"
                    )
            return 0

        if args.cmd == "set":
            result = set_role(
                args.role,
                target_id=args.target,
                backend=args.backend,
                previous_id=args.previous,
                reason=args.reason,
                expected_etag=args.expected_etag,
                path=roles_file,
            )
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(
                    f"set {result['role']} -> {result['target_id']} "
                    f"(backend={result['backend']}, previous={result['previous_id'] or 'none'})"
                )
            return 0

        if args.cmd == "resolve":
            result = resolve_role(args.target, path=roles_file, backend=args.backend)
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                print(result["target_id"])
            return 0

        if args.cmd == "takeover":
            result = takeover(
                args.role,
                target_id=args.target,
                backend=args.backend,
                path=roles_file,
                board_path=args.board,
                no_board=args.no_board,
                server=args.server,
                reason=args.reason,
                expected_etag=args.expected_etag,
                skip_rebind=args.skip_rebind,
            )
            if as_json:
                print(json.dumps(result, indent=2, sort_keys=True))
            else:
                board_note = (
                    f", board={result['board']['path']}" if result["board"] else ", board=none"
                )
                print(
                    f"takeover {result['role']}: {result['previous_id'] or 'none'} -> "
                    f"{result['target_id']} (backend={result['backend']}, "
                    f"rebind={result['rebind_status']}{board_note})"
                )
                if result["rebind_status"] == "fallback" and result.get("rebind_detail"):
                    print(f"note: {result['rebind_detail']}")
            return 0
    except (RoleDirectoryError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
