"""A runner whose sessions' agents all left idle exits after the short window."""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.entities.session_resources import terminal_resource_id
from omnigent.native import native_cost_popup
from omnigent.runner import _entry, create_runner_app, pending_approvals
from omnigent.runner.app import (
    _session_agent_ids_ref,
    _session_inboxes_ref,
    _session_timers,
    register_timer,
    unregister_timer,
)
from omnigent.runner.resource_registry import OMNIGENT_REPL_TERMINAL_ROLE
from omnigent.runner.subagent_work import register_child_session, unregister_child_session
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, _SubprocessEntry
from omnigent.terminals.registry import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.helpers import NullServerClient

pytestmark = pytest.mark.asyncio

_WINDOW_S = 0.1
_STAYS_S = 0.5


class _Workers(HarnessProcessManager):
    """The real release check over entries with no real process behind them."""

    def __init__(self, tmp_path: Path) -> None:
        super().__init__(tmp_parent=tmp_path)
        self.markers = tmp_path

    def worker(self, session_id: str, *, left: bool, exited: bool | None = None) -> None:
        marker = self.markers / f"{session_id}.ending"
        if left:
            marker.touch()
        else:
            marker.unlink(missing_ok=True)
        process = SimpleNamespace(returncode=0 if (left if exited is None else exited) else None)
        entry = _SubprocessEntry(process, None, None, "acp")  # type: ignore[arg-type]
        entry.ending_file = marker
        self._entries[session_id] = entry

    async def get_client(self, *_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        """Session initialization warms a worker; give it one that answers nothing."""
        return httpx.AsyncClient(base_url="http://harness")


class _Runner:
    """A runner app serving one session, with the real idle monitor on it."""

    def __init__(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        server_client: NullServerClient | None = None,
    ) -> None:
        self.session_id = uuid.uuid4().hex
        monkeypatch.setenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", self.session_id)
        self.workers = _Workers(tmp_path)
        self.app: FastAPI = create_runner_app(
            process_manager=self.workers,
            server_client=server_client or NullServerClient(),  # type: ignore[arg-type]
        )
        self.shutdowns: list[float] = []
        self.last_activity = asyncio.get_running_loop().time()
        self.monitor: asyncio.Task[None] | None = None

    def start(self, window_s: float = _WINDOW_S) -> None:
        self.monitor = _entry._start_idle_monitor(
            app=self.app,
            event_dispatcher=SimpleNamespace(has_pending=False),
            idle_timeout_s=3600,
            idle_hold_max_s=0,
            released_idle_timeout_s=window_s,
            get_last_activity=lambda: self.last_activity,
            get_work_progress=lambda: None,
            request_shutdown=lambda: self.shutdowns.append(asyncio.get_running_loop().time()),
            name="test-idle-monitor",
            poll_interval_s=0.02,
        )

    async def stays(self) -> None:
        await asyncio.sleep(_STAYS_S)
        assert self.shutdowns == []

    async def exits(self) -> None:
        await poll_until_async(lambda: bool(self.shutdowns), timeout_s=5, interval_s=0.01)


@pytest.fixture
async def runner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runner]:
    pending_approvals.reset_for_tests()
    # Shared by every app in this process; a real runner has one app.
    _session_agent_ids_ref.clear()
    monkeypatch.setattr(_entry, "_runner_keeps_idle_session", lambda _ids: False)
    built = _Runner(tmp_path, monkeypatch)
    yield built
    pending_approvals.reset_for_tests()
    if built.monitor is not None:
        built.monitor.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await built.monitor


async def test_exits_after_the_window_once_the_only_agent_left(runner: _Runner) -> None:
    runner.workers.worker(runner.session_id, left=True)
    started = asyncio.get_running_loop().time()
    runner.start()
    await runner.exits()
    assert runner.shutdowns[0] - started >= _WINDOW_S


@pytest.mark.parametrize(
    ("left", "exited"),
    [(False, False), (True, False), (False, True)],
    ids=["working-worker", "still-ending", "died-without-leaving"],
)
async def test_an_unreleased_session_keeps_the_runner(
    runner: _Runner, left: bool, exited: bool
) -> None:
    runner.workers.worker(runner.session_id, left=left, exited=exited)
    runner.start()
    await runner.stays()


async def test_a_session_that_never_had_a_worker_keeps_the_runner(runner: _Runner) -> None:
    runner.start()
    await runner.stays()


async def _serve_another(runner: _Runner) -> str:
    other = uuid.uuid4().hex
    transport = httpx.ASGITransport(app=runner.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        response = await client.post(
            "/v1/sessions", json={"session_id": other, "agent_id": "agent_test"}
        )
        response.raise_for_status()
    assert other in runner.app.state.served_session_ids()
    return other


async def test_a_second_unreleased_session_keeps_the_runner(runner: _Runner) -> None:
    other = await _serve_another(runner)
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.stays()

    runner.workers.worker(other, left=True)
    await runner.exits()


async def test_a_sub_agent_riding_this_runner_keeps_it(runner: _Runner) -> None:
    other = await _serve_another(runner)
    register_child_session(
        other,
        parent_session_id=runner.session_id,
        title="researcher:auth",
        tool="researcher",
        session_name="auth",
    )
    try:
        runner.workers.worker(runner.session_id, left=True)
        runner.workers.worker(other, left=True)
        runner.start()
        await runner.stays()
    finally:
        unregister_child_session(other)


async def test_an_unread_inbox_item_keeps_the_runner(runner: _Runner) -> None:
    inbox: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
    inbox.put_nowait({"type": "result"})
    _session_inboxes_ref[runner.session_id] = inbox
    try:
        runner.workers.worker(runner.session_id, left=True)
        runner.start()
        await runner.stays()

        inbox.get_nowait()
        await runner.exits()
    finally:
        _session_inboxes_ref.pop(runner.session_id, None)


@pytest.mark.parametrize("hold", ["turn", "timer", "approval"])
async def test_work_keeps_a_released_runner(runner: _Runner, hold: str) -> None:
    runner.workers.worker(runner.session_id, left=True)
    real_hold = runner.app.state.active_work_hold
    timer = asyncio.create_task(asyncio.sleep(60))
    if hold == "turn":
        runner.app.state.active_work_hold = lambda: "turn"
    elif hold == "timer":
        register_timer(runner.session_id, "t", timer)
    else:
        pending_approvals.register("elicit_released")
    try:
        runner.start()
        await runner.stays()
        if hold == "turn":
            runner.app.state.active_work_hold = real_hold
        elif hold == "timer":
            unregister_timer(runner.session_id, "t")
        else:
            pending_approvals.reset_for_tests()
        await runner.exits()
    finally:
        timer.cancel()
        _session_timers.pop(runner.session_id, None)


async def test_an_attached_terminal_client_keeps_the_runner(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    attached = [True]
    registry = TerminalRegistry()
    repl = SimpleNamespace(socket_path=Path("/repl.sock"))
    registry._by_conversation[runner.session_id] = {("tui", "main"): repl}  # type: ignore[dict-item]
    real = runner.app.state.terminal_has_attached_client
    cell = dict(zip(real.__code__.co_freevars, real.__closure__, strict=True))
    resource_registry = cell["resource_registry"].cell_contents
    monkeypatch.setattr(resource_registry, "_terminal_registry", registry)
    monkeypatch.setitem(
        resource_registry._terminal_roles,
        (runner.session_id, terminal_resource_id("tui", "main")),
        OMNIGENT_REPL_TERMINAL_ROLE,
    )
    monkeypatch.setattr(native_cost_popup, "tmux_client_attached", lambda *_: attached[0])
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.stays()

    attached[0] = False
    await runner.exits()


async def test_a_second_terminal_keeps_the_runner_without_a_client(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry = TerminalRegistry()
    repl = SimpleNamespace(socket_path=Path("/repl.sock"))
    shell = SimpleNamespace(socket_path=Path("/shell.sock"))
    registry._by_conversation[runner.session_id] = {  # type: ignore[assignment]
        ("tui", "main"): repl,
        ("shell", "main"): shell,
    }
    real = runner.app.state.terminal_has_attached_client
    cell = dict(zip(real.__code__.co_freevars, real.__closure__, strict=True))
    resource_registry = cell["resource_registry"].cell_contents
    monkeypatch.setattr(resource_registry, "_terminal_registry", registry)
    monkeypatch.setitem(
        resource_registry._terminal_roles,
        (runner.session_id, terminal_resource_id("tui", "main")),
        OMNIGENT_REPL_TERMINAL_ROLE,
    )
    monkeypatch.setattr(native_cost_popup, "tmux_client_attached", lambda *_: False)
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.stays()


async def test_the_host_exclude_list_keeps_the_runner(
    runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_entry, "_runner_keeps_idle_session", lambda ids: bool(ids))
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.stays()


async def test_a_request_or_a_new_worker_restarts_the_window(runner: _Runner) -> None:
    loop = asyncio.get_running_loop()
    runner.workers.worker(runner.session_id, left=True)
    runner.start(window_s=0.3)
    for _ in range(5):
        runner.last_activity = loop.time()
        await asyncio.sleep(0.1)
    runner.workers.worker(runner.session_id, left=False)
    await asyncio.sleep(0.5)
    assert runner.shutdowns == []

    runner.workers.worker(runner.session_id, left=True)
    left_at = loop.time()
    await runner.exits()
    assert runner.shutdowns[0] - left_at >= 0.3


async def test_a_zero_window_turns_the_short_exit_off(runner: _Runner) -> None:
    runner.workers.worker(runner.session_id, left=True)
    runner.start(window_s=0)
    await runner.stays()


@pytest.mark.parametrize(
    ("config", "host_launched", "window_s"),
    [("", True, 60), ("runner:\n  released_idle_timeout_s: 0\n", True, 0), ("", False, 0)],
    ids=["default", "off", "not-host-launched"],
)
async def test_the_window_is_60s_for_host_launched_runners_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config: str,
    host_launched: bool,
    window_s: int,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text(config)
    monkeypatch.setattr(_entry, "_runner_config_path", lambda: path)
    if host_launched:
        monkeypatch.setenv("OMNIGENT_RUNNER_DELEGATED_AUTH", "1")
    else:
        monkeypatch.delenv("OMNIGENT_RUNNER_DELEGATED_AUTH", raising=False)
    assert _entry._released_idle_timeout_s() == window_s


async def test_a_buffered_message_keeps_the_runner(runner: _Runner) -> None:
    buffers = runner.app.state.session_message_buffers
    buffers[runner.session_id] = [{"type": "message", "role": "user", "content": []}]
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.stays()

    buffers.clear()
    await runner.exits()


class _SlowHistory(NullServerClient):
    """Holds the history read a message needs before its turn can start."""

    def __init__(self) -> None:
        super().__init__()
        self.reading = asyncio.Event()
        self.answer = asyncio.Event()

    async def get(self, *args: Any, **kwargs: Any) -> Any:
        self.reading.set()
        await self.answer.wait()
        return await super().get(*args, **kwargs)


async def test_a_message_still_being_ingested_keeps_the_runner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = _SlowHistory()
    runner = _Runner(tmp_path, monkeypatch, server_client=server)
    runner.workers.worker(runner.session_id, left=True)
    transport = httpx.ASGITransport(app=runner.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://runner") as client:
        post = asyncio.create_task(
            client.post(
                f"/v1/sessions/{runner.session_id}/events",
                json={"type": "message", "role": "user", "content": [], "agent_id": "a"},
            )
        )
        await asyncio.wait_for(server.reading.wait(), timeout=5)
        assert runner.app.state.active_turns == {}
        monkeypatch.setattr(_entry, "_runner_keeps_idle_session", lambda _ids: False)
        runner.start()
        try:
            await runner.stays()
        finally:
            post.cancel()
            runner.monitor.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await post


async def test_activity_during_the_client_probe_restarts_the_window(runner: _Runner) -> None:
    loop = asyncio.get_running_loop()
    probed: list[float] = []

    def probe() -> bool:
        if not probed:
            runner.last_activity = loop.time()  # a request arrives while the probe runs
        probed.append(loop.time())
        return False

    runner.app.state.terminal_has_attached_client = probe
    runner.workers.worker(runner.session_id, left=True)
    runner.start()
    await runner.exits()

    assert runner.shutdowns[0] - probed[0] >= _WINDOW_S
