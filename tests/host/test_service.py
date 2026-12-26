"""Tests for per-user host service installation."""

from __future__ import annotations

import os
import plistlib
import shlex
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from omnigent.host import service


def _capture_runs(monkeypatch: pytest.MonkeyPatch) -> list[list[str]]:
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = 1 if args[:2] == ["launchctl", "print"] else 0
        return subprocess.CompletedProcess(args, returncode, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_record_service", lambda installed: None)
    monkeypatch.setattr(service, "_forget_service", lambda installed: None)
    return calls


def test_enable_launchd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    monkeypatch.setattr(service.sys, "executable", "/opt/omnigent/bin/python")
    calls = _capture_runs(monkeypatch)

    installed = service.enable_user_host_service(
        "https://example.com",
        environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    payload = plistlib.loads(installed.path.read_bytes())
    assert installed.path == tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    assert payload["Label"] == "ai.omnigent.host"
    assert payload["ProgramArguments"] == [
        "/opt/omnigent/bin/python",
        "-P",
        "-m",
        "omnigent.host.service_entry",
        "--server",
        "https://example.com",
    ]
    assert payload["EnvironmentVariables"]["PATH"] == "/usr/bin:/bin"
    assert payload["KeepAlive"] == {"SuccessfulExit": False}
    # Runners keep serving while launchd restarts the daemon.
    assert payload["AbandonProcessGroup"] is True
    assert "ProcessType" not in payload
    assert calls == [
        ["launchctl", "bootout", "gui/501/ai.omnigent.host"],
        ["launchctl", "print", "gui/501/ai.omnigent.host"],
        [
            "launchctl",
            "bootstrap",
            "gui/501",
            str(installed.path),
        ],
    ]
    assert installed.path.stat().st_mode & 0o777 == 0o600


def _enable_launchd_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    monkeypatch.setattr(service.sys, "executable", "/opt/omnigent/bin/python")
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.0)
    monkeypatch.setattr(service, "_record_service", lambda installed: None)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(b"old definition")
    return path


def test_enable_launchd_bootstraps_only_after_the_old_job_unloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``bootout`` returns before the job is gone, and a ``bootstrap`` then fails with EIO.

    Re-enabling over a running host must wait out the unload, or launchd is left
    with no job and the host stays offline.
    """
    _enable_launchd_env(tmp_path, monkeypatch)
    calls: list[list[str]] = []
    print_answers = iter([0, 113])  # still unloading, then gone

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = next(print_answers) if args[:2] == ["launchctl", "print"] else 0
        return subprocess.CompletedProcess(args, returncode, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)

    installed = service.enable_user_host_service(
        "https://example.com", environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    )

    assert calls == [
        ["launchctl", "bootout", "gui/501/ai.omnigent.host"],
        ["launchctl", "print", "gui/501/ai.omnigent.host"],
        ["launchctl", "print", "gui/501/ai.omnigent.host"],
        ["launchctl", "bootstrap", "gui/501", str(installed.path)],
    ]
    assert plistlib.loads(installed.path.read_bytes())["Label"] == "ai.omnigent.host"


def test_enable_launchd_keeps_the_old_definition_when_the_job_never_unloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A job stuck past the timeout is left running on its old plist, never half-replaced."""
    path = _enable_launchd_env(tmp_path, monkeypatch)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_TIMEOUT", 0.0)
    calls: list[list[str]] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        return subprocess.CompletedProcess(args, 0, "", "")  # print keeps finding the job

    monkeypatch.setattr(service.subprocess, "run", _run)
    spawned: list[list[str]] = []
    monkeypatch.setattr(
        service.subprocess, "Popen", lambda args, **kwargs: spawned.append(list(args))
    )

    with pytest.raises(service.HostServiceError, match="did not stop"):
        service.enable_user_host_service(
            "https://example.com", environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
        )

    assert path.read_bytes() == b"old definition"
    assert not any(args[:2] == ["launchctl", "bootstrap"] for args in calls)
    # The job still stops later; the helper loads the unchanged definition then, unless
    # a newer step removed its marker.
    marker = tmp_path / "state/host/ai.omnigent.host.reload-pending"
    lock_path = tmp_path / "state/host/ai.omnigent.host.lifecycle.lock"
    assert [args[4:] for args in spawned] == [
        [
            "gui/501/ai.omnigent.host",
            "gui/501",
            str(path),
            "300",
            str(marker),
            str(lock_path),
        ]
    ]
    assert marker.exists()
    installed = service.HostService("launchd", path, service.LAUNCHD_LABEL, tmp_path / "log")
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_TIMEOUT", 1.0)
    calls.clear()
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(
            args, 1 if args[:2] == ["launchctl", "print"] else 0, "", ""
        ),
    )
    service.stop_user_host_service(installed)
    assert not marker.exists(), "a stop after the failed enable must cancel the pending reload"


@pytest.mark.skipif(sys.platform != "darwin", reason="needs launchd")
def test_launchd_reload_script_loads_a_job_that_stops_after_the_wait(tmp_path: Path) -> None:
    """The helper waits out a real job that stops late, then loads its definition again."""
    label = f"ai.omnigent.test-reload.{os.getpid()}"
    domain = f"gui/{os.getuid()}"
    target = f"{domain}/{label}"
    plist = tmp_path / f"{label}.plist"
    plist.write_bytes(
        plistlib.dumps(
            {
                "Label": label,
                "ProgramArguments": [
                    "/bin/sh",
                    "-c",
                    "trap 'sleep 3; exit 0' TERM; while :; do sleep 1; done",
                ],
                "RunAtLoad": True,
            }
        )
    )

    def loaded() -> bool:
        return subprocess.run(["launchctl", "print", target], capture_output=True).returncode == 0

    subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    try:
        time.sleep(1)
        subprocess.run(["launchctl", "bootout", target], check=True)  # returns while it stops
        marker = tmp_path / "reload-pending"
        lock_path = tmp_path / "lifecycle.lock"
        marker.touch()
        reload_cmd = service._launchd_reload_command(
            service_target=target,
            domain=domain,
            plist_path=plist,
            timeout=30,
            marker=marker,
            lock_path=lock_path,
        )
        subprocess.run(reload_cmd, check=True, timeout=60)
        assert loaded(), "the helper did not load the job again"
        assert not marker.exists()
        # Without its marker (a newer stop removed it) the helper leaves the stopped job alone.
        subprocess.run(["launchctl", "bootout", target], check=True)
        subprocess.run(reload_cmd, check=True, timeout=60)
        assert not loaded(), "the helper reloaded a job a newer step had stopped"
    finally:
        subprocess.run(["launchctl", "bootout", target], capture_output=True)


def test_launchd_reload_helper_serialized_with_stop_after_marker_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pausing the reload helper after its marker check cannot race a later stop.

    The helper holds the lifecycle lock from its marker check through
    ``launchctl bootstrap``; ``stop_user_host_service`` waits on the same lock
    and then boots out the loaded job, leaving it unloaded.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.01)

    state_dir = tmp_path / "fake-launchd"
    state_dir.mkdir()
    loaded_file = state_dir / "loaded"
    pause_gate = state_dir / "pause-bootstrap"
    paused_signal = state_dir / "bootstrap-paused"
    resume_signal = state_dir / "bootstrap-resume"
    events_log = state_dir / "events.log"

    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_launchctl = fake_bin / "launchctl"
    fake_launchctl.write_text(
        f"#!{sys.executable}\n"
        "import sys, time\n"
        "from pathlib import Path\n"
        f"state = Path({str(state_dir)!r})\n"
        'loaded = state / "loaded"\n'
        'pause_gate = state / "pause-bootstrap"\n'
        'paused = state / "bootstrap-paused"\n'
        'resume = state / "bootstrap-resume"\n'
        'log = state / "events.log"\n'
        "cmd = sys.argv[1]\n"
        'if cmd == "print":\n'
        "    sys.exit(0 if loaded.exists() else 113)\n"
        'if cmd == "bootstrap":\n'
        "    if pause_gate.exists():\n"
        "        paused.touch()\n"
        "        deadline = time.monotonic() + 10.0\n"
        "        while not resume.exists() and time.monotonic() < deadline:\n"
        "            time.sleep(0.01)\n"
        "    loaded.touch()\n"
        '    with log.open("a") as fh:\n'
        '        fh.write("bootstrap\\n")\n'
        "    sys.exit(0)\n"
        'if cmd == "bootout":\n'
        "    loaded.unlink(missing_ok=True)\n"
        '    with log.open("a") as fh:\n'
        '        fh.write("bootout\\n")\n'
        "    sys.exit(0)\n"
        "sys.exit(1)\n"
    )
    fake_launchctl.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")

    plist = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    plist.parent.mkdir(parents=True)
    plist.write_bytes(b"plist")
    installed = service.HostService("launchd", plist, service.LAUNCHD_LABEL, tmp_path / "log")
    marker = service._launchd_reload_marker(service.LAUNCHD_LABEL)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    lock_path = service._launchd_lifecycle_lock_path(service.LAUNCHD_LABEL)
    pause_gate.touch()

    helper = subprocess.Popen(
        service._launchd_reload_command(
            service_target=f"gui/501/{service.LAUNCHD_LABEL}",
            domain="gui/501",
            plist_path=plist,
            timeout=30,
            marker=marker,
            lock_path=lock_path,
        )
    )
    stop_errors: list[BaseException] = []

    def _stop() -> None:
        try:
            service.stop_user_host_service(installed)
        except BaseException as exc:
            stop_errors.append(exc)

    stop_thread = threading.Thread(target=_stop)
    try:
        deadline = time.monotonic() + 5.0
        while not paused_signal.exists() and time.monotonic() < deadline:
            assert helper.poll() is None, "reload helper exited before reaching bootstrap"
            time.sleep(0.01)
        assert paused_signal.exists(), "reload helper did not pause after its marker check"
        assert not marker.exists(), "helper must have already passed and cleared its marker"
        assert not loaded_file.exists()

        stop_thread.start()
        # stop_user_host_service must wait for the helper's lock rather than racing ahead.
        stop_thread.join(timeout=0.2)
        assert stop_thread.is_alive(), "stop returned while the helper still held the lock"

        resume_signal.touch()
        assert helper.wait(timeout=10) == 0
        stop_thread.join(timeout=10)
        assert not stop_thread.is_alive()
    finally:
        resume_signal.touch()
        if helper.poll() is None:
            helper.kill()
            helper.wait(timeout=5)
        if stop_thread.is_alive():
            stop_thread.join(timeout=5)

    assert not stop_errors
    assert not loaded_file.exists(), "stop raced the reload helper and left the job loaded"
    assert events_log.read_text().splitlines() == ["bootstrap", "bootout"]


def test_installed_user_host_service_reads_launchd_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_bytes(
        service._launchd_payload(
            service.HostService(
                kind="launchd",
                path=path,
                label=service.LAUNCHD_LABEL,
                log_path=tmp_path / "service.log",
            ),
            command=[
                "/opt/python",
                "-m",
                "omnigent.host.service_entry",
                "--server",
                "https://example.com",
            ],
            environment={},
        )
    )

    installed = service.installed_user_host_service()

    assert installed is not None
    assert installed[0].path == path
    assert installed[1] == "https://example.com"


def test_disable_launchd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls = _capture_runs(monkeypatch)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["launchctl", "bootout", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
    ]


def test_disable_launchd_tolerates_stale_print_during_async_unload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stale ``launchctl print`` right after ``bootout`` must not leak the plist.

    ``bootout`` unloads asynchronously, so ``print`` can still report the job
    for a moment; disable must retry instead of aborting before the unlink.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.0)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls: list[list[str]] = []
    print_answers = iter([0, 113])  # stale window, then the job is gone

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(list(args))
        returncode = next(print_answers) if args[:2] == ["launchctl", "print"] else 0
        return subprocess.CompletedProcess(args, returncode, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_forget_service", lambda installed: None)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["launchctl", "bootout", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
        ["launchctl", "print", "gui/502/ai.omnigent.host"],
    ]


def test_disable_launchd_removes_plist_even_when_job_never_unloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A genuinely stuck job still must not retain the RunAtLoad plist.

    The error is surfaced, but only after the definition is removed — a
    surviving plist would silently restore the service at the next login.
    """
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(service.platform, "system", lambda: "Darwin")
    monkeypatch.setattr(service.os, "getuid", lambda: 502)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_TIMEOUT", 0.0)
    monkeypatch.setattr(service, "_LAUNCHD_UNLOAD_POLL_INTERVAL", 0.0)
    path = tmp_path / "Library/LaunchAgents/ai.omnigent.host.plist"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    forgotten: list[service.HostService] = []

    def _run(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service.subprocess, "run", _run)
    monkeypatch.setattr(service, "_forget_service", forgotten.append)

    with pytest.raises(service.HostServiceError, match="still running"):
        service.disable_user_host_service()

    assert not path.exists()
    assert forgotten, "the uninstall ledger entry must still be cleared"


def test_enable_systemd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    monkeypatch.setattr(service.sys, "executable", "/opt/omnigent/bin/python")
    calls = _capture_runs(monkeypatch)

    installed = service.enable_user_host_service(
        None,
        environment={"HOME": str(tmp_path), "PATH": "/usr/bin:/bin"},
    )

    unit = installed.path.read_text()
    assert installed.path == tmp_path / "xdg/systemd/user/omnigent-host.service"
    assert 'Environment="HOME=' in unit
    assert (
        'ExecStart="/opt/omnigent/bin/python" "-P" "-m" "omnigent.host.service_entry" "--local"'
    ) in unit
    assert "Restart=on-failure" in unit
    assert "RestartPreventExitStatus=78 143" in unit
    # Stopping the unit ends only the daemon; runners keep serving.
    assert "\nKillMode=process\n" in unit
    # Running out of memory ends the process the kernel chose, not the host and every session.
    assert "\nOOMPolicy=continue\n" in unit.partition("[Service]")[2].partition("[Install]")[0]
    assert calls == [
        ["systemctl", "--user", "daemon-reload"],
        ["systemctl", "--user", "enable", "--now", "omnigent-host.service"],
    ]


def _recorded_command(installed: service.HostService) -> list[str]:
    contents = installed.path.read_bytes()
    if installed.kind == "launchd":
        return list(plistlib.loads(contents)["ProgramArguments"])
    (exec_start,) = (
        line for line in contents.decode().splitlines() if line.startswith("ExecStart=")
    )
    return shlex.split(exec_start.removeprefix("ExecStart="))


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_wrapper_launched_service_survives_interpreter_cache_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    """Re-enabling through a wrapper replaces a service pinned to its disposable cache venv."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(service.platform, "system", lambda: system)
    monkeypatch.setattr(service.os, "getuid", lambda: 501)
    cache_venv = tmp_path / "cache" / "wrapper-venv"
    cache_python = cache_venv / "bin" / "python"
    cache_python.parent.mkdir(parents=True)
    cache_python.write_text("")
    cache_python.chmod(0o755)
    monkeypatch.setattr(service.sys, "executable", str(cache_python))
    wrapper = tmp_path / "tool bin" / "my wrapper"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    calls = _capture_runs(monkeypatch)
    environment = {"HOME": str(tmp_path), "PATH": f"{wrapper.parent}:/usr/bin:/bin"}
    stale = service.enable_user_host_service("https://example.com", environment=environment)
    assert _recorded_command(stale)[0] == str(cache_python)
    calls.clear()
    shutil.rmtree(cache_venv)

    installed = service.enable_user_host_service(
        "https://example.com",
        environment={
            **environment,
            "OMNIGENT_WRAPPER_COMMAND": shlex.join(
                [str(wrapper), "omni", "--profile", 'team "quoted"\\config']
            ),
        },
    )

    command = _recorded_command(installed)
    assert os.access(command[0], os.X_OK), f"service launches missing {command[0]}"
    assert command == [
        str(wrapper),
        "omni",
        "--profile",
        'team "quoted"\\config',
        "host-service-entry",
        "--server",
        "https://example.com",
    ]
    if system == "Linux":
        assert (
            f'ExecStart="{wrapper}" "omni" "--profile" '
            '"team \\"quoted\\"\\\\config" "host-service-entry" '
            '"--server" "https://example.com"'
        ) in installed.path.read_text().splitlines()
    reloads = {
        "Darwin": [
            ["launchctl", "bootout", f"gui/501/{installed.label}"],
            ["launchctl", "print", f"gui/501/{installed.label}"],
            ["launchctl", "bootstrap", "gui/501", str(installed.path)],
        ],
        "Linux": [
            ["systemctl", "--user", "daemon-reload"],
            ["systemctl", "--user", "enable", "--now", installed.label],
            ["systemctl", "--user", "restart", installed.label],
        ],
    }
    assert calls == reloads[system]


@pytest.mark.parametrize(
    ("configured", "wrapper_mode", "error"),
    [
        pytest.param("wrapper omni", None, "Cannot find 'wrapper'", id="missing"),
        pytest.param("wrapper omni", 0o644, "Cannot find 'wrapper'", id="not-executable"),
        pytest.param(
            "wrapper 'omni", 0o755, "Cannot parse OMNIGENT_WRAPPER_COMMAND", id="bad-quote"
        ),
        pytest.param("wrapper omni\r", 0o755, "carriage return", id="carriage-return"),
    ],
)
@pytest.mark.parametrize("existing_definition", [False, True], ids=["fresh", "existing"])
def test_service_refuses_unusable_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    configured: str,
    wrapper_mode: int | None,
    error: str,
    existing_definition: bool,
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    calls = _capture_runs(monkeypatch)
    if wrapper_mode is not None:
        (tmp_path / "wrapper").write_text("#!/bin/sh\n")
        (tmp_path / "wrapper").chmod(wrapper_mode)
    environment = {"PATH": str(tmp_path), "OMNIGENT_WRAPPER_COMMAND": configured}
    definition = tmp_path / "xdg/systemd/user/omnigent-host.service"
    previous = b"[Service]\nExecStart=/missing/cache/python -m omnigent.host.service_entry\n"
    if existing_definition:
        definition.parent.mkdir(parents=True)
        definition.write_bytes(previous)

    with pytest.raises(service.HostServiceError, match=error):
        service.validate_user_host_service(None, environment=environment)
    with pytest.raises(service.HostServiceError, match=error):
        service.enable_user_host_service(None, environment=environment)

    assert calls == []
    if existing_definition:
        assert definition.read_bytes() == previous
    else:
        assert not definition.exists()


@pytest.mark.parametrize("by_path", [False, True], ids=["path-lookup", "absolute-path"])
@pytest.mark.parametrize(
    "symlink_parent", [False, True], ids=["direct", "symlink-parent-traversal"]
)
def test_wrapper_command_keeps_quoted_words(
    tmp_path: Path, by_path: bool, symlink_parent: bool
) -> None:
    wrapper = tmp_path / "tool $dir" / "my wrapper"
    wrapper.parent.mkdir()
    wrapper.write_text("#!/bin/sh\n")
    wrapper.chmod(0o755)
    selected = wrapper
    if symlink_parent:
        nested = wrapper.parent / "nested"
        nested.mkdir()
        alias = tmp_path / "alias"
        alias.symlink_to(nested, target_is_directory=True)
        link = wrapper.with_name("wrapper link")
        link.symlink_to(wrapper)
        wrapper = link
        selected = alias / ".." / link.name
    executable = shlex.quote(str(selected) if by_path else selected.name)

    command = service._service_command(
        None,
        {
            "PATH": str(selected.parent),
            "OMNIGENT_WRAPPER_COMMAND": f"{executable} 'omni cli' --flag",
        },
    )

    assert command == [str(wrapper), "omni cli", "--flag", "host-service-entry", "--local"]
    assert shutil.which(command[0]) == command[0]
    if symlink_parent:
        assert Path(command[0]).is_symlink()


def test_systemd_unit_escapes_specifiers_dollars_and_newlines() -> None:
    unit = service._systemd_unit(
        command=["/opt/%literal/$tools/python", "--server", "https://example.com/%h/$target"],
        environment={"CONFIG": "$HOME/%h", "HEADERS": "first: 1\nsecond: C:\\new"},
    ).decode()

    assert 'Environment="CONFIG=$HOME/%%h"' in unit
    assert 'Environment="HEADERS=first: 1\\nsecond: C:\\\\new"' in unit.splitlines()
    assert (
        'ExecStart="/opt/%%literal/$tools/python" "--server" "https://example.com/%%h/$$target"'
    ) in unit


@pytest.mark.parametrize("system", ["Darwin", "Linux"])
def test_service_persists_explicit_host_credentials_privately(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, system: str
) -> None:
    from omnigent.cli import _build_host_daemon_env

    monkeypatch.setattr(
        service.os,
        "environ",
        {
            "HOME": str(tmp_path),
            "OMNIGENT_CONFIG_HOME": str(tmp_path / "config"),
            "OMNIGENT_DATA_DIR": str(tmp_path / "state"),
            "OMNIGENT_RUNNER_ENV_PASSTHROUGH": "MY_GATEWAY_TOKEN,ANTHROPIC_CUSTOM_HEADERS",
            "MY_GATEWAY_TOKEN": "synthetic-provider-key",
            "ANTHROPIC_CUSTOM_HEADERS": (
                "x-databricks-use-coding-agent-mode: true\n"
                "Databricks-Custom-Coding-Agent: claude-code"
            ),
            "UNRELATED_SHELL_SECRET": "unrelated-secret",  # pragma: allowlist secret
        },
    )
    monkeypatch.setattr(service.platform, "system", lambda: system)
    _capture_runs(monkeypatch)
    installed = service.enable_user_host_service(
        "https://example.com",
        environment=_build_host_daemon_env(server_url="https://example.com"),
    )

    contents = installed.path.read_bytes()
    if system == "Darwin":
        assert plistlib.loads(contents)["EnvironmentVariables"]["MY_GATEWAY_TOKEN"] == (
            "synthetic-provider-key"
        )
        assert plistlib.loads(contents)["EnvironmentVariables"]["ANTHROPIC_CUSTOM_HEADERS"] == (
            "x-databricks-use-coding-agent-mode: true\nDatabricks-Custom-Coding-Agent: claude-code"
        )
    else:
        line = b'Environment="MY_GATEWAY_TOKEN=synthetic-provider-key"'  # pragma: allowlist secret
        assert line in contents
        unit_lines = [line for line in contents.decode().splitlines() if line]
        assert all(line.startswith("[") or "=" in line for line in unit_lines), unit_lines
        assert (
            'Environment="ANTHROPIC_CUSTOM_HEADERS=x-databricks-use-coding-agent-mode: true'
            '\\nDatabricks-Custom-Coding-Agent: claude-code"'
        ) in unit_lines
    assert b"unrelated-secret" not in contents
    assert installed.path.stat().st_mode & 0o777 == 0o600


def test_stop_and_start_systemd_user_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    installed = service.HostService(
        kind="systemd_user",
        path=tmp_path / "xdg/systemd/user/omnigent-host.service",
        label=service.SYSTEMD_UNIT,
    )
    calls = _capture_runs(monkeypatch)

    service.stop_user_host_service(installed)
    service.start_user_host_service(installed)

    assert calls == [
        ["systemctl", "--user", "stop", "omnigent-host.service"],
        ["systemctl", "--user", "start", "omnigent-host.service"],
    ]


def test_disable_systemd_user_service(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / ".config"))
    monkeypatch.setattr(service.platform, "system", lambda: "Linux")
    path = tmp_path / ".config/systemd/user/omnigent-host.service"
    path.parent.mkdir(parents=True)
    path.write_text("old")
    calls = _capture_runs(monkeypatch)

    removed = service.disable_user_host_service()

    assert removed.path == path
    assert not path.exists()
    assert calls == [
        ["systemctl", "--user", "disable", "--now", "omnigent-host.service"],
        ["systemctl", "--user", "daemon-reload"],
    ]


def test_host_service_rejects_unsupported_platform(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(service.platform, "system", lambda: "Windows")

    with pytest.raises(service.HostServiceError, match="macOS and Linux"):
        service.enable_user_host_service(None, environment={})


def test_service_entry_maps_fatal_host_exit(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent.cli import cli
    from omnigent.host import HOST_FATAL_EXIT_CODE, service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--local"])

    def _fatal(**kwargs: object) -> None:
        raise SystemExit(HOST_FATAL_EXIT_CODE)

    monkeypatch.setattr(cli, "main", _fatal)

    assert service_entry.main() == 0


def test_service_entry_waits_while_another_daemon_serves_the_workspace(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A service host next to another URL's daemon for its workspace waits.

    Starting would be refused, and the service manager would restart the host
    every few seconds; it starts once the other daemon is gone instead.
    """
    from types import SimpleNamespace

    from omnigent import cli as cli_module
    from omnigent.host import service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--server", "https://ws.example.com"])
    monkeypatch.setattr(cli_module, "_resolve_host_server", lambda server: server)
    sibling = SimpleNamespace(pid=4242, target="https://other.example.com/api/2.0/omnigent")
    answers = [sibling, sibling, None]
    monkeypatch.setattr(cli_module, "_same_workspace_daemon", lambda _url: answers.pop(0))
    sleeps: list[float] = []
    monkeypatch.setattr(service_entry.time, "sleep", sleeps.append)
    hosts: list[list[str]] = []
    monkeypatch.setattr(cli_module.cli, "main", lambda **kwargs: hosts.append(kwargs["args"]))

    assert service_entry.main() == 0

    assert sleeps == [service_entry._STANDBY_POLL_S] * 2
    assert hosts == [
        ["host", "--server", "https://ws.example.com", "--non-interactive", "--replace"]
    ]
    assert capsys.readouterr().err.count("waiting until it stops") == 1


def test_service_entry_local_mode_does_not_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    from omnigent import cli as cli_module
    from omnigent.host import service_entry

    monkeypatch.setattr(sys, "argv", ["service-entry", "--local"])

    def _unexpected(_url: str) -> None:
        raise AssertionError("local mode has no workspace to wait for")

    monkeypatch.setattr(cli_module, "_same_workspace_daemon", _unexpected)
    hosts: list[list[str]] = []
    monkeypatch.setattr(cli_module.cli, "main", lambda **kwargs: hosts.append(kwargs["args"]))

    assert service_entry.main() == 0
    assert hosts == [["host", "--server", "", "--non-interactive", "--replace"]]
