"""Phone push costs nothing until it is turned on and has a topic."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import pending_elicitations
from omnigent.server import phone_push
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes._sessions.common import _session_status_cache


class _Untouched:
    """Fails the test when anything on it is used."""

    def __getattr__(self, name: str) -> object:
        raise AssertionError(f"push is off, yet {name} was used")


class _Sender:
    async def send(self, *_args: object, **_kwargs: object) -> str | None:
        raise AssertionError("push is off, yet a notice was sent")


@pytest.fixture(autouse=True)
def _reset() -> Iterator[None]:
    _session_status_cache.clear()
    yield
    phone_push.configure(None)
    _session_status_cache.clear()


def _run_a_session(session_id: str) -> None:
    for status in ("running", "idle", "running", "failed"):
        session_helpers._publish_status(session_id, status)  # type: ignore[arg-type]
    pending_elicitations.record_publish(
        session_id, {"type": "response.elicitation_request", "elicitation_id": "q1"}
    )
    phone_push.child_ended(session_id, live=True, failure_origin=None)
    phone_push.background_work_ended(session_id)
    phone_push.session_opened(session_id, None)
    phone_push.on_screen(session_id, None, None)
    phone_push.on_screen(None, session_id, None)


@pytest.mark.asyncio
async def test_with_the_feature_off_nothing_is_scheduled_read_or_sent() -> None:
    push = phone_push.PhonePush(
        _Sender(),  # type: ignore[arg-type]
        owner=None,
        settings=_Untouched(),  # type: ignore[arg-type]
        conversations=_Untouched(),  # type: ignore[arg-type]
        projects=None,
        enabled=lambda: False,
    )
    phone_push.configure(push)
    _run_a_session("a" * 32)
    await asyncio.sleep(0)
    assert push._timer is None
    assert not push._tasks
    assert push._decisions.next_due() is None


@pytest.mark.asyncio
async def test_turning_the_feature_off_drops_a_turn_end_that_waits(db_uri: str) -> None:
    on = [True]
    now = [0.0]
    push = phone_push.PhonePush(
        _Sender(),  # type: ignore[arg-type]
        owner=None,
        settings=_Untouched(),  # type: ignore[arg-type]
        conversations=_Untouched(),  # type: ignore[arg-type]
        projects=None,
        enabled=lambda: on[0],
        clock=lambda: now[0],
    )
    phone_push.configure(push)
    for status in ("running", "idle"):
        session_helpers._publish_status("a" * 32, status)  # type: ignore[arg-type]
    await asyncio.sleep(0)
    assert push._timer is not None
    on[0] = False
    now[0] = 60.0
    push._tell_due()
    await asyncio.gather(*push._tasks)
    assert push._decisions.next_due() is None


@pytest.mark.asyncio
async def test_without_a_topic_the_server_offers_nothing(
    app: FastAPI, client: httpx.AsyncClient
) -> None:
    app.state.feature_flags = FeatureFlags(frozenset({Feature.PHONE_PUSH}))
    body = {"app_origin": "https://omnigent.example"}
    for response in (
        await client.get("/v1/settings/phone-notices"),
        await client.put("/v1/settings/phone-notices", json=body),
        await client.delete("/v1/settings/phone-notices"),
        await client.post("/v1/settings/phone-notices/test", json={**body, "session_id": "a"}),
    ):
        assert response.status_code == 404
    assert phone_push.current() is None


def test_the_feature_is_off_by_default() -> None:
    from omnigent.server.feature_flags import FEATURE_DEFINITIONS

    (definition,) = [d for d in FEATURE_DEFINITIONS if d.feature is Feature.PHONE_PUSH]
    assert definition.default_enabled is False
