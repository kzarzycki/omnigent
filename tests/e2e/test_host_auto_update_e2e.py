"""A real host daemon updates itself through a real server once its owner opts in."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import yaml

from omnigent.host.frames import HOST_RESOURCES_INTERVAL_S
from tests._helpers.compat import runner_executable
from tests._helpers.host import Host, isolated_host
from tests._helpers.live_server import isolated_local_server

_TARGET = "c25ddceb8000000000000000000000000000000f"  # pragma: allowlist secret
_CHECK_INTERVAL_S = 0.5
# The daemon's own entry point, checking often instead of once a minute.
_FAST_DAEMON = f"""
import runpy, sys
import omnigent.host.connect as connect
connect.HOST_RESOURCES_INTERVAL_S = {_CHECK_INTERVAL_S}
sys.argv = ["omnigent.host._daemon_entry", "--server", sys.argv[1]]
runpy.run_module("omnigent.host._daemon_entry", run_name="__main__")
"""


def _host_row(client: httpx.Client, host: Host) -> dict[str, Any]:
    rows = client.get("/v1/hosts").json()["hosts"]
    return next(row for row in rows if row["host_id"] == host.host_id)


def _wait_for(client: httpx.Client, host: Host, ready: Callable[[dict[str, Any]], bool]) -> Any:
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if ready(row := _host_row(client, host)):
            return row
        time.sleep(0.1)
    raise AssertionError(f"{_host_row(client, host)}\n{host.log_path.read_text()[-3000:]}")


def test_idle_outdated_daemon_updates_itself_only_after_opt_in(tmp_path: Path) -> None:
    assert HOST_RESOURCES_INTERVAL_S == 60
    updated_to = tmp_path / "updated-to"
    release = tmp_path / "release"
    updater = tmp_path / "update-host.sh"
    updater.write_text(
        f'#!/bin/sh\necho "$1" >> "{updated_to}"\n'
        f'while [ ! -e "{release}" ]; do sleep 0.1; done\necho "updated to $1"\n'
    )
    updater.chmod(0o755)

    with isolated_local_server(
        tmp_path / "server", env={"OMNIGENT_DEPLOY_COMMIT": _TARGET}
    ) as base_url:
        with (
            httpx.Client(base_url=base_url, trust_env=False) as client,
            isolated_host(
                tmp_path / "host",
                base_url,
                env={"OMNIGENT_HOST_UPDATER": str(updater)},
                command=[runner_executable(), "-c", _FAST_DAEMON, base_url],
            ) as host,
        ):
            host.wait_online(client)
            time.sleep(_CHECK_INTERVAL_S * 6)
            # Off by default: only the banner's data, through several checks.
            update = _host_row(client, host)["update"]
            assert update["can_update"] is True and update["progress"] is None
            assert not updated_to.exists()

            config_path = host.home / ".omnigent" / "config.yaml"
            config = yaml.safe_load(config_path.read_text())
            config["host"]["auto_update"] = True
            config_path.write_text(yaml.safe_dump(config))

            row = _wait_for(client, host, lambda row: row["update"]["progress"] is not None)
            assert row["update"]["progress"]["state"] == "updating"
            time.sleep(_CHECK_INTERVAL_S * 4)
            release.touch()
            row = _wait_for(
                client, host, lambda row: row["update"]["progress"]["state"] != "updating"
            )
            assert row["update"]["progress"] == {
                "state": "finished",
                "message": f"updated to {_TARGET}",
                "exit_code": 0,
            }
            time.sleep(_CHECK_INTERVAL_S * 4)
            # One updater run, although the build did not change and checks went on.
            assert updated_to.read_text().splitlines() == [_TARGET]
