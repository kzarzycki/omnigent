"""``delivery="queue_on_idle"``: a busy session holds a message until its turn settles."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from starlette.datastructures import Headers

from omnigent.runner.session_message import execute_message_tool
from omnigent.runtime import pending_inputs
from omnigent.server import idle_queue
from omnigent.server.routes import sessions as sessions_facade
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from tests._helpers.polling import poll_until_async
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio

_NATIVE = {"type": "omnigent", "config": {"harness": "claude-native"}}


class _Runner:
    """Stands in for every session's runner and records the messages it gets."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.split("/")[3]
        self.events.append((session_id, json.loads(request.content)))
        return httpx.Response(200, json={"queued": False})

    def texts(self, session_id: str) -> list[str]:
        return [
            body["content"][0]["text"]
            for sid, body in self.events
            if sid == session_id and body.get("type") == "message"
        ]


@pytest.fixture
async def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runner]:
    fake = _Runner()

    async def get_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return fake.client

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    async with fake.client:
        yield fake


async def _settle() -> None:
    """Wait for the background drains scheduled so far."""
    for _ in range(5):
        await asyncio.sleep(0)
        await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)


async def _status(
    client: httpx.AsyncClient,
    session_id: str,
    status: str,
    turn: str,
    *,
    confirmed: bool = True,
    settle: bool = True,
) -> None:
    data: dict[str, Any] = {"status": status, "response_id": turn}
    if status == "idle" and confirmed:
        data["turn_completed"] = True
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={"type": "external_session_status", "data": data},
    )
    assert response.status_code == 202, response.text
    if settle:
        await _settle()


async def _send(
    client: httpx.AsyncClient, session_id: str, text: str, **fields: Any
) -> httpx.Response:
    return await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "message",
            "data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
            **fields,
        },
    )


async def _echo(client: httpx.AsyncClient, session_id: str, text: str, source: str) -> None:
    """The transcript forwarder mirrors *text* back as a recorded user message."""
    response = await client.post(
        f"/v1/sessions/{session_id}/events",
        json={
            "type": "external_conversation_item",
            "data": {
                "item_type": "message",
                "item_data": {"role": "user", "content": [{"type": "input_text", "text": text}]},
                "response_id": source,
                "source_id": source,
            },
        },
    )
    assert response.status_code == 202, response.text
    await _settle()


async def _worker(client: httpx.AsyncClient) -> str:
    return (await create_test_session(client, title="worker", executor=_NATIVE))["id"]


async def test_a_busy_session_holds_a_queued_message_until_its_turn_settles(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")

    response = await _send(client, worker, "wake", delivery="queue_on_idle")
    await _settle()

    assert response.status_code == 202, response.text
    assert response.json()["held"] is True
    assert runner.texts(worker) == []  # nothing pasted into the running turn

    await _status(client, worker, "idle", "t1")

    assert runner.texts(worker) == ["wake"]


async def test_queued_messages_are_delivered_once_each_in_order_one_per_turn(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    for text in ("first", "second", "third"):
        assert (await _send(client, worker, text, delivery="queue_on_idle")).json()["held"]
    await _settle()
    assert runner.texts(worker) == []

    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["first"]
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]
    await _status(client, worker, "running", "t3")
    await _status(client, worker, "idle", "t3")
    assert runner.texts(worker) == ["first", "second", "third"]
    # A further idle edge finds nothing left to send.
    await _status(client, worker, "running", "t4")
    await _status(client, worker, "idle", "t4")
    assert runner.texts(worker) == ["first", "second", "third"]


async def test_two_drains_before_the_turn_reports_running_start_only_one_message(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _send(client, worker, "second", delivery="queue_on_idle")
    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["first"]  # no running edge for it has arrived yet

    await asyncio.gather(idle_queue.drain(worker), idle_queue.drain(worker))
    assert runner.texts(worker) == ["first"]  # the second never enters the first's turn

    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]


async def test_a_quiet_native_pane_does_not_release_a_held_message(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "wake", delivery="queue_on_idle")

    await _status(client, worker, "idle", "t1", confirmed=False)  # the pane went quiet
    assert runner.texts(worker) == []
    # A message sent now still waits: the turn may be going.
    assert (await _send(client, worker, "later", delivery="queue_on_idle")).json()["held"]
    assert runner.texts(worker) == []

    await _status(client, worker, "idle", "t1")  # the turn is confirmed over
    assert runner.texts(worker) == ["wake"]
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["wake", "later"]


def _age_quiet_pane(session_id: str) -> None:
    """Make the session's pane look quiet for longer than a silent turn is believed."""
    idle_queue._quiet[session_id] -= idle_queue._QUIET_TTL_S


async def test_a_message_to_a_long_quiet_native_session_is_delivered_at_once(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _status(client, worker, "idle", "t1", confirmed=False)  # e.g. a slash command
    _age_quiet_pane(worker)

    response = await _send(client, worker, "wake", delivery="queue_on_idle")
    await _settle()

    assert "held" not in response.json()
    assert runner.texts(worker) == ["wake"]


async def test_a_held_message_goes_out_once_a_quiet_pane_expires_without_another_edge(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(idle_queue, "_QUIET_TTL_S", 0.5)
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "wake", delivery="queue_on_idle")
    await _status(client, worker, "idle", "t1", confirmed=False)  # interrupted: no Stop hook

    await poll_until_async(lambda: runner.texts(worker) == ["wake"])


async def test_a_held_message_stays_in_the_snapshot_until_it_is_delivered(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _status(client, worker, "idle", "t1", confirmed=False)
    held = (await _send(client, worker, "wake", delivery="queue_on_idle")).json()
    await _settle()

    snapshot = (await client.get(f"/v1/sessions/{worker}")).json()

    assert held["held"] is True
    assert [item["pending_id"] for item in snapshot["pending_inputs"]] == [held["pending_id"]]
    assert snapshot["pending_inputs_count"] == 1
    assert runner.texts(worker) == []


async def test_an_adopted_idle_session_with_a_stored_quiet_pane_runs_the_turn(
    client: httpx.AsyncClient,
    runner: _Runner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(idle_queue, "_QUIET_TTL_S", 0.5)
    worker = await _worker(client)
    store = SqlAlchemyConversationStore(db_uri)
    # The labels a server without quiet expiry left behind: quiet, with no time.
    store.set_labels(
        worker,
        {
            idle_queue.QUEUE_LABEL: "1",
            idle_queue.STATE_LABEL: json.dumps({"quiet": True, "consumed": "t0"}),
        },
    )
    _restart()
    await idle_queue.resume_after_restart()

    held = await _send(client, worker, "wake", delivery="queue_on_idle")

    await poll_until_async(lambda: runner.texts(worker) == ["wake"])
    assert held.status_code == 202, held.text


async def test_the_first_completion_after_a_restart_delivers_held_messages(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "survivor", delivery="queue_on_idle")
    await _settle()
    # A restart empties every in-memory view; only the stored status and the label remain.
    sessions_facade._session_status_cache.pop(worker, None)
    idle_queue._may_hold.clear()
    idle_queue._reserved.clear()
    idle_queue._quiet.clear()

    await idle_queue.resume_after_restart()
    await _settle()
    assert runner.texts(worker) == []  # still running, as stored

    await _status(client, worker, "idle", "t1")

    assert runner.texts(worker) == ["survivor"]


async def test_a_later_message_never_overtakes_an_earlier_held_one(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _settle()

    # The turn ends and its drain is queued, but the later message gets in first.
    async with idle_queue.session_lock(worker):
        later = asyncio.ensure_future(_send(client, worker, "later", delivery="queue_on_idle"))
        await asyncio.sleep(0.2)
        await _status(client, worker, "idle", "t1", settle=False)
    response = await later
    await _settle()

    assert response.json()["held"] is True
    assert runner.texts(worker) == ["first"]
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "later"]


async def test_the_orphaned_work_notice_waits_for_a_busy_session(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    from omnigent.server import orphaned_background_work

    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    post = orphaned_background_work._post
    assert post is not None

    await post(worker, None, orphaned_background_work.NOTICE)
    await _settle()
    assert runner.texts(worker) == []

    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == [orphaned_background_work.NOTICE]


async def test_held_messages_stay_apart_from_a_startup_input_on_the_same_session(
    db_uri: str,
) -> None:
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.routes._sessions.helpers import _build_new_item
    from omnigent.server.schemas import SessionEventInput
    from omnigent.server.startup_inputs import ManagedStartupInputs, _list_startup
    from omnigent.stores.conversation_store import PENDING_INPUT_RESPONSE_ID

    store = SqlAlchemyConversationStore(db_uri)
    session_id = store.create_conversation().id
    startup = ManagedStartupInputs(store, HostRegistry())
    event = SessionEventInput(
        type="message", data={"role": "user", "content": [{"type": "input_text", "text": "boot"}]}
    )
    boot = _build_new_item(event, PENDING_INPUT_RESPONSE_ID, created_by=None).model_copy(
        update={"status": "in_progress"}
    )
    store.append(session_id, [boot])
    await idle_queue.enqueue(store, session_id, event, user_id=None, headers=Headers())

    assert [i.id for i in await _list_startup(store, session_id)] == [
        store.list_pending_inputs(session_id)[0].id
    ]
    assert len(store.list_pending_inputs(session_id)) == 2
    queued, failed = await startup.snapshot(session_id)
    assert len(queued) == 1 and failed == []
    assert await startup.has_undelivered(session_id) is True
    assert await idle_queue._held(store, session_id, status="in_progress")

    await startup.cancel(session_id)  # clears the startup input only

    remaining = store.list_pending_inputs(session_id)
    assert [idle_queue.is_idle_queued(i) for i in remaining] == [True]


async def test_an_idle_session_gets_a_queued_message_at_once(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)

    response = await _send(client, worker, "now", delivery="queue_on_idle")

    assert response.status_code == 202, response.text
    assert "held" not in response.json()
    assert runner.texts(worker) == ["now"]


_CODEX_NATIVE = {"type": "omnigent", "config": {"harness": "codex-native"}}


async def test_an_idle_native_session_whose_harness_never_confirms_turns_gets_it_at_once(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    # codex-native reports a finished turn as a bare idle: there is no confirmed edge to wait for.
    worker = (await create_test_session(client, title="worker", executor=_CODEX_NATIVE))["id"]
    await _status(client, worker, "running", "t1")
    await _status(client, worker, "idle", "t1", confirmed=False)

    response = await _send(client, worker, "now", delivery="queue_on_idle")
    await _settle()

    assert response.status_code == 202, response.text
    assert "held" not in response.json()
    assert runner.texts(worker) == ["now"]


async def test_a_held_message_drains_on_the_bare_idle_of_a_harness_that_never_confirms(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = (await create_test_session(client, title="worker", executor=_CODEX_NATIVE))["id"]
    await _status(client, worker, "running", "t1")
    assert (await _send(client, worker, "wake", delivery="queue_on_idle")).json()["held"]
    await _settle()
    assert runner.texts(worker) == []  # held while the turn runs

    await _status(client, worker, "idle", "t1", confirmed=False)

    assert runner.texts(worker) == ["wake"]


async def test_steer_is_the_default_and_goes_through_a_busy_session(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")

    default = await _send(client, worker, "default")
    explicit = await _send(client, worker, "explicit", delivery="steer")

    assert "held" not in default.json() and "held" not in explicit.json()
    assert runner.texts(worker) == ["default", "explicit"]


async def test_an_unknown_delivery_is_rejected(client: httpx.AsyncClient) -> None:
    worker = await _worker(client)

    response = await _send(client, worker, "x", delivery="whenever")

    assert response.status_code == 422


async def test_held_messages_survive_a_reload_of_the_store(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "kept", delivery="queue_on_idle")

    reloaded = SqlAlchemyConversationStore(db_uri)
    held = [
        item for item in reloaded.list_pending_inputs(worker) if idle_queue.is_idle_queued(item)
    ]
    assert [item.data.content[0]["text"] for item in held] == ["kept"]
    assert reloaded.get_conversation(worker).labels[idle_queue.QUEUE_LABEL] == "1"


async def test_a_restart_delivers_held_messages_to_an_idle_session(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "survivor", delivery="queue_on_idle")
    await _settle()
    # The idle edge arrives while the server is down, so nothing drains it.
    with monkeypatch.context() as down:
        down.setattr(idle_queue, "note_status", lambda *_args, **_kwargs: None)
        await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == []

    await idle_queue.resume_after_restart()
    await _settle()

    assert runner.texts(worker) == ["survivor"]


async def test_sys_session_message_forwards_delivery() -> None:
    seen: list[dict[str, Any]] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={"queued": True})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handle), base_url="http://server"
    ) as http:
        target = "0123456789abcdef0123456789abcdef"  # pragma: allowlist secret
        args = {"session_id": target, "message": "hi", "delivery": "queue_on_idle"}
        queued = json.loads(await execute_message_tool(args, http, "source"))
        plain = json.loads(await execute_message_tool({**args, "delivery": None}, http, "source"))
        bad = json.loads(await execute_message_tool({**args, "delivery": "soon"}, http, "source"))

    assert queued == {"queued": True}
    assert seen[0]["delivery"] == "queue_on_idle"
    assert "delivery" not in seen[1] and plain == {"queued": True}
    assert bad["delivery"] == "refused" and len(seen) == 2


@pytest.fixture
def resume_calls(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(idle_queue, "start_resume", lambda: calls.append(1))
    return calls


async def test_server_startup_looks_for_held_messages(
    resume_calls: list[int], app: FastAPI
) -> None:
    async with app.router.lifespan_context(app):
        assert resume_calls == [1]


def _stored_status(store: SqlAlchemyConversationStore, session_id: str) -> str | None:
    conv = store.get_conversation(session_id)
    return conv.live_status if conv is not None else None


def _restart() -> None:
    """Forget everything a server keeps in memory, as a restart does."""
    sessions_facade._session_status_cache.clear()
    idle_queue._may_hold.clear()
    idle_queue._quiet.clear()
    idle_queue._reserved.clear()
    idle_queue._consumed.clear()
    idle_queue._retries.clear()


async def test_a_message_queued_as_the_turn_ends_is_not_lost(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    real_enqueue = idle_queue.enqueue

    async def enqueue_after_the_turn_ended(*args: Any, **kwargs: Any) -> Any:
        # The idle edge lands before the message is saved, so it finds nothing to deliver.
        await _status(client, worker, "idle", "t1", settle=False)
        return await real_enqueue(*args, **kwargs)

    monkeypatch.setattr(idle_queue, "enqueue", enqueue_after_the_turn_ended)

    await _send(client, worker, "racing", delivery="queue_on_idle")
    await _settle()

    assert runner.texts(worker) == ["racing"]


async def test_a_second_drain_waits_for_the_first_to_finish_handing_over(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _send(client, worker, "second", delivery="queue_on_idle")
    await _settle()
    # A drain of an idle session, parked just before it hands anything over.
    sessions_facade._session_status_cache[worker] = "idle"
    entered = asyncio.Event()
    release = asyncio.Event()
    checks = 0
    real_check = idle_queue.message_drop_reason

    async def parked_check(*args: Any, **kwargs: Any) -> Any:
        nonlocal checks
        checks += 1
        entered.set()
        await release.wait()
        return await real_check(*args, **kwargs)

    monkeypatch.setattr(idle_queue, "message_drop_reason", parked_check)
    first_drain = asyncio.ensure_future(idle_queue.drain(worker))
    await entered.wait()

    second_drain = asyncio.ensure_future(idle_queue.drain(worker))
    await asyncio.sleep(0.2)  # custom-lint: disable=sleep-then-assert -- proves lock blocks 2nd
    assert checks == 1  # the second drain is held back by the first one's lock

    release.set()
    await asyncio.gather(first_drain, second_drain)
    assert runner.texts(worker) == ["first"]


async def test_a_runner_that_cannot_be_reached_is_tried_again_after_a_backoff(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _send(client, worker, "second", delivery="queue_on_idle")
    real = idle_queue._dispatch
    assert real is not None

    async def unreachable(*_args: Any, **_kwargs: Any) -> Any:
        raise httpx.ConnectError("runner is down")

    timers: list[tuple[float, Any]] = []
    real_later = idle_queue._later
    monkeypatch.setattr(idle_queue, "_dispatch", unreachable)
    monkeypatch.setattr(idle_queue, "_later", lambda delay, call: timers.append((delay, call)))
    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == []
    retries = [timer for timer in timers if timer[0] < 60]
    assert min(delay for delay, _call in retries) == 1.0  # a retry was scheduled

    monkeypatch.setattr(idle_queue, "_dispatch", real)
    monkeypatch.setattr(idle_queue, "_later", real_later)
    retries[0][1]()  # the timer fires
    await _settle()

    assert runner.texts(worker) == ["first"]  # still first, nothing lost or reordered
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]


async def test_a_failure_after_the_hand_over_is_not_sent_again_and_keeps_the_session_reserved(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    held = await _send(client, worker, "once", delivery="queue_on_idle")
    await _send(client, worker, "next", delivery="queue_on_idle")
    real = idle_queue._dispatch
    assert real is not None
    seen: list[Any] = []

    async def fails_after_claim(context: Any, session_id: str, event: Any) -> Any:
        seen.append(event)
        await real(context, session_id, event)
        raise httpx.ReadTimeout("no acknowledgement")

    monkeypatch.setattr(idle_queue, "_dispatch", fails_after_claim)
    await _status(client, worker, "idle", "t1")

    assert runner.texts(worker) == ["once"]  # the second one is not sent into that turn
    # The saved row's id is the event's id, so the delivery replaces the saved copy.
    assert [pending_inputs.make_pending_id(worker, event.data["stable_id"]) for event in seen] == [
        held.json()["pending_id"]
    ]

    await idle_queue.drain(worker)
    assert runner.texts(worker) == ["once"]
    await _status(client, worker, "running", "t2")
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["once", "next"]


async def test_a_quiet_pane_is_remembered_across_a_restart(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "one", delivery="queue_on_idle")
    await _send(client, worker, "two", delivery="queue_on_idle")
    await _status(client, worker, "idle", "t1", confirmed=False)  # the pane went quiet
    _restart()

    await idle_queue.resume_after_restart()
    await _settle()
    assert runner.texts(worker) == []  # a stored idle is not a finished turn

    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["one"]


async def _restart_mid_turn(client: httpx.AsyncClient, db_uri: str, stored_status: str) -> str:
    """Restart with a held message and a running turn saved, then store *stored_status*."""
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _status(client, worker, "idle", "t1")
    await _status(client, worker, "running", "t2")  # the handed-over message's turn
    await _send(client, worker, "second", delivery="queue_on_idle")
    store = SqlAlchemyConversationStore(db_uri)
    await poll_until_async(lambda: _stored_status(store, worker) == "running")
    await _settle()  # no drain from before the restart may run after it
    _restart()
    store.set_session_live_status(worker, stored_status)  # what the store holds at startup
    return worker


@pytest.mark.parametrize("stored_status", ["idle", "failed"])
async def test_a_restart_drops_the_running_turn_of_a_session_no_longer_running(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str, stored_status: str
) -> None:
    worker = await _restart_mid_turn(client, db_uri, stored_status)

    await idle_queue.resume_after_restart()
    await _settle()

    assert runner.texts(worker) == ["first", "second"]


async def test_a_restart_keeps_a_still_running_turn_reserved_until_its_idle_edge(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    worker = await _restart_mid_turn(client, db_uri, "running")

    await idle_queue.resume_after_restart()
    await _settle()
    assert runner.texts(worker) == ["first"]
    assert worker in idle_queue._reserved  # held by the hand-over, not only the stored status

    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]


@pytest.mark.parametrize("stored_status", ["running", "idle"])
async def test_an_unconfirmed_idle_after_a_restart_releases_the_turn_once_quiet(
    client: httpx.AsyncClient,
    runner: _Runner,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    stored_status: str,
) -> None:
    monkeypatch.setattr(idle_queue, "_QUIET_TTL_S", 0.5)
    worker = await _restart_mid_turn(client, db_uri, "running")
    await idle_queue.resume_after_restart()
    await _settle()
    # "idle" stands for a lost runner, settled in the store before the idle edge is published.
    SqlAlchemyConversationStore(db_uri).set_session_live_status(worker, stored_status)

    await _status(client, worker, "idle", "t2", confirmed=False)
    assert runner.texts(worker) == ["first"]  # a quiet pane may still be in its turn

    await poll_until_async(lambda: runner.texts(worker) == ["first", "second"])


async def test_a_quiet_pane_seen_by_a_cold_server_still_holds_new_messages(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    store = SqlAlchemyConversationStore(db_uri)
    await poll_until_async(lambda: _stored_status(store, worker) == "running")
    _restart()  # the server came up after the turn began
    await _status(client, worker, "idle", "t1", confirmed=False)

    held = await _send(client, worker, "wake", delivery="queue_on_idle")
    await _settle()

    assert held.json()["held"] is True
    assert runner.texts(worker) == []
    _restart()
    await idle_queue.resume_after_restart()  # and a restart in this state keeps it too
    await _settle()
    assert runner.texts(worker) == []
    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["wake"]


async def test_a_retried_turn_end_releases_one_message_not_two(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _send(client, worker, "second", delivery="queue_on_idle")

    await _status(client, worker, "idle", "t1")
    await _status(client, worker, "idle", "t1")  # the forwarder retried the same report

    assert runner.texts(worker) == ["first"]
    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]


async def test_a_hand_over_is_remembered_across_a_restart(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    await _send(client, worker, "first", delivery="queue_on_idle")
    await _send(client, worker, "second", delivery="queue_on_idle")
    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["first"]  # handed over; its turn has not shown running
    _restart()

    await idle_queue.resume_after_restart()
    await _settle()
    assert runner.texts(worker) == ["first"]  # the second does not join that turn

    await _status(client, worker, "idle", "t2")
    assert runner.texts(worker) == ["first", "second"]


async def test_an_expired_reservation_found_while_checking_is_dropped_from_the_saved_state(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _send(client, worker, "wake", delivery="queue_on_idle")  # no turn ever shows
    await _settle()
    store = SqlAlchemyConversationStore(db_uri)
    conv = store.get_conversation(worker)
    assert conv is not None
    assert "handoff_at" in json.loads(conv.labels[idle_queue.STATE_LABEL])
    monkeypatch.setattr(idle_queue, "_RESERVE_TTL_S", 0.0)

    async with idle_queue.session_lock(worker):
        assert not await idle_queue.is_busy(worker, conv)

    saved = store.get_conversation(worker)
    assert saved is not None
    assert "handoff_at" not in json.loads(saved.labels.get(idle_queue.STATE_LABEL, "{}"))


async def test_two_immediate_queue_on_idle_messages_enter_separate_turns(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _worker(client)

    first = await _send(client, worker, "first", delivery="queue_on_idle")
    second = await _send(client, worker, "second", delivery="queue_on_idle")

    assert "held" not in first.json()
    assert second.json()["held"] is True
    assert runner.texts(worker) == ["first"]
    await _status(client, worker, "running", "t1")
    await _status(client, worker, "idle", "t1")
    assert runner.texts(worker) == ["first", "second"]


async def test_a_message_that_is_refused_before_the_runner_releases_its_reservation(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.server.routes.sessions import routes_events

    worker = await _worker(client)

    async def deny(*_args: Any, **_kwargs: Any) -> Any:
        return {"verdict": "deny", "reason": "not today"}

    with monkeypatch.context() as denying:
        denying.setattr(routes_events, "_evaluate_input_policy", deny)
        refused = await _send(client, worker, "refused", delivery="queue_on_idle")
    assert refused.json().get("denied") is True
    assert runner.texts(worker) == []

    accepted = await _send(client, worker, "accepted", delivery="queue_on_idle")

    assert "held" not in accepted.json()
    assert runner.texts(worker) == ["accepted"]


async def _submitted(client: httpx.AsyncClient, runner: _Runner, *texts: str) -> str:
    """A native session that was handed *texts*, one turn each, with no transcript echo."""
    worker = await _worker(client)
    await _status(client, worker, "running", "t0")
    for text in texts:
        await _send(client, worker, text, delivery="queue_on_idle")
    for turn, _ in enumerate(texts):
        await _status(client, worker, "idle", f"t{turn}")
        await _status(client, worker, "running", f"t{turn + 1}")
    await _status(client, worker, "idle", f"t{len(texts)}")
    assert runner.texts(worker) == list(texts)
    return worker


async def _snapshot(client: httpx.AsyncClient, session_id: str) -> dict[str, Any]:
    response = await client.get(f"/v1/sessions/{session_id}")
    assert response.status_code == 200, response.text
    return response.json()


def _assert_queue_is_clear(snapshot: dict[str, Any]) -> None:
    assert snapshot["pending_inputs_count"] == 0
    assert snapshot["pending_inputs"] == []
    assert idle_queue.QUEUE_LABEL not in snapshot["labels"]
    assert idle_queue.STATE_LABEL not in snapshot["labels"]


async def test_an_echoed_message_leaves_no_pending_count_or_label(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _submitted(client, runner, "wake")
    assert (await _snapshot(client, worker))["pending_inputs_count"] == 1

    await _echo(client, worker, "wake", "echo-1")  # after the turn's end, with no later edge

    _assert_queue_is_clear(await _snapshot(client, worker))


async def test_a_restart_restores_receipt_matching_for_a_handed_over_message(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    worker = await _submitted(client, runner, "first", "second")
    _restart()
    pending_inputs.reset_for_tests()
    await idle_queue.resume_after_restart()
    await _settle()

    await _echo(client, worker, "first", "echo-1")
    [left] = SqlAlchemyConversationStore(db_uri).list_pending_inputs(worker)
    assert left.data.content[0]["text"] == "second"
    await _echo(client, worker, "second", "echo-2")

    _assert_queue_is_clear(await _snapshot(client, worker))
    assert runner.texts(worker) == ["first", "second"]  # restored, never sent again


@pytest.mark.parametrize("restarted", [False, True])
async def test_a_message_whose_echo_never_comes_is_settled_into_the_transcript(
    client: httpx.AsyncClient,
    runner: _Runner,
    monkeypatch: pytest.MonkeyPatch,
    restarted: bool,
) -> None:
    timers: list[tuple[float, Any]] = []
    monkeypatch.setattr(idle_queue, "_later", lambda delay, call: timers.append((delay, call)))
    worker = await _submitted(client, runner, "first", "second")
    if restarted:
        timers.clear()  # they died with the old server
        _restart()
        pending_inputs.reset_for_tests()
        await idle_queue.resume_after_restart()
        await _settle()
    assert (await _snapshot(client, worker))["pending_inputs_count"] == 2

    for delay, call in list(timers):
        if delay == idle_queue.RECEIPT_TIMEOUT_S:
            call()
    await _settle()

    snapshot = await _snapshot(client, worker)
    _assert_queue_is_clear(snapshot)
    texts = [
        item["data"]["content"][0]["text"]
        for item in snapshot["items"]
        if item["type"] == "message"
    ]
    assert texts == ["first", "second"]  # kept where the person can see and resend them
    errors = [item for item in snapshot["items"] if item["type"] == "error"]
    assert {error["data"]["code"] for error in errors} == {"native_prompt_not_recorded"}
    assert len(errors) == (1 if restarted else 2)
    assert runner.texts(worker) == ["first", "second"]


async def test_an_overlay_command_that_is_never_echoed_settles_at_once(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _submitted(client, runner, "/btw what is this?")

    _assert_queue_is_clear(await _snapshot(client, worker))


async def test_a_message_cancelled_by_an_interrupt_stops_counting(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    worker = await _submitted(client, runner, "wake")

    response = await client.post(f"/v1/sessions/{worker}/events", json={"type": "interrupt"})
    assert response.status_code == 202, response.text
    await _status(client, worker, "idle", "t9")

    _assert_queue_is_clear(await _snapshot(client, worker))


async def test_a_message_that_could_not_be_sent_still_shows_once_the_queue_label_clears(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    worker = await _worker(client)
    await _status(client, worker, "running", "t1")
    held = (await _send(client, worker, "refused", delivery="queue_on_idle")).json()

    async def refuse(*_args: Any) -> dict[str, bool | str]:
        return {"denied": True, "reason": "policy"}

    monkeypatch.setattr(idle_queue, "_dispatch", refuse)
    await _status(client, worker, "idle", "t1")

    snapshot = await _snapshot(client, worker)
    _assert_queue_is_clear(snapshot)
    assert [item["pending_id"] for item in snapshot["failed_inputs"]] == [held["pending_id"]]
