"""Tests for WebAuthn passkey enrolment proof rules, listing, and removal."""

from __future__ import annotations

import secrets

import httpx
import pytest

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.passwords import hash_password
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._webauthn_test_helper import VirtualPasskey

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"


def _build_accounts_app(tmp_path):
    db_uri = f"sqlite:///{tmp_path / 'passkeys.db'}"
    cookie_secret = secrets.token_bytes(32)
    accounts_cfg = AccountsConfig(
        cookie_secret=cookie_secret,
        session_ttl_hours=8,
        base_url=_ORIGIN,
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=600,
    )
    auth_provider = UnifiedAuthProvider(source="accounts", accounts_config=accounts_cfg)
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password(
        "alice",
        password_hash=hash_password("correct-horse-battery-staple"),
        is_admin=True,
    )
    approval_store = SqlAlchemyApprovalStore(db_uri)
    broker = ApprovalBroker(
        approval_store,
        GrantSigner(),
        WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID),
    )
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth_provider,
        account_store=account_store,
        approval_broker=broker,
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    _pw_hash, generation = account_store.login_snapshot("alice")
    cookie = mint_session_cookie(
        "alice",
        cookie_secret,
        8,
        "accounts",
        account_generation=generation,
    )
    headers = {"Origin": _ORIGIN, "Cookie": f"{accounts_cfg.session_cookie_name}={cookie}"}
    return app, broker, headers


async def test_enrolment_needs_proof(tmp_path) -> None:
    """First passkey enrolment requires password; a second requires an existing-key assertion."""
    app, _broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=headers) as client:
        listed = await client.get("/v1/passkeys")
        assert listed.status_code == 200
        assert listed.json()["first_enrolment_method"] == "password"
        assert listed.json()["data"] == []

        # 1. First passkey without password -> 403
        no_pw = await client.post("/v1/passkeys/enrol/begin", json={"name": "Phone"})
        assert no_pw.status_code == 403

        # 2. First passkey with wrong password -> 403
        bad_pw = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Phone", "password": "wrong-password-123"},
        )
        assert bad_pw.status_code == 403

        # 3. First passkey with correct password -> succeeds
        begin1 = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Phone", "password": "correct-horse-battery-staple"},
        )
        assert begin1.status_code == 200, begin1.text
        passkey1 = VirtualPasskey(name="Phone")
        reg1 = passkey1.register(begin1.json()["options"], origin=_ORIGIN)
        finish1 = await client.post(
            "/v1/passkeys/enrol/finish",
            json={"challenge_id": begin1.json()["challenge_id"], "credential": reg1},
        )
        assert finish1.status_code == 200, finish1.text
        pk1_id = finish1.json()["passkey"]["id"]

        # 4. Second passkey with no proof at all -> 403
        no_proof = await client.post("/v1/passkeys/enrol/begin", json={"name": "Laptop"})
        assert no_proof.status_code == 403
        assert (await client.get("/v1/passkeys")).json()["additional_password_allowed"] is True

        # 5. Second passkey with forged assertion from unknown key -> 403
        proof_challenge = await client.post("/v1/passkeys/enrol/proof-challenge")
        assert proof_challenge.status_code == 200
        stranger_key = VirtualPasskey(name="Stranger")
        bad_assertion = stranger_key.authenticate(
            proof_challenge.json()["options"], origin=_ORIGIN
        )
        bad_second = await client.post(
            "/v1/passkeys/enrol/begin",
            json={
                "name": "Laptop",
                "proof_challenge_id": proof_challenge.json()["challenge_id"],
                "proof_credential": bad_assertion,
            },
        )
        assert bad_second.status_code == 403

        # 6. Second passkey with valid assertion from first passkey -> succeeds
        proof_challenge2 = await client.post("/v1/passkeys/enrol/proof-challenge")
        assert proof_challenge2.status_code == 200
        good_assertion = passkey1.authenticate(proof_challenge2.json()["options"], origin=_ORIGIN)
        begin2 = await client.post(
            "/v1/passkeys/enrol/begin",
            json={
                "name": "Laptop",
                "proof_challenge_id": proof_challenge2.json()["challenge_id"],
                "proof_credential": good_assertion,
            },
        )
        assert begin2.status_code == 200, begin2.text
        passkey2 = VirtualPasskey(name="Laptop")
        reg2 = passkey2.register(begin2.json()["options"], origin=_ORIGIN)
        finish2 = await client.post(
            "/v1/passkeys/enrol/finish",
            json={"challenge_id": begin2.json()["challenge_id"], "credential": reg2},
        )
        assert finish2.status_code == 200, finish2.text

        # Both passkeys are listed and removable
        listed_after = await client.get("/v1/passkeys")
        assert {p["name"] for p in listed_after.json()["data"]} == {"Phone", "Laptop"}

        deleted = await client.delete(f"/v1/passkeys/{pk1_id}")
        assert deleted.status_code == 200
        listed_final = await client.get("/v1/passkeys")
        assert [p["name"] for p in listed_final.json()["data"]] == ["Laptop"]


async def _enrol_first(client, name="Phone"):
    begin = await client.post(
        "/v1/passkeys/enrol/begin",
        json={"name": name, "password": "correct-horse-battery-staple"},
    )
    assert begin.status_code == 200, begin.text
    key = VirtualPasskey(name=name)
    reg = key.register(begin.json()["options"], origin=_ORIGIN)
    finish = await client.post(
        "/v1/passkeys/enrol/finish",
        json={"challenge_id": begin.json()["challenge_id"], "credential": reg},
    )
    assert finish.status_code == 200, finish.text
    return key


async def test_second_passkey_with_account_password_succeeds(tmp_path) -> None:
    """A user on a new device can add a passkey by re-entering the account password."""
    app, _broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=headers) as client:
        await _enrol_first(client)
        begin = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Pixel", "password": "correct-horse-battery-staple"},
        )
        assert begin.status_code == 200, begin.text
        reg = VirtualPasskey(name="Pixel").register(begin.json()["options"], origin=_ORIGIN)
        finish = await client.post(
            "/v1/passkeys/enrol/finish",
            json={"challenge_id": begin.json()["challenge_id"], "credential": reg},
        )
        assert finish.status_code == 200, finish.text
        listed = await client.get("/v1/passkeys")
        assert {p["name"] for p in listed.json()["data"]} == {"Phone", "Pixel"}


async def test_second_passkey_with_wrong_password_rejected(tmp_path) -> None:
    """A wrong password fails closed, even if a valid passkey proof is also supplied."""
    app, _broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=headers) as client:
        key = await _enrol_first(client)
        bad = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Pixel", "password": "wrong-password-123"},
        )
        assert bad.status_code in (401, 403)
        challenge = await client.post("/v1/passkeys/enrol/proof-challenge")
        assertion = key.authenticate(challenge.json()["options"], origin=_ORIGIN)
        mixed = await client.post(
            "/v1/passkeys/enrol/begin",
            json={
                "name": "Pixel",
                "password": "wrong-password-123",
                "proof_challenge_id": challenge.json()["challenge_id"],
                "proof_credential": assertion,
            },
        )
        assert mixed.status_code in (401, 403)


async def test_second_passkey_with_existing_passkey_assertion_succeeds(tmp_path) -> None:
    """The existing-passkey step-up still works without a password."""
    app, _broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=headers) as client:
        key = await _enrol_first(client)
        challenge = await client.post("/v1/passkeys/enrol/proof-challenge")
        assertion = key.authenticate(challenge.json()["options"], origin=_ORIGIN)
        begin = await client.post(
            "/v1/passkeys/enrol/begin",
            json={
                "name": "Laptop",
                "proof_challenge_id": challenge.json()["challenge_id"],
                "proof_credential": assertion,
            },
        )
        assert begin.status_code == 200, begin.text


async def test_second_passkey_with_neither_proof_rejected(tmp_path) -> None:
    """No password and no assertion -> rejected."""
    app, _broker, headers = _build_accounts_app(tmp_path)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN, headers=headers) as client:
        await _enrol_first(client)
        resp = await client.post("/v1/passkeys/enrol/begin", json={"name": "Pixel"})
        assert resp.status_code in (401, 403)


async def test_non_password_enrolment_requires_single_use_code(tmp_path) -> None:
    """Header/single-user servers without passwords require a single-use server enrolment code."""
    db_uri = f"sqlite:///{tmp_path / 'header_passkeys.db'}"
    approval_store = SqlAlchemyApprovalStore(db_uri)
    broker = ApprovalBroker(
        approval_store,
        GrantSigner(),
        WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID),
    )
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=None,
        approval_broker=broker,
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers={"Origin": _ORIGIN}
    ) as client:
        listed = await client.get("/v1/passkeys")
        assert listed.status_code == 200
        assert listed.json()["first_enrolment_method"] == "enrolment_code"

        # Missing or bad code -> 403
        assert (
            await client.post("/v1/passkeys/enrol/begin", json={"name": "Key"})
        ).status_code == 403
        assert (
            await client.post(
                "/v1/passkeys/enrol/begin",
                json={"name": "Key", "enrolment_code": "invalid-code"},
            )
        ).status_code == 403

        code, _exp = approval_store.create_enrolment_code("local")
        ok = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Key", "enrolment_code": code},
        )
        assert ok.status_code == 200
        # Reusing the same one-time code -> 403
        reused = await client.post(
            "/v1/passkeys/enrol/begin",
            json={"name": "Key2", "enrolment_code": code},
        )
        assert reused.status_code == 403


@pytest.mark.parametrize(("step_up", "passkeys_on"), [(None, True), ("oidc", False)])
async def test_create_app_wires_approval_broker_from_storage_location(
    tmp_path, monkeypatch: pytest.MonkeyPatch, step_up: str | None, passkeys_on: bool
) -> None:
    """create_app mounts /v1/passkeys and /v1/approvals using store.storage_location.

    It reads OMNIGENT_APPROVAL_STEP_UP once: ``oidc`` turns passkey enrolment off.
    """
    if step_up is None:
        monkeypatch.delenv("OMNIGENT_APPROVAL_STEP_UP", raising=False)
    else:
        monkeypatch.setenv("OMNIGENT_APPROVAL_STEP_UP", step_up)
    db_uri = f"sqlite:///{tmp_path / 'autowired.db'}"
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversation_store = SqlAlchemyConversationStore(db_uri)
    assert not hasattr(conversation_store, "_db_uri")

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        auth_provider=None,
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    assert app.state.approval_broker is not None
    assert app.state.approval_broker_available() is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers={"Origin": _ORIGIN}
    ) as client:
        passkeys_resp = await client.get("/v1/passkeys")
        assert passkeys_resp.status_code == 200
        grants_resp = await client.get("/v1/approvals/grants")
        assert grants_resp.status_code == 200
        enrol = await client.post("/v1/passkeys/enrol/begin", json={"name": "Key"})
        # Off: refused before any proof is checked; on: refused only for the missing code.
        assert enrol.status_code == 403
        assert ("OMNIGENT_APPROVAL_STEP_UP" in enrol.json()["detail"]) is not passkeys_on
    assert app.state.approval_broker.passkeys_allowed is passkeys_on


async def test_create_app_falls_back_to_permission_store_storage_location(tmp_path) -> None:
    """Fallback to permission_store.storage_location when conversation_store lacks one."""
    db_uri = f"sqlite:///{tmp_path / 'fallback.db'}"
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conversation_store = SqlAlchemyConversationStore(db_uri)
    conversation_store.storage_location = ""

    accounts_cfg = AccountsConfig(
        cookie_secret=secrets.token_bytes(32),
        session_ttl_hours=8,
        base_url=_ORIGIN,
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=600,
    )
    auth_provider = UnifiedAuthProvider(source="accounts", accounts_config=accounts_cfg)

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth_provider,
        account_store=SqlAlchemyAccountStore(db_uri),
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    assert app.state.approval_broker is not None
    assert app.state.approval_broker_available() is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers={"Origin": _ORIGIN}
    ) as client:
        # Unauthenticated requests reach the mounted routers (401, not 404).
        assert (await client.get("/v1/passkeys")).status_code == 401
        assert (await client.get("/v1/approvals/grants")).status_code == 401
