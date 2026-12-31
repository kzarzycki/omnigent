"""Security primitives for ``omnigent-sudo-gate``: resolution, TOCTOU, env sanitization, grants."""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import platform
import re
import sqlite3
import stat
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

from omnigent.host.osudo.constants import (
    ALLOWLISTED_ENV_EXACT,
    ALLOWLISTED_ENV_PREFIXES,
    DARWIN_SECURE_PATH,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    INTERPRETER_BASENAMES,
    LINUX_SECURE_PATH,
    MAX_CLOCK_SKEW_SECONDS,
)
from omnigent.host.osudo.templates import (
    COMMAND_TEMPLATES,
    TEMPLATE_DURATIONS,
    TemplateMismatchError,
    requires_one_shot,
)

if TYPE_CHECKING:
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

# Disallow '/' so allowlisted values (TERM, COLORTERM, NO_COLOR) cannot supply filesystem paths.
_SAFE_ENV_VALUE_RE = re.compile(r"^[A-Za-z0-9_.\-:+ ,=]{1,128}$")
# Plain locale names (e.g. C, POSIX, en_US.UTF-8, sr_RS.UTF-8@latin); never paths.
_SAFE_LOCALE_VALUE_RE = re.compile(r"^[A-Za-z0-9_.\-@]{1,64}$")
# Standard IANA timezone identifiers (e.g. UTC, Europe/Warsaw, America/Argentina/Buenos_Aires).
_SAFE_TZ_VALUE_RE = re.compile(r"^[A-Z][A-Za-z0-9_+\-]{0,31}(?:/[A-Za-z0-9_+\-]{1,32}){0,2}$")
_PYTHON_VERSIONED_RE = re.compile(r"^python3(\.\d+)?$")
_REQUIRED_GRANT_CLAIMS = ["jti", "sub", "act", "tgt", "scp", "dur", "iat"]
_MAX_SYMLINK_DEPTH = 40


def _load_ed25519_public_key(
    public_key: Ed25519PublicKey | dict[str, Any] | str,
) -> Ed25519PublicKey:
    import jwt
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey as Ed25519PubKey

    if isinstance(public_key, Ed25519PubKey):
        return public_key
    if isinstance(public_key, dict):
        if public_key.get("kty") != "OKP" or public_key.get("crv") != "Ed25519":
            raise jwt.InvalidKeyError("Unsupported JWK: expected OKP/Ed25519")
        x = public_key.get("x")
        if not isinstance(x, str) or not x:
            raise jwt.InvalidKeyError("JWK is missing 'x' coordinate")
        padding = "=" * (-len(x) % 4)
        raw = base64.urlsafe_b64decode(x + padding)
        return Ed25519PubKey.from_public_bytes(raw)
    loaded = serialization.load_pem_public_key(public_key.encode("utf-8"))
    if not isinstance(loaded, Ed25519PubKey):
        raise jwt.InvalidKeyError("Expected an Ed25519 public key")
    return loaded


def _decode_eddsa_grant(
    token: str,
    public_key: Ed25519PublicKey | dict[str, Any] | str,
    *,
    now: int,
) -> dict[str, Any]:
    import jwt

    key = _load_ed25519_public_key(public_key)
    claims = jwt.decode(
        token,
        key,
        algorithms=["EdDSA"],
        options={"require": _REQUIRED_GRANT_CLAIMS, "verify_exp": False},
    )
    exp = claims.get("exp")
    if exp is not None and int(exp) <= now:
        raise jwt.ExpiredSignatureError("Grant signature has expired")
    return claims


class SudoGateSecurityError(RuntimeError):
    """Raised when ``omnigent-sudo-gate`` refuses execution on a security or verification check."""

    def __init__(self, message: str, *, exit_code: int = EXIT_REFUSED) -> None:
        super().__init__(message)
        self.exit_code = exit_code


@dataclass(frozen=True)
class ExecutableSnapshot:
    """Identity and content digest of the resolved executable captured before approval."""

    path: str
    dev: int
    ino: int
    sha256: str


def secure_path_for_system(system: str | None = None) -> str:
    """Return the hardcoded root-safe ``PATH`` for Linux or macOS."""
    resolved = system if system is not None else platform.system()
    if resolved == "Darwin":
        return DARWIN_SECURE_PATH
    return LINUX_SECURE_PATH


def parse_gate_argv(raw_argv: Sequence[str]) -> list[str]:
    """Validate the mandatory ``--`` separator and return the target command argv."""
    if not raw_argv or raw_argv[0] != "--":
        raise SudoGateSecurityError(
            "omnigent-sudo-gate requires '--' followed by the command to execute",
            exit_code=EXIT_REFUSED,
        )
    cmd = list(raw_argv[1:])
    if not cmd or not cmd[0]:
        raise SudoGateSecurityError("No command specified after '--'", exit_code=EXIT_REFUSED)
    if any("\x00" in arg for arg in cmd):
        raise SudoGateSecurityError(
            "Command arguments must not contain NUL bytes", exit_code=EXIT_REFUSED
        )
    return cmd


def resolve_command_argv(cmd_argv: Sequence[str], *, system: str | None = None) -> list[str]:
    """Resolve ``cmd_argv[0]`` safely without trusting the caller's ``PATH``.

    Bare command names are searched exclusively inside the platform's hardcoded
    ``SECURE_PATH``. Path-containing commands must be absolute paths and are
    canonicalized with ``realpath``.
    """
    if not cmd_argv or not cmd_argv[0]:
        raise SudoGateSecurityError("Empty command vector", exit_code=EXIT_REFUSED)
    if any("\x00" in arg for arg in cmd_argv):
        raise SudoGateSecurityError(
            "Command arguments must not contain NUL bytes", exit_code=EXIT_REFUSED
        )

    raw_cmd = cmd_argv[0]
    candidate: str | None = None
    if "/" not in raw_cmd:
        for directory in secure_path_for_system(system).split(":"):
            probe = os.path.join(directory, raw_cmd)
            try:
                st = os.stat(probe)
            except OSError:
                continue
            if stat.S_ISREG(st.st_mode) and bool(st.st_mode & 0o111):
                candidate = probe
                break
        if candidate is None:
            raise SudoGateSecurityError(
                f"Command {raw_cmd!r} not found in SECURE_PATH",
                exit_code=EXIT_NOT_FOUND,
            )
    else:
        if not raw_cmd.startswith("/"):
            raise SudoGateSecurityError(
                f"Command path must be absolute or a bare name, got {raw_cmd!r}",
                exit_code=EXIT_REFUSED,
            )
        candidate = raw_cmd

    try:
        # ``realpath(strict=True)`` is 3.10+ and the gate also runs on stock macOS
        # 3.9. Non-strict ``realpath`` collapses ``..`` lexically, so first
        # ``os.stat`` the unresolved path: the kernel walk raises the OSError a
        # strict resolve would for a missing component, dangling link or loop.
        os.stat(candidate)
        resolved = os.path.realpath(candidate)
        st = os.stat(resolved)
    except OSError as exc:
        raise SudoGateSecurityError(
            f"Executable {candidate!r} does not exist or cannot be resolved",
            exit_code=EXIT_NOT_FOUND,
        ) from exc

    if not stat.S_ISREG(st.st_mode):
        raise SudoGateSecurityError(
            f"Target {resolved!r} is not a regular file",
            exit_code=EXIT_REFUSED,
        )
    if not bool(st.st_mode & 0o111):
        raise SudoGateSecurityError(
            f"Target {resolved!r} is not executable",
            exit_code=EXIT_REFUSED,
        )
    return [resolved, *cmd_argv[1:]]


def snapshot_executable(path: str) -> ExecutableSnapshot:
    """Open *path* with ``O_CLOEXEC``, record ``(dev, ino)``, and hash its bytes."""
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise SudoGateSecurityError(
            f"Cannot open executable {path!r} for verification: {exc}",
            exit_code=EXIT_REFUSED,
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SudoGateSecurityError(
                f"Target {path!r} is not a regular file",
                exit_code=EXIT_REFUSED,
            )
        digest = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            digest.update(chunk)
        return ExecutableSnapshot(
            path=path,
            dev=st.st_dev,
            ino=st.st_ino,
            sha256=digest.hexdigest(),
        )
    finally:
        os.close(fd)


def open_verified_executable(snapshot: ExecutableSnapshot) -> tuple[int, bool]:
    """Open *snapshot.path* ``O_RDONLY`` and verify ``(dev, ino, sha256)`` on the open descriptor.

    Returns ``(fd, is_shebang)`` positioned at byte 0 so callers on Linux can execute the
    verified descriptor directly with ``os.execve(fd, ...)`` (``fexecve``) without a path race.
    """
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(snapshot.path, flags)
    except OSError as exc:
        raise SudoGateSecurityError(
            f"Cannot open executable {snapshot.path!r} for verification: {exc}",
            exit_code=EXIT_REFUSED,
        ) from exc
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise SudoGateSecurityError(
                f"Target {snapshot.path!r} is not a regular file",
                exit_code=EXIT_REFUSED,
            )
        if not bool(st.st_mode & 0o111):
            raise SudoGateSecurityError(
                f"Target {snapshot.path!r} is not executable",
                exit_code=EXIT_REFUSED,
            )
        digest = hashlib.sha256()
        first_chunk = True
        is_shebang = False
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            if first_chunk:
                is_shebang = chunk.startswith(b"#!")
                first_chunk = False
            digest.update(chunk)
        if (
            st.st_dev != snapshot.dev
            or st.st_ino != snapshot.ino
            or digest.hexdigest() != snapshot.sha256
        ):
            raise SudoGateSecurityError(
                f"Executable {snapshot.path!r} changed between request and approval "
                "(TOCTOU blocked)",
                exit_code=EXIT_REFUSED,
            )
        os.lseek(fd, 0, os.SEEK_SET)
        return fd, is_shebang
    except BaseException:
        os.close(fd)
        raise


def verify_executable_unchanged(snapshot: ExecutableSnapshot) -> None:
    """Confirm that *snapshot.path* still has the exact ``(dev, ino, sha256)`` captured earlier."""
    fd, _is_shebang = open_verified_executable(snapshot)
    os.close(fd)


def _is_writable_by_caller(st: os.stat_result, caller_uid: int, caller_gids: set[int]) -> bool:
    if caller_uid == 0:
        return False
    # An owner can chmod their own file to make it writable even if currently 0555.
    if st.st_uid == caller_uid:
        return True
    if st.st_gid in caller_gids and bool(st.st_mode & stat.S_IWGRP):
        return True
    if bool(st.st_mode & stat.S_IWOTH):
        return True
    return False


def _is_interpreter(executable_path: str) -> bool:
    base = os.path.basename(executable_path).lower()
    return base in INTERPRETER_BASENAMES or bool(_PYTHON_VERSIONED_RE.match(base))


_SHELL_BASENAMES = frozenset({"sh", "bash", "dash", "zsh"})
# Escapes, quoted strings and comments, matched left to right so quotes pair up correctly.
_SHELL_LITERAL_RE = re.compile(
    r"""\\.|'[^']*'|"(?:\\.|[^"\\])*"|(?<![^\s;&|(])#[^\n]*""", re.DOTALL
)
_SHELL_FILTER_RE = re.compile(
    r"(?<![|>])\|(?!\|)"  # a pipe, not `||` or the `>|` redirect
    r"|(?<![\w])2>\s*/dev/null"
    r"|(?:^|[;&\n(`])[ \t]*(?:[\w./-]*/)?(?:grep|sort|head|tail|awk|sed|cut|wc)(?![\w./=-])"
)
SHELL_FILTER_HINT = (
    "The shell -c command pipes or filters output inside the privileged shell. Run only "
    "the privileged command under osudo and filter outside, e.g. `osudo <cmd> | head -n 20`."
)


def _shell_command_string(argv: Sequence[str]) -> str | None:
    """Return the command string of a ``sh|bash|dash|zsh -c`` argv, else ``None``."""
    if not argv or os.path.basename(argv[0]) not in _SHELL_BASENAMES:
        return None
    has_c = False
    index = 1
    while index < len(argv):
        arg = argv[index]
        if arg in ("-", "--"):
            index += 1
            break
        if len(arg) < 2 or arg[0] not in "-+":
            break
        if arg in ("--rcfile", "--init-file"):
            index += 1
        elif not arg.startswith("--"):
            has_c = has_c or (arg[0] == "-" and "c" in arg)
            index += arg.count("o") + arg.count("O")  # each takes the next word
        index += 1
    return argv[index] if has_c and index < len(argv) else None


def _blank_literal(match: re.Match[str]) -> str:
    text = match.group(0)
    # Command substitution inside double quotes still runs, so keep it visible.
    if text.startswith('"') and ("$(" in text or "`" in text):
        return text
    return "_"


def has_privileged_shell_filter(argv: Sequence[str]) -> bool:
    """Whether *argv* is a shell ``-c`` whose command pipes or filters output (advisory only)."""
    command = _shell_command_string(argv)
    if command is None:
        return False
    return _SHELL_FILTER_RE.search(_SHELL_LITERAL_RE.sub(_blank_literal, command)) is not None


def detect_risk_warnings(
    resolved_argv: Sequence[str],
    *,
    cwd: str,
    caller_uid: int,
    caller_gid: int,
    caller_groups: Sequence[int] | None = None,
) -> list[dict[str, str]]:
    """Inspect target binary, parent directories, and script arguments for caller writability."""
    warnings: list[dict[str, str]] = []
    if not resolved_argv:
        return warnings

    if has_privileged_shell_filter(resolved_argv):
        warnings.append(
            {"code": "shell_output_filter", "severity": "warning", "message": SHELL_FILTER_HINT}
        )

    caller_gids = {caller_gid, *(caller_groups or ())}
    exe_path = resolved_argv[0]

    try:
        exe_stat = os.stat(exe_path)
    except OSError:
        exe_stat = None

    if exe_stat is not None:
        if exe_stat.st_uid != 0:
            warnings.append(
                {
                    "code": "non_root_executable",
                    "severity": "high",
                    "message": f"Target executable is owned by uid {exe_stat.st_uid}, not root",
                    "path": exe_path,
                }
            )
        if _is_writable_by_caller(exe_stat, caller_uid, caller_gids):
            warnings.append(
                {
                    "code": "writable_executable",
                    "severity": "high",
                    "message": (
                        f"Target executable is writable or owned by caller uid {caller_uid}"
                    ),
                    "path": exe_path,
                }
            )

    parent = Path(exe_path).parent
    seen_parents: set[Path] = set()
    while parent not in seen_parents:
        seen_parents.add(parent)
        try:
            parent_stat = os.stat(parent)
        except OSError:
            break
        if _is_writable_by_caller(parent_stat, caller_uid, caller_gids):
            warnings.append(
                {
                    "code": "writable_parent_dir",
                    "severity": "high",
                    "message": f"Parent directory {parent} is writable by caller uid {caller_uid}",
                    "path": str(parent),
                }
            )
            break
        if parent.parent == parent:
            break
        parent = parent.parent

    if _is_interpreter(exe_path):
        for arg in resolved_argv[1:]:
            if not arg or arg.startswith("-"):
                continue
            candidate = arg if arg.startswith("/") else os.path.join(cwd, arg)
            try:
                os.stat(candidate)  # strict-resolve parity, see resolve_command_argv
                resolved_arg = os.path.realpath(candidate)
                arg_stat = os.stat(resolved_arg)
            except OSError:
                continue
            if stat.S_ISREG(arg_stat.st_mode) and (
                arg_stat.st_uid != 0 or _is_writable_by_caller(arg_stat, caller_uid, caller_gids)
            ):
                warnings.append(
                    {
                        "code": "writable_script_arg",
                        "severity": "high",
                        "message": (
                            f"Interpreter script argument {resolved_arg} is owned by or "
                            f"writable by caller uid {caller_uid}"
                        ),
                        "path": resolved_arg,
                    }
                )
                break

    return warnings


def _is_safe_env_value(key: str, value: str) -> bool:
    if not value or "\x00" in value or "\n" in value or "\r" in value:
        return False
    if key == "TZ":
        return bool(_SAFE_TZ_VALUE_RE.match(value))
    if key == "LANG" or key.startswith("LC_"):
        return (
            not value.startswith(".")
            and ".." not in value
            and bool(_SAFE_LOCALE_VALUE_RE.match(value))
        )
    return ".." not in value and bool(_SAFE_ENV_VALUE_RE.match(value))


def sanitize_environment(
    source_env: Mapping[str, str],
    *,
    system: str | None = None,
    caller_uid: int,
    caller_gid: int,
    caller_user: str | None = None,
    session_id: str | None = None,
) -> dict[str, str]:
    """Build a clean root execution environment from scratch using a strict allowlist."""
    sys_name = system if system is not None else platform.system()
    clean: dict[str, str] = {
        "PATH": secure_path_for_system(sys_name),
        "HOME": "/var/root" if sys_name == "Darwin" else "/root",
        "USER": "root",
        "LOGNAME": "root",
        "SHELL": "/bin/sh",
        "OSUDO_UID": str(caller_uid),
        "OSUDO_GID": str(caller_gid),
    }
    if caller_user:
        clean["OSUDO_USER"] = caller_user
    if session_id:
        clean["OSUDO_SESSION_ID"] = session_id

    for key, value in source_env.items():
        if key not in ALLOWLISTED_ENV_EXACT and not key.startswith(ALLOWLISTED_ENV_PREFIXES):
            continue
        if not _is_safe_env_value(key, value):
            continue
        clean[key] = value
    return clean


def verify_root_owned_path(
    path: Path,
    *,
    require_private: bool = False,
    check_owner: bool = True,
) -> None:
    """Fail closed if *path* is a symlink, non-root-owned, or overly permissive."""
    try:
        lst = os.lstat(path)
    except OSError as exc:
        raise SudoGateSecurityError(
            f"Required path {path} is missing or unreadable: {exc}",
            exit_code=EXIT_REFUSED,
        ) from exc
    if stat.S_ISLNK(lst.st_mode):
        raise SudoGateSecurityError(
            f"Refusing symlink at privileged path {path}",
            exit_code=EXIT_REFUSED,
        )
    if check_owner and lst.st_uid != 0:
        raise SudoGateSecurityError(
            f"Privileged path {path} must be owned by root (uid 0), found uid {lst.st_uid}",
            exit_code=EXIT_REFUSED,
        )
    forbidden_mask = 0o077 if require_private else 0o022
    if lst.st_mode & forbidden_mask:
        raise SudoGateSecurityError(
            f"Privileged path {path} has unsafe permissions {oct(stat.S_IMODE(lst.st_mode))}",
            exit_code=EXIT_REFUSED,
        )


def _check_single_entry_root_trust(
    entry_path: Path,
    lst: os.stat_result,
    *,
    check_owner: bool,
) -> None:
    if check_owner and lst.st_uid != 0:
        raise SudoGateSecurityError(
            f"Privileged path {entry_path} must be owned by root (uid 0), found uid {lst.st_uid}",
            exit_code=EXIT_REFUSED,
        )
    # Symlinks always report mode 0777 on Linux; safety is enforced via link owner and parent dir.
    if not stat.S_ISLNK(lst.st_mode) and (lst.st_mode & 0o022):
        raise SudoGateSecurityError(
            f"Privileged path {entry_path} is group- or world-writable "
            f"({oct(stat.S_IMODE(lst.st_mode))})",
            exit_code=EXIT_REFUSED,
        )


def _verify_chain_recursive(
    target: Path,
    *,
    check_owner: bool,
    allow_missing_leaf: bool,
    depth: int,
    verified_paths: set[str],
) -> Path:
    if depth > _MAX_SYMLINK_DEPTH:
        raise SudoGateSecurityError(
            f"Too many symlink hops while verifying {target}",
            exit_code=EXIT_REFUSED,
        )
    raw = os.path.normpath(str(target))
    if not os.path.isabs(raw):
        raise SudoGateSecurityError(
            f"Privileged path must be absolute, got {target}",
            exit_code=EXIT_REFUSED,
        )

    parts = Path(raw).parts
    current = Path(parts[0])
    for index, part in enumerate(parts):
        current = Path(part) if index == 0 else current / part
        key = str(current)
        if key in verified_paths:
            continue
        try:
            lst = os.lstat(current)
        except OSError as exc:
            if allow_missing_leaf and index == len(parts) - 1:
                return current
            raise SudoGateSecurityError(
                f"Required path {current} is missing or unreadable: {exc}",
                exit_code=EXIT_REFUSED,
            ) from exc
        _check_single_entry_root_trust(current, lst, check_owner=check_owner)
        if stat.S_ISLNK(lst.st_mode):
            link_target = os.readlink(current)
            resolved_next = (
                Path(link_target) if os.path.isabs(link_target) else current.parent / link_target
            )
            current = _verify_chain_recursive(
                resolved_next,
                check_owner=check_owner,
                allow_missing_leaf=allow_missing_leaf and index == len(parts) - 1,
                depth=depth + 1,
                verified_paths=verified_paths,
            )
            verified_paths.add(key)
        else:
            verified_paths.add(key)
    return current


def verify_root_owned_tree(
    path: Path,
    *,
    check_owner: bool = True,
    check_descendants: bool = False,
    allow_missing_leaf: bool = False,
) -> None:
    """Verify *path*, every ancestor directory, and any symlink target are root-owned and safe.

    Every non-symlink entry in the ancestor chain (and every resolved symlink target)
    must be owned by ``uid == 0`` (when *check_owner* is True) and must not have group
    or world write bits (``mode & 0o022 == 0``). When *check_descendants* is True and
    the resolved path is a directory, the same invariant is enforced across its tree.
    """
    verified_paths: set[str] = set()
    resolved = _verify_chain_recursive(
        path,
        check_owner=check_owner,
        allow_missing_leaf=allow_missing_leaf,
        depth=0,
        verified_paths=verified_paths,
    )
    if not check_descendants or not resolved.is_dir():
        return
    for root, dirs, files in os.walk(resolved, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            child = root_path / name
            try:
                lst = os.lstat(child)
            except OSError as exc:
                raise SudoGateSecurityError(
                    f"Cannot stat {child} during tree verification: {exc}",
                    exit_code=EXIT_REFUSED,
                ) from exc
            _check_single_entry_root_trust(child, lst, check_owner=check_owner)
            if stat.S_ISLNK(lst.st_mode):
                link_target = os.readlink(child)
                resolved_target = (
                    Path(link_target) if os.path.isabs(link_target) else child.parent / link_target
                )
                _verify_chain_recursive(
                    resolved_target,
                    check_owner=check_owner,
                    allow_missing_leaf=False,
                    depth=1,
                    verified_paths=verified_paths,
                )


def record_consumed_jti(
    db_path: Path,
    *,
    jti: str,
    expires_at: int,
    now: int,
) -> None:
    """Atomically record a consumed one-shot grant ``jti`` in SQLite to prevent replay."""
    db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0, isolation_level=None)
    try:
        with contextlib.suppress(OSError):
            os.chmod(db_path, 0o600)
        conn.execute("PRAGMA busy_timeout = 10000")
        with contextlib.suppress(sqlite3.OperationalError):
            conn.execute("PRAGMA journal_mode = WAL")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS consumed_grants ("
            "jti TEXT PRIMARY KEY, "
            "expires_at INTEGER NOT NULL"
            ")"
        )
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("DELETE FROM consumed_grants WHERE expires_at <= ?", (now,))
        try:
            conn.execute(
                "INSERT INTO consumed_grants (jti, expires_at) VALUES (?, ?)",
                (jti, expires_at),
            )
            conn.execute("COMMIT")
        except sqlite3.IntegrityError as exc:
            conn.execute("ROLLBACK")
            raise SudoGateSecurityError(
                f"One-shot grant {jti!r} was already consumed (replay refused)",
                exit_code=EXIT_REFUSED,
            ) from exc
    finally:
        conn.close()


def _verify_template_claims(
    claims: Mapping[str, Any],
    *,
    expected_argv: Sequence[str],
    expected_cwd: str,
    expected_argv0_sha256: str | None,
) -> None:
    """Check a template grant against this host's own catalog, never the server's word."""
    template_id = claims["template_id"]
    template = COMMAND_TEMPLATES.get(template_id) if isinstance(template_id, str) else None
    if template is None:
        raise SudoGateSecurityError(f"Grant names an unknown command template {template_id!r}")
    try:
        template.check_argv(expected_argv)
    except TemplateMismatchError as exc:
        raise SudoGateSecurityError(
            f"Command is outside the granted template {template_id!r}: {exc}"
        ) from exc
    if not template.ignore_cwd and claims.get("cwd") != expected_cwd:
        raise SudoGateSecurityError("Grant cwd does not match the current working directory")
    if claims.get("dur") not in TEMPLATE_DURATIONS:
        raise SudoGateSecurityError("A template grant must be a lasting grant")
    # An exact grant may omit the digest; a template grant must bind the approved binary.
    if not expected_argv0_sha256 or claims.get("argv0_sha256") != expected_argv0_sha256:
        raise SudoGateSecurityError("Grant argv0_sha256 does not match the executable on disk")


def verify_sudo_grant_offline(
    signed_token: str,
    *,
    public_key: Ed25519PublicKey | dict[str, Any] | str,
    pinned_kid: str | None,
    expected_host_id: str,
    expected_argv: Sequence[str],
    expected_cwd: str,
    expected_ruid: int = 0,
    expected_rgid: int = 0,
    expected_caller_uid: int | None = None,
    expected_session_id: str | None = None,
    session_attribution_verified: bool = False,
    expected_nonce: str | None = None,
    expected_argv0_sha256: str | None = None,
    has_writable_warning: bool = False,
    consumed_db_path: Path | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify an Ed25519 ``sudo`` grant offline against the pinned server public key.

    A grant covers one exact ``argv`` and ``cwd``, or, when it carries ``template_id``, whatever
    that template of the built-in catalog allows.
    """
    import jwt

    check_now = now if now is not None else int(time.time())
    try:
        header = jwt.get_unverified_header(signed_token)
    except jwt.InvalidTokenError as exc:
        raise SudoGateSecurityError(f"Malformed grant token header: {exc}") from exc

    if header.get("alg") != "EdDSA":
        raise SudoGateSecurityError(
            f"Refusing grant signed with unsupported algorithm {header.get('alg')!r}"
        )
    if pinned_kid and header.get("kid") != pinned_kid:
        raise SudoGateSecurityError(
            f"Grant key id {header.get('kid')!r} does not match pinned kid {pinned_kid!r}"
        )

    try:
        claims = _decode_eddsa_grant(signed_token, public_key, now=check_now)
    except jwt.InvalidTokenError as exc:
        raise SudoGateSecurityError(f"Offline Ed25519 grant verification failed: {exc}") from exc

    iat = claims.get("iat")
    if not isinstance(iat, int) or iat > check_now + MAX_CLOCK_SKEW_SECONDS:
        raise SudoGateSecurityError("Grant 'iat' claim is invalid or too far in the future")

    if claims.get("act") != "sudo":
        raise SudoGateSecurityError(
            f"Grant action mismatch: expected 'sudo', got {claims.get('act')!r}"
        )
    if claims.get("hid") != expected_host_id:
        raise SudoGateSecurityError("Grant host_id does not match this host")
    if "template_id" in claims:
        _verify_template_claims(
            claims,
            expected_argv=expected_argv,
            expected_cwd=expected_cwd,
            expected_argv0_sha256=expected_argv0_sha256,
        )
    else:
        if claims.get("argv") != list(expected_argv):
            raise SudoGateSecurityError("Grant argv does not match the requested command")
        if claims.get("cwd") != expected_cwd:
            raise SudoGateSecurityError("Grant cwd does not match the current working directory")
    if claims.get("ruid") != expected_ruid or claims.get("rgid") != expected_rgid:
        raise SudoGateSecurityError("Grant target uid/gid does not match")

    claim_cuid = claims.get("cuid")
    if expected_caller_uid is not None:
        if claim_cuid != expected_caller_uid:
            raise SudoGateSecurityError("Grant caller_uid does not match the invoking user")
    elif claim_cuid is not None:
        raise SudoGateSecurityError("Grant is bound to a caller_uid that was not verified")

    scope_type = claims.get("scp")
    scope_value = claims.get("scv")
    if scope_type == "session":
        if not session_attribution_verified:
            raise SudoGateSecurityError(
                "Refusing session-scoped grant without verified session attribution"
            )
        if not expected_session_id or scope_value != expected_session_id:
            raise SudoGateSecurityError("Session-scoped grant does not match attributed session")
    elif scope_type == "host":
        if scope_value != expected_host_id:
            raise SudoGateSecurityError("Host-scoped grant does not match this host")
    else:
        raise SudoGateSecurityError(f"Grant scope {scope_type!r} is not allowed for sudo")

    duration = claims.get("dur")
    if duration not in ("once", "1h", "until_revoked"):
        raise SudoGateSecurityError(f"Grant duration {duration!r} is not supported")
    if has_writable_warning and duration != "once":
        raise SudoGateSecurityError(
            "Refusing lasting grant for an agent-writable or non-root executable/script"
        )
    if duration != "once" and requires_one_shot(expected_argv):
        raise SudoGateSecurityError(
            "Refusing lasting grant for an interpreter or a command that runs other programs"
        )

    exp = claims.get("exp")
    if duration in ("once", "1h"):
        if not isinstance(exp, int) or exp <= check_now:
            raise SudoGateSecurityError("Grant is missing a valid future 'exp' claim")

    claim_sha = claims.get("argv0_sha256")
    if (
        claim_sha is not None
        and expected_argv0_sha256 is not None
        and claim_sha != expected_argv0_sha256
    ):
        raise SudoGateSecurityError("Grant argv0_sha256 does not match the executable on disk")

    if duration == "once":
        if not expected_nonce or claims.get("nonce") != expected_nonce:
            raise SudoGateSecurityError("One-shot grant nonce does not match this request")
        jti = claims.get("jti")
        if not isinstance(jti, str) or not jti:
            raise SudoGateSecurityError("One-shot grant is missing 'jti'")
        if consumed_db_path is not None:
            if not isinstance(exp, int):
                raise SudoGateSecurityError("One-shot grant is missing integer 'exp'")
            record_consumed_jti(
                consumed_db_path,
                jti=jti,
                expires_at=exp,
                now=check_now,
            )

    return claims
