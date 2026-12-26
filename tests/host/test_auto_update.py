"""Host side of automatic updates: when an opted-in host asks the server to update it."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from pathlib import Path

import pytest
import yaml

from omnigent.host.connect import HostProcess
from omnigent.host.frames import (
    SERVER_CAP_REPLACE_RUNNER,
    SERVER_CAP_REQUEST_UPDATE,
    HostFrame,
    HostRequestUpdateFrame,
    HostUpdateFrame,
    HostUpdateResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.identity import HostIdentity

_UPDATER = "/usr/local/bin/update-host.sh"


@pytest.mark.parametrize("runners", [[], ["runner_a", "runner_b"]])
def test_request_update_frame_round_trips(runners: list[str]) -> None:
    """The request keeps the host's live runners, whose sessions the server checks."""
    frame = HostRequestUpdateFrame(runners=runners)
    assert decode_host_frame(encode_host_frame(frame)) == frame


@pytest.fixture
def sent() -> list[HostFrame]:
    return []


@pytest.fixture
def make_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sent: list[HostFrame]
) -> Callable[[dict[str, object]], HostProcess]:
    """A host with an updater and a ``host:`` config, on a server that starts updates."""

    async def record(_ws: object, text: str) -> None:
        sent.append(decode_host_frame(text))

    def make(host_section: dict[str, object]) -> HostProcess:
        monkeypatch.setenv("OMNIGENT_HOST_UPDATER", _UPDATER)
        _configure(tmp_path, host_section)
        host = HostProcess(
            HostIdentity(host_id="host_test_connect", name="test-laptop"),
            "http://localhost:8000",
            config_path=tmp_path / "config.yaml",
        )
        host._server_capabilities = frozenset({SERVER_CAP_REQUEST_UPDATE})
        monkeypatch.setattr(host, "_alive_runner_ids", lambda: ["runner_a"])
        monkeypatch.setattr(host, "_send_text", record)
        return host

    return make


def _configure(tmp_path: Path, host_section: dict[str, object]) -> None:
    (tmp_path / "config.yaml").write_text(yaml.safe_dump({"host": host_section}))


def _check(host: HostProcess) -> Awaitable[None]:
    return host._check_auto_update(None)  # type: ignore[arg-type]


async def test_periodic_check_asks_once_the_owner_turns_it_on(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    make_host: Callable[[dict[str, object]], HostProcess],
    sent: list[HostFrame],
) -> None:
    """Off by default; the setting is read at every check, so it needs no restart."""
    host = make_host({})
    checks = 0

    async def after_each_check(_ws: object) -> None:
        nonlocal checks
        checks += 1
        if checks == 2:
            assert sent == []
            _configure(tmp_path, {"auto_update": True})
        elif checks == 3:
            raise asyncio.CancelledError

    monkeypatch.setattr("omnigent.host.connect.sample_host_resources", lambda: None)
    monkeypatch.setattr("omnigent.host.connect.HOST_RESOURCES_INTERVAL_S", 0.0)
    monkeypatch.setattr(host, "_check_stale_runners", after_each_check)
    with contextlib.suppress(asyncio.CancelledError):
        await host._resources_loop(None)  # type: ignore[arg-type]

    assert sent == [HostRequestUpdateFrame(runners=["runner_a"])]


async def test_host_that_cannot_update_does_not_ask(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    make_host: Callable[[dict[str, object]], HostProcess],
    sent: list[HostFrame],
) -> None:
    """No request to an older server, without an updater, or on an unreadable setting."""
    host = make_host({"auto_update": True})

    host._server_capabilities = frozenset({SERVER_CAP_REPLACE_RUNNER})
    await _check(host)
    host._server_capabilities = frozenset({SERVER_CAP_REQUEST_UPDATE})
    monkeypatch.delenv("OMNIGENT_HOST_UPDATER")
    await _check(host)
    monkeypatch.setenv("OMNIGENT_HOST_UPDATER", _UPDATER)
    _configure(tmp_path, {"auto_update": "yes"})
    with caplog.at_level(logging.WARNING, logger="omnigent.host.connect"):
        await _check(host)
        await _check(host)

    assert sent == []
    warnings = [r.getMessage() for r in caplog.records if "host.auto_update" in r.getMessage()]
    assert len(warnings) == 1


async def test_host_does_not_ask_while_its_updater_runs(
    monkeypatch: pytest.MonkeyPatch,
    make_host: Callable[[dict[str, object]], HostProcess],
    sent: list[HostFrame],
) -> None:
    """A new target during an update must not start a second updater beside the first."""
    host = make_host({"auto_update": True})
    result = HostUpdateResultFrame(request_id="u1", status="finished")

    async def updater(_frame: HostUpdateFrame) -> HostUpdateResultFrame:
        await _check(host)
        assert sent == []
        return result

    monkeypatch.setattr("omnigent.host.connect.run_updater", updater)
    await host._dispatch_host_frame(
        None,  # type: ignore[arg-type]
        HostUpdateFrame(request_id="u1", target="v1"),
    )
    await _check(host)

    assert sent == [result, HostRequestUpdateFrame(runners=["runner_a"])]
