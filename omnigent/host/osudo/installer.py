"""Install, uninstall, and inspect ``/etc/sudoers.d/omnigent`` + ``omnigent-sudo-gate``."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import platform
import pwd
import shutil
import stat
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from omnigent.host.osudo.constants import (
    DEFAULT_AUDIT_LOG_PATH,
    DEFAULT_CONFIG_D_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CONSUMED_DB_PATH,
    DEFAULT_GATE_PATH,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SUDOERS_PATH,
    DEFAULT_WRAPPER_PATH,
    EXIT_REFUSED,
    GATE_RUNTIME_IMPORTS,
    GATE_RUNTIME_PACKAGES,
    MAX_REQUEST_TIMEOUT_SECONDS,
)
from omnigent.host.osudo.security import SudoGateSecurityError, verify_root_owned_tree
from omnigent.host.osudo.sudoers import (
    ALLOW_ALL_RULE,
    SudoersValidationError,
    config_path_for_user,
    parse_sudoers_allowed_commands,
    parse_sudoers_users,
    render_sudoers_content,
    sudoers_path_for_user,
    validate_sudoers_content,
    validate_username,
)

_SYSTEM_PYTHON_CANDIDATES: tuple[str, ...] = (
    "/usr/bin/python3",
    "/usr/local/bin/python3",
    "/Library/Frameworks/Python.framework/Versions/Current/bin/python3",
)
_UV_SYSTEM_CANDIDATES: tuple[str, ...] = (
    "/usr/local/bin/uv",
    "/usr/bin/uv",
    "/opt/homebrew/bin/uv",
    "/root/.local/bin/uv",
    "/root/.cargo/bin/uv",
)
# The gate runtime (the modules `_stage_runtime_package` copies) is kept 3.9-compatible so
# stock macOS `/usr/bin/python3` (3.9, root-owned) works out of the box. The installer
# itself runs under the CLI's own (>= 3.12) interpreter.
_MIN_PYTHON_VERSION = (3, 9)
# Downloaded by ``uv`` when no existing interpreter is root-trusted.
_STANDALONE_PYTHON_VERSION = "3.12"


class OsudoInstallError(RuntimeError):
    """Raised when installing or removing ``omnigent-sudo-gate`` fails."""


@dataclass(frozen=True)
class OsudoPaths:
    """Filesystem layout for ``omnigent-sudo-gate`` (overridable in tests)."""

    sudoers_path: Path = DEFAULT_SUDOERS_PATH
    config_path: Path = DEFAULT_CONFIG_PATH
    gate_path: Path = DEFAULT_GATE_PATH
    runtime_dir: Path = DEFAULT_RUNTIME_DIR
    wrapper_path: Path = DEFAULT_WRAPPER_PATH
    audit_log_path: Path = DEFAULT_AUDIT_LOG_PATH
    consumed_db_path: Path = DEFAULT_CONSUMED_DB_PATH
    config_d_dir: Path | None = None

    @property
    def resolved_config_d_dir(self) -> Path:
        """Per-user config directory (defaults to ``<config_path.parent>/sudo-gate.d``)."""
        if self.config_d_dir is not None:
            return self.config_d_dir
        if self.config_path == DEFAULT_CONFIG_PATH:
            return DEFAULT_CONFIG_D_DIR
        return self.config_path.parent / "sudo-gate.d"

    @property
    def sudoers_dir(self) -> Path:
        """Directory holding sudoers drop-in files (``/etc/sudoers.d``)."""
        return self.sudoers_path.parent

    def user_config_path(self, username: str) -> Path:
        """Return ``<config_d_dir>/<username>.yaml`` after validating *username*."""
        return config_path_for_user(username, config_d_dir=self.resolved_config_d_dir)

    def user_sudoers_path(self, username: str) -> Path:
        """Return ``<sudoers_dir>/omnigent-<sanitized_user>`` after validating *username*."""
        return sudoers_path_for_user(username, sudoers_dir=self.sudoers_dir)


DEFAULT_OSUDO_PATHS = OsudoPaths()


def _root_group_id(system: str | None = None) -> int:
    # root:root (0) on Linux, root:wheel (0) on macOS.
    _ = system
    return 0


def _harden_tree_permissions(root_dir: Path, *, chown_root: bool) -> None:
    """Strip group/world write bits across *root_dir* and chown to root when requested."""
    gid = _root_group_id()
    do_chown = chown_root and os.geteuid() == 0

    def _harden_entry(entry: Path) -> None:
        lst = os.lstat(entry)
        if not stat.S_ISLNK(lst.st_mode):
            safe_mode = stat.S_IMODE(lst.st_mode) & ~0o022
            if safe_mode != stat.S_IMODE(lst.st_mode):
                os.chmod(entry, safe_mode)
        if do_chown:
            os.lchown(entry, 0, gid)

    _harden_entry(root_dir)
    for root, dirs, files in os.walk(root_dir, followlinks=False):
        root_path = Path(root)
        for name in (*dirs, *files):
            _harden_entry(root_path / name)


def _deepest_existing_ancestor(path: Path) -> Path:
    cur = path
    while not cur.exists() and not cur.is_symlink():
        if cur.parent == cur:
            break
        cur = cur.parent
    return cur


def _atomic_write_file(
    path: Path,
    content: bytes,
    *,
    mode: int,
    chown_root: bool = False,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        if chown_root and os.geteuid() == 0:
            os.chown(temp_path, 0, _root_group_id())
        os.replace(temp_path, path)
        os.chmod(path, mode)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _render_launcher_script(
    *,
    python_executable: str,
    runtime_dir: Path,
    module_name: str,
    extra_sys_paths: Sequence[str] = (),
    enforce_root_ownership: bool = True,
) -> bytes:
    """Render an isolated-mode (``python -I``) launcher with runtime root-trust checks.

    When *enforce_root_ownership* is True (the default for ``omnigent-sudo-gate``),
    the launcher verifies using only Python stdlib (``os``, ``stat``, ``sys``) that
    ``sys.executable``, the launcher itself, ``runtime_dir``, and every ``sys.path``
    directory (plus every ancestor dir and symlink target) are owned by ``uid == 0``
    and not group/world-writable before importing any third-party or Omnigent module.
    """
    paths_literal = repr([str(runtime_dir), *extra_sys_paths])
    if enforce_root_ownership:
        guard_block = (
            "import os, stat\n"
            "def _fail_trust(_msg):\n"
            "    sys.stderr.write('omnigent-sudo-gate: ' + _msg + '\\n')\n"
            f"    raise SystemExit({EXIT_REFUSED})\n"
            "def _verify_chain(_raw, _allow_missing=False, _depth=0, _seen=None):\n"
            "    if _seen is None:\n"
            "        _seen = set()\n"
            "    if _depth > 40:\n"
            "        _fail_trust('too many symlink hops while verifying ' + str(_raw))\n"
            "    if not isinstance(_raw, str) or not _raw or not os.path.isabs(_raw):\n"
            "        _fail_trust('untrusted non-absolute runtime path: ' + repr(_raw))\n"
            "    _norm = os.path.normpath(_raw)\n"
            "    _parts = _norm.split(os.sep)\n"
            "    _cur = os.sep\n"
            "    _segs = [os.sep] + [_s for _s in _parts if _s]\n"
            "    for _i, _seg in enumerate(_segs):\n"
            "        _cur = os.sep if _i == 0 else os.path.join(_cur, _seg)\n"
            "        if _cur in _seen:\n"
            "            continue\n"
            "        try:\n"
            "            _st = os.lstat(_cur)\n"
            "        except OSError:\n"
            "            if _allow_missing and _i == len(_segs) - 1:\n"
            "                return _cur\n"
            "            _fail_trust('missing runtime path: ' + _cur)\n"
            "        if _st.st_uid != 0:\n"
            "            _fail_trust('runtime path not owned by root: ' + _cur)\n"
            "        if not stat.S_ISLNK(_st.st_mode) and (_st.st_mode & 0o022):\n"
            "            _fail_trust('runtime path is group- or world-writable: ' + _cur)\n"
            "        if stat.S_ISLNK(_st.st_mode):\n"
            "            _tgt = os.readlink(_cur)\n"
            "            _nxt = (\n"
            "                _tgt if os.path.isabs(_tgt)\n"
            "                else os.path.join(os.path.dirname(_cur), _tgt)\n"
            "            )\n"
            "            _leaf_ok = _allow_missing and _i == len(_segs) - 1\n"
            "            _cur = _verify_chain(_nxt, _leaf_ok, _depth + 1, _seen)\n"
            "        _seen.add(_cur)\n"
            "    return _cur\n"
            "for _req in (sys.executable, os.path.abspath(__file__)):\n"
            "    _verify_chain(_req, False)\n"
            f"for _p in reversed({paths_literal}):\n"
            "    _verify_chain(_p, False)\n"
            "    if _p not in sys.path:\n"
            "        sys.path.insert(0, _p)\n"
            "for _sp in list(sys.path):\n"
            "    _verify_chain(_sp, True)\n"
        )
    else:
        guard_block = (
            f"for _p in reversed({paths_literal}):\n"
            "    if _p not in sys.path:\n"
            "        sys.path.insert(0, _p)\n"
        )

    script = (
        f"#!{python_executable} -I\n"
        "import sys\n"
        f"{guard_block}"
        f"from {module_name} import main\n"
        "raise SystemExit(main())\n"
    )
    return script.encode("utf-8")


def _stage_runtime_package(runtime_dir: Path, *, chown_root: bool = False) -> None:
    """Copy the self-contained ``omnigent.host.osudo`` modules into root-owned storage.

    Replaces only the ``omnigent/`` subdirectory atomically so an isolated
    ``runtime_dir/venv`` sibling is preserved intact across upgrades.
    """
    import omnigent as omnigent_pkg

    pkg_root = Path(omnigent_pkg.__file__).resolve().parent
    files_to_copy = [
        Path("host/osudo/__init__.py"),
        Path("host/osudo/constants.py"),
        Path("host/osudo/security.py"),
        Path("host/osudo/templates.py"),
        Path("host/osudo/attribution.py"),
        Path("host/osudo/sudoers.py"),
        Path("host/osudo/gate.py"),
        Path("host/osudo/wrapper.py"),
    ]

    runtime_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    if chown_root and os.geteuid() == 0:
        os.chown(runtime_dir, 0, _root_group_id())
    os.chmod(runtime_dir, 0o755)

    target_pkg_dir = runtime_dir / "omnigent"
    staging = runtime_dir / f".omnigent.{os.getpid()}.staging"
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        init_dirs = [
            staging,
            staging / "host",
        ]
        for directory in init_dirs:
            directory.mkdir(mode=0o755, parents=True, exist_ok=True)
            init_file = directory / "__init__.py"
            if not init_file.exists():
                init_file.write_text(
                    '"""Isolated omnigent-sudo-gate runtime."""\n', encoding="utf-8"
                )
                os.chmod(init_file, 0o644)

        for rel in files_to_copy:
            src = pkg_root / rel
            if not src.is_file():
                continue
            dst = staging / rel
            dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, 0o644)

        _harden_tree_permissions(staging, chown_root=chown_root)

        backup = runtime_dir / f".omnigent.{os.getpid()}.old"
        if target_pkg_dir.exists():
            os.replace(target_pkg_dir, backup)
        try:
            os.replace(staging, target_pkg_dir)
        except Exception:
            if backup.exists() and not target_pkg_dir.exists():
                os.replace(backup, target_pkg_dir)
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _inspect_python_runtime(
    python_executable: str,
) -> tuple[tuple[int, int], list[str], list[str]]:
    """Inspect a Python interpreter in ``-I`` mode: version, ``sys.path``, missing deps."""
    probe_code = (
        "import importlib.util, json, sys\n"
        f"mods = {list(GATE_RUNTIME_IMPORTS)!r}\n"
        "missing = [m for m in mods if importlib.util.find_spec(m) is None]\n"
        "out = {'version': list(sys.version_info[:2]), 'sys_path': list(sys.path), "
        "'missing': missing}\n"
        "print(json.dumps(out))\n"
    )
    try:
        proc = subprocess.run(
            [python_executable, "-I", "-c", probe_code],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OsudoInstallError(
            f"Failed to probe Python interpreter {python_executable}: {exc}"
        ) from exc
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise OsudoInstallError(
            f"Python interpreter {python_executable} failed isolated probe: {detail}"
        )
    try:
        data = json.loads(proc.stdout)
        ver = data["version"]
        version_tuple = (int(ver[0]), int(ver[1]))
        sys_paths = [str(p) for p in data["sys_path"]]
        missing = [str(m) for m in data["missing"]]
    except (ValueError, KeyError, TypeError) as exc:
        raise OsudoInstallError(
            f"Unexpected probe output from {python_executable}: {proc.stdout!r}"
        ) from exc
    if version_tuple < _MIN_PYTHON_VERSION:
        raise OsudoInstallError(
            f"Python interpreter {python_executable} is {version_tuple[0]}.{version_tuple[1]}; "
            f"requires >= {_MIN_PYTHON_VERSION[0]}.{_MIN_PYTHON_VERSION[1]}"
        )
    return version_tuple, sys_paths, missing


def verify_python_trust(
    python_executable: str,
    *,
    runtime_dir: Path | None = None,
    extra_sys_paths: Sequence[str] = (),
    check_owner: bool = True,
) -> list[str]:
    """Verify *python_executable*, its ``-I`` ``sys.path``, and runtime dirs are root-trusted."""
    try:
        verify_root_owned_tree(Path(python_executable), check_owner=check_owner)
    except SudoGateSecurityError as exc:
        raise OsudoInstallError(
            f"Untrusted Python interpreter {python_executable}: {exc}"
        ) from exc

    _ver, sys_paths, _missing = _inspect_python_runtime(python_executable)
    for entry in sys_paths:
        if not entry or not os.path.isabs(entry):
            raise OsudoInstallError(
                f"Untrusted non-absolute sys.path entry {entry!r} for {python_executable}"
            )
        try:
            verify_root_owned_tree(
                Path(entry),
                check_owner=check_owner,
                allow_missing_leaf=True,
            )
        except SudoGateSecurityError as exc:
            raise OsudoInstallError(
                f"Untrusted sys.path entry {entry!r} for {python_executable}: {exc}"
            ) from exc

    if runtime_dir is not None:
        try:
            verify_root_owned_tree(runtime_dir, check_owner=check_owner)
        except SudoGateSecurityError as exc:
            raise OsudoInstallError(f"Untrusted runtime_dir {runtime_dir}: {exc}") from exc

    for extra in extra_sys_paths:
        if not extra or not os.path.isabs(extra):
            raise OsudoInstallError(f"Untrusted extra sys.path entry {extra!r}")
        try:
            verify_root_owned_tree(Path(extra), check_owner=check_owner)
        except SudoGateSecurityError as exc:
            raise OsudoInstallError(f"Untrusted extra sys.path entry {extra!r}: {exc}") from exc

    return sys_paths


def _check_base_python(candidate: str) -> None:
    """Raise unless *candidate* and the stdlib it runs from are root-trusted.

    The path alone is not enough: Apple's ``/usr/bin/python3`` is a root-owned shim that runs
    an interpreter under the group-writable ``/Applications``, and a venv built from it would
    link there. ``site-packages`` is skipped because an isolated venv does not inherit it.
    """
    verify_root_owned_tree(Path(candidate), check_owner=True)
    _ver, sys_paths, _missing = _inspect_python_runtime(candidate)
    for entry in sys_paths:
        if os.path.basename(entry) not in ("site-packages", "dist-packages"):
            verify_root_owned_tree(Path(entry), check_owner=True, allow_missing_leaf=True)


def _provision_standalone_python(python_dir: Path, *, chown_root: bool) -> list[str]:
    """Download a standalone CPython into *python_dir* with ``uv`` and return its interpreters."""
    uv_bin = _find_uv_binary(enforce_trust=chown_root)
    if not uv_bin:
        raise OsudoInstallError("`uv` was not found to download a standalone Python")
    # Never write an interpreter as root below a directory another user can change.
    try:
        verify_root_owned_tree(_deepest_existing_ancestor(python_dir), check_owner=True)
    except SudoGateSecurityError as exc:
        raise OsudoInstallError(
            f"Refusing to install a standalone Python into {python_dir}: {exc}"
        ) from exc
    python_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="omnigent-osudo-uv-") as tmp_cache:
        proc = _run_venv_subprocess(
            [
                uv_bin,
                "python",
                "install",
                "--no-config",
                "--no-bin",
                "--install-dir",
                str(python_dir),
                "--cache-dir",
                tmp_cache,
                _STANDALONE_PYTHON_VERSION,
            ],
            timeout=600,
            error_prefix=f"Failed to install a standalone Python into {python_dir}",
        )
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout).strip()
        raise OsudoInstallError(
            f"Failed to install a standalone Python into {python_dir}: {detail}"
        )
    # The unprivileged ``osudo`` wrapper runs this interpreter, so a strict umask must not
    # leave it readable by root only.
    for root, dirs, files in os.walk(python_dir):
        for path in (Path(root), *(Path(root) / name for name in (*dirs, *files))):
            if not path.is_symlink():
                mode = stat.S_IMODE(path.stat().st_mode)
                executable = path.is_dir() or mode & stat.S_IXUSR
                path.chmod(mode | 0o444 | (0o111 if executable else 0))
    _harden_tree_permissions(python_dir, chown_root=chown_root)
    return _standalone_pythons(python_dir)


def _standalone_pythons(python_dir: Path) -> list[str]:
    return [str(path) for path in sorted(python_dir.glob("*/bin/python3"), reverse=True)]


def _resolve_trusted_python(
    python_executable: str | None,
    *,
    require_root_owned: bool,
    standalone_dir: Path | None = None,
    provision: bool = False,
    chown_root: bool = False,
) -> str:
    """Resolve a Python 3.9+ interpreter, enforcing root ownership when *require_root_owned*."""
    if python_executable is not None:
        candidate = Path(python_executable)
        if not candidate.is_absolute():
            raise OsudoInstallError(
                f"Python interpreter path must be absolute, got {python_executable!r}"
            )
        if not candidate.exists() or not os.access(candidate, os.X_OK):
            raise OsudoInstallError(f"Python interpreter {python_executable!r} is not executable")
        if require_root_owned:
            try:
                verify_root_owned_tree(candidate, check_owner=True)
            except SudoGateSecurityError as exc:
                raise OsudoInstallError(
                    f"Refusing non-root-owned or writable Python interpreter "
                    f"{python_executable!r}: {exc}"
                ) from exc
        _inspect_python_runtime(str(candidate))
        return str(candidate)

    if not require_root_owned:
        return sys.executable

    errors: list[str] = []

    def _first_trusted(candidates: Sequence[str]) -> str | None:
        for cand in dict.fromkeys(candidates):
            if not cand or not Path(cand).exists() or not os.access(cand, os.X_OK):
                continue
            try:
                _check_base_python(cand)
                return cand
            except (SudoGateSecurityError, OsudoInstallError) as exc:
                errors.append(f"{cand}: {exc}")
        return None

    standalone = _standalone_pythons(standalone_dir) if standalone_dir else []
    found = _first_trusted((sys.executable, *standalone, *_SYSTEM_PYTHON_CANDIDATES))
    if found is None and provision and standalone_dir:
        try:
            found = _first_trusted(
                _provision_standalone_python(standalone_dir, chown_root=chown_root)
            )
        except OsudoInstallError as exc:
            errors.append(str(exc))
    if found is not None:
        return found
    detail = "; ".join(errors) if errors else "no candidates found"
    raise OsudoInstallError(
        "No root-owned, non-writable Python 3.9+ interpreter found for omnigent-sudo-gate "
        f"(pass --python to specify one): {detail}"
    )


def _verify_uv_candidate(candidate: Path, *, allowed_uids: set[int] | None) -> bool:
    """Return True if *candidate* is an executable regular file meeting ownership/mode checks."""
    try:
        resolved = candidate.resolve(strict=True)
        resolved_st = os.stat(resolved)
    except OSError:
        return False
    if not stat.S_ISREG(resolved_st.st_mode) or not os.access(resolved, os.X_OK):
        return False
    if allowed_uids is None:
        return True

    def _chain_ok(raw: str, depth: int = 0) -> str | None:
        if depth > 40 or not raw or not os.path.isabs(raw):
            return None
        norm = os.path.normpath(raw)
        segs = [os.sep] + [part for part in norm.split(os.sep) if part]
        cur = os.sep
        for idx, seg in enumerate(segs):
            cur = os.sep if idx == 0 else os.path.join(cur, seg)
            try:
                st = os.lstat(cur)
            except OSError:
                return None
            if st.st_uid not in allowed_uids:
                return None
            if not stat.S_ISLNK(st.st_mode) and (st.st_mode & 0o022):
                return None
            if stat.S_ISLNK(st.st_mode):
                raw_link = os.readlink(cur)
                nxt = (
                    raw_link
                    if os.path.isabs(raw_link)
                    else os.path.join(os.path.dirname(cur), raw_link)
                )
                resolved_cur = _chain_ok(nxt, depth + 1)
                if resolved_cur is None:
                    return None
                cur = resolved_cur
        return cur

    return _chain_ok(str(candidate)) is not None


def _find_uv_binary(*, enforce_trust: bool) -> str | None:
    """Locate ``uv`` even under ``sudo``'s stripped ``secure_path``."""
    raw_candidates: list[Path] = []
    which_uv = shutil.which("uv")
    if which_uv:
        raw_candidates.append(Path(which_uv))
    for sys_path in _UV_SYSTEM_CANDIDATES:
        path = Path(sys_path)
        if path not in raw_candidates:
            raw_candidates.append(path)

    sudo_uid: int | None = None
    sudo_user = (os.environ.get("SUDO_USER") or "").strip()
    if sudo_user and sudo_user != "root":
        try:
            pw = pwd.getpwnam(sudo_user)
        except KeyError:
            pw = None
        if pw is not None and pw.pw_uid > 0:
            sudo_uid = pw.pw_uid
            for rel in (Path(".local/bin/uv"), Path(".cargo/bin/uv")):
                cand = Path(pw.pw_dir) / rel
                if cand not in raw_candidates:
                    raw_candidates.append(cand)

    if not enforce_trust:
        for cand in raw_candidates:
            if _verify_uv_candidate(cand, allowed_uids=None):
                return str(cand)
        return None

    # Prefer a root-owned uv binary before accepting one owned by the invoking SUDO_USER.
    for cand in raw_candidates:
        if _verify_uv_candidate(cand, allowed_uids={0}):
            return str(cand)
    if sudo_uid is not None:
        for cand in raw_candidates:
            if _verify_uv_candidate(cand, allowed_uids={0, sudo_uid}):
                return str(cand)
    return None


def _venv_install_remediation() -> str:
    pkgs = ", ".join(GATE_RUNTIME_PACKAGES)
    return (
        "Install python3-venv/pip for the system Python (e.g. `apt install python3-venv`), "
        "make `uv` available on PATH or at `/usr/local/bin/uv`, or pass `--python` pointing "
        f"to a root-owned Python with {pkgs} pre-installed."
    )


def _run_venv_subprocess(
    argv: Sequence[str], *, timeout: int, error_prefix: str
) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            argv,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise OsudoInstallError(f"{error_prefix}: {exc}") from exc


def _provision_isolated_venv(
    base_python: str,
    venv_dir: Path,
    *,
    chown_root: bool,
) -> Path:
    """Atomically create a root-owned ``0755`` isolated venv at *venv_dir* with gate deps."""
    venv_dir.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    staging = venv_dir.parent / f".{venv_dir.name}.{os.getpid()}.staging"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)

    try:
        create_proc = _run_venv_subprocess(
            [base_python, "-I", "-m", "venv", "--clear", str(staging)],
            timeout=120,
            error_prefix=f"Failed to create isolated gate venv at {venv_dir}",
        )

        has_pip = create_proc.returncode == 0
        create_err = (create_proc.stderr or create_proc.stdout).strip()
        uv_bin: str | None = None

        if not has_pip:
            # Debian/Ubuntu without python3-venv fails at ensurepip after creating partial files.
            shutil.rmtree(staging, ignore_errors=True)
            fallback_proc = _run_venv_subprocess(
                [base_python, "-I", "-m", "venv", "--clear", "--without-pip", str(staging)],
                timeout=120,
                error_prefix=f"Failed to create isolated gate venv at {venv_dir}",
            )
            if fallback_proc.returncode != 0:
                shutil.rmtree(staging, ignore_errors=True)
                uv_bin = _find_uv_binary(enforce_trust=chown_root)
                uv_created = False
                uv_create_err = ""
                if uv_bin:
                    with tempfile.TemporaryDirectory(prefix="omnigent-osudo-uv-") as tmp_cache:
                        uv_venv_proc = _run_venv_subprocess(
                            [
                                uv_bin,
                                "venv",
                                "--no-config",
                                "--no-python-downloads",
                                "--python",
                                base_python,
                                "--clear",
                                "--cache-dir",
                                tmp_cache,
                                str(staging),
                            ],
                            timeout=120,
                            error_prefix=(
                                f"Failed to create isolated gate venv at {venv_dir} via uv"
                            ),
                        )
                    uv_created = uv_venv_proc.returncode == 0
                    uv_create_err = (uv_venv_proc.stderr or uv_venv_proc.stdout).strip()
                if not uv_created:
                    detail = (
                        uv_create_err
                        or create_err
                        or (fallback_proc.stderr or fallback_proc.stdout).strip()
                    )
                    raise OsudoInstallError(
                        f"Failed to create isolated gate venv at {venv_dir} using {base_python}: "
                        f"{detail}. {_venv_install_remediation()}"
                    )

        venv_python = staging / "bin" / "python3"
        if not venv_python.exists():
            venv_python = staging / "bin" / "python"
        if not venv_python.exists():
            raise OsudoInstallError(f"Isolated gate venv at {venv_dir} is missing bin/python3")

        installed = False
        pip_err = create_err
        if has_pip:
            pip_proc = _run_venv_subprocess(
                [
                    str(venv_python),
                    "-I",
                    "-m",
                    "pip",
                    "install",
                    "--no-input",
                    "--no-cache-dir",
                    "--disable-pip-version-check",
                    *GATE_RUNTIME_PACKAGES,
                ],
                timeout=300,
                error_prefix=f"Failed to run pip in isolated gate venv {venv_dir}",
            )
            installed = pip_proc.returncode == 0
            pip_err = (pip_proc.stderr or pip_proc.stdout).strip()

        if not installed:
            if uv_bin is None:
                uv_bin = _find_uv_binary(enforce_trust=chown_root)
            uv_err = ""
            if uv_bin:
                with tempfile.TemporaryDirectory(prefix="omnigent-osudo-uv-") as tmp_cache:
                    uv_proc = _run_venv_subprocess(
                        [
                            uv_bin,
                            "pip",
                            "install",
                            "--no-config",
                            "--link-mode",
                            "copy",
                            "--cache-dir",
                            tmp_cache,
                            "--python",
                            str(venv_python),
                            *GATE_RUNTIME_PACKAGES,
                        ],
                        timeout=300,
                        error_prefix=(
                            f"Failed to run uv pip install in isolated gate venv {venv_dir}"
                        ),
                    )
                installed = uv_proc.returncode == 0
                uv_err = (uv_proc.stderr or uv_proc.stdout).strip()
            if not installed:
                pkgs = ", ".join(GATE_RUNTIME_PACKAGES)
                detail = uv_err or pip_err or "neither pip nor uv is available"
                raise OsudoInstallError(
                    f"Failed to install minimal gate dependencies ({pkgs}) "
                    f"into isolated venv {venv_dir}: {detail}. {_venv_install_remediation()}"
                )

        _harden_tree_permissions(staging, chown_root=chown_root)
        try:
            verify_root_owned_tree(staging, check_owner=chown_root, check_descendants=True)
        except SudoGateSecurityError as exc:
            raise OsudoInstallError(
                f"Isolated gate venv {venv_dir} failed ownership verification: {exc}"
            ) from exc

        backup = venv_dir.parent / f".{venv_dir.name}.{os.getpid()}.old"
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        if venv_dir.exists():
            os.replace(venv_dir, backup)
        try:
            os.replace(staging, venv_dir)
            final_python = venv_dir / "bin" / venv_python.name
            _ver, _paths, missing = _inspect_python_runtime(str(final_python))
            if missing:
                raise OsudoInstallError(
                    f"Isolated gate venv {venv_dir} is missing required modules: "
                    f"{', '.join(missing)}"
                )
        except Exception:
            if venv_dir.exists():
                shutil.rmtree(venv_dir, ignore_errors=True)
            if backup.exists():
                os.replace(backup, venv_dir)
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
        return final_python
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def public_key_fingerprint(jwk: dict[str, Any]) -> str:
    """Return a short human-readable SHA-256 fingerprint for a pinned Ed25519 JWK."""
    raw = f"{jwk.get('kty')}:{jwk.get('crv')}:{jwk.get('x')}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def _path_exists_safe(path: Path) -> bool | None:
    """Return True/False for existence, or None if a parent directory denies traversal."""
    try:
        return path.exists()
    except PermissionError:
        return None


def _legacy_belongs_to_user(username: str, paths: OsudoPaths) -> bool | None:
    """Return True if a legacy single-account install belongs exclusively to *username*.

    Returns ``False`` when no legacy install exists or it belongs to another user (or
    multiple users), and ``None`` when legacy files exist (or cannot be traversed) and
    cannot be read without root.
    """
    has_legacy_config = _path_exists_safe(paths.config_path)
    has_legacy_sudoers = _path_exists_safe(paths.sudoers_path)

    # Fresh host: no legacy config and no readable/present legacy sudoers.
    if has_legacy_config is False and has_legacy_sudoers is not True:
        return False

    if has_legacy_sudoers is True:
        try:
            content = paths.sudoers_path.read_text(encoding="utf-8")
        except PermissionError:
            return None
        except OSError:
            return False
        users = parse_sudoers_users(content, gate_path=paths.gate_path)
        if users:
            return users == {username}
        return False

    if has_legacy_config is None:
        return None

    # Only legacy sudo-gate.yaml exists (or sudoers.d is untraversable): match allowed_uids.
    try:
        raw = yaml.safe_load(paths.config_path.read_text(encoding="utf-8"))
    except PermissionError:
        return None
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return False
    if not isinstance(raw, dict):
        return False
    uids = raw.get("allowed_uids")
    if (
        not isinstance(uids, list)
        or len(uids) != 1
        or isinstance(uids[0], bool)
        or not isinstance(uids[0], int)
    ):
        return False
    try:
        return pwd.getpwnam(username).pw_uid == uids[0]
    except KeyError:
        return False


def installed_config_state(
    username: str | None = None,
    paths: OsudoPaths | None = None,
) -> str:
    """Return ``'installed'``, ``'not_installed'``, or ``'legacy_owner_unknown'``."""
    resolved_paths = paths or DEFAULT_OSUDO_PATHS
    if username is None:
        return (
            "not_installed"
            if _path_exists_safe(resolved_paths.config_path) is False
            else "installed"
        )
    try:
        valid_user = validate_username(username)
        target = resolved_paths.user_config_path(valid_user)
    except SudoersValidationError as exc:
        raise OsudoInstallError(str(exc)) from exc
    if _path_exists_safe(target) is not False:
        return "installed"
    legacy_config_exists = _path_exists_safe(resolved_paths.config_path)
    if legacy_config_exists is False:
        return "not_installed"
    if legacy_config_exists is None:
        return "legacy_owner_unknown"
    legacy_owner = _legacy_belongs_to_user(valid_user, resolved_paths)
    if legacy_owner is True:
        return "installed"
    if legacy_owner is None:
        return "legacy_owner_unknown"
    return "not_installed"


def has_installed_config(
    username: str | None = None,
    paths: OsudoPaths | None = None,
) -> bool:
    """Whether an ``osudo`` config exists for *username* (or legacy); works without root."""
    return installed_config_state(username=username, paths=paths) != "not_installed"


def read_installed_token(
    *,
    server_url: str,
    host_id: str,
    username: str | None = None,
    paths: OsudoPaths | None = None,
) -> str:
    """Return the installed ``osudo`` token, for a refresh that must not rotate it.

    Refuses unless the config is for this same server and host, so a token is
    never sent anywhere it was not minted for.
    """
    resolved_paths = paths or DEFAULT_OSUDO_PATHS
    hint = "Rerun with --new-token to mint a fresh one."
    if username is None:
        config_path = resolved_paths.config_path
    else:
        try:
            valid_user = validate_username(username)
            user_cfg = resolved_paths.user_config_path(valid_user)
        except SudoersValidationError as exc:
            raise OsudoInstallError(str(exc)) from exc
        if user_cfg.exists():
            config_path = user_cfg
        elif resolved_paths.config_path.exists():
            if _legacy_belongs_to_user(valid_user, resolved_paths) is True:
                config_path = resolved_paths.config_path
            else:
                raise OsudoInstallError(
                    f"{resolved_paths.config_path} belongs to a different user, so its token "
                    f"was not reused for {valid_user!r}. {hint}"
                )
        else:
            config_path = user_cfg
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise OsudoInstallError(f"Cannot read {config_path}: {exc}. {hint}") from exc
    config = raw if isinstance(raw, dict) else {}
    installed_server = str(config.get("server_url") or "").rstrip("/")
    if installed_server != server_url.rstrip("/") or config.get("host_id") != host_id:
        raise OsudoInstallError(
            f"{config_path} is for a different server or host, so its token was not reused. {hint}"
        )
    token = str(config.get("token") or "").strip()
    if not token:
        raise OsudoInstallError(f"{config_path} holds no token. {hint}")
    return token


def read_uninstall_revoke_target(
    *,
    username: str | None = None,
    paths: OsudoPaths | None = None,
) -> tuple[str | None, str | None]:
    """Read ``(server_url, host_id)`` from the config that ``uninstall_osudo`` targets."""
    resolved_paths = paths or DEFAULT_OSUDO_PATHS
    target_cfg: Path | None = None
    if username is not None:
        try:
            valid_user = validate_username(username)
        except SudoersValidationError as exc:
            raise OsudoInstallError(str(exc)) from exc
        user_cfg = resolved_paths.user_config_path(valid_user)
        if user_cfg.exists():
            target_cfg = user_cfg
        elif (
            resolved_paths.config_path.exists()
            and _legacy_belongs_to_user(valid_user, resolved_paths) is True
        ):
            target_cfg = resolved_paths.config_path
    elif resolved_paths.config_path.exists():
        target_cfg = resolved_paths.config_path

    if target_cfg is None:
        return None, None
    try:
        raw = yaml.safe_load(target_cfg.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None, None
    if not isinstance(raw, dict):
        return None, None
    srv = str(raw.get("server_url") or "").strip().rstrip("/") or None
    hid = str(raw.get("host_id") or "").strip() or None
    return srv, hid


def install_osudo(
    *,
    username: str,
    allowed_uid: int | None = None,
    allowed_commands: Sequence[str],
    allow_all: bool = False,
    server_url: str,
    host_id: str,
    token: str,
    pinned_public_key: dict[str, Any],
    allow_unattributed: bool = False,
    ca_bundle: str | None = None,
    timeout_seconds: float | None = None,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    visudo_bin: str | None = None,
    python_executable: str | None = None,
    require_root: bool = True,
    validate_sudoers: bool = True,
    verify_root_trust: bool | None = None,
    provision_venv: bool | None = None,
) -> dict[str, Any]:
    """Install per-user sudoers drop-in, ``omnigent-sudo-gate``, ``osudo``, and per-user config."""
    if timeout_seconds is not None and not 0 < timeout_seconds <= MAX_REQUEST_TIMEOUT_SECONDS:
        raise OsudoInstallError(
            f"Approval timeout must be > 0 and <= {MAX_REQUEST_TIMEOUT_SECONDS:.0f} seconds"
        )
    system = platform.system()
    if system not in ("Linux", "Darwin"):
        raise OsudoInstallError(
            f"osudo is supported on Linux and macOS, not {system or 'unknown'}"
        )
    if require_root and os.geteuid() != 0:
        raise OsudoInstallError("omnigent host osudo install must be run as root (via sudo)")

    try:
        valid_user = validate_username(username)
        target_config_path = paths.user_config_path(valid_user)
        target_sudoers_path = paths.user_sudoers_path(valid_user)
    except SudoersValidationError as exc:
        raise OsudoInstallError(str(exc)) from exc

    resolved_uid = allowed_uid
    if resolved_uid is None:
        try:
            resolved_uid = pwd.getpwnam(valid_user).pw_uid
        except KeyError as exc:
            raise OsudoInstallError(f"Unknown local user {valid_user!r}") from exc
    if resolved_uid <= 0:
        raise OsudoInstallError("Allowed user must have a non-root UID (> 0)")

    try:
        sudoers_content = render_sudoers_content(
            valid_user,
            allowed_commands,
            gate_path=paths.gate_path,
            allow_all=allow_all,
        )
    except SudoersValidationError as exc:
        raise OsudoInstallError(str(exc)) from exc

    if validate_sudoers:
        ok, diag = validate_sudoers_content(sudoers_content, visudo_bin=visudo_bin)
        if not ok:
            raise OsudoInstallError(f"visudo -cf rejected generated sudoers file: {diag}")

    trust_check = require_root if verify_root_trust is None else verify_root_trust
    should_provision_venv = require_root if provision_venv is None else provision_venv

    base_python = _resolve_trusted_python(
        python_executable,
        require_root_owned=trust_check,
        standalone_dir=paths.runtime_dir / "python",
        provision=should_provision_venv,
        chown_root=require_root and os.geteuid() == 0,
    )

    if trust_check:
        for privileged_target in (
            paths.runtime_dir,
            paths.gate_path,
            target_config_path,
            target_sudoers_path,
        ):
            ancestor = _deepest_existing_ancestor(privileged_target.parent)
            try:
                verify_root_owned_tree(ancestor, check_owner=True)
            except SudoGateSecurityError as exc:
                raise OsudoInstallError(
                    f"Refusing to install privileged target {privileged_target} under untrusted "
                    f"directory {ancestor}: {exc}"
                ) from exc

    config_payload: dict[str, Any] = {
        "server_url": server_url.rstrip("/"),
        "host_id": host_id,
        "token": token,
        "pinned_public_key": pinned_public_key,
        "pinned_kid": pinned_public_key.get("kid"),
        "allowed_uids": [resolved_uid],
        "require_session_attribution": not allow_unattributed,
        "allow_unattributed": allow_unattributed,
        "audit_log_path": str(paths.audit_log_path),
        "consumed_db_path": str(paths.consumed_db_path),
    }
    if ca_bundle:
        config_payload["ca_bundle"] = ca_bundle
    if timeout_seconds is not None:
        config_payload["timeout_seconds"] = timeout_seconds
    config_bytes = yaml.safe_dump(config_payload, sort_keys=True).encode("utf-8")

    created_files: list[Path] = []
    backups: list[tuple[Path, bytes, int]] = []
    chown_root = require_root and os.geteuid() == 0
    gate_existed = paths.gate_path.exists()
    wrapper_existed = paths.wrapper_path.exists()
    config_existed = target_config_path.exists()
    sudoers_existed = target_sudoers_path.exists()
    legacy_is_only_this_user = _legacy_belongs_to_user(valid_user, paths) is True
    if config_existed:
        with contextlib.suppress(OSError):
            backups.append(
                (
                    target_config_path,
                    target_config_path.read_bytes(),
                    stat.S_IMODE(os.stat(target_config_path).st_mode),
                )
            )
    try:
        _stage_runtime_package(paths.runtime_dir, chown_root=chown_root)

        gate_python = base_python
        _ver, _sys_paths, missing_mods = _inspect_python_runtime(base_python)
        base_paths_trusted = True
        if trust_check:
            try:
                verify_python_trust(
                    base_python,
                    runtime_dir=paths.runtime_dir,
                    check_owner=True,
                )
            except OsudoInstallError:
                base_paths_trusted = False

        if missing_mods or not base_paths_trusted:
            if should_provision_venv:
                venv_python = _provision_isolated_venv(
                    base_python,
                    paths.runtime_dir / "venv",
                    chown_root=chown_root,
                )
                gate_python = str(venv_python)
            elif trust_check:
                verify_python_trust(
                    base_python,
                    runtime_dir=paths.runtime_dir,
                    check_owner=True,
                )
                raise OsudoInstallError(
                    f"Python interpreter {base_python} is missing required gate modules: "
                    f"{', '.join(missing_mods)}"
                )

        if trust_check:
            verify_python_trust(
                gate_python,
                runtime_dir=paths.runtime_dir,
                check_owner=True,
            )

        gate_script = _render_launcher_script(
            python_executable=gate_python,
            runtime_dir=paths.runtime_dir,
            module_name="omnigent.host.osudo.gate",
            enforce_root_ownership=trust_check,
        )
        wrapper_script = _render_launcher_script(
            python_executable=base_python,
            runtime_dir=paths.runtime_dir,
            module_name="omnigent.host.osudo.wrapper",
            enforce_root_ownership=False,
        )

        config_d_dir = target_config_path.parent
        config_d_dir.mkdir(mode=0o755, parents=True, exist_ok=True)
        os.chmod(config_d_dir, 0o755)
        if chown_root:
            os.chown(config_d_dir.parent, 0, _root_group_id())
            os.chown(config_d_dir, 0, _root_group_id())

        _atomic_write_file(target_config_path, config_bytes, mode=0o600, chown_root=chown_root)
        if not config_existed:
            created_files.append(target_config_path)

        _atomic_write_file(paths.gate_path, gate_script, mode=0o755, chown_root=chown_root)
        if not gate_existed:
            created_files.append(paths.gate_path)

        _atomic_write_file(paths.wrapper_path, wrapper_script, mode=0o755, chown_root=chown_root)
        if not wrapper_existed:
            created_files.append(paths.wrapper_path)

        paths.audit_log_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        paths.consumed_db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if chown_root:
            os.chown(paths.audit_log_path.parent, 0, _root_group_id())
            os.chown(paths.consumed_db_path.parent, 0, _root_group_id())

        _atomic_write_file(
            target_sudoers_path,
            sudoers_content.encode("utf-8"),
            mode=0o440,
            chown_root=chown_root,
        )
        if not sudoers_existed:
            created_files.append(target_sudoers_path)

        # If this user is migrating/reinstalling over their own exclusive legacy install,
        # remove the legacy files once the new per-user config and sudoers are in place
        # so narrowing rules never leaves an older broad legacy grant active.
        if legacy_is_only_this_user:
            for legacy_path in (paths.sudoers_path, paths.config_path):
                if os.path.lexists(legacy_path):
                    legacy_path.unlink()
    except Exception as exc:
        for path in reversed(created_files):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        for path, old_bytes, old_mode in reversed(backups):
            with contextlib.suppress(OSError):
                _atomic_write_file(path, old_bytes, mode=old_mode, chown_root=chown_root)
        if isinstance(exc, OsudoInstallError):
            raise
        raise OsudoInstallError(f"Installation failed and rolled back: {exc}") from exc

    return {
        "installed": True,
        "username": valid_user,
        "allowed_uid": resolved_uid,
        "allowed_commands": parse_sudoers_allowed_commands(
            sudoers_content, gate_path=paths.gate_path
        ),
        "allow_all": allow_all,
        "sudoers_path": str(target_sudoers_path),
        "config_path": str(target_config_path),
        "gate_path": str(paths.gate_path),
        "wrapper_path": str(paths.wrapper_path),
        "runtime_dir": str(paths.runtime_dir),
        "python_executable": gate_python,
        "pinned_kid": pinned_public_key.get("kid"),
        "pinned_fingerprint": public_key_fingerprint(pinned_public_key),
    }


def _list_per_user_config_files(paths: OsudoPaths) -> list[Path]:
    """Return sorted ``*.yaml`` entries inside ``sudo-gate.d`` (including symlinks)."""
    config_d = paths.resolved_config_d_dir
    if not config_d.is_dir():
        return []
    try:
        entries = [
            Path(entry.path) for entry in os.scandir(config_d) if entry.name.endswith(".yaml")
        ]
    except OSError:
        return []
    return sorted(entries)


def uninstall_osudo(
    *,
    username: str | None = None,
    keep_audit_log: bool = False,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    require_root: bool = True,
) -> dict[str, Any]:
    """Remove per-user (or legacy) osudo config and sudoers drop-in.

    Shared binaries, runtime venv, and state are removed only when no other
    per-user config and no legacy ``sudo-gate.yaml`` remain.
    """
    if require_root and os.geteuid() != 0:
        raise OsudoInstallError("omnigent host osudo uninstall must be run as root (via sudo)")

    removed: list[str] = []
    valid_user: str | None = None
    if username is not None:
        try:
            valid_user = validate_username(username)
            user_sudoers = paths.user_sudoers_path(valid_user)
            user_config = paths.user_config_path(valid_user)
        except SudoersValidationError as exc:
            raise OsudoInstallError(str(exc)) from exc
        for file_path in (user_sudoers, user_config):
            if os.path.lexists(file_path):
                file_path.unlink()
                removed.append(str(file_path))
        if _legacy_belongs_to_user(valid_user, paths) is True:
            for legacy_path in (paths.sudoers_path, paths.config_path):
                if os.path.lexists(legacy_path):
                    legacy_path.unlink()
                    removed.append(str(legacy_path))
        any_remaining = bool(_list_per_user_config_files(paths)) or os.path.lexists(
            paths.config_path
        )
    else:
        for file_path in (paths.sudoers_path, paths.config_path):
            if os.path.lexists(file_path):
                file_path.unlink()
                removed.append(str(file_path))
        any_remaining = bool(_list_per_user_config_files(paths))

    shared_removed = not any_remaining
    if shared_removed:
        config_d = paths.resolved_config_d_dir
        if config_d.is_dir():
            try:
                config_d.rmdir()
                removed.append(str(config_d))
            except OSError:
                pass

        for file_path in (
            paths.gate_path,
            paths.wrapper_path,
            paths.consumed_db_path,
        ):
            if os.path.lexists(file_path):
                file_path.unlink()
                removed.append(str(file_path))

        if paths.runtime_dir.exists():
            shutil.rmtree(paths.runtime_dir)
            removed.append(str(paths.runtime_dir))

        if paths.consumed_db_path.parent.exists():
            shutil.rmtree(paths.consumed_db_path.parent, ignore_errors=True)

        if not keep_audit_log and paths.audit_log_path.parent.exists():
            shutil.rmtree(paths.audit_log_path.parent, ignore_errors=True)
            removed.append(str(paths.audit_log_path.parent))

    result: dict[str, Any] = {
        "uninstalled": True,
        "removed": removed,
        "shared_removed": shared_removed,
        "kept_audit_log": keep_audit_log,
    }
    if valid_user is not None:
        result["username"] = valid_user
    return result


def _stat_path_info(path: Path) -> dict[str, Any]:
    exists = _path_exists_safe(path)
    if exists is None:
        return {
            "path": str(path),
            "exists": None,
            "note": f"Run as root (sudo) to inspect {path}",
        }
    info: dict[str, Any] = {"path": str(path), "exists": exists}
    if exists:
        try:
            st = os.stat(path)
            info["uid"] = st.st_uid
            info["mode"] = oct(stat.S_IMODE(st.st_mode))
        except OSError as exc:
            info["error"] = str(exc)
    return info


def _inspect_account_install(
    *,
    sudoers_path: Path,
    config_path: Path,
    gate_path: Path,
    shared_installed: bool,
    visudo_bin: str | None = None,
) -> dict[str, Any]:
    sudoers_info = _stat_path_info(sudoers_path)
    config_info = _stat_path_info(config_path)

    sudoers_valid: bool | None = None
    sudoers_detail = ""
    allowed_commands: list[str] = []
    if sudoers_info["exists"] is True:
        try:
            content = sudoers_path.read_text(encoding="utf-8")
            allowed_commands = parse_sudoers_allowed_commands(content, gate_path=gate_path)
            sudoers_valid, sudoers_detail = validate_sudoers_content(
                content, visudo_bin=visudo_bin
            )
        except PermissionError:
            sudoers_detail = f"Run as root (sudo) to inspect {sudoers_path}"
        except OSError as exc:
            sudoers_detail = str(exc)
    elif sudoers_info["exists"] is None:
        sudoers_detail = f"Run as root (sudo) to inspect {sudoers_path}"

    config_summary: dict[str, Any] | None = None
    if config_info["exists"] is True:
        try:
            raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                config_summary = {
                    "server_url": raw.get("server_url"),
                    "host_id": raw.get("host_id"),
                    "pinned_kid": raw.get("pinned_kid"),
                    "allowed_uids": raw.get("allowed_uids"),
                    "require_session_attribution": raw.get("require_session_attribution", True),
                    "audit_log_path": raw.get("audit_log_path"),
                }
        except PermissionError:
            config_summary = {"readable": False, "note": "Run as root (sudo) to inspect config"}
        except (OSError, yaml.YAMLError) as exc:
            config_summary = {"readable": False, "error": str(exc)}
    elif config_info["exists"] is None:
        config_summary = {"readable": False, "note": "Run as root (sudo) to inspect config"}

    return {
        "installed": (
            shared_installed
            and config_info["exists"] is not False
            and sudoers_info["exists"] is not False
        ),
        "files": {
            "sudoers": sudoers_info,
            "config": config_info,
        },
        "sudoers_valid": sudoers_valid,
        "sudoers_detail": sudoers_detail,
        "allowed_commands": allowed_commands,
        "allow_all": ALLOW_ALL_RULE in allowed_commands,
        "config": config_summary,
    }


def status_osudo(
    *,
    username: str | None = None,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    visudo_bin: str | None = None,
) -> dict[str, Any]:
    """Inspect ``omnigent-sudo-gate`` installation, permissions, sudoers rules, and config."""
    shared_files: dict[str, dict[str, Any]] = {
        label: _stat_path_info(path)
        for label, path in (
            ("gate", paths.gate_path),
            ("wrapper", paths.wrapper_path),
            ("runtime", paths.runtime_dir),
        )
    }
    shared_installed = (
        shared_files["gate"]["exists"] is True and shared_files["wrapper"]["exists"] is True
    )

    if username is not None:
        try:
            valid_user = validate_username(username)
            user_sudoers = paths.user_sudoers_path(valid_user)
            user_config = paths.user_config_path(valid_user)
        except SudoersValidationError as exc:
            raise OsudoInstallError(str(exc)) from exc
        user_config_exists = _path_exists_safe(user_config)
        user_sudoers_exists = _path_exists_safe(user_sudoers)
        legacy_config_exists = _path_exists_safe(paths.config_path)
        legacy_owner = _legacy_belongs_to_user(valid_user, paths)
        if (
            user_config_exists is False
            and user_sudoers_exists is not True
            and (
                legacy_owner is True
                or (legacy_owner is None and legacy_config_exists is not False)
            )
        ):
            acct = _inspect_account_install(
                sudoers_path=paths.sudoers_path,
                config_path=paths.config_path,
                gate_path=paths.gate_path,
                shared_installed=shared_installed,
                visudo_bin=visudo_bin,
            )
            owner_unknown = legacy_owner is None
            return {
                "installed": False if owner_unknown else acct["installed"],
                "platform": platform.system(),
                "username": valid_user,
                "is_legacy": True,
                "legacy_owner_unknown": owner_unknown,
                "files": {
                    "sudoers": acct["files"]["sudoers"],
                    "config": acct["files"]["config"],
                    **shared_files,
                },
                "sudoers_valid": acct["sudoers_valid"],
                "sudoers_detail": acct["sudoers_detail"],
                "allowed_commands": acct["allowed_commands"],
                "allow_all": acct["allow_all"],
                "config": acct["config"],
                "users": {valid_user: acct},
                "legacy_installed": False if owner_unknown else acct["installed"],
            }
        acct = _inspect_account_install(
            sudoers_path=user_sudoers,
            config_path=user_config,
            gate_path=paths.gate_path,
            shared_installed=shared_installed,
            visudo_bin=visudo_bin,
        )
        return {
            "installed": acct["installed"],
            "platform": platform.system(),
            "username": valid_user,
            "files": {
                "sudoers": acct["files"]["sudoers"],
                "config": acct["files"]["config"],
                **shared_files,
            },
            "sudoers_valid": acct["sudoers_valid"],
            "sudoers_detail": acct["sudoers_detail"],
            "allowed_commands": acct["allowed_commands"],
            "allow_all": acct["allow_all"],
            "config": acct["config"],
            "users": {valid_user: acct},
            "legacy_installed": legacy_config_exists is True,
        }

    users_status: dict[str, dict[str, Any]] = {}
    for cfg_file in _list_per_user_config_files(paths):
        stem = cfg_file.stem
        try:
            valid_user = validate_username(stem)
        except SudoersValidationError:
            continue
        users_status[valid_user] = _inspect_account_install(
            sudoers_path=paths.user_sudoers_path(valid_user),
            config_path=cfg_file,
            gate_path=paths.gate_path,
            shared_installed=shared_installed,
            visudo_bin=visudo_bin,
        )

    legacy_present = (
        _path_exists_safe(paths.config_path) is True
        or _path_exists_safe(paths.sudoers_path) is True
    )
    legacy_status = _inspect_account_install(
        sudoers_path=paths.sudoers_path,
        config_path=paths.config_path,
        gate_path=paths.gate_path,
        shared_installed=shared_installed,
        visudo_bin=visudo_bin,
    )

    if len(users_status) == 1 and not legacy_present:
        only_user, primary = next(iter(users_status.items()))
        return {
            "installed": primary["installed"],
            "platform": platform.system(),
            "username": only_user,
            "files": {
                "sudoers": primary["files"]["sudoers"],
                "config": primary["files"]["config"],
                **shared_files,
            },
            "sudoers_valid": primary["sudoers_valid"],
            "sudoers_detail": primary["sudoers_detail"],
            "allowed_commands": primary["allowed_commands"],
            "allow_all": primary["allow_all"],
            "config": primary["config"],
            "users": users_status,
            "legacy_installed": False,
        }

    any_installed = legacy_status["installed"] or any(
        entry["installed"] for entry in users_status.values()
    )
    result: dict[str, Any] = {
        "installed": any_installed,
        "platform": platform.system(),
        "files": {
            "sudoers": legacy_status["files"]["sudoers"],
            "config": legacy_status["files"]["config"],
            **shared_files,
        },
        "sudoers_valid": legacy_status["sudoers_valid"],
        "sudoers_detail": legacy_status["sudoers_detail"],
        "allowed_commands": legacy_status["allowed_commands"],
        "allow_all": legacy_status["allow_all"],
        "config": legacy_status["config"],
        "users": users_status,
        "legacy_installed": legacy_status["installed"],
    }
    if legacy_present:
        result["legacy"] = legacy_status
    return result
