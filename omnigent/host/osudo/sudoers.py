"""Generate, validate, and parse ``/etc/sudoers.d/omnigent`` allowlist rules."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Sequence
from pathlib import Path

from omnigent.host.osudo.constants import (
    DEFAULT_CONFIG_D_DIR,
    DEFAULT_GATE_PATH,
    DEFAULT_SUDOERS_DIR,
)

_USERNAME_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_.\-]{0,63}$")
_FORBIDDEN_RULE_CHARS = ("\n", "\r", "\x00", ",", ":", ";", "\\", "=", "(", ")")
_MANAGED_HEADER = (
    "# Managed by omnigent host osudo — do not edit without validating via visudo -cf"
)


class SudoersValidationError(ValueError):
    """Raised when a sudoers rule or file fails safety or ``visudo -cf`` checks."""


def validate_username(username: str) -> str:
    """Validate a POSIX username safe for sudoers rules and per-user config filenames."""
    if not isinstance(username, str) or any(
        ch in username for ch in ("/", "\\", "\x00", "\n", "\r")
    ):
        raise SudoersValidationError(f"Invalid sudoers username: {username!r}")
    cleaned = username.strip()
    if not cleaned or ".." in cleaned or not _USERNAME_RE.fullmatch(cleaned):
        raise SudoersValidationError(f"Invalid sudoers username: {username!r}")
    if cleaned == "root":
        raise SudoersValidationError("Refusing to generate sudoers allowlist rules for root")
    return cleaned


_SUDOERS_PASSTHROUGH_RE = re.compile(r"^[a-zA-Z0-9\-]$")


def sanitize_sudoers_username(username: str) -> str:
    """Return a collision-free sudoers drop-in safe username in ``[A-Za-z0-9_-]+``.

    Escapes ``_`` (``_5f``), ``.`` (``_2e``), and any other non-``[A-Za-z0-9-]`` byte
    as ``_<hex>`` so ``sudo`` never skips dots and distinct usernames such as ``a.b``
    and ``a_b`` never map to the same drop-in filename.
    """
    valid = validate_username(username)
    out: list[str] = []
    for ch in valid:
        if _SUDOERS_PASSTHROUGH_RE.match(ch):
            out.append(ch)
        else:
            for byte in ch.encode("utf-8"):
                out.append(f"_{byte:02x}")
    return "".join(out)


def sudoers_path_for_user(
    username: str,
    *,
    sudoers_dir: Path = DEFAULT_SUDOERS_DIR,
) -> Path:
    """Return ``<sudoers_dir>/omnigent-<sanitized_user>`` for a validated username."""
    safe_name = f"omnigent-{sanitize_sudoers_username(username)}"
    candidate = sudoers_dir / safe_name
    if candidate.parent != sudoers_dir:
        raise SudoersValidationError(f"Invalid sudoers username: {username!r}")
    return candidate


def config_path_for_user(
    username: str,
    *,
    config_d_dir: Path = DEFAULT_CONFIG_D_DIR,
) -> Path:
    """Return ``<config_d_dir>/<username>.yaml`` for a validated username."""
    valid_user = validate_username(username)
    candidate = config_d_dir / f"{valid_user}.yaml"
    if candidate.parent != config_d_dir:
        raise SudoersValidationError(f"Invalid sudoers username: {username!r}")
    return candidate


def validate_allowed_command(rule: str) -> str:
    """Validate one command rule to place after ``omnigent-sudo-gate --`` in sudoers.

    Rules must specify an explicit absolute executable path (optionally followed
    by arguments or a trailing wildcard such as ``/usr/bin/systemctl *``).
    Overly broad rules such as ``*`` or ``/*`` are rejected.
    """
    cleaned = rule.strip()
    if not cleaned:
        raise SudoersValidationError("Allowed command rule cannot be empty")
    if any(ch in cleaned for ch in _FORBIDDEN_RULE_CHARS):
        raise SudoersValidationError(
            f"Allowed command rule {rule!r} contains forbidden sudoers control characters"
        )
    parts = cleaned.split()
    binary = parts[0]
    if not binary.startswith("/") or len(binary) < 2:
        raise SudoersValidationError(
            f"Allowed command rule {rule!r} must begin with an absolute executable path"
        )
    if "*" in binary or "?" in binary or "[" in binary:
        raise SudoersValidationError(
            f"Allowed command executable {binary!r} must be an explicit path without wildcards"
        )
    if os.path.normpath(binary) == "/":
        raise SudoersValidationError("Allowed command rule cannot target '/'")
    return " ".join(parts)


ALLOW_ALL_RULE = "*"
"""Sudoers command spec emitted after ``gate --`` by the opt-in ``--allow-all`` mode."""


def render_sudoers_content(
    username: str,
    allowed_commands: Sequence[str],
    *,
    gate_path: Path = DEFAULT_GATE_PATH,
    allow_all: bool = False,
) -> str:
    """Render a minimal default-deny ``/etc/sudoers.d/omnigent`` file.

    With ``allow_all=True`` (explicit opt-in) the single rule
    ``<user> ALL=(root) NOPASSWD: <gate> -- *`` is emitted instead of per-binary
    rules; every command then relies on the gate's passkey step-up approval.
    ``allow_all`` cannot be combined with ``allowed_commands``; a literal ``*`` in
    ``allowed_commands`` is still rejected by :func:`validate_allowed_command`.
    """
    valid_user = validate_username(username)
    gate_str = str(gate_path)
    if not gate_str.startswith("/") or any(ch in gate_str for ch in _FORBIDDEN_RULE_CHARS):
        raise SudoersValidationError(f"Invalid gate executable path: {gate_str!r}")
    if allow_all and allowed_commands:
        raise SudoersValidationError("--allow-all cannot be combined with --allow rules")
    if not allow_all and not allowed_commands:
        raise SudoersValidationError(
            "At least one --allow command rule (or --allow-all) is required (default-deny)"
        )

    deduped_rules: list[str] = []
    seen: set[str] = set()
    for raw in [ALLOW_ALL_RULE] if allow_all else allowed_commands:
        normalized = ALLOW_ALL_RULE if allow_all else validate_allowed_command(raw)
        if normalized not in seen:
            seen.add(normalized)
            deduped_rules.append(normalized)

    lines = [
        _MANAGED_HEADER,
        f"Defaults!{gate_str} !requiretty",
        *(f"{valid_user} ALL=(root) NOPASSWD: {gate_str} -- {rule}" for rule in deduped_rules),
        "",
    ]
    return "\n".join(lines)


def find_visudo(visudo_bin: str | None = None) -> str | None:
    """Locate ``visudo`` in standard system directories."""
    if visudo_bin:
        return visudo_bin
    for candidate in ("/usr/sbin/visudo", "/sbin/visudo", "/usr/local/sbin/visudo"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    return shutil.which("visudo")


def validate_sudoers_content(
    content: str,
    *,
    visudo_bin: str | None = None,
) -> tuple[bool, str]:
    """Validate rendered sudoers content via ``visudo -cf`` using a ``0440`` temporary file."""
    visudo = find_visudo(visudo_bin)
    if not visudo:
        return False, "visudo binary was not found; cannot validate sudoers syntax"

    fd, temp_name = tempfile.mkstemp(prefix="omnigent-sudoers-")
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o440)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
        proc = subprocess.run(
            [visudo, "-cf", str(temp_path)],
            check=False,
            capture_output=True,
            text=True,
        )
        output = (proc.stdout + "\n" + proc.stderr).strip()
        return proc.returncode == 0, output
    except OSError as exc:
        return False, f"Failed to execute {visudo}: {exc}"
    finally:
        if temp_path.exists():
            temp_path.unlink()


def parse_sudoers_allowed_commands(
    content: str,
    *,
    gate_path: Path = DEFAULT_GATE_PATH,
) -> list[str]:
    """Extract allowed command specs from a managed ``/etc/sudoers.d/omnigent`` file."""
    marker = f"NOPASSWD: {gate_path} -- "
    rules: list[str] = []
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if marker in line:
            _, suffix = line.split(marker, 1)
            rule = suffix.strip()
            if rule:
                rules.append(rule)
    return rules


def parse_sudoers_users(
    content: str,
    *,
    gate_path: Path = DEFAULT_GATE_PATH,
) -> set[str]:
    """Extract the set of Unix usernames granted rules in a managed sudoers file."""
    marker = f"ALL=(root) NOPASSWD: {gate_path} -- "
    users: set[str] = set()
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith(("#", "Defaults")):
            continue
        if marker in line:
            prefix, _ = line.split(marker, 1)
            user = prefix.strip()
            if user:
                users.add(user)
    return users
