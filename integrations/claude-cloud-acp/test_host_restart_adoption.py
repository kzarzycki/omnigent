"""A host service restarted in the middle of a cloud turn takes over the runner under it."""

from __future__ import annotations

import importlib.util
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import httpx
import psutil
import pytest

from omnigent.host.runner_registry import process_start_stamp, stop_registered_runners
from omnigent.process_logging import PROCESS_LOG_FILE_ENV_VAR
from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server, terminate_process

pytestmark = [
    pytest.mark.skipif(sys.platform != "linux", reason="reads /proc"),
    pytest.mark.timeout(300),
]

_HERE = Path(__file__).parent
_spec = importlib.util.spec_from_file_location("recovery", _HERE / "test_shared_recovery.py")
recovery = importlib.util.module_from_spec(_spec)
sys.modules["recovery"] = recovery
_spec.loader.exec_module(recovery)

_PROCESSES = ("runner", "harness-worker", "bridge")
# A runner whose host is gone for good ends itself within about four seconds.
_WATCHDOG_S = 8


@contextmanager
def _restarted(host: Host, command: list[str], log_path: Path) -> Iterator[Host]:
    """SIGTERM *host* and start it again at once, as a service manager's restart does."""
    process = psutil.Process(host.proc.pid)
    env, cwd = {**process.environ(), PROCESS_LOG_FILE_ENV_VAR: str(log_path)}, process.cwd()
    host.proc.send_signal(signal.SIGTERM)
    host.proc.wait(timeout=15)
    with log_path.open("ab") as log:
        proc = subprocess.Popen(command, env=env, cwd=cwd, stdout=log, stderr=subprocess.STDOUT)
    try:
        yield Host(proc, host.host_id, host.home, log_path)
    finally:
        terminate_process(proc)
        for registry in (host.home / ".omnigent" / "daemons").glob("*.runners"):
            stop_registered_runners(registry)


@pytest.mark.parametrize(
    ("shared", "host_settings"),
    [(True, {}), (False, {}), (True, {"keep_runners_on_restart": False})],
    ids=["shared-runner", "own-runner", "key-off"],
)
def test_a_turn_runs_on_through_a_host_service_restart(
    tmp_path: Path, shared: bool, host_settings: dict[str, bool]
) -> None:
    """With nothing configured the runners are adopted; with the key off they end."""
    cloud = recovery._Cloud()
    threading.Thread(target=cloud.serve_forever, daemon=True).start()
    env = {
        "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{cloud.server_address[1]}",
        "CLAUDE_CLOUD_TOKEN": "test",
        "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
    }
    names = list(env)
    env["OMNIGENT_RUNNER_ENV_PASSTHROUGH"] = ",".join(names)
    agent = {
        "name": "Claude Cloud",
        "command": f"{sys.executable} {_HERE / 'claude_cloud_acp.py'}",
        "inject_system_prompt": False,
        "shared_worker": shared,
        "env_passthrough": names,
    }
    config = {"acp": {"agents": [agent]}, "host": host_settings}
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    try:
        with (
            isolated_local_server(tmp_path / "server") as url,
            httpx.Client(base_url=url, timeout=90) as client,
        ):
            command = [sys.executable, "-m", "omnigent.host.service_entry", "--server", url]
            with isolated_host(
                tmp_path / "host", url, env=env, config=config, command=command
            ) as first:
                first.wait_online(client, timeout=60)
                stack = recovery._Stack(client, cloud, None, first, workspace, "")
                sessions = stack.start(2)
                for session in sessions:
                    cloud.say(stack.cloud_of[session], "one ")
                    stack.wait("not streamed", lambda s=session: "one " in stack.live_text(s))
                runners = {stack.snapshot(session)["runner_id"] for session in sessions}
                assert len(runners) == (1 if shared else 2)
                pids = {pid for role in _PROCESSES for pid in stack.processes(role)}
                before = {pid: process_start_stamp(pid) for pid in pids}

                with _restarted(first, command, tmp_path / "second.log") as second:
                    if host_settings:
                        second.wait_online(client, timeout=60)
                        assert " 0 live runner(s)" in second.log_path.read_text()
                        stack.wait(
                            "the runner stayed",
                            lambda: not stack.snapshot(sessions[0])["runner_online"],
                        )
                        stack.wait(
                            "a process stayed",
                            lambda: all(process_start_stamp(pid) is None for pid in pids),
                        )
                        return
                    # Over the restart and past the watchdog of a runner nobody adopted.
                    watched_until = time.monotonic() + _WATCHDOG_S
                    connected = f"{len(runners)} live runner(s)"
                    while (
                        time.monotonic() < watched_until
                        or connected not in second.log_path.read_text()
                    ):
                        assert time.monotonic() < watched_until + 60, second.log_path.read_text()
                        for session in sessions:
                            now = stack.snapshot(session)
                            assert (now["runner_online"], now["status"]) == (True, "running")
                    second.wait_online(client, timeout=60)

                    for session in sessions:
                        stack.finish(session, "two")
                        assert stack.stored_text(session).count("one two") == 1
                        assert not stack.errors(session)
                        assert cloud.prompts(stack.cloud_of[session]) == 1
                    assert {stack.snapshot(s)["runner_id"] for s in sessions} == runners
                    assert {pid: process_start_stamp(pid) for pid in pids} == before
    finally:
        cloud.shutdown()
