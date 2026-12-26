"""``host.keep_runners_on_restart`` left unset: on for a service host, off for one run by hand."""

from __future__ import annotations

import asyncio
import json
import uuid
from pathlib import Path

import pytest

from omnigent.host import crash_reporting
from omnigent.host.connect import run_host_process
from omnigent.host.runner_registry import read_registry, runner_registry_path
from tests.host.test_connect import _ConnectSpy, _patch_connect, _StubLifecycleLock


@pytest.mark.parametrize(
    ("configured", "runs_as_service", "keeps"),
    [
        (None, True, True),
        (None, False, False),
        (False, True, False),
        (True, False, True),
    ],
    ids=["service", "by-hand", "service-key-off", "by-hand-key-on"],
)
def test_a_service_host_keeps_its_runners_unless_the_config_says_otherwise(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    configured: bool | None,
    runs_as_service: bool,
    keeps: bool,
) -> None:
    """The running daemon also records its answer on disk, where ``host enable`` reads it."""
    monkeypatch.setattr(Path, "home", classmethod(lambda _cls: tmp_path))
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / ".omnigent"))
    monkeypatch.setattr("omnigent.host.crash_reporting._runner_release_hook", None)
    key = "" if configured is None else f"  keep_runners_on_restart: {json.dumps(configured)}\n"
    config = tmp_path / "config.yaml"
    config.write_text(f"host:\n  host_id: {uuid.uuid4().hex}\n  name: test-host\n{key}")
    _patch_connect(monkeypatch, _ConnectSpy([asyncio.CancelledError()]))

    run_host_process(
        server_url="https://srv.example.com",
        config_path=config,
        lifecycle_lock=_StubLifecycleLock(),  # type: ignore[arg-type]
        runs_as_service=runs_as_service,
    )

    assert (crash_reporting._runner_release_hook is not None) is keeps
    snapshot = read_registry(runner_registry_path(_StubLifecycleLock.target))
    assert snapshot is not None and snapshot.owner.keeps_runners is keeps
