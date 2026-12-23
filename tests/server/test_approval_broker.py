"""End-to-end tests for the passkey-enforced approval broker and MCP gateway integration."""

from __future__ import annotations

import asyncio
import secrets
from unittest.mock import AsyncMock

import httpx
import pytest
from mcp.types import CallToolResult, TextContent, Tool

from omnigent.policies.types import PolicyResult
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.approval_broker import (
    ENROLMENT_PAGE_PATH,
    ApprovalBroker,
    PendingApprovalRequest,
)
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.mcp_registry import McpRegistry, McpRegistryConfig, McpService
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.passwords import hash_password
from omnigent.server.routes._sessions import orchestration
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.spec.types import Phase, PolicyAction
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._webauthn_test_helper import VirtualPasskey
from tests.server.helpers import create_test_session
from tests.server.routes.test_sessions_mcp_proxy_policy_retry import _FixedPolicyEngine

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"
_PASSWORD = "correct-horse-battery-staple"  # pragma: allowlist secret


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch):
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)


def _build_gateway_app(
    tmp_path,
    *,
    flag_enabled: bool = True,
    timeout_seconds: float = 5.0,
):
    db_uri = f"sqlite:///{tmp_path / 'broker.db'}"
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
        "alice", password_hash=hash_password(_PASSWORD), is_admin=True
    )
    approval_store = SqlAlchemyApprovalStore(db_uri)
    webauthn_svc = WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID)
    broker = ApprovalBroker(
        approval_store,
        GrantSigner(),
        webauthn_svc,
        default_timeout_seconds=timeout_seconds,
    )

    registry = McpRegistry(
        McpRegistryConfig(
            services=[
                McpService(
                    id="tracker",
                    title="Tracker",
                    url="https://tracker.example.test/mcp",
                    auth="none",
                    tools=["read_ticket", "delete_ticket"],
                )
            ]
        ),
        None,
    )
    backend = AsyncMock()
    backend.list_tools.return_value = [
        Tool(name="read_ticket", inputSchema={"type": "object"}),
        Tool(name="delete_ticket", inputSchema={"type": "object"}),
    ]
    backend.call_tool.return_value = CallToolResult(
        content=[TextContent(type="text", text="ticket-42-result")]
    )

    flags = (
        FeatureFlags(frozenset({Feature.APPROVAL_BROKER}))
        if flag_enabled
        else FeatureFlags(frozenset())
    )
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    from omnigent.runtime import init as init_runtime

    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
    )
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth_provider,
        account_store=account_store,
        mcp_registry=registry,
        approval_broker=broker,
        feature_flags=flags,
    )
    app.state.mcp_gateway_backend = backend

    _pw_hash, generation = account_store.login_snapshot("alice")
    owner_cookie = mint_session_cookie(
        "alice", cookie_secret, 8, "accounts", account_generation=generation
    )
    owner_headers = {
        "Origin": _ORIGIN,
        "Cookie": f"{accounts_cfg.session_cookie_name}={owner_cookie}",
    }
    # Mint a real runner token for the session owner (the exact credential an agent holds).
    from omnigent.db.account_authority import account_authority_scope

    with account_authority_scope("alice", generation):
        runner_token = auth_provider.mint_runner_token("alice", ttl_seconds=600)
    assert runner_token is not None
    runner_headers = {
        "Origin": _ORIGIN,
        "Authorization": f"Bearer {runner_token}",
    }
    return app, broker, backend, owner_headers, runner_headers


def _install_ask_policy(monkeypatch, broker: ApprovalBroker | None = None) -> None:
    """Make every TOOL_CALL ask; when *broker* is given its timeout drives the ask timeout."""
    engine = _FixedPolicyEngine(PolicyResult(action=PolicyAction.ALLOW))

    async def evaluate(session_id, spec, store, conv, ctx):
        if broker is not None:
            # The gateway passes the engine's ask timeout to the broker explicitly.
            engine.ask_timeout = broker.default_timeout_seconds
        if ctx.phase == Phase.TOOL_CALL:
            return engine, PolicyResult(action=PolicyAction.ASK, reason="Sensitive MCP call")
        return engine, PolicyResult(action=PolicyAction.ALLOW)

    monkeypatch.setattr(orchestration, "_evaluate_policy_with_fresh_engine", evaluate)


async def _enrol_passkey(client: httpx.AsyncClient, name: str = "Phone") -> VirtualPasskey:
    begin = await client.post(
        "/v1/passkeys/enrol/begin",
        json={"name": name, "password": _PASSWORD},
    )
    assert begin.status_code == 200, begin.text
    passkey = VirtualPasskey(name=name)
    reg = passkey.register(begin.json()["options"], origin=_ORIGIN)
    finish = await client.post(
        "/v1/passkeys/enrol/finish",
        json={"challenge_id": begin.json()["challenge_id"], "credential": reg},
    )
    assert finish.status_code == 200, finish.text
    return passkey


async def _setup_gateway_session(client: httpx.AsyncClient, *, host_id: str | None = None) -> str:
    session = await create_test_session(client, name="broker-session")
    session_id = session["id"]
    if host_id is not None:
        # Attach host_id directly via store if needed for host-scoped grant tests.
        pass
    attach = await client.post(
        f"/v1/sessions/{session_id}/agent/mcp-servers",
        json={"name": "tracker", "transport": "registry"},
    )
    assert attach.status_code == 200, attach.text
    return session_id


async def _gateway_call(
    client: httpx.AsyncClient,
    session_id: str,
    tool: str = "read_ticket",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    merged = {"X-Omnigent-Session-Id": session_id, **(headers or {})}
    return await client.post(
        "/v1/mcp/tracker",
        headers=merged,
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": tool, "arguments": {"ticket": 42}},
        },
    )


async def _wait_for_pending(client: httpx.AsyncClient, expected: int = 1) -> list[dict]:
    for _ in range(100):
        resp = await client.get("/v1/approvals/requests")
        assert resp.status_code == 200
        data = resp.json()["data"]
        if len(data) >= expected:
            return data
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for {expected} pending approval request(s)")


@pytest.mark.parametrize(
    ("risk_warnings", "durations", "default"),
    [
        ([], ["once", "1h", "until_revoked"], "1h"),
        ([{"code": "writable_executable"}], ["once"], "once"),
    ],
    ids=["no-warning", "writable-path-warning"],
)
async def test_sudo_card_default_duration(
    risk_warnings: list[dict[str, str]], durations: list[str], default: str
) -> None:
    request = PendingApprovalRequest(
        id="req",
        user_id="alice",
        action_kind="sudo",
        target="/usr/bin/true",
        session_id=None,
        host_id="host",
        harness=None,
        reason="",
        arguments_preview="",
        created_at=0,
        expires_at=1,
        future=asyncio.get_running_loop().create_future(),
        risk_warnings=risk_warnings,
    )

    card = request.to_dict()

    assert card["available_durations"] == durations
    assert card["default_duration"] == default


async def test_gateway_call_waits_for_passkey_approval(tmp_path, monkeypatch) -> None:
    """A gated registry MCP call parks until passkey approval, then returns the tool result."""
    app, _broker, backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        passkey = await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        # Agent invokes the gated MCP tool using its runner token.
        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        assert len(pending) == 1
        req = pending[0]
        assert req["target"] == "tracker__read_ticket"
        assert req["session_id"] == session_id
        # Tool has NOT executed while parked.
        backend.call_tool.assert_not_awaited()

        # Owner fetches challenge, signs with passkey, and approves.
        ch_resp = await client.post(
            f"/v1/approvals/requests/{req['id']}/challenge",
            json={"duration": "once", "scope": "session"},
        )
        assert ch_resp.status_code == 200, ch_resp.text
        assertion = passkey.authenticate(ch_resp.json()["options"], origin=_ORIGIN)
        approve_resp = await client.post(
            f"/v1/approvals/requests/{req['id']}/approve",
            json={
                "challenge_id": ch_resp.json()["challenge_id"],
                "duration": "once",
                "scope": "session",
                "credential": assertion,
            },
        )
        assert approve_resp.status_code == 200, approve_resp.text

        # Parked MCP call completes and returns the upstream tool result.
        rpc_resp = await call_task
        assert rpc_resp.status_code == 200
        assert rpc_resp.json()["result"]["content"][0]["text"] == "ticket-42-result"
        backend.call_tool.assert_awaited_once()

        # Audit log recorded request_created, approved, and grant_used.
        audit = await client.get("/v1/approvals/audit")
        event_types = {e["event_type"] for e in audit.json()["data"]}
        assert {"request_created", "approved", "grant_used"} <= event_types


async def test_deny_and_timeout_refuse(tmp_path, monkeypatch) -> None:
    """A gated MCP call is refused when denied by the owner and when the request times out."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(
        tmp_path, timeout_seconds=5.0
    )
    _install_ask_policy(monkeypatch, broker)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        # 1. Owner denies (no passkey needed) -> call returns error, tool never runs.
        deny_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        deny_resp = await client.post(
            f"/v1/approvals/requests/{pending[0]['id']}/deny",
            json={"reason": "Not now"},
        )
        assert deny_resp.status_code == 200
        rpc_denied = await deny_task
        assert "Not now" in rpc_denied.json()["error"]["message"]
        backend.call_tool.assert_not_awaited()

        # 2. Request times out -> call returns timeout error, tool never runs.
        broker.default_timeout_seconds = 0.08
        rpc_timed_out = await _gateway_call(client, session_id, headers=runner_headers)
        assert "timed out" in rpc_timed_out.json()["error"]["message"].lower()
        backend.call_tool.assert_not_awaited()


async def test_owner_token_alone_cannot_approve(tmp_path, monkeypatch) -> None:
    """An approve call authenticated only by the owner's runner token with no passkey fails 403."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        req_id = pending[0]["id"]

        # Runner tries to self-approve using the session owner's bearer token and no assertion.
        async with httpx.AsyncClient(
            transport=transport, base_url=_ORIGIN, headers=runner_headers
        ) as runner_client:
            attempt_empty = await runner_client.post(
                f"/v1/approvals/requests/{req_id}/approve",
                json={"duration": "until_revoked", "scope": "everywhere"},
            )
            assert attempt_empty.status_code == 403

            attempt_fake = await runner_client.post(
                f"/v1/approvals/requests/{req_id}/approve",
                json={
                    "challenge_id": "ach_forged",
                    "duration": "once",
                    "scope": "session",
                    "credential": {"id": "fake", "response": {}},
                },
            )
            assert attempt_fake.status_code == 403

        # No grant was created and the request is still pending.
        assert broker.list_live_grants("alice") == []
        assert len(broker.list_pending("alice")) == 1
        backend.call_tool.assert_not_awaited()

        # Cleanly deny to finish the parked call.
        await client.post(f"/v1/approvals/requests/{req_id}/deny")
        await call_task


async def test_assertion_is_bound_to_the_card(tmp_path, monkeypatch) -> None:
    """An assertion signed for one request fails on another request or wider scope/duration."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        passkey = await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        call_a = asyncio.create_task(
            _gateway_call(client, session_id, tool="read_ticket", headers=runner_headers)
        )
        call_b = asyncio.create_task(
            _gateway_call(client, session_id, tool="delete_ticket", headers=runner_headers)
        )
        pending = await _wait_for_pending(client, expected=2)
        req_a = next(r for r in pending if r["target"] == "tracker__read_ticket")
        req_b = next(r for r in pending if r["target"] == "tracker__delete_ticket")

        # 1. Challenge issued for req_a (once, session); replayed against req_b -> 403.
        ch1 = await client.post(
            f"/v1/approvals/requests/{req_a['id']}/challenge",
            json={"duration": "once", "scope": "session"},
        )
        assert ch1.status_code == 200
        assertion1 = passkey.authenticate(ch1.json()["options"], origin=_ORIGIN)
        replay_other_req = await client.post(
            f"/v1/approvals/requests/{req_b['id']}/approve",
            json={
                "challenge_id": ch1.json()["challenge_id"],
                "duration": "once",
                "scope": "session",
                "credential": assertion1,
            },
        )
        assert replay_other_req.status_code == 403

        # 2. Challenge issued for req_a (once, session); submitted with wider duration -> 403.
        ch2 = await client.post(
            f"/v1/approvals/requests/{req_a['id']}/challenge",
            json={"duration": "once", "scope": "session"},
        )
        assert ch2.status_code == 200
        assertion2 = passkey.authenticate(ch2.json()["options"], origin=_ORIGIN)
        wider_duration = await client.post(
            f"/v1/approvals/requests/{req_a['id']}/approve",
            json={
                "challenge_id": ch2.json()["challenge_id"],
                "duration": "until_revoked",
                "scope": "session",
                "credential": assertion2,
            },
        )
        assert wider_duration.status_code == 403

        # 3. Challenge issued for req_a (once, session); submitted with wider scope -> 403.
        ch3 = await client.post(
            f"/v1/approvals/requests/{req_a['id']}/challenge",
            json={"duration": "once", "scope": "session"},
        )
        assert ch3.status_code == 200
        assertion3 = passkey.authenticate(ch3.json()["options"], origin=_ORIGIN)
        wider_scope = await client.post(
            f"/v1/approvals/requests/{req_a['id']}/approve",
            json={
                "challenge_id": ch3.json()["challenge_id"],
                "duration": "once",
                "scope": "everywhere",
                "credential": assertion3,
            },
        )
        assert wider_scope.status_code == 403

        assert broker.list_live_grants("alice") == []
        backend.call_tool.assert_not_awaited()

        await client.post(f"/v1/approvals/requests/{req_a['id']}/deny")
        await client.post(f"/v1/approvals/requests/{req_b['id']}/deny")
        await asyncio.gather(call_a, call_b)


async def test_no_passkey_fails_closed(tmp_path, monkeypatch) -> None:
    """With no step-up method at all (no passkey, password or OIDC), a gated call fails closed."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(tmp_path)
    # Take away the account-password step-up the accounts app offers by default.
    broker.configure_step_up()
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        session_id = await _setup_gateway_session(client)
        resp = await _gateway_call(client, session_id, headers=runner_headers)
        assert resp.status_code == 200
        err_msg = resp.json()["error"]["message"]
        assert "no passkey" in err_msg.lower()
        assert ENROLMENT_PAGE_PATH in err_msg
        backend.call_tool.assert_not_awaited()


async def test_flag_off_keeps_today(tmp_path, monkeypatch) -> None:
    """With the flag off, ASK on a registry MCP call raises the existing elicitation flow."""
    app, _broker, backend, owner_headers, _runner_headers = _build_gateway_app(
        tmp_path, flag_enabled=False
    )
    _install_ask_policy(monkeypatch)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        # Broker and passkeys routes stay 404 while flag is off.
        assert (await client.get("/v1/passkeys")).status_code == 404
        assert (await client.get("/v1/approvals/requests")).status_code == 404
        assert (await client.get("/v1/approvals/grants")).status_code == 404

        session_id = await _setup_gateway_session(client)
        resp = await _gateway_call(client, session_id)
        assert resp.status_code == 200
        result = resp.json()["result"]
        assert result["resultType"] == "input_required"
        eid = next(iter(result["inputRequests"]))
        orchestration._pending_policy_ask_writes.pop(eid, None)
        backend.call_tool.assert_not_awaited()


async def test_timeout_vs_approve_race_does_not_mint_grant(tmp_path, monkeypatch) -> None:
    """An approve overlapping a request timeout returns 410 and never persists a grant."""
    import threading

    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(
        tmp_path, timeout_seconds=0.15
    )
    _install_ask_policy(monkeypatch, broker)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        passkey = await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        req_id = pending[0]["id"]

        ch_resp = await client.post(
            f"/v1/approvals/requests/{req_id}/challenge",
            json={"duration": "until_revoked", "scope": "everywhere"},
        )
        assert ch_resp.status_code == 200, ch_resp.text
        assertion = passkey.authenticate(ch_resp.json()["options"], origin=_ORIGIN)

        # Pause complete_approve mid-flight inside WebAuthn verification until timeout wins.
        entered_verify = threading.Event()
        release_verify = threading.Event()
        real_verify = broker.webauthn.verify_authentication

        def paused_verify(*args, **kwargs):
            entered_verify.set()
            assert release_verify.wait(timeout=5.0)
            return real_verify(*args, **kwargs)

        monkeypatch.setattr(broker.webauthn, "verify_authentication", paused_verify)

        approve_task = asyncio.create_task(
            client.post(
                f"/v1/approvals/requests/{req_id}/approve",
                json={
                    "challenge_id": ch_resp.json()["challenge_id"],
                    "duration": "until_revoked",
                    "scope": "everywhere",
                    "credential": assertion,
                },
            )
        )
        await asyncio.to_thread(entered_verify.wait, 5.0)
        assert entered_verify.is_set()

        # Wait for the parked MCP call to time out first, then let approve finish verifying.
        rpc_timed_out = await call_task
        assert "timed out" in rpc_timed_out.json()["error"]["message"].lower()
        release_verify.set()

        approve_resp = await approve_task
        assert approve_resp.status_code == 410, approve_resp.text
        assert broker.list_live_grants("alice") == []
        assert broker.store.list_live_grants("alice", now=broker.now()) == []
        backend.call_tool.assert_not_awaited()

        audit = await client.get("/v1/approvals/audit")
        event_types = {e["event_type"] for e in audit.json()["data"]}
        assert "timed_out" in event_types
        assert "approved" not in event_types


async def test_deny_vs_approve_race_does_not_mint_grant(tmp_path, monkeypatch) -> None:
    """An approve overlapping or following a deny returns 409 and never persists a grant."""
    app, broker, backend, owner_headers, runner_headers = _build_gateway_app(
        tmp_path, timeout_seconds=5.0
    )
    _install_ask_policy(monkeypatch, broker)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(
        transport=transport, base_url=_ORIGIN, headers=owner_headers
    ) as client:
        passkey = await _enrol_passkey(client)
        session_id = await _setup_gateway_session(client)

        call_task = asyncio.create_task(_gateway_call(client, session_id, headers=runner_headers))
        pending = await _wait_for_pending(client)
        req_id = pending[0]["id"]

        ch_resp = await client.post(
            f"/v1/approvals/requests/{req_id}/challenge",
            json={"duration": "1h", "scope": "everywhere"},
        )
        assert ch_resp.status_code == 200, ch_resp.text
        assertion = passkey.authenticate(ch_resp.json()["options"], origin=_ORIGIN)

        deny_resp = await client.post(
            f"/v1/approvals/requests/{req_id}/deny",
            json={"reason": "Rejected"},
        )
        assert deny_resp.status_code == 200
        rpc_denied = await call_task
        assert "Rejected" in rpc_denied.json()["error"]["message"]

        approve_resp = await client.post(
            f"/v1/approvals/requests/{req_id}/approve",
            json={
                "challenge_id": ch_resp.json()["challenge_id"],
                "duration": "1h",
                "scope": "everywhere",
                "credential": assertion,
            },
        )
        assert approve_resp.status_code == 409, approve_resp.text
        assert broker.list_live_grants("alice") == []
        assert broker.store.list_live_grants("alice", now=broker.now()) == []
        backend.call_tool.assert_not_awaited()
