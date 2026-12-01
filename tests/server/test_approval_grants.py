"""Tests for approval grant scope, expiry, pattern matching, revocation, and EdDSA signatures."""

from __future__ import annotations

import asyncio
import base64
import json

import httpx
import jwt
import pytest

from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.server.approval_broker import (
    ApprovalBroker,
    ApprovalInvalidInputError,
)
from omnigent.server.approval_matching import (
    target_matches_pattern,
    validate_grant_parameters,
    validate_target_pattern,
)
from omnigent.server.approval_signing import GrantSigner, verify_grant_token
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from tests.server._webauthn_test_helper import VirtualPasskey

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"


class _ManualClock:
    def __init__(self, start: int = 1_700_000_000) -> None:
        self.current = start

    def __call__(self) -> int:
        return self.current

    def advance(self, seconds: int) -> None:
        self.current += seconds


def _make_broker(tmp_path) -> tuple[ApprovalBroker, VirtualPasskey, _ManualClock]:
    db_uri = f"sqlite:///{tmp_path / 'grants.db'}"
    clock = _ManualClock()
    store = SqlAlchemyApprovalStore(db_uri)
    webauthn_svc = WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID)
    broker = ApprovalBroker(
        store,
        GrantSigner(),
        webauthn_svc,
        default_timeout_seconds=0.25,
        clock=clock,
    )
    passkey = VirtualPasskey(name="Owner Key")
    challenge_id, options = webauthn_svc.begin_registration(
        user_id="alice",
        name=passkey.name,
        existing_passkeys=[],
        origin=_ORIGIN,
        rp_id=_RP_ID,
    )
    verified, name = webauthn_svc.finish_registration(
        challenge_id=challenge_id,
        user_id="alice",
        credential=passkey.register(options, origin=_ORIGIN),
    )
    store.create_passkey(
        user_id="alice",
        credential_id_b64=verified.credential_id_b64,
        public_key=verified.public_key,
        sign_count=verified.sign_count,
        name=name,
        now=clock(),
    )
    return broker, passkey, clock


async def _approve_first_pending(
    broker: ApprovalBroker,
    passkey: VirtualPasskey,
    *,
    duration="1h",
    scope="host",
    target_pattern: str | None = None,
):
    for _ in range(50):
        pending = broker.list_pending("alice")
        if pending:
            req = pending[0]
            challenge = broker.begin_approve_challenge(
                request_id=req.id,
                user_id="alice",
                duration=duration,
                scope=scope,
                target_pattern=target_pattern,
                origin=_ORIGIN,
                rp_id=_RP_ID,
            )
            assertion = passkey.authenticate(challenge["options"], origin=_ORIGIN)
            return broker.complete_approve(
                request_id=req.id,
                user_id="alice",
                challenge_id=challenge["challenge_id"],
                duration=duration,
                scope=scope,
                target_pattern=target_pattern,
                credential=assertion,
            )
        await asyncio.sleep(0.005)
    raise AssertionError("Expected a pending approval request")


async def test_scope_and_expiry(tmp_path) -> None:
    """A 1h host grant passes another session on that host, refuses other hosts, and expires."""
    broker, passkey, clock = _make_broker(tmp_path)

    # First call parks and gets approved with ("1h", "host").
    first_task = asyncio.create_task(
        broker.request_approval(
            user_id="alice",
            action_kind="mcp_tool",
            target="tracker__read_ticket",
            session_id="sess_1",
            host_id="host_alpha",
            harness="claude",
            reason="review ticket",
            timeout_seconds=5.0,
        )
    )
    grant = await _approve_first_pending(broker, passkey, duration="1h", scope="host")
    first_decision = await first_task
    assert first_decision.approved is True
    assert grant.scope_type == "host"
    assert grant.scope_value == "host_alpha"

    # Second call from a DIFFERENT session on the SAME host passes immediately with no card.
    second_decision = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_2",
        host_id="host_alpha",
        harness="codex",
        reason="review ticket",
        timeout_seconds=0.05,
    )
    assert second_decision.approved is True
    assert second_decision.status == "granted"
    assert broker.list_pending("alice") == []

    # Call from a DIFFERENT host is NOT covered -> parks and times out.
    other_host = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_3",
        host_id="host_beta",
        harness="claude",
        reason="review ticket",
        timeout_seconds=0.05,
    )
    assert other_host.approved is False
    assert other_host.status == "timed_out"

    # Advance past 1 hour expiry -> grant no longer matches, refuses on timeout.
    clock.advance(3601)
    after_expiry = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_2",
        host_id="host_alpha",
        harness="claude",
        reason="review ticket",
        timeout_seconds=0.05,
    )
    assert after_expiry.approved is False
    assert after_expiry.status == "timed_out"


async def test_pattern_matching(tmp_path) -> None:
    """Trailing '*' matches by prefix; '*' anywhere else is rejected at grant creation."""
    assert validate_target_pattern("tracker__read_ticket") == "tracker__read_ticket"
    assert validate_target_pattern("tracker__*") == "tracker__*"
    assert target_matches_pattern("tracker__read_ticket", "tracker__*")
    assert target_matches_pattern("tracker__delete_ticket", "tracker__*")
    assert not target_matches_pattern("other__read_ticket", "tracker__*")
    assert target_matches_pattern("tracker__read_ticket", "tracker__read_ticket")
    assert not target_matches_pattern("tracker__read_ticket_extra", "tracker__read_ticket")

    for bad_pattern in ("*read_ticket", "tracker__*ticket", "tracker__**", "a*b*"):
        with pytest.raises(ValueError, match="end"):
            validate_target_pattern(bad_pattern)

    # Lasting sudo grants reject wildcards (must be exact command).
    with pytest.raises(ValueError, match="sudo"):
        validate_grant_parameters(
            action_kind="sudo",
            target="apt update",
            target_pattern="apt *",
            duration="1h",
            scope_type="host",
            scope_value="host_alpha",
        )

    # End-to-end broker check: prefix grant matches sibling tools; invalid '*' is rejected.
    broker, passkey, _clock = _make_broker(tmp_path)
    task = asyncio.create_task(
        broker.request_approval(
            user_id="alice",
            action_kind="mcp_tool",
            target="tracker__read_ticket",
            session_id="sess_1",
            host_id="host_alpha",
            harness="claude",
            reason="review",
            timeout_seconds=5.0,
        )
    )
    # Wait for pending request, then confirm bad pattern is rejected at challenge creation.
    for _ in range(50):
        if broker.list_pending("alice"):
            break
        await asyncio.sleep(0.005)
    req = broker.list_pending("alice")[0]
    with pytest.raises(ApprovalInvalidInputError):
        broker.begin_approve_challenge(
            request_id=req.id,
            user_id="alice",
            duration="1h",
            scope="session",
            target_pattern="tracker__*ticket",
            origin=_ORIGIN,
            rp_id=_RP_ID,
        )

    # Approve with valid trailing '*' prefix pattern.
    await _approve_first_pending(
        broker, passkey, duration="1h", scope="session", target_pattern="tracker__*"
    )
    assert (await task).approved is True

    # Sibling tool under tracker__* passes with no card; other service is refused.
    sibling = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__delete_ticket",
        session_id="sess_1",
        host_id="host_alpha",
        harness="claude",
        reason="delete",
        timeout_seconds=0.05,
    )
    assert sibling.approved is True
    assert sibling.status == "granted"

    other_service = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="billing__charge",
        session_id="sess_1",
        host_id="host_alpha",
        harness="claude",
        reason="charge",
        timeout_seconds=0.05,
    )
    assert other_service.approved is False


async def test_revoke(tmp_path) -> None:
    """Revoking a grant takes effect immediately on the very next call."""
    broker, passkey, _clock = _make_broker(tmp_path)
    task = asyncio.create_task(
        broker.request_approval(
            user_id="alice",
            action_kind="mcp_tool",
            target="tracker__read_ticket",
            session_id="sess_1",
            host_id="host_alpha",
            harness="claude",
            reason="review",
            timeout_seconds=5.0,
        )
    )
    grant = await _approve_first_pending(
        broker, passkey, duration="until_revoked", scope="everywhere"
    )
    assert (await task).approved is True

    # Covered before revoke.
    before = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_2",
        host_id="host_beta",
        harness="claude",
        reason="review",
        timeout_seconds=0.05,
    )
    assert before.approved is True
    assert before.status == "granted"

    # Revoke (requires no passkey) -> next call is refused.
    broker.revoke_grant(grant.id, "alice")
    assert broker.list_live_grants("alice") == []
    after = await broker.request_approval(
        user_id="alice",
        action_kind="mcp_tool",
        target="tracker__read_ticket",
        session_id="sess_2",
        host_id="host_beta",
        harness="claude",
        reason="review",
        timeout_seconds=0.05,
    )
    assert after.approved is False
    assert after.status == "timed_out"


async def test_signature(tmp_path) -> None:
    """Grant signature verifies with the published public key and fails after any mutation."""
    broker, passkey, clock = _make_broker(tmp_path)
    db_uri = f"sqlite:///{tmp_path / 'sig_app.db'}"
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

    task = asyncio.create_task(
        broker.request_approval(
            user_id="alice",
            action_kind="mcp_tool",
            target="tracker__read_ticket",
            session_id="sess_1",
            host_id="host_alpha",
            harness="claude",
            reason="review",
            timeout_seconds=5.0,
        )
    )
    grant = await _approve_first_pending(broker, passkey, duration="1h", scope="host")
    assert (await task).approved is True

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
        key_resp = await client.get("/v1/approvals/public-key")
        assert key_resp.status_code == 200
        key_data = key_resp.json()
        assert key_data["alg"] == "EdDSA"
        jwk = key_data["keys"][0]
        pem = key_data["public_key_pem"]

    # Valid signature verifies against both published JWK and PEM.
    claims_jwk = verify_grant_token(grant.signed_token, jwk, now=clock())
    claims_pem = verify_grant_token(grant.signed_token, pem, now=clock())
    assert claims_jwk == claims_pem
    assert claims_jwk["jti"] == grant.id
    assert claims_jwk["sub"] == "alice"
    assert claims_jwk["act"] == "mcp_tool"
    assert claims_jwk["tgt"] == "tracker__read_ticket"
    assert claims_jwk["scp"] == "host"
    assert claims_jwk["scv"] == "host_alpha"

    # Tampering with ANY field in the payload invalidates the EdDSA signature.
    header_b64, payload_b64, sig_b64 = grant.signed_token.split(".")
    pad = "=" * (-len(payload_b64) % 4)
    original_payload = json.loads(base64.urlsafe_b64decode(payload_b64 + pad))
    mutations = [
        ("tgt", "tracker__*"),
        ("scp", "everywhere"),
        ("scv", "host_other"),
        ("act", "sudo"),
        ("sub", "mallory"),
        ("dur", "until_revoked"),
        ("exp", original_payload["exp"] + 86400),
    ]
    for field_name, mutated_value in mutations:
        tampered = {**original_payload, field_name: mutated_value}
        tampered_b64 = (
            base64.urlsafe_b64encode(json.dumps(tampered, separators=(",", ":")).encode("utf-8"))
            .rstrip(b"=")
            .decode("ascii")
        )
        forged_token = f"{header_b64}.{tampered_b64}.{sig_b64}"
        with pytest.raises(jwt.InvalidSignatureError):
            verify_grant_token(forged_token, jwk, now=clock())


async def test_default_signing_key_persists_across_app_restarts(tmp_path, monkeypatch) -> None:
    """Two server starts on one data dir keep the same signing key id, with no explicit key dir."""
    data_dir = tmp_path / "data"
    monkeypatch.delenv("OMNIGENT_APPROVAL_SIGNING_KEY", raising=False)
    monkeypatch.delenv("OMNIGENT_ADMIN_CREDENTIALS_PATH", raising=False)
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(data_dir))

    async def start_and_read_kid() -> str:
        db_uri = f"sqlite:///{tmp_path / 'restart.db'}"
        artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
        app = create_app(
            agent_store=SqlAlchemyAgentStore(db_uri),
            file_store=SqlAlchemyFileStore(db_uri),
            conversation_store=SqlAlchemyConversationStore(db_uri),
            artifact_store=artifact_store,
            agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
            auth_provider=None,
            approval_store=SqlAlchemyApprovalStore(db_uri),
            feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
            response = await client.get("/v1/approvals/public-key")
        assert response.status_code == 200
        return response.json()["kid"]

    first_kid = await start_and_read_kid()
    key_path = data_dir / "approval-signing-key.pem"
    assert key_path.is_file()
    assert key_path.stat().st_mode & 0o777 == 0o600

    assert await start_and_read_kid() == first_kid
