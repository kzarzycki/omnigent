"""Install, uninstall, and inspect ``/etc/sudoers.d/omnigent`` + ``omnigent-sudo-gate``."""

from __future__ import annotations

import hashlib
import os
import platform
import pwd
import shutil
import stat
import sys
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from omnigent.host.osudo.constants import (
    DEFAULT_AUDIT_LOG_PATH,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CONSUMED_DB_PATH,
    DEFAULT_GATE_PATH,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SUDOERS_PATH,
    DEFAULT_WRAPPER_PATH,
)
from omnigent.host.osudo.sudoers import (
    SudoersValidationError,
    parse_sudoers_allowed_commands,
    render_sudoers_content,
    validate_sudoers_content,
)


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


DEFAULT_OSUDO_PATHS = OsudoPaths()


def _root_group_id(system: str | None = None) -> int:
    # root:root (0) on Linux, root:wheel (0) on macOS.
    _ = system
    return 0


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
) -> bytes:
    """Render an isolated-mode (``python -I``) launcher that never imports user/CWD code."""
    paths_literal = repr([str(runtime_dir), *extra_sys_paths])
    script = (
        f"#!{python_executable} -I\n"
        "import sys\n"
        f"for _p in reversed({paths_literal}):\n"
        "    if _p not in sys.path:\n"
        "        sys.path.insert(0, _p)\n"
        f"from {module_name} import main\n"
        "raise SystemExit(main())\n"
    )
    return script.encode("utf-8")


def _stage_runtime_package(runtime_dir: Path, *, chown_root: bool = False) -> None:
    """Copy the self-contained ``omnigent.host.osudo`` modules into root-owned storage."""
    import omnigent as omnigent_pkg

    pkg_root = Path(omnigent_pkg.__file__).resolve().parent
    files_to_copy = [
        Path("host/osudo/__init__.py"),
        Path("host/osudo/constants.py"),
        Path("host/osudo/security.py"),
        Path("host/osudo/attribution.py"),
        Path("host/osudo/sudoers.py"),
        Path("host/osudo/gate.py"),
        Path("host/osudo/wrapper.py"),
    ]

    staging = runtime_dir.with_name(f".{runtime_dir.name}.{os.getpid()}.staging")
    if staging.exists():
        shutil.rmtree(staging)
    staging.mkdir(mode=0o755, parents=True, exist_ok=True)
    try:
        init_dirs = [
            staging / "omnigent",
            staging / "omnigent" / "host",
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
            dst = staging / "omnigent" / rel
            dst.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            os.chmod(dst, 0o644)

        if chown_root and os.geteuid() == 0:
            for root, dirs, files in os.walk(staging):
                os.chown(root, 0, _root_group_id())
                for name in dirs:
                    os.chown(os.path.join(root, name), 0, _root_group_id())
                for name in files:
                    os.chown(os.path.join(root, name), 0, _root_group_id())

        backup = runtime_dir.with_name(f".{runtime_dir.name}.{os.getpid()}.old")
        if runtime_dir.exists():
            os.replace(runtime_dir, backup)
        try:
            os.replace(staging, runtime_dir)
        except Exception:
            if backup.exists() and not runtime_dir.exists():
                os.replace(backup, runtime_dir)
            raise
        finally:
            if backup.exists():
                shutil.rmtree(backup, ignore_errors=True)
    finally:
        if staging.exists():
            shutil.rmtree(staging, ignore_errors=True)


def _site_packages_paths() -> list[str]:
    """Collect third-party site-packages directories (excluding user/editable source dirs)."""
    results: list[str] = []
    for entry in sys.path:
        if not entry:
            continue
        if "site-packages" in entry or "dist-packages" in entry:
            results.append(entry)
    return results


def public_key_fingerprint(jwk: dict[str, Any]) -> str:
    """Return a short human-readable SHA-256 fingerprint for a pinned Ed25519 JWK."""
    raw = f"{jwk.get('kty')}:{jwk.get('crv')}:{jwk.get('x')}".encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def install_osudo(
    *,
    username: str,
    allowed_uid: int | None = None,
    allowed_commands: Sequence[str],
    server_url: str,
    host_id: str,
    token: str,
    pinned_public_key: dict[str, Any],
    allow_unattributed: bool = False,
    ca_bundle: str | None = None,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    visudo_bin: str | None = None,
    python_executable: str | None = None,
    require_root: bool = True,
    validate_sudoers: bool = True,
) -> dict[str, Any]:
    """Install ``/etc/sudoers.d/omnigent``, ``omnigent-sudo-gate``, ``osudo``, and config."""
    system = platform.system()
    if system not in ("Linux", "Darwin"):
        raise OsudoInstallError(
            f"osudo is supported on Linux and macOS, not {system or 'unknown'}"
        )
    if require_root and os.geteuid() != 0:
        raise OsudoInstallError("omnigent host osudo install must be run as root (via sudo)")

    resolved_uid = allowed_uid
    if resolved_uid is None:
        try:
            resolved_uid = pwd.getpwnam(username).pw_uid
        except KeyError as exc:
            raise OsudoInstallError(f"Unknown local user {username!r}") from exc
    if resolved_uid <= 0:
        raise OsudoInstallError("Allowed user must have a non-root UID (> 0)")

    try:
        sudoers_content = render_sudoers_content(
            username,
            allowed_commands,
            gate_path=paths.gate_path,
        )
    except SudoersValidationError as exc:
        raise OsudoInstallError(str(exc)) from exc

    if validate_sudoers:
        ok, diag = validate_sudoers_content(sudoers_content, visudo_bin=visudo_bin)
        if not ok:
            raise OsudoInstallError(f"visudo -cf rejected generated sudoers file: {diag}")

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
    config_bytes = yaml.safe_dump(config_payload, sort_keys=True).encode("utf-8")

    py_exe = python_executable or sys.executable
    extra_paths = _site_packages_paths()
    gate_script = _render_launcher_script(
        python_executable=py_exe,
        runtime_dir=paths.runtime_dir,
        module_name="omnigent.host.osudo.gate",
        extra_sys_paths=extra_paths,
    )
    wrapper_script = _render_launcher_script(
        python_executable=py_exe,
        runtime_dir=paths.runtime_dir,
        module_name="omnigent.host.osudo.wrapper",
        extra_sys_paths=extra_paths,
    )

    created_files: list[Path] = []
    chown_root = require_root and os.geteuid() == 0
    try:
        _stage_runtime_package(paths.runtime_dir, chown_root=chown_root)

        paths.config_path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
        _atomic_write_file(paths.config_path, config_bytes, mode=0o600, chown_root=chown_root)
        created_files.append(paths.config_path)

        _atomic_write_file(paths.gate_path, gate_script, mode=0o755, chown_root=chown_root)
        created_files.append(paths.gate_path)

        _atomic_write_file(paths.wrapper_path, wrapper_script, mode=0o755, chown_root=chown_root)
        created_files.append(paths.wrapper_path)

        paths.audit_log_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        paths.consumed_db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        if chown_root:
            os.chown(paths.audit_log_path.parent, 0, _root_group_id())
            os.chown(paths.consumed_db_path.parent, 0, _root_group_id())

        _atomic_write_file(
            paths.sudoers_path,
            sudoers_content.encode("utf-8"),
            mode=0o440,
            chown_root=chown_root,
        )
        created_files.append(paths.sudoers_path)
    except Exception as exc:
        for path in reversed(created_files):
            try:
                if path.exists():
                    path.unlink()
            except OSError:
                pass
        raise OsudoInstallError(f"Installation failed and rolled back: {exc}") from exc

    return {
        "installed": True,
        "username": username,
        "allowed_uid": resolved_uid,
        "allowed_commands": parse_sudoers_allowed_commands(
            sudoers_content, gate_path=paths.gate_path
        ),
        "sudoers_path": str(paths.sudoers_path),
        "config_path": str(paths.config_path),
        "gate_path": str(paths.gate_path),
        "wrapper_path": str(paths.wrapper_path),
        "runtime_dir": str(paths.runtime_dir),
        "pinned_kid": pinned_public_key.get("kid"),
        "pinned_fingerprint": public_key_fingerprint(pinned_public_key),
    }


def uninstall_osudo(
    *,
    keep_audit_log: bool = False,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    require_root: bool = True,
) -> dict[str, Any]:
    """Remove ``/etc/sudoers.d/omnigent``, ``omnigent-sudo-gate``, ``osudo``, and config."""
    if require_root and os.geteuid() != 0:
        raise OsudoInstallError("omnigent host osudo uninstall must be run as root (via sudo)")

    removed: list[str] = []
    for file_path in (
        paths.sudoers_path,
        paths.gate_path,
        paths.wrapper_path,
        paths.config_path,
        paths.consumed_db_path,
    ):
        if file_path.exists() or file_path.is_symlink():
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

    return {
        "uninstalled": True,
        "removed": removed,
        "kept_audit_log": keep_audit_log,
    }


def status_osudo(
    *,
    paths: OsudoPaths = DEFAULT_OSUDO_PATHS,
    visudo_bin: str | None = None,
) -> dict[str, Any]:
    """Inspect ``omnigent-sudo-gate`` installation, permissions, sudoers rules, and config."""
    files_status: dict[str, dict[str, Any]] = {}
    for label, path in (
        ("sudoers", paths.sudoers_path),
        ("config", paths.config_path),
        ("gate", paths.gate_path),
        ("wrapper", paths.wrapper_path),
        ("runtime", paths.runtime_dir),
    ):
        exists = path.exists()
        info: dict[str, Any] = {"path": str(path), "exists": exists}
        if exists:
            try:
                st = os.stat(path)
                info["uid"] = st.st_uid
                info["mode"] = oct(stat.S_IMODE(st.st_mode))
            except OSError as exc:
                info["error"] = str(exc)
        files_status[label] = info

    installed = all(
        files_status[key]["exists"] for key in ("sudoers", "config", "gate", "wrapper")
    )

    sudoers_valid: bool | None = None
    sudoers_detail = ""
    allowed_commands: list[str] = []
    if paths.sudoers_path.exists():
        try:
            content = paths.sudoers_path.read_text(encoding="utf-8")
            allowed_commands = parse_sudoers_allowed_commands(content, gate_path=paths.gate_path)
            sudoers_valid, sudoers_detail = validate_sudoers_content(
                content, visudo_bin=visudo_bin
            )
        except PermissionError:
            sudoers_detail = "Run as root (sudo) to inspect /etc/sudoers.d/omnigent"
        except OSError as exc:
            sudoers_detail = str(exc)

    config_summary: dict[str, Any] | None = None
    if paths.config_path.exists():
        try:
            raw = yaml.safe_load(paths.config_path.read_text(encoding="utf-8"))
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

    return {
        "installed": installed,
        "platform": platform.system(),
        "files": files_status,
        "sudoers_valid": sudoers_valid,
        "sudoers_detail": sudoers_detail,
        "allowed_commands": allowed_commands,
        "config": config_summary,
    }
