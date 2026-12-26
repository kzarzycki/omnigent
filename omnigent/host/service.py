"""Install the Omnigent host as a per-user operating-system service."""

from __future__ import annotations

import contextlib
import os
import platform
import plistlib
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows has no flock.
    fcntl = None  # type: ignore[assignment]

from omnigent.cli_invocation import WRAPPER_COMMAND_ENV
from omnigent.process_logging import data_dir

LAUNCHD_LABEL = "ai.omnigent.host"
SYSTEMD_UNIT = "omnigent-host.service"
# launchctl bootout returns before the job is gone; poll for the unload to land.
_LAUNCHD_UNLOAD_TIMEOUT = 10.0
_LAUNCHD_UNLOAD_POLL_INTERVAL = 0.2
# A booted-out job still stops after the timeout: a detached helper waits this long for that,
# then loads the unchanged definition again, so a slow shutdown never leaves no host loaded.
# The helper holds the launchd lifecycle lock from its marker check through launchctl bootstrap;
# any later stop, start, enable or disable takes the same lock before removing the marker.
_LAUNCHD_RELOAD_AFTER_SECONDS = 300
_LAUNCHD_RELOAD_SCRIPT = (
    "import fcntl, os, subprocess, sys, time\n"
    "target, domain, plist, timeout, marker, lock_path = sys.argv[1:7]\n"
    "deadline = time.monotonic() + float(timeout)\n"
    "while subprocess.run("
    '["launchctl", "print", target], '
    "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL"
    ").returncode == 0:\n"
    "    if time.monotonic() >= deadline:\n"
    '        os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)\n'
    "        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
    "        try:\n"
    "            fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "            try:\n"
    "                os.unlink(marker)\n"
    "            except FileNotFoundError:\n"
    "                pass\n"
    "        finally:\n"
    "            os.close(fd)\n"
    "        sys.exit(0)\n"
    "    time.sleep(1)\n"
    'os.makedirs(os.path.dirname(lock_path) or ".", exist_ok=True)\n'
    "fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)\n"
    "try:\n"
    "    fcntl.flock(fd, fcntl.LOCK_EX)\n"
    "    if not os.path.exists(marker):\n"
    "        sys.exit(0)\n"
    "    try:\n"
    "        os.unlink(marker)\n"
    "    except FileNotFoundError:\n"
    "        pass\n"
    '    result = subprocess.run(["launchctl", "bootstrap", domain, plist], check=False)\n'
    "    sys.exit(result.returncode)\n"
    "finally:\n"
    "    os.close(fd)\n"
)
_ENV_NAME_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class HostServiceError(RuntimeError):
    """Raised when a host service cannot be installed or removed."""


@dataclass(frozen=True)
class HostService:
    """Description of the current platform's per-user host service."""

    kind: Literal["launchd", "systemd_user"]
    path: Path
    label: str
    log_path: Path | None = None


def _service_for_current_platform() -> HostService:
    """Return the current platform's per-user service description."""
    system = platform.system()
    if system == "Darwin":
        log_path = data_dir() / "logs" / "host" / "service.log"
        return HostService(
            kind="launchd",
            path=Path.home() / "Library" / "LaunchAgents" / f"{LAUNCHD_LABEL}.plist",
            label=LAUNCHD_LABEL,
            log_path=log_path,
        )
    if system == "Linux":
        config_home = Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config"))
        return HostService(
            kind="systemd_user",
            path=config_home / "systemd" / "user" / SYSTEMD_UNIT,
            label=SYSTEMD_UNIT,
        )
    raise HostServiceError(
        f"Host services are supported on macOS and Linux, not {system or 'this platform'}."
    )


def _wrapper_command(environment: Mapping[str, str]) -> list[str] | None:
    """Return the configured CLI wrapper, resolved to an absolute path.

    A wrapper's cache venv can be deleted between boots, so don't pin its interpreter.
    """
    configured = environment.get(WRAPPER_COMMAND_ENV, "").strip()
    if not configured:
        return None
    try:
        executable, *arguments = shlex.split(configured)
    except ValueError as exc:
        raise HostServiceError(f"Cannot parse {WRAPPER_COMMAND_ENV}={configured!r}.") from exc
    resolved = shutil.which(executable, path=environment.get("PATH"))
    if resolved is None:
        raise HostServiceError(
            f"Cannot find {executable!r} from {WRAPPER_COMMAND_ENV} on PATH; "
            "the host service launches through it."
        )
    # Resolve parent traversal through symlinks, preserving the wrapper's final symlink.
    try:
        parent = os.path.realpath(os.path.dirname(resolved), strict=True)
    except OSError as exc:
        raise HostServiceError(f"Cannot resolve wrapper directory for {executable!r}.") from exc
    absolute = os.path.join(parent, os.path.basename(resolved))
    if shutil.which(absolute) is None:
        raise HostServiceError(f"Cannot execute the resolved wrapper {absolute!r}.")
    return [absolute, *arguments]


def _service_command(server_url: str | None, environment: Mapping[str, str]) -> list[str]:
    """Build the persistent service entry-point command."""
    mode = ["--server", server_url] if server_url else ["--local"]
    wrapper = _wrapper_command(environment)
    if wrapper is not None:
        return [*wrapper, "host-service-entry", *mode]
    return [sys.executable, "-P", "-m", "omnigent.host.service_entry", *mode]


def _clean_environment(environment: Mapping[str, str]) -> dict[str, str]:
    """Validate environment values before persisting them in a service file."""
    cleaned: dict[str, str] = {}
    for key, value in environment.items():
        if not _ENV_NAME_RE.fullmatch(key):
            raise HostServiceError(f"Cannot persist invalid environment variable name {key!r}.")
        # launchd plists turn a carriage return into a newline; NUL cannot reach a process env.
        if "\x00" in value or "\r" in value:
            raise HostServiceError(
                f"Cannot persist environment variable {key!r} containing NUL or a carriage return."
            )
        cleaned[key] = value
    return dict(sorted(cleaned.items()))


def _launchd_payload(
    service: HostService,
    *,
    command: Sequence[str],
    environment: Mapping[str, str],
) -> bytes:
    """Render a launchd user-agent plist."""
    assert service.log_path is not None
    payload = {
        "Label": service.label,
        "ProgramArguments": list(command),
        "EnvironmentVariables": dict(environment),
        "RunAtLoad": True,
        # Leave the job's other processes alone when the daemon stops, so
        # runners keep serving through a restart.
        "AbandonProcessGroup": True,
        # service_entry maps permanent host failures to a successful exit.
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 10,
        "StandardOutPath": str(service.log_path),
        "StandardErrorPath": str(service.log_path),
        # No ProcessType: the default (Standard) keeps runner/harness children
        # out of the background QoS band, which would starve their deadlines.
    }
    return plistlib.dumps(payload, fmt=plistlib.FMT_XML, sort_keys=True)


def _systemd_quote(value: str, *, escape_dollar: bool = False) -> str:
    """Quote one systemd unit value without invoking a shell."""
    escaped = (
        value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("%", "%%")
    )
    if escape_dollar:
        escaped = escaped.replace("$", "$$")
    return f'"{escaped}"'


def _systemd_unit(
    *,
    command: Sequence[str],
    environment: Mapping[str, str],
) -> bytes:
    """Render a systemd user service unit."""
    env_lines = [
        f"Environment={_systemd_quote(f'{key}={value}')}" for key, value in environment.items()
    ]
    lines = [
        "[Unit]",
        "Description=Omnigent host",
        "Wants=network-online.target",
        "After=network-online.target",
        "",
        "[Service]",
        "Type=simple",
        # Stop only the daemon: its runners keep serving through a restart.
        "KillMode=process",
        # An out-of-memory kill of one session's process must not stop the host.
        "OOMPolicy=continue",
        *env_lines,
        # systemd expands dollars in arguments, but treats argv[0] literally.
        "ExecStart="
        + " ".join(
            _systemd_quote(part, escape_dollar=index > 0) for index, part in enumerate(command)
        ),
        "Restart=on-failure",
        "RestartPreventExitStatus=78 143",
        "RestartSec=10s",
        "",
        "[Install]",
        "WantedBy=default.target",
        "",
    ]
    return "\n".join(lines).encode()


def _atomic_write(path: Path, content: bytes) -> None:
    """Atomically write a private service definition."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, path)
        path.chmod(0o600)
    finally:
        if temp_path.exists():
            temp_path.unlink()


def _run_checked(args: Sequence[str]) -> None:
    """Run one service-manager command and surface a concise failure."""
    try:
        subprocess.run(
            list(args),
            check=True,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise HostServiceError(f"Required service manager {args[0]!r} was not found.") from exc
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or exc.stdout or "").strip()
        suffix = f": {detail}" if detail else ""
        raise HostServiceError(
            f"Service manager command failed ({' '.join(args)}){suffix}"
        ) from exc


def _run_best_effort(args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run an idempotent service-manager cleanup command."""
    try:
        return subprocess.run(
            list(args),
            check=False,
            capture_output=True,
            text=True,
        )
    except FileNotFoundError as exc:
        raise HostServiceError(f"Required service manager {args[0]!r} was not found.") from exc


def _wait_for_launchd_unload(service_target: str) -> bool:
    """Wait for launchd to finish unloading a booted-out job.

    ``launchctl bootout`` unloads asynchronously, so a ``launchctl print``
    issued right after it can still report the job during the unload window.
    """
    deadline = time.monotonic() + _LAUNCHD_UNLOAD_TIMEOUT
    while True:
        if _run_best_effort(["launchctl", "print", service_target]).returncode != 0:
            return True
        if time.monotonic() >= deadline:
            return False
        time.sleep(_LAUNCHD_UNLOAD_POLL_INTERVAL)


def _restore_file(path: Path, previous: bytes | None) -> None:
    """Restore a service definition after a manager command fails."""
    if previous is None:
        path.unlink(missing_ok=True)
    else:
        _atomic_write(path, previous)


def _launchd_reload_marker(label: str) -> Path:
    return data_dir() / "host" / f"{label}.reload-pending"


def _launchd_lifecycle_lock_path(label: str) -> Path:
    return data_dir() / "host" / f"{label}.lifecycle.lock"


@contextlib.contextmanager
def _launchd_lifecycle_lock(label: str) -> Iterator[None]:
    """Serialize launchd lifecycle steps with the detached reload helper."""
    if fcntl is None:  # pragma: no cover - Windows has no flock.
        yield
        return
    lock_path = _launchd_lifecycle_lock_path(label)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _launchd_reload_command(
    *,
    service_target: str,
    domain: str,
    plist_path: Path,
    timeout: int | float,
    marker: Path,
    lock_path: Path,
) -> list[str]:
    """Build the detached helper command that reloads an unchanged launchd plist."""
    return [
        sys.executable,
        "-P",
        "-c",
        _LAUNCHD_RELOAD_SCRIPT,
        service_target,
        domain,
        str(plist_path),
        str(timeout),
        str(marker),
        str(lock_path),
    ]


def _cancel_launchd_reload(label: str) -> None:
    """Stop a pending reload helper from acting: the caller's step is newer."""
    _launchd_reload_marker(label).unlink(missing_ok=True)


def _enable_launchd(service: HostService, content: bytes) -> None:
    assert service.log_path is not None
    with _launchd_lifecycle_lock(service.label):
        _cancel_launchd_reload(service.label)
        service.log_path.parent.mkdir(parents=True, exist_ok=True)
        previous = service.path.read_bytes() if service.path.exists() else None
        domain = f"gui/{os.getuid()}"
        service_target = f"{domain}/{service.label}"
        _run_best_effort(["launchctl", "bootout", service_target])
        # bootstrap fails with EIO while the booted-out job is still unloading, which
        # would leave no job loaded.
        if not _wait_for_launchd_unload(service_target):
            # The definition is unchanged, so once the job stops it is loaded again as it was.
            marker = _launchd_reload_marker(service.label)
            marker.parent.mkdir(parents=True, exist_ok=True)
            marker.touch()
            subprocess.Popen(
                _launchd_reload_command(
                    service_target=service_target,
                    domain=domain,
                    plist_path=service.path,
                    timeout=_LAUNCHD_RELOAD_AFTER_SECONDS,
                    marker=marker,
                    lock_path=_launchd_lifecycle_lock_path(service.label),
                ),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                start_new_session=True,
            )
            raise HostServiceError(
                f"launchd service {service.label!r} did not stop within "
                f"{_LAUNCHD_UNLOAD_TIMEOUT:g}s; it is loaded again unchanged once it stops. "
                "Run `omnigent host enable` again after that."
            )
        _atomic_write(service.path, content)
        try:
            _run_checked(["launchctl", "bootstrap", domain, str(service.path)])
        except HostServiceError:
            _restore_file(service.path, previous)
            if previous is not None:
                _run_best_effort(["launchctl", "bootstrap", domain, str(service.path)])
            raise


def _enable_systemd(service: HostService, content: bytes) -> None:
    previous = service.path.read_bytes() if service.path.exists() else None
    changed = previous != content
    _atomic_write(service.path, content)
    try:
        _run_checked(["systemctl", "--user", "daemon-reload"])
        _run_checked(["systemctl", "--user", "enable", "--now", service.label])
        if previous is not None and changed:
            _run_checked(["systemctl", "--user", "restart", service.label])
    except HostServiceError:
        _restore_file(service.path, previous)
        _run_best_effort(["systemctl", "--user", "daemon-reload"])
        raise


def _record_service(service: HostService) -> None:
    """Add the service to the uninstall ledger."""
    from omnigent.install_ledger import LaunchAgentEntry, record_launch_agent

    try:
        record_launch_agent(
            LaunchAgentEntry(
                kind=service.kind,
                path=str(service.path),
                label=service.label,
                source="recorded",
                confidence="certain",
            )
        )
    except OSError as exc:
        raise HostServiceError(
            f"The service was enabled, but its uninstall record could not be written: {exc}"
        ) from exc


def _forget_service(service: HostService) -> None:
    """Remove the service from install ledgers."""
    from omnigent.install_ledger import remove_launch_agent

    try:
        remove_launch_agent(kind=service.kind, label=service.label)
    except OSError as exc:
        raise HostServiceError(
            f"The service was disabled, but its uninstall record could not be updated: {exc}"
        ) from exc


def validate_user_host_service(
    server_url: str | None,
    *,
    environment: Mapping[str, str],
) -> HostService:
    """Return the platform service, or raise :class:`HostServiceError` if invalid.

    :param server_url: Remote server URL, or ``None`` for local mode.
    :param environment: Environment the service would persist.
    """
    service = _service_for_current_platform()
    _service_command(server_url, _clean_environment(environment))
    return service


def enable_user_host_service(
    server_url: str | None,
    *,
    environment: Mapping[str, str],
) -> HostService:
    """Install, enable, and start the current user's host service.

    The persisted environment is copied into the service file and read only at
    service start. After changing a variable such as ``OMNIGENT_FRAME_ANCESTORS``,
    reinstall this service so its definition is rewritten with the new
    environment, then restart it. The local server then respawns with the value.
    """
    service = _service_for_current_platform()
    clean_environment = _clean_environment(environment)
    command = _service_command(server_url, clean_environment)
    if service.kind == "launchd":
        content = _launchd_payload(
            service,
            command=command,
            environment=clean_environment,
        )
        _enable_launchd(service, content)
    else:
        content = _systemd_unit(command=command, environment=clean_environment)
        _enable_systemd(service, content)
    _record_service(service)
    return service


def installed_user_host_service() -> tuple[HostService, str | None] | None:
    """Return the installed service and its recorded server target, if any.

    ``None`` on unsupported platforms and when no definition is installed.
    The server target is ``None`` for a ``--local`` service.
    """
    try:
        service = _service_for_current_platform()
    except HostServiceError:
        return None
    if not service.path.exists():
        return None
    return service, _recorded_server_url(service)


def _recorded_server_url(service: HostService) -> str | None:
    """Read the ``--server`` value back out of an installed definition."""
    content = service.path.read_bytes()
    command: list[str] = []
    if service.kind == "launchd":
        try:
            command = list(plistlib.loads(content).get("ProgramArguments", []))
        except (plistlib.InvalidFileException, ValueError) as exc:
            raise HostServiceError(
                f"Cannot read the installed host service definition {service.path}."
            ) from exc
    else:
        try:
            for line in content.decode(errors="replace").splitlines():
                if line.startswith("ExecStart="):
                    # Undo _systemd_quote: shell-style quotes, then %% and $$.
                    command = [
                        part.replace("%%", "%").replace("$$", "$")
                        for part in shlex.split(line[len("ExecStart=") :])
                    ]
                    break
        except ValueError as exc:
            raise HostServiceError(
                f"Cannot read the installed host service definition {service.path}."
            ) from exc
    if "--local" in command:
        return None
    try:
        return command[command.index("--server") + 1]
    except (ValueError, IndexError) as exc:
        raise HostServiceError(
            f"Cannot determine the target of the installed host service {service.path}."
        ) from exc


def stop_user_host_service(service: HostService) -> None:
    """Stop the service process but keep its definition so it returns at login."""
    if service.kind == "launchd":
        with _launchd_lifecycle_lock(service.label):
            _cancel_launchd_reload(service.label)
            service_target = f"gui/{os.getuid()}/{service.label}"
            _run_best_effort(["launchctl", "bootout", service_target])
            if not _wait_for_launchd_unload(service_target):
                raise HostServiceError(f"launchd service {service.label!r} did not stop.")
    else:
        _run_checked(["systemctl", "--user", "stop", service.label])


def start_user_host_service(service: HostService) -> None:
    """Start the installed service definition as-is."""
    if service.kind == "launchd":
        with _launchd_lifecycle_lock(service.label):
            _cancel_launchd_reload(service.label)
            _run_checked(["launchctl", "bootstrap", f"gui/{os.getuid()}", str(service.path)])
    else:
        _run_checked(["systemctl", "--user", "start", service.label])


def disable_user_host_service() -> HostService:
    """Stop, disable, and remove the current user's host service."""
    service = _service_for_current_platform()
    still_running = False
    if service.kind == "launchd":
        with _launchd_lifecycle_lock(service.label):
            _cancel_launchd_reload(service.label)
            domain = f"gui/{os.getuid()}"
            service_target = f"{domain}/{service.label}"
            _run_best_effort(["launchctl", "bootout", service_target])
            still_running = not _wait_for_launchd_unload(service_target)
            # Unlink even when the job lingers: a retained RunAtLoad plist would
            # silently restore the service at the next login.
            service.path.unlink(missing_ok=True)
    else:
        disable_args = ["systemctl", "--user", "disable", "--now", service.label]
        if service.path.exists():
            _run_checked(disable_args)
        else:
            _run_best_effort(disable_args)
        service.path.unlink(missing_ok=True)
        _run_checked(["systemctl", "--user", "daemon-reload"])
    _forget_service(service)
    if still_running:
        raise HostServiceError(
            f"launchd service {service.label!r} is still running; its definition "
            "was removed, so it will not return at the next login."
        )
    return service
