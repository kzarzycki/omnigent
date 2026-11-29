"""Per-session launch environment validation, runner registry, and shared merge.

Every harness launch path (native terminal launchers, native servers, SDK
harness subprocesses, and inner SDK/ACP executors) routes through
:func:`merge_launch_env` so no individual launcher reads ``launch_env``
directly and every launch enforces identical precedence:

    host / base env  <  session ``launch_env``  <  Omnigent-owned launch env

Values are sensitive (callers may pass tokens or flags) and must never appear
in logs, validation error messages, or public session responses — only variable
names may be surfaced.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from collections.abc import Mapping, Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from omnigent.runner.session_init_protocol import RunnerSessionInitEnvelope

_logger = logging.getLogger(__name__)

# Runner-private JSON-encoded wire variable passed into harness subprocesses so
# inner executors can merge the session's ``launch_env`` via ``merge_launch_env``.
# Always stripped from child CLI environments by ``merge_launch_env``.
SESSION_LAUNCH_ENV_WIRE_VAR = "OMNIGENT_SESSION_LAUNCH_ENV"

# Bounds enforced at the API boundary so oversized payloads cannot bloat
# session metadata or exceed OS execve environment limits.
MAX_LAUNCH_ENV_ENTRIES = 64
MAX_LAUNCH_ENV_NAME_LEN = 128
MAX_LAUNCH_ENV_VALUE_LEN = 4096

_LAUNCH_ENV_NAME_RE = re.compile(r"^[A-Z_][A-Z0-9_]*$")

# Loader, path, and framework-owned variables a session must not redirect.
_FORBIDDEN_EXACT_NAMES: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "PATH",
        "HOME",
        "OMNIGENT",
    }
)
_FORBIDDEN_PREFIXES: tuple[str, ...] = ("OMNIGENT_", "DYLD_", "HARNESS_")

_REGISTRY_LOCK = threading.Lock()
_SESSION_LAUNCH_ENV: dict[str, dict[str, str]] = {}


def is_forbidden_launch_env_name(name: str) -> bool:
    """Return whether *name* is on the launch-env deny list."""
    return name in _FORBIDDEN_EXACT_NAMES or name.startswith(_FORBIDDEN_PREFIXES)


def is_allowed_launch_env_name(name: str) -> bool:
    """Return whether *name* has valid syntax, length, and is not forbidden."""
    return (
        isinstance(name, str)
        and 0 < len(name) <= MAX_LAUNCH_ENV_NAME_LEN
        and _LAUNCH_ENV_NAME_RE.fullmatch(name) is not None
        and not is_forbidden_launch_env_name(name)
    )


def validate_launch_env(value: Mapping[str, str] | None) -> dict[str, str] | None:
    """Validate a caller-supplied per-session ``launch_env`` mapping.

    Raises :class:`ValueError` naming the offending variable (never its value)
    so Pydantic field validators surface HTTP 422 without leaking secrets.
    """
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise ValueError("launch_env must be a mapping of string names to string values")
    if len(value) > MAX_LAUNCH_ENV_ENTRIES:
        raise ValueError(
            f"launch_env exceeds maximum of {MAX_LAUNCH_ENV_ENTRIES} entries (got {len(value)})"
        )
    validated: dict[str, str] = {}
    for raw_name, raw_val in value.items():
        if not isinstance(raw_name, str):
            raise ValueError("launch_env variable names must be strings")
        if len(raw_name) > MAX_LAUNCH_ENV_NAME_LEN or not _LAUNCH_ENV_NAME_RE.fullmatch(raw_name):
            raise ValueError(
                f"launch_env variable {raw_name!r} must match [A-Z_][A-Z0-9_]* "
                f"and be at most {MAX_LAUNCH_ENV_NAME_LEN} characters"
            )
        if is_forbidden_launch_env_name(raw_name):
            raise ValueError(f"launch_env variable {raw_name!r} is forbidden")
        if not isinstance(raw_val, str):
            raise ValueError(f"launch_env value for {raw_name!r} must be a string")
        if len(raw_val) > MAX_LAUNCH_ENV_VALUE_LEN:
            raise ValueError(
                f"launch_env value for {raw_name!r} exceeds maximum length of "
                f"{MAX_LAUNCH_ENV_VALUE_LEN} characters"
            )
        if "\x00" in raw_val:
            raise ValueError(f"launch_env value for {raw_name!r} must not contain NUL bytes")
        validated[raw_name] = raw_val
    return validated


def launch_env_names(value: Mapping[str, str] | None) -> list[str] | None:
    """Return sorted variable names for public session responses (values omitted)."""
    if value is None:
        return None
    return sorted(value.keys())


def redact_launch_env_validation_errors(
    errors: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Scrub raw ``input`` values from Pydantic error entries touching ``launch_env``."""
    redacted: list[dict[str, Any]] = []
    for err in errors:
        entry = dict(err)
        loc = entry.get("loc")
        if isinstance(loc, (list, tuple)) and "launch_env" in loc and "input" in entry:
            entry["input"] = "<redacted>"
        redacted.append(entry)
    return redacted


def set_session_launch_env(session_id: str, launch_env: Mapping[str, str] | None) -> None:
    """Record (or clear) the validated ``launch_env`` for a runner session."""
    if not session_id:
        return
    with _REGISTRY_LOCK:
        if launch_env is None:
            _SESSION_LAUNCH_ENV.pop(session_id, None)
        else:
            _SESSION_LAUNCH_ENV[session_id] = _sanitize_launch_env(launch_env)


def get_session_launch_env(session_id: str | None) -> dict[str, str] | None:
    """Return a copy of the recorded ``launch_env`` for *session_id*, or ``None``."""
    if not session_id:
        return None
    with _REGISTRY_LOCK:
        stored = _SESSION_LAUNCH_ENV.get(session_id)
        return dict(stored) if stored is not None else None


def clear_session_launch_env(session_id: str) -> None:
    """Remove any recorded ``launch_env`` for *session_id* on session teardown."""
    with _REGISTRY_LOCK:
        _SESSION_LAUNCH_ENV.pop(session_id, None)


def encode_session_launch_env(launch_env: Mapping[str, str] | None) -> dict[str, str]:
    """Encode *launch_env* into the runner-private harness wire env var."""
    safe = _sanitize_launch_env(launch_env)
    if not safe:
        return {}
    return {SESSION_LAUNCH_ENV_WIRE_VAR: json.dumps(safe, separators=(",", ":"), sort_keys=True)}


def decode_session_launch_env(source: Mapping[str, str] | None = None) -> dict[str, str]:
    """Decode ``SESSION_LAUNCH_ENV_WIRE_VAR`` from *source* (default ``os.environ``)."""
    env_source = os.environ if source is None else source
    raw = env_source.get(SESSION_LAUNCH_ENV_WIRE_VAR)
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (ValueError, RecursionError):
        _logger.warning("Ignoring malformed %s payload", SESSION_LAUNCH_ENV_WIRE_VAR)
        return {}
    if not isinstance(parsed, dict):
        _logger.warning("Ignoring non-mapping %s payload", SESSION_LAUNCH_ENV_WIRE_VAR)
        return {}
    return _sanitize_launch_env(parsed)


def _sanitize_launch_env(raw: Mapping[Any, object] | None) -> dict[str, str]:
    """Defensively drop any invalid or forbidden entry without logging values."""
    if not raw:
        return {}
    clean: dict[str, str] = {}
    for key, value in raw.items():
        if (
            isinstance(key, str)
            and is_allowed_launch_env_name(key)
            and isinstance(value, str)
            and len(value) <= MAX_LAUNCH_ENV_VALUE_LEN
            and "\x00" not in value
        ):
            clean[key] = value
    return clean


def _resolve_launch_env(
    *,
    launch_env: Mapping[str, str] | None,
    session_id: str | None,
    session_init: RunnerSessionInitEnvelope | None,
    read_wire_env: bool,
    wire_source: Mapping[str, str] | None,
) -> dict[str, str]:
    """Resolve the session's ``launch_env`` from explicit args, runner cache, or wire env."""
    if launch_env is not None:
        return _sanitize_launch_env(launch_env)
    if session_init is not None:
        snapshot_env = getattr(session_init.snapshot, "launch_env", None)
        if snapshot_env is not None:
            return _sanitize_launch_env(snapshot_env)
    if session_id is not None:
        cached = get_session_launch_env(session_id)
        if cached is not None:
            return cached
    if read_wire_env:
        wire_env = os.environ if wire_source is None else wire_source
        decoded = decode_session_launch_env(wire_env)
        # Inside a harness subprocess, the runner already merged launch_env
        # underneath Omnigent's spawn env and sandbox/egress setup may have
        # overlaid proxy or CA vars onto os.environ. Keep only wire entries
        # that the harness environment did not override.
        return {
            key: value
            for key, value in decoded.items()
            if key not in wire_env or wire_env[key] == value
        }
    return {}


def merge_launch_env(
    base_env: Mapping[str, str],
    *,
    session_id: str | None = None,
    session_init: RunnerSessionInitEnvelope | None = None,
    launch_env: Mapping[str, str] | None = None,
    omnigent_env: Mapping[str, str] | None = None,
    read_wire_env: bool = False,
    wire_source: Mapping[str, str] | None = None,
    carry_wire_env: bool = False,
) -> dict[str, str]:
    """Merge host/base env, per-session ``launch_env``, and Omnigent-owned env.

    Precedence (lowest to highest):
    1. *base_env* (host or allowlist-filtered environment)
    2. Session ``launch_env`` (resolved via *launch_env*, *session_init*,
       runner session registry for *session_id*, or *wire_source* when
       *read_wire_env* is ``True`` — wire entries overridden in the harness
       environment are omitted so Omnigent-set egress/proxy/CA vars win)
    3. *omnigent_env* (Omnigent-owned credentials, relay tokens, bridge paths,
       ``HOME``, etc.)

    Any forbidden or invalid name in ``launch_env`` is dropped defensively.
    The internal wire var :data:`SESSION_LAUNCH_ENV_WIRE_VAR` is stripped from
    the result unless *carry_wire_env* is ``True`` (used only when spawning
    Omnigent's own harness subprocess so inner executors can read it).
    """
    resolved = _resolve_launch_env(
        launch_env=launch_env,
        session_id=session_id,
        session_init=session_init,
        read_wire_env=read_wire_env,
        wire_source=wire_source,
    )
    merged = dict(base_env)
    merged.pop(SESSION_LAUNCH_ENV_WIRE_VAR, None)
    if resolved:
        merged.update(resolved)
    if omnigent_env:
        merged.update(omnigent_env)
    if carry_wire_env and resolved:
        wire_payload = (
            {key: value for key, value in resolved.items() if key not in omnigent_env}
            if omnigent_env
            else resolved
        )
        if wire_payload:
            merged.update(encode_session_launch_env(wire_payload))
    return merged
