"""Both ends of a shared worker: the runner's pool, and the app that holds the conversations."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import httpx
import pytest
from fastapi import FastAPI, Request

from omnigent.runtime.harnesses import _shared_worker_app as worker_app
from omnigent.runtime.harnesses import _shared_worker_pool as worker_pool
from omnigent.runtime.harnesses._shared_worker_app import SharedWorkerApp
from omnigent.runtime.harnesses._shared_worker_pool import SharedWorkerHandle, SharedWorkerPool

pytestmark = pytest.mark.asyncio


# ---- the pool ----


class FakeProcess:
    def __init__(self) -> None:
        self.returncode: int | None = None
        self.stopped: list[str] = []
        self._exited = asyncio.Event()

    def exits(self, status: int) -> None:
        self.returncode = status
        self._exited.set()

    async def wait(self) -> int:
        await self._exited.wait()
        assert self.returncode is not None
        return self.returncode


class FakeWorker:
    """A worker entry whose answers to attach and detach the test sets."""

    def __init__(self, name: str, env: dict[str, str], root: Path) -> None:
        self.name, self.env = name, env
        self.process = FakeProcess()
        self.ending_file = root / f"{name}.ending"
        socket = root / f"{name}.sock"
        socket.touch()
        self.endpoint = SimpleNamespace(
            socket_path=socket,
            base_url="http://worker",
            make_transport=lambda: httpx.MockTransport(self._answer),
            cleanup=socket.unlink,
        )
        self.calls: list[tuple[str, str]] = []
        self.settings: dict[str, dict[str, str]] = {}
        self.status = {"PUT": 204, "DELETE": 204}
        self.unreachable: set[str] = set()
        self.unanswered: set[str] = set()
        self.hold_delete = asyncio.Event()
        self.hold_delete.set()

    def ending_file_exists(self) -> bool:
        return self.ending_file.exists()

    async def _answer(self, request: httpx.Request) -> httpx.Response:
        conversation = request.url.path.split("/")[-2]
        self.calls.append((request.method, conversation))
        if request.method in self.unreachable:
            raise httpx.ConnectError("gone")
        if request.method in self.unanswered:
            raise httpx.ReadTimeout("busy")
        if request.method == "PUT":
            self.settings[conversation] = json.loads(request.content)["settings"]
        else:
            await self.hold_delete.wait()
        return httpx.Response(self.status[request.method], text="because")


@pytest.fixture
def workers() -> list[FakeWorker]:
    return []


@pytest.fixture
def pool(
    workers: list[FakeWorker], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> SharedWorkerPool:
    async def launch(name: str, harness: str, env: dict[str, str]) -> FakeWorker:
        await asyncio.sleep(0)
        workers.append(FakeWorker(name, env, tmp_path))
        return workers[-1]

    for name in ("terminate_tree", "kill_tree"):
        monkeypatch.setattr(
            worker_pool._proc, name, lambda process, name=name: process.stopped.append(name)
        )
    return SharedWorkerPool(launch)


async def _attach(pool: SharedWorkerPool, conversation: str, **env: str) -> SharedWorkerHandle:
    return await pool.attach(conversation, "acp", {"HARNESS_ACP_COMMAND": "agent", **env})


# What two sessions of one agent may differ in and still share, by the names they travel under.
_PER_SESSION = (
    "HARNESS_ACP_CWD",
    "HARNESS_ACP_MODEL",
    "HARNESS_ACP_DEFAULT_MODEL",
    "HARNESS_ACP_PERMISSION_MODE",
    "HARNESS_ACP_OS_ENV",
    "HARNESS_ACP_SESSION_NEW_META",
    "CLAUDE_CLOUD_ENVIRONMENT_ID",
    "CLAUDE_CLOUD_REMOTE_URL",
    "CLAUDE_CLOUD_REF",
    "OMNIGENT_SESSION_ID",
    "OMNIGENT_SESSION_URL",
)


async def test_conversations_starting_together_start_one_worker(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    own = {name: f"{name} of a" for name in _PER_SESSION}
    own["HARNESS_ACP_OS_ENV"] = json.dumps({"cwd": "/a", "fork": False})
    b_env = {"HARNESS_ACP_OS_ENV": json.dumps({"cwd": "/b", "fork": False})}

    await asyncio.gather(_attach(pool, "a", **own), _attach(pool, "b", **b_env))

    (worker,) = workers
    assert worker.env == {"HARNESS_ACP_COMMAND": "agent"}
    assert worker.settings == {"a": own, "b": b_env}


async def test_any_other_difference_gives_another_worker(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    await _attach(pool, "a")
    await _attach(pool, "b", HARNESS_ACP_NAME="other")
    await _attach(pool, "c", UNKNOWN="value")
    await _attach(pool, "d", HARNESS_ACP_OS_ENV=json.dumps({"cwd": None, "fork": True}))

    assert len(workers) == 4


@pytest.mark.parametrize("sign", ["exited", "marked", "socket lost", "refuses", "unreachable"])
async def test_a_conversation_never_ends_up_on_a_worker_that_is_leaving(
    pool: SharedWorkerPool, workers: list[FakeWorker], sign: str
) -> None:
    await _attach(pool, "a")
    first = workers[0]
    if sign == "exited":
        first.process.exits(0)
    elif sign == "marked":
        first.ending_file.touch()
    elif sign == "socket lost":
        first.endpoint.socket_path.unlink()
    elif sign == "refuses":
        first.status["PUT"] = 503
    else:
        first.unreachable.add("PUT")

    handle = await _attach(pool, "b")

    assert handle.worker.entry is workers[1] and "b" in workers[1].settings
    assert first.process.stopped == []  # a is still on it


async def test_a_refused_attach_is_an_error_and_leaves_no_worker_behind(
    pool: SharedWorkerPool, workers: list[FakeWorker], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(FakeWorker, "_answer", _refuse)
    with pytest.raises(RuntimeError, match="because"):
        await _attach(pool, "a")

    assert workers[0].process.stopped == ["terminate_tree"]


async def _refuse(self: FakeWorker, request: httpx.Request) -> httpx.Response:
    return httpx.Response(500, text="because")


async def test_only_the_last_conversation_out_ends_the_worker(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    a, b = await _attach(pool, "a"), await _attach(pool, "b")
    (worker,) = workers

    a.terminate()
    a.terminate()
    await a.wait()
    a.endpoint.cleanup()
    assert worker.calls.count(("DELETE", "a")) == 1
    assert worker.process.stopped == [] and worker.endpoint.socket_path.exists()

    b.terminate()
    assert worker.process.stopped == ["terminate_tree"] and b.returncode is None
    c = await _attach(pool, "c")
    assert c.worker.entry is workers[1]  # nobody joins one that was told to stop

    worker.ending_file.touch()
    worker.process.exits(-15)
    assert await b.wait() == -15
    b.endpoint.cleanup()
    assert not worker.endpoint.socket_path.exists() and not worker.ending_file.exists()


async def test_an_idle_exit_stays_visible_until_every_conversation_has_seen_it(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    a, b = await _attach(pool, "a"), await _attach(pool, "b")
    (worker,) = workers
    worker.ending_file.touch()
    worker.process.exits(-15)

    a.endpoint.cleanup()
    assert worker.ending_file.exists()  # what says b's worker left by itself
    b.endpoint.cleanup()
    assert not worker.ending_file.exists()


async def test_a_slow_detach_is_let_go_without_ending_the_worker(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    a, _b = await _attach(pool, "a"), await _attach(pool, "b")
    workers[0].hold_delete.clear()
    a.terminate()
    await asyncio.sleep(0)
    assert a.returncode is None

    a.kill()

    assert await a.wait() == -9
    assert workers[0].process.stopped == []


async def test_a_worker_that_cannot_release_a_conversation_is_ended(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    a, _b = await _attach(pool, "a"), await _attach(pool, "b")
    workers[0].unreachable.add("DELETE")

    a.terminate()
    await a.wait()

    assert workers[0].process.stopped == ["terminate_tree"]


async def test_a_detach_that_outlasts_its_deadline_leaves_the_others_running(
    pool: SharedWorkerPool, workers: list[FakeWorker]
) -> None:
    a, _b = await _attach(pool, "a"), await _attach(pool, "b")
    workers[0].unanswered.add("DELETE")

    a.terminate()
    await a.wait()

    assert workers[0].process.stopped == []


# ---- the app ----


class FakeHarness:
    """Stands in for ``acp_harness``: one small app per conversation, driven by the test."""

    def __init__(self) -> None:
        self.apps: dict[str, SimpleNamespace] = {}
        self.stopped: list[str] = []
        self.release_turn = asyncio.Event()

    def create_app(self, *, settings: Any, open_shared_process: Any, on_idle_exit: Any) -> FastAPI:
        name = settings["NAME"]

        @asynccontextmanager
        async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
            yield
            self.stopped.append(name)

        app = FastAPI(lifespan=lifespan)

        @app.post("/v1/sessions/{conversation_id}/events")
        async def event(conversation_id: str, request: Request) -> dict[str, str]:
            if (await request.json())["type"] == "turn":
                await self.release_turn.wait()
            return {"served": conversation_id, "by": name}

        self.apps[name] = SimpleNamespace(
            app=app, left_idle=on_idle_exit, open=open_shared_process
        )
        return app


class FakeHandle:
    closed = False
    returncode: int | None = None


@pytest.fixture
def harness(monkeypatch: pytest.MonkeyPatch) -> FakeHarness:
    fake = FakeHarness()
    module = ModuleType("fake_shared_harness")
    module.create_app = fake.create_app  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fake_shared_harness", module)
    return fake


@pytest.fixture
def ended(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    calls: list[bool] = []
    monkeypatch.setattr(worker_app, "_end_this_worker", lambda: calls.append(True))
    return calls


def _client(app: SharedWorkerApp) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://worker")


async def _put(client: httpx.AsyncClient, name: str, attachment: str = "1") -> int:
    path = f"{worker_pool.CONVERSATIONS_PATH}/{name}/{attachment}"
    return (await client.put(path, json={"settings": {"NAME": name}})).status_code


async def _post(client: httpx.AsyncClient, name: str, kind: str = "ping") -> httpx.Response:
    return await client.post(f"/v1/sessions/{name}/events", json={"type": kind})


async def _agents(app: SharedWorkerApp, harness: FakeHarness, *names: str) -> list[FakeHandle]:
    """Give each named conversation a handle on one running agent."""
    handles = [FakeHandle() for _ in names]
    given = iter(handles)

    async def opened(*_: Any, **__: Any) -> FakeHandle:
        return next(given)

    app._agents.open = opened  # type: ignore[method-assign,assignment]
    for name in names:
        await harness.apps[name].open((), {}, cancel_on_close=True)
    return handles


async def test_requests_reach_their_own_conversations_app(harness: FakeHarness) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await _post(client, "a")).status_code == 404
        assert await _put(client, "a") == await _put(client, "b") == 204

        assert (await _post(client, "b")).json() == {"served": "b", "by": "b"}
        assert harness.apps["a"].app.state.conversation_id == "a"

        await client.delete(f"{worker_pool.CONVERSATIONS_PATH}/a/1")
        assert harness.stopped == ["a"]
        assert (await _post(client, "a")).status_code == 404
        assert (await _post(client, "b")).status_code == 200


async def test_a_late_detach_does_not_end_the_conversations_next_stay(
    harness: FakeHarness,
) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        await _put(client, "a", "first")
        await _put(client, "a", "second")
        assert harness.stopped == ["a"]

        await client.delete(f"{worker_pool.CONVERSATIONS_PATH}/a/first")

        assert harness.stopped == ["a"]
        assert (await _post(client, "a")).status_code == 200


async def test_the_worker_ends_once_when_the_last_executor_reports_the_idle_exit(
    harness: FakeHarness, ended: list[bool]
) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        for name in ("a", "b", "unused"):
            await _put(client, name)
        handles = await _agents(app, harness, "a", "b")
        for handle in handles:
            handle.returncode = 75

        harness.apps["a"].left_idle()
        assert ended == []  # b has yet to note what its next worker needs
        harness.apps["b"].left_idle()
        assert ended == [True]
        harness.apps["b"].left_idle()
        assert ended == [True]

        # From here on it takes nothing, so nothing sent to it is lost.
        assert (await _post(client, "a")).status_code == 503
        assert await _put(client, "late") == 503


async def test_a_running_turn_or_a_newer_agent_keeps_the_worker(
    harness: FakeHarness, ended: list[bool]
) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        for name in ("a", "b", "c"):
            await _put(client, name)
        (old, newer, crashed) = await _agents(app, harness, "a", "b", "c")
        turn = asyncio.create_task(_post(client, "b", "turn"))
        await asyncio.sleep(0.05)
        crashed.returncode = 1  # its executor reports nothing: it is not an idle exit
        old.returncode = 75
        harness.apps["a"].left_idle()
        harness.release_turn.set()
        await turn
        assert ended == []  # b's own agent still runs

        newer.returncode = 75
        harness.apps["b"].left_idle()
        assert ended == [True]


async def test_a_turn_that_has_no_agent_yet_keeps_the_worker(
    harness: FakeHarness, ended: list[bool]
) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        await _put(client, "a")
        await _put(client, "starting")
        (handle,) = await _agents(app, harness, "a")
        turn = asyncio.create_task(_post(client, "starting", "turn"))
        await asyncio.sleep(0.05)
        handle.returncode = 75

        harness.apps["a"].left_idle()
        assert ended == []

        harness.release_turn.set()
        await turn
        assert ended == [True]


async def test_letting_the_last_busy_conversation_go_ends_an_idle_worker(
    harness: FakeHarness, ended: list[bool]
) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        await _put(client, "a")
        await _put(client, "b")
        (old, _running) = await _agents(app, harness, "a", "b")
        old.returncode = 75
        harness.apps["a"].left_idle()
        assert ended == []

        await client.delete(f"{worker_pool.CONVERSATIONS_PATH}/b/1")

        assert ended == [True]


async def test_the_workers_shutdown_stops_every_conversation(harness: FakeHarness) -> None:
    app = SharedWorkerApp("acp", "fake_shared_harness")
    async with _client(app) as client:
        await _put(client, "a")
        await _put(client, "b")
    inbox = iter([{"type": "lifespan.startup"}, {"type": "lifespan.shutdown"}])
    sent: list[str] = []

    async def receive() -> Any:
        return next(inbox)

    async def send(message: Any) -> None:
        sent.append(message["type"])

    await app({"type": "lifespan"}, receive, send)

    assert sorted(harness.stopped) == ["a", "b"]
    assert sent == ["lifespan.startup.complete", "lifespan.shutdown.complete"]
