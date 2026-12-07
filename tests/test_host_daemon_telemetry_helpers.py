"""Host selection regressions for the daemon telemetry E2E journey, and the runner's OTel env."""

from __future__ import annotations

import subprocess
from pathlib import Path

import httpx
import pytest

from omnigent.host.connect import _apply_omnigent_telemetry_env
from tests.e2e.omnigent.test_host_daemon_telemetry_env_e2e import (
    _online_host_id,
    _telemetry_env,
)


def test_telemetry_env_isolates_inherited_host_identity(tmp_path: Path) -> None:
    inherited = {"OMNIGENT_HOST_ID": "a" * 32, "OMNIGENT_HOST_NAME": "shared-machine"}
    first = _telemetry_env(inherited, tmp_path / "first")
    second = _telemetry_env(inherited, tmp_path / "second")

    for key in ("OMNIGENT_HOST_ID", "OMNIGENT_HOST_NAME"):
        assert len({inherited[key], first[key], second[key]}) == 3


@pytest.mark.parametrize("initial_status", ["missing", "offline"])
def test_waits_for_own_host_while_another_host_is_online(initial_status: str) -> None:
    expected_host_id = "a" * 32
    unrelated = {"host_id": "b" * 32, "status": "online"}
    own_host_polls = 0

    def respond(request: httpx.Request) -> httpx.Response:
        nonlocal own_host_polls
        if request.url.path == "/v1/hosts":
            return httpx.Response(200, json={"hosts": [unrelated]})
        assert request.url.path == f"/v1/hosts/{expected_host_id}"
        own_host_polls += 1
        if own_host_polls == 1 and initial_status == "missing":
            return httpx.Response(404, json={"detail": "Host not found"})
        return httpx.Response(
            200,
            json={
                "host_id": expected_host_id,
                "status": "online" if own_host_polls > 1 else "offline",
            },
        )

    with httpx.Client(base_url="http://test", transport=httpx.MockTransport(respond)) as client:
        selected = _online_host_id(client, host_id=expected_host_id, timeout=2)

    assert selected == expected_host_id
    assert own_host_polls == 2


# What a host owner exported for their own collector, which a decision must replace.
_HOST_OWN_ENV = {
    "OMNIGENT_TELEMETRY_ENABLED": "1",
    "OTEL_EXPORTER_OTLP_ENDPOINT": "https://own-collector.example.test",
    "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT": "https://own-collector.example.test/v1/traces",
    "OTEL_EXPORTER_OTLP_HEADERS": "x-own=1",
    "OMNIGENT_OTEL_CAPTURE_CONTENT": "1",
    "OTEL_RESOURCE_ATTRIBUTES": "team=own",
    "OTEL_SERVICE_NAME": "own-service",
    "PATH": "/usr/bin",
}


def _decision(**switches: object) -> dict[str, object]:
    return {
        "enabled": True,
        "endpoint": "https://otlp.example.test/",
        "headers": {"x-ingest-token": "made-up,token"},
        "exclude_repos": ["git.example.test/team/private"],
        "resource_attributes": {"omnigent.session.id": "conv_1", "omnigent.project": "p 1"},
        "harness": True,
        "omnigent": False,
        "omnigent_logs": False,
        "capture_content": False,
        **switches,
    }


def _checkout(path: Path, origin: str) -> Path:
    path.mkdir()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "remote", "add", "origin", origin], check=True)
    return path


def _runner_env(decision: dict[str, object], workspace: Path) -> dict[str, str]:
    env = dict(_HOST_OWN_ENV)
    _apply_omnigent_telemetry_env(env, decision, workspace, "build-box")
    return env


@pytest.mark.parametrize(
    ("logs", "capture", "logs_exporter", "capture_env"),
    [(False, False, "none", "0"), (True, True, "otlp", "1")],
)
def test_omnigent_on_replaces_the_hosts_own_otel_settings(
    tmp_path: Path, logs: bool, capture: bool, logs_exporter: str, capture_env: str
) -> None:
    public = _checkout(tmp_path / "public", "https://git.example.test/team/public.git")

    env = _runner_env(
        _decision(omnigent=True, omnigent_logs=logs, capture_content=capture), public
    )

    assert env == {
        "OMNIGENT_TELEMETRY_ENABLED": "1",
        "OTEL_EXPORTER_OTLP_ENDPOINT": "https://otlp.example.test",
        "OTEL_EXPORTER_OTLP_PROTOCOL": "http/protobuf",
        "OTEL_EXPORTER_OTLP_HEADERS": "x-ingest-token=made-up%2Ctoken",
        "OTEL_LOGS_EXPORTER": logs_exporter,
        "OMNIGENT_OTEL_CAPTURE_CONTENT": capture_env,
        "OTEL_RESOURCE_ATTRIBUTES": (
            "omnigent.session.id=conv_1,omnigent.project=p%201,host.name=build-box"
        ),
        "OTEL_SERVICE_NAME": "own-service",
        "PATH": "/usr/bin",
    }


@pytest.mark.parametrize(
    "excluded",
    [
        "server",
        "repository",
        "unreadable origin",
    ],
)
def test_an_excluded_session_turns_omnigent_export_off(tmp_path: Path, excluded: str) -> None:
    if excluded == "server":
        decision: dict[str, object] = {"enabled": False}
        workspace = tmp_path
    elif excluded == "repository":
        decision = _decision(omnigent=True)
        workspace = _checkout(tmp_path / "private", "git@git.example.test:team/private.git")
    else:
        decision = _decision(omnigent=True)
        workspace = tmp_path  # not a checkout, so no origin to clear it

    env = _runner_env(decision, workspace)

    assert env["OMNIGENT_TELEMETRY_ENABLED"] == "0"
    assert not [name for name in env if name.startswith("OTEL_EXPORTER_OTLP_")]
    assert env["OTEL_SERVICE_NAME"] == "own-service"


_OLD_SERVER_KEYS = ("enabled", "endpoint", "headers", "exclude_repos", "resource_attributes")


@pytest.mark.parametrize(
    "decision",
    [
        _decision(),
        # An older server sends none of the switches.
        {key: value for key, value in _decision().items() if key in _OLD_SERVER_KEYS},
    ],
)
def test_omnigent_off_leaves_the_runner_env_as_today(
    tmp_path: Path, decision: dict[str, object]
) -> None:
    public = _checkout(tmp_path / "public", "https://git.example.test/team/public.git")

    assert _runner_env(decision, public) == _HOST_OWN_ENV
