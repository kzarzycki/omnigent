"""A runner whose every session was left by an agent that declared an idle exit leaves soon after.

Anything a session still has on the host keeps the runner: work, a worker that did not
leave idle, a terminal client, a shell, an undelivered result.
"""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runner import _entry, create_runner_app, subagent_work
from omnigent.runner.resource_registry import OMNIGENT_REPL_TERMINAL_ROLE
from omnigent.runtime.harnesses.process_manager import HarnessProcessManager, _SubprocessEntry
from omnigent.spec.types import AgentSpec, ExecutorSpec
from omnigent.terminals import TerminalRegistry
from tests._helpers.polling import poll_until_async
from tests.runner.conftest import _runner_client
from tests.runner.helpers import NullServerClient, make_test_terminal_instance

pytestmark = pytest.mark.asyncio

SESSION = uuid.uuid4().hex
OTHER = uuid.uuid4().hex
WINDOW_S = 0.04


class _Server(NullServerClient):
    """Answers like the null client; a history read can be held open."""

    def __init__(self) -> None:
        self.history = asyncio.Event()
        self.history.set()
        self.reading = asyncio.Event()

    async def get(self, url: str, **kwargs: Any) -> Any:
        if url.endswith("/items"):
            self.reading.set()
            await self.history.wait()
        return await super().get(url, **kwargs)


@dataclass
class _Runner:
    app: FastAPI
    manager: HarnessProcessManager
    terminals: TerminalRegistry
    server: _Server
    client: httpx.AsyncClient
    tmp_path: Path

    def worker(self, session_id: str = SESSION, *, left_idle: bool, exited: bool = True) -> None:
        """Register the session's worker as gone, by an idle exit or otherwise."""
        entry = _SubprocessEntry(
            process=SimpleNamespace(returncode=-15 if exited else None, pid=0),
            client=SimpleNamespace(),  # type: ignore[arg-type]
            endpoint=SimpleNamespace(),  # type: ignore[arg-type]
            harness="acp",
        )
        entry.ending_file = self.tmp_path / f"{session_id}.ending"
        entry.ending_file.unlink(missing_ok=True)
        if left_idle:
            entry.ending_file.touch()
        self.manager._entries[session_id] = entry

    def terminal(self, name: str, role: str, *, running: bool = True) -> None:
        instance = make_test_terminal_instance(name, "main", self.tmp_path, running=running)
        self.terminals._by_conversation.setdefault(SESSION, {})[(name, "main")] = instance
        self.app.state.session_resource_registry._terminal_roles[
            (SESSION, f"terminal_{name}_main")
        ] = role

    async def leaves(
        self,
        *,
        released_s: float = WINDOW_S,
        idle_timeout_s: float = 3600.0,
        last_activity: Callable[[], float] | None = None,
        pending_events: bool = False,
        within_s: float = 10.0,
    ) -> bool:
        """Whether the monitors ask for a shutdown in time."""
        loop = asyncio.get_running_loop()
        started = loop.time() - 10
        asked = asyncio.Event()
        monitors = _entry._start_idle_monitors(
            app=self.app,
            event_dispatcher=SimpleNamespace(has_pending=pending_events),
            idle_timeout_s=idle_timeout_s,
            idle_hold_max_s=0.0,
            released_idle_timeout_s=released_s,
            get_last_activity=last_activity or (lambda: started),
            get_work_progress=lambda: None,
            request_shutdown=asked.set,
            runner_id="runner_test",
        )
        try:
            await asyncio.wait_for(asked.wait(), timeout=within_s)
            return True
        except TimeoutError:
            return False
        finally:
            for monitor in monitors:
                monitor.cancel()
            await asyncio.gather(*monitors, return_exceptions=True)

    async def stays(self, **settings: Any) -> bool:
        """Whether no shutdown is asked for in several windows."""
        return not await self.leaves(within_s=WINDOW_S * 8, **settings)


@asynccontextmanager
async def _serving(tmp_path: Path, *session_ids: str) -> AsyncIterator[_Runner]:
    """A runner app that initialized *session_ids*, with no worker registered yet."""

    async def resolver(agent_id: str, session_id: str | None = None) -> AgentSpec:
        return AgentSpec(
            spec_version=1,
            name="cloud",
            executor=ExecutorSpec(type="omnigent", config={"harness": "acp", "command": "x"}),
        )

    manager = HarnessProcessManager(tmp_parent=tmp_path / "harnesses")
    # Session init warms a worker up; the test registers the workers it is about.
    manager.get_client = AsyncMock(return_value=SimpleNamespace())  # type: ignore[method-assign]
    terminals = TerminalRegistry()
    server = _Server()
    app = create_runner_app(
        process_manager=manager,
        spec_resolver=resolver,
        server_client=server,  # type: ignore[arg-type]
        terminal_registry=terminals,
    )
    async with _runner_client(app) as client:
        for session_id in session_ids:
            created = await client.post(
                "/v1/sessions", json={"session_id": session_id, "agent_id": "agent"}
            )
            assert created.status_code == 201, created.text
        terminals._by_conversation.clear()
        yield _Runner(app, manager, terminals, server, client, tmp_path)


@pytest.fixture(autouse=True)
def _isolated(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> AsyncIterator[None]:
    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path))
    monkeypatch.delenv("OMNIGENT_RUNNER_PRIMARY_SESSION_ID", raising=False)
    subagent_work._session_inboxes_ref.clear()
    subagent_work._subagent_work_by_child.clear()
    subagent_work._subagent_work_by_parent.clear()
    yield
    subagent_work._session_inboxes_ref.clear()
    subagent_work._subagent_work_by_child.clear()
    subagent_work._subagent_work_by_parent.clear()


async def test_a_runner_leaves_after_the_window_once_its_only_agent_left_idle(
    tmp_path: Path,
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        assert await runner.leaves()


async def test_zero_turns_the_window_off_and_so_does_keeping_the_runner_for_good(
    tmp_path: Path,
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        assert await runner.stays(released_s=0.0)
        assert await runner.stays(idle_timeout_s=0.0)


async def test_the_window_counts_from_when_the_worker_left_and_from_the_last_activity(
    tmp_path: Path,
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        assert await runner.stays(last_activity=asyncio.get_running_loop().time)
        # Long idle already, but the worker has only just left.
        runner.worker(left_idle=True)
        started = time.monotonic()
        assert await runner.leaves(released_s=WINDOW_S * 3)
        assert time.monotonic() - started >= WINDOW_S * 3


@pytest.mark.parametrize("exited", [True, False], ids=["crashed-or-killed", "still-running"])
async def test_a_worker_that_did_not_leave_idle_releases_nothing(
    tmp_path: Path, exited: bool
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=False, exited=exited)
        assert await runner.stays()


async def test_a_worker_still_ending_has_not_left(tmp_path: Path) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True, exited=False)
        assert await runner.stays()


async def test_a_session_with_no_worker_yet_is_not_released(tmp_path: Path) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        assert await runner.stays()
    async with _serving(tmp_path) as empty:
        assert await empty.stays(), "a runner that serves nothing yet stays"


@pytest.mark.parametrize("served", [True, False], ids=["served", "worker-only"])
async def test_a_second_session_that_was_not_released_keeps_the_runner(
    tmp_path: Path, served: bool
) -> None:
    async with _serving(tmp_path, SESSION, *([OTHER] if served else [])) as runner:
        runner.worker(left_idle=True)
        if not served:
            runner.worker(OTHER, left_idle=False, exited=False)
        assert await runner.stays()
        runner.worker(OTHER, left_idle=True)
        assert await runner.leaves()


async def test_work_undoes_a_release_from_the_moment_its_worker_is_being_started(
    tmp_path: Path,
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        lock = await runner.manager._get_spawn_lock(SESSION)
        async with lock:
            assert await runner.stays()
        runner.manager.mark_in_flight(SESSION, "resp_1")
        assert runner.manager.left_idle_for_s([SESSION]) is None
        runner.manager.clear_in_flight(SESSION)
        assert await runner.leaves()


async def _hold(runner: _Runner, hold: str) -> None:
    if hold == "turn":
        runner.app.state.active_turns[SESSION] = None
    elif hold == "timer":
        from omnigent.runner.app import register_timer

        register_timer(SESSION, "timer_1", asyncio.create_task(asyncio.sleep(30)))
    elif hold == "unread result":
        subagent_work._session_inboxes_ref[SESSION].put_nowait({"handle_id": "h"})
    elif hold == "dispatch without a result":
        subagent_work.register_subagent_work(
            parent_session_id=SESSION, child_session_id=OTHER, agent="worker", title="t"
        )
    elif hold == "shell":
        runner.terminal("bash", "user-shell")
    elif hold == "excluded":
        (runner.tmp_path / "config.yaml").write_text(
            f"host:\n  replace_stale_runners_exclude: [{SESSION}]\n", encoding="utf-8"
        )


@pytest.mark.parametrize(
    "hold",
    ["turn", "timer", "unread result", "dispatch without a result", "shell", "excluded"],
)
async def test_work_a_shell_or_the_exclude_list_keeps_a_released_runner(
    tmp_path: Path, hold: str
) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        await _hold(runner, hold)
        assert await runner.stays()


async def test_undelivered_events_keep_a_released_runner(tmp_path: Path) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        assert await runner.stays(pending_events=True)


async def test_a_finished_dispatch_and_a_closed_shell_do_not_keep_it(tmp_path: Path) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        entry = subagent_work.register_subagent_work(
            parent_session_id=SESSION, child_session_id=OTHER, agent="worker", title="t"
        )
        entry.status = "completed"
        runner.terminal("bash", "user-shell", running=False)
        assert await runner.leaves()


async def test_the_embedded_repl_keeps_it_only_while_a_client_is_attached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.native import native_cost_popup

    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        runner.terminal("tui", OMNIGENT_REPL_TERMINAL_ROLE)
        monkeypatch.setattr(native_cost_popup, "tmux_client_attached", lambda *_: True)
        assert await runner.stays()
        monkeypatch.setattr(native_cost_popup, "tmux_client_attached", lambda *_: False)
        assert await runner.leaves()


async def test_a_message_being_taken_in_keeps_it_until_its_turn_does(tmp_path: Path) -> None:
    async with _serving(tmp_path, SESSION) as runner:
        runner.worker(left_idle=True)
        runner.server.reading.clear()
        runner.server.history.clear()
        message = {
            "type": "message",
            "role": "user",
            "content": [{"type": "input_text", "text": "hi"}],
        }
        sending = asyncio.create_task(
            runner.client.post(f"/v1/sessions/{SESSION}/events", json=message)
        )
        await asyncio.wait_for(runner.server.reading.wait(), timeout=5)
        assert runner.app.state.active_work_hold() is None, "no turn yet"
        assert await runner.stays()
        sending.cancel()
        await asyncio.gather(sending, return_exceptions=True)


@pytest.mark.parametrize("started", ["hold", "activity", "worker"])
async def test_work_that_starts_during_the_off_loop_probe_keeps_the_runner(started: str) -> None:
    """Between the check and the shutdown request nothing can start unseen."""
    loop = asyncio.get_running_loop()
    state: dict[str, Any] = {"hold": None, "activity": loop.time() - 10, "worker": 10.0}
    probes = 0
    asked: list[str] = []

    def probe() -> bool:
        nonlocal probes
        probes += 1
        if probes > 1:
            return True
        state[started] = {"hold": "turn", "activity": loop.time() + 60, "worker": None}[started]
        return False

    monitor = asyncio.create_task(
        _entry._run_released_monitor(
            timeout_s=0.01,
            get_released_s=lambda: state["worker"],
            get_last_activity=lambda: state["activity"],
            get_hold=lambda: state["hold"],
            keeps_runner=probe,
            request_shutdown=lambda: asked.append("shutdown"),
        )
    )
    await poll_until_async(lambda: probes >= 1, timeout_s=5, interval_s=0.005)
    await asyncio.sleep(0.05)
    monitor.cancel()
    assert asked == []


async def test_the_window_is_read_from_the_config_and_defaults_to_a_minute(
    tmp_path: Path,
) -> None:
    load = _entry._load_runner_released_idle_timeout_s_from_config
    assert load() == 60.0
    config = tmp_path / "config.yaml"
    config.write_text("runner:\n  released_idle_timeout_s: 0\n", encoding="utf-8")
    assert load() == 0.0
    config.write_text("runner:\n  released_idle_timeout_s: -1\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match=r"runner\.released_idle_timeout_s"):
        load()
