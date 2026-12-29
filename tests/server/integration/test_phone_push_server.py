"""A running server tells a registered phone about its sessions, through a fake Google."""

from __future__ import annotations

import functools
import json
from pathlib import Path

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server import phone_push, phone_push_decisions
from omnigent.server.app import create_app
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.routes._sessions import helpers as session_helpers
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests._helpers.polling import poll_until_async

_PHONE = "1" * 32


def _key_file(directory: Path) -> Path:
    pem = rsa.generate_private_key(public_exponent=65537, key_size=2048).private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path = directory / "service-account.json"
    path.write_text(
        json.dumps(
            {"project_id": "demo", "client_email": "push@demo", "private_key": pem.decode()}
        )
    )
    path.chmod(0o600)
    return path


@pytest.mark.asyncio
async def test_a_registered_phone_hears_again_only_after_its_owner_opens_or_writes(
    runtime_init: None, db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[dict[str, object]] = []

    def google(request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "access", "expires_in": 3599})
        sent.append(json.loads(request.content)["message"])
        return httpx.Response(200, json={})

    monkeypatch.setattr(
        phone_push,
        "PhonePushSender",
        functools.partial(phone_push.PhonePushSender, transport=httpx.MockTransport(google)),
    )
    monkeypatch.setattr(phone_push_decisions, "SETTLE_S", 0.0)
    store = SqlAlchemyConversationStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=store,
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache"),
        feature_flags=FeatureFlags(frozenset({Feature.PHONE_PUSH})),
        server_config={"phone_push": {"google_service_account": str(_key_file(tmp_path))}},
    )
    session = store.create_conversation(title="a").id
    _session_status_cache.clear()

    async def finish_a_turn() -> None:
        push = phone_push._push
        assert push is not None
        for status in ("running", "idle"):
            session_helpers._publish_status(session, status)  # type: ignore[arg-type]
        await poll_until_async(
            lambda: not push._tasks and push._decisions.next_due() is None, timeout_s=10.0
        )

    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/v1/info")).json()["phone_push_available"] is True
            registered = await client.put(
                f"/v1/push/devices/{_PHONE}", json={"platform": "android", "token": "token-a"}
            )
            assert registered.status_code == 204

            await finish_a_turn()
            await poll_until_async(lambda: len(sent) == 1, timeout_s=10.0)
            assert sent[0]["token"] == "token-a"
            assert sent[0]["data"] == {"session_id": session}
            await finish_a_turn()
            assert len(sent) == 1

            read_state = f"/v1/sessions/{session}/read-state"
            await client.put(read_state, json={"last_seen": 1, "unread": True})
            await finish_a_turn()
            assert len(sent) == 1
            await client.put(read_state, json={"last_seen": 1, "unread": False})
            await finish_a_turn()
            await poll_until_async(lambda: len(sent) == 2, timeout_s=10.0)

            # Refused for want of an agent, but the owner did write to the session.
            await client.post(
                f"/v1/sessions/{session}/events",
                json={
                    "type": "message",
                    "data": {
                        "role": "user",
                        "content": [{"type": "input_text", "text": "go on"}],
                    },
                },
            )
            _session_status_cache.clear()
            await finish_a_turn()
            await poll_until_async(lambda: len(sent) == 3, timeout_s=10.0)
    assert phone_push._push is None
    _session_status_cache.clear()
