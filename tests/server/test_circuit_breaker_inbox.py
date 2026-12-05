"""Inbox alert cards and the owner-only resume, snooze and stop routes of the breaker."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from omnigent.runner.identity import ORCHESTRATION_SOURCE_HEADER, RUNNER_TUNNEL_TOKEN_HEADER
from omnigent.server.circuit_breaker import FENCE_LABEL_KEY, CircuitBreaker, _Trip
from omnigent.stores.inbox_item_store import INBOX_ITEMS_PER_SESSION
from tests.server._breaker_app import ORIGIN, BreakerApp, build_breaker_app

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", ORIGIN)


def _cards(app: BreakerApp, user: str = "alice") -> list:
    items, _ = app.inbox.list_for_user(user)
    return [item for item in items if item.topic == "circuit-breaker"]


def _block(item) -> dict:
    [block] = [m for m in item.media if m["type"] == "circuit_breaker"]
    return block["circuit_breaker"]


async def _settled(app: BreakerApp) -> None:
    await app.breaker.drain(watchdogs=True)


async def test_trip_card_created_and_updated_on_escalation(tmp_path: Path) -> None:
    """A trip posts one unread card to the owner; the escalation rewrites that same card."""
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        app.breaker.observe_tool_call(session, "bash", {"command": "pytest -x tests/"}, "c1")
        app.breaker.observe_tool_result(session, "c1", False)
        app.breaker.observe_tool_call(session, "read_file", {"path": "a.py"}, "c2")
        app.breaker.observe_tool_result(session, "c2", True)

        app.burn(session, 3.6)  # 72% of the $5 limit: the warning tier
        await app.breaker.drain()
        [warning] = _cards(app)
        assert warning.status == "unread" and warning.source_session_id == session
        assert _block(warning)["stage"] == "warning"
        assert app.actions.interrupted == []

        app.burn(session, 3.0)  # $6.60 > $5.00: tier 1 interrupts and fences
        await app.breaker.drain()
        [interrupted] = _cards(app)
        assert interrupted.id == warning.id  # one coherent incident card, not a second one
        block = _block(interrupted)
        assert block["stage"] == "interrupted" and block["trip_id"] == session
        assert block["summary"] == "$6.60 in 10m > $5.00"
        assert (block["value"], block["threshold"], block["window_seconds"]) == (6.6, 5.0, 600.0)
        assert [(c["tool"], c["args"], c["status"]) for c in block["tool_calls"]] == [
            ("bash", "command=pytest -x tests/", "ok"),
            ("read_file", "path=a.py", "error"),
        ]
        assert interrupted.title.startswith("Circuit breaker: Interrupted & fenced")
        assert "Interrupted & fenced" in interrupted.body_md
        assert app.actions.interrupted == [session]

        # The owner reads it; the burn keeps climbing so tier 2 escalates the same card.
        app.inbox.update(
            interrupted.id, "alice", status="read", resolution=None, now=1_700_000_000
        )
        original_sleep = app.breaker._sleep
        slept = 0

        async def sleep_and_burn(seconds: float) -> None:
            nonlocal slept
            slept += 1
            if slept == 1:
                app.burn(session, 1.0)
            await original_sleep(0)

        app.breaker._sleep = sleep_and_burn
        app.burn(session, 0.0)
        app.breaker._last_notice.clear()
        app.breaker._watchdogs.clear()
        await app.breaker.escalate_now(session)
        await _settled(app)
        [escalated] = _cards(app)
        assert escalated.id == warning.id
        assert escalated.status == "unread"  # reopened: it changed
        assert _block(escalated)["stage"] == "stopped"
        assert "Escalated — session stopped" in escalated.body_md
        assert app.actions.stopped
        # Bob, another user, never sees it; nothing counts against the agent's allowance.
        assert _cards(app, "bob") == []
        assert app.inbox.count_unread("alice", limit=100) == 1
        assert INBOX_ITEMS_PER_SESSION > 1


async def test_card_does_not_go_back_a_stage_and_resume_resolves_it(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        app.burn(session, 6.0)
        await app.breaker.drain()
        [card] = _cards(app)
        assert _block(card)["stage"] == "interrupted"

        # A later warning of the same incident must not turn the card back into a warning.
        app.breaker._post_card("warn", _warn_trip(session), session, "enforce")
        await app.breaker.drain()
        assert _block(_cards(app)[0])["stage"] == "interrupted"

        async with app.client(app.alice) as client:
            resumed = await client.post(
                f"/v1/circuit-breaker/trips/{session}/resume", json={"snooze_duration": "30m"}
            )
        assert resumed.status_code == 200, resumed.text
        [done] = _cards(app)
        assert done.status == "done" and done.resolution == "already_done"


def _warn_trip(session: str) -> _Trip:
    return _Trip(
        scope="session",
        signal="usd",
        value=3.6,
        threshold=5.0,
        warn=True,
        root_conversation_id=session,
        user_id="alice",
        harness="claude-native",
        window_seconds=600.0,
    )


async def test_owner_resume_snooze_and_hard_stop(tmp_path: Path) -> None:
    """Resume lifts the fence and snoozes the trailing window; stop runs stop_session."""
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        other = await app.new_session(app.alice, name="other")
        app.burn(session, 6.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(session) is not None

        async with app.client(app.alice) as client:
            status = (await client.get("/v1/circuit-breaker/status")).json()
            assert [trip["trip_id"] for trip in status["trips"]] == [session]
            assert status["thresholds"]["session"]["usd"] == 5.0

            resumed = await client.post(
                f"/v1/circuit-breaker/trips/{session}/resume", json={"snooze_duration": "2h"}
            )
            assert resumed.status_code == 200, resumed.text
            body = resumed.json()
            assert body["trip_id"] == session and body["lifted"] is True
            assert 7100 < body["snoozed_until"] - app.breaker._clock() < 7300

            # The fence is gone in memory and on the session, and the snooze is kept.
            assert app.breaker.fence_for_root(session) is None
            assert FENCE_LABEL_KEY not in app.conversations.get_conversation(session).labels
            status = (await client.get("/v1/circuit-breaker/status")).json()
            assert status["trips"] == []
            assert [snooze["trip_id"] for snooze in status["snoozes"]] == [session]
            persisted = app.user_settings.get_circuit_breaker_preferences(user_id="alice")
            assert session in persisted.snoozes

            # The trailing window still holds the burn, but the snooze stops an instant re-trip.
            interrupts = len(app.actions.interrupted)
            app.burn(session, 9.0)
            await app.breaker.drain()
            assert len(app.actions.interrupted) == interrupts
            assert app.breaker.fence_for_root(session) is None

            # Clearing the snooze makes the breaker act on the session again.
            cleared = await client.delete(f"/v1/circuit-breaker/snoozes/{session}")
            assert cleared.status_code == 200 and cleared.json()["lifted"] is True
            app.breaker._last_notice.clear()
            app.burn(session, 0.5)
            await app.breaker.drain()
            assert app.breaker.fence_for_root(session) is not None

            # Hard stop escalates a fenced session at once; an unfenced one is refused.
            stopped = await client.post(f"/v1/circuit-breaker/trips/{session}/stop")
            assert stopped.status_code == 200, stopped.text
            assert session in app.actions.stopped
            not_fenced = await client.post(f"/v1/circuit-breaker/trips/{other}/stop")
            assert not_fenced.status_code == 409

            # Only the owner: another user is refused, and a missing session is a 404.
        async with app.client(app.bob) as bob:
            assert (
                await bob.post(f"/v1/circuit-breaker/trips/{session}/resume")
            ).status_code == 403
        async with app.client(app.alice) as client:
            assert (
                await client.post("/v1/circuit-breaker/trips/" + "0" * 32 + "/resume")
            ).status_code == 404
            assert (
                await client.post(
                    f"/v1/circuit-breaker/trips/{session}/resume", json={"snooze_duration": "1y"}
                )
            ).status_code == 422


async def test_snooze_survives_a_restart(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        app.burn(session, 6.0)
        await app.breaker.drain()
        await app.breaker.resume(session, snooze_seconds=3600, owner="alice")
        # A restarted process remembers nothing in memory; the owner's saved preferences
        # bring the snooze back the first time they are read.
        app.breaker._snoozed.clear()
        app.breaker._hydrated.clear()
        assert session in app.breaker.snoozes_for("alice")
        assert app.breaker._snoozed[session] > app.breaker._clock()


async def test_status_lists_fences_that_survived_a_restart(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        app.burn(session, 6.0)
        await app.breaker.drain()
        # A new process holds no fence in memory; the listing finds it on the session's label.
        restarted = CircuitBreaker(
            app.breaker.setting,
            conversation_store=app.conversations,
            actions=app.actions,
            user_settings=app.user_settings,
            harness_resolver=lambda _conv: "claude-native",
        )
        assert restarted.fence_in_memory(session) is None
        assert [fence.trip_id for fence in restarted.fences_for("alice")] == [session]
        assert restarted.fences_for("bob") == []


async def test_runner_token_cannot_override_or_resume(tmp_path: Path) -> None:
    """A runaway agent holds its owner's runner token and can still never un-fence itself."""
    with build_breaker_app(tmp_path) as app:
        session = await app.new_session(app.alice)
        app.burn(session, 6.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(session) is not None

        agent_calls = {
            "runner bearer": app.runner,
            "runner headers": {
                **app.alice,
                RUNNER_TUNNEL_TOKEN_HEADER: "tunnel-token",
                ORCHESTRATION_SOURCE_HEADER: session,
            },
            "runner bearer with headers": {**app.runner, ORCHESTRATION_SOURCE_HEADER: session},
        }
        for label, headers in agent_calls.items():
            async with app.client(headers) as client:
                resume = await client.post(f"/v1/circuit-breaker/trips/{session}/resume")
                assert resume.status_code == 403, (label, resume.text)
                stop = await client.post(f"/v1/circuit-breaker/trips/{session}/stop")
                assert stop.status_code == 403, (label, stop.text)
                snooze = await client.delete(f"/v1/circuit-breaker/snoozes/{session}")
                assert snooze.status_code == 403, (label, snooze.text)
                settings = await client.put(
                    "/v1/settings/circuit-breaker", json={"overrides": {"session": {"usd": 1}}}
                )
                assert settings.status_code == 403, (label, settings.text)

        # Nothing changed: still fenced, no snooze, no saved limits.
        assert app.breaker.fence_for_root(session) is not None
        assert app.breaker.snoozes_for("alice") == {}
        assert app.user_settings.get_circuit_breaker_preferences(user_id="alice").empty
        assert app.actions.stopped == []

        # Reading the status with a runner token is harmless; the owner's own cookie still works.
        async with app.client(app.runner) as client:
            assert (await client.get("/v1/circuit-breaker/status")).status_code == 200
        async with app.client(app.alice) as client:
            assert (
                await client.post(f"/v1/circuit-breaker/trips/{session}/resume")
            ).status_code == 200
        assert app.breaker.fence_for_root(session) is None


async def test_routes_answer_404_while_the_breaker_is_off(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        app.app.state.circuit_breaker = None
        async with app.client(app.alice) as client:
            assert (await client.get("/v1/circuit-breaker/status")).status_code == 404
            assert (await client.get("/v1/settings/circuit-breaker")).status_code == 404
        await asyncio.sleep(0)
