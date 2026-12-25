"""A stored question card reaches the owner notifier, and never waits on it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

from omnigent.server import owner_notify
from tests.server.integration.test_ask_user_question_api import (
    _ask,
)
from tests.server.integration.test_ask_user_question_api import (
    _clean_question_state as _clean_question_state,
)
from tests.server.integration.test_ask_user_question_api import (
    peer_sessions as peer_sessions,
)
from tests.server.integration.test_managed_startup_inputs import auth_app as auth_app
from tests.server.integration.test_managed_startup_inputs import (
    startup_permissions as startup_permissions,
)

pytestmark = pytest.mark.asyncio


async def test_card_posts_despite_a_dead_transport_and_answering_withdraws_it(
    auth_client: httpx.AsyncClient, peer_sessions, tmp_path: Path
) -> None:
    source, _, _ = peer_sessions
    sends: list[str] = []
    now = datetime(2026, 6, 10, 12, tzinfo=UTC)

    def dead(title: str, _body: str) -> bool:
        sends.append(title)
        raise ConnectionError("unreachable")

    notifier = owner_notify.OwnerNotifier(
        dead,
        web_url="https://ui.example",
        state_path=tmp_path / "state.json",
        timezone=UTC,
        clock=lambda: now,
    )
    owner_notify.configure(notifier)
    try:
        question_id = await _ask(auth_client, source["id"], "Spend 12 EUR on s3cret?")
        now += timedelta(minutes=30)
        await notifier.flush()
        assert sends == ["1 question waiting"]

        resolved = await auth_client.post(
            f"/v1/sessions/{source['id']}/elicitations/{question_id}/resolve",
            json={"action": "accept", "content": {"Spend 12 EUR on s3cret?": "Yes"}},
        )
        assert resolved.status_code == 202, resolved.text
        now += timedelta(minutes=30)
        await notifier.flush()
        assert sends == ["1 question waiting"]
    finally:
        owner_notify.configure(None)
