"""Server integration tests for sudo approval broker requests, osudo tokens, and lasting grants."""

from __future__ import annotations

import asyncio
import secrets
import uuid

import httpx
import pytest

from omnigent.host.osudo.constants import OSUDO_HOST_ID_HEADER, OSUDO_TOKEN_HEADER
from omnigent.host.osudo.security import verify_sudo_grant_offline
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_signing import GrantSigner
from omnigent.server.auth import LEVEL_OWNER, UnifiedAuthProvider
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.passwords import hash_password
from omnigent.server.webauthn_service import WebAuthnService
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.approval_store import SqlAlchemyApprovalStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.polling import poll_until_async
from tests.server._webauthn_test_helper import VirtualPasskey

pytestmark = pytest.mark.asyncio

_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"
_PASSWORD = "correct-horse-battery-staple"


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch):
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)


def _build_app(tmp_path):
    db_uri = f"sqlite:///{tmp_path / 'sudo_broker.db'}"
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
    host_store = HostStore(db_uri)
    signer = GrantSigner()
    webauthn_svc = WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID)
    broker = ApprovalBroker(
        approval_store,
        signer,
        webauthn_svc,
        default_timeout_seconds=10.0,
    )

    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversation_store = SqlAlchemyConversationStore(db_uri)
    permission_store = SqlAlchemyPermissionStore(db_uri)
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
        host_store=host_store,
        permission_store=permission_store,
        auth_provider=auth_provider,
        account_store=account_store,
        approval_broker=broker,
        feature_flags=FeatureFlags(frozenset({Feature.APPROVAL_BROKER})),
    )
    app.state.test_conversation_store = conversation_store
    app.state.test_permission_store = permission_store

    _pw_hash, generation = account_store.login_snapshot("alice")
    owner_cookie = mint_session_cookie(
        "alice", cookie_secret, 8, "accounts", account_generation=generation
    )
    owner_headers = {
        "Origin": _ORIGIN,
        "Cookie": f"{accounts_cfg.session_cookie_name}={owner_cookie}",
    }
    return app, broker, host_store, owner_headers


async def _enrol_passkey(
    client: httpx.AsyncClient, owner_headers: dict[str, str]
) -> VirtualPasskey:
    passkey = VirtualPasskey(name="Owner Key")
    begin = await client.post(
        "/v1/passkeys/enrol/begin",
        json={"name": "Owner Key", "password": _PASSWORD},
        headers=owner_headers,
    )
    assert begin.status_code == 200, begin.text
    challenge_id = begin.json()["challenge_id"]
    options = begin.json()["options"]
    cred = passkey.register(options, origin=_ORIGIN)
    finish = await client.post(
        "/v1/passkeys/enrol/finish",
        json={"challenge_id": challenge_id, "name": "Owner Key", "credential": cred},
        headers=owner_headers,
    )
    assert finish.status_code == 200, finish.text
    return passkey


async def test_osudo_token_least_privilege_and_tunnel_isolation(tmp_path) -> None:
    app, broker, host_store, owner_headers = _build_app(tmp_path)
    host_id = uuid.uuid4().hex
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
        # Mint normal host tunnel token AND separate osudo token.
        tunnel_resp = await client.post(
            f"/v1/hosts/{host_id}/token",
            json={"name": "example-host"},
            headers=owner_headers,
        )
        assert tunnel_resp.status_code == 200
        tunnel_token = tunnel_resp.json()["token"]

        osudo_resp = await client.post(
            f"/v1/hosts/{host_id}/osudo-token",
            json={"name": "example-host"},
            headers=owner_headers,
        )
        assert osudo_resp.status_code == 200
        osudo_token = osudo_resp.json()["token"]
        assert osudo_token != tunnel_token

        # Tunnel token remains valid after minting and revoking osudo token.
        assert host_store.resolve_tunnel_token(host_id, tunnel_token) is not None
        assert host_store.resolve_osudo_token(host_id, osudo_token) is not None
        assert host_store.resolve_osudo_token(host_id, tunnel_token) is None

        osudo_headers = {
            "Origin": _ORIGIN,
            OSUDO_HOST_ID_HEADER: host_id,
            OSUDO_TOKEN_HEADER: osudo_token,
        }

        # Public key & submit endpoints accept osudo token (no_passkey when the owner
        # has no step-up method: no passkey, and the account password turned off here).
        broker.configure_step_up()
        pub = await client.get("/v1/approvals/public-key", headers=osudo_headers)
        assert pub.status_code == 200

        submit = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": ["/usr/bin/systemctl", "status", "nginx"],
                "cwd": "/srv/app",
                "unattributed": True,
            },
            headers=osudo_headers,
        )
        assert submit.status_code == 200
        assert submit.json()["status"] == "no_passkey"

        # osudo token CANNOT list pending requests, approve, deny, list grants, or access hosts.
        for method, path, body in [
            ("GET", "/v1/approvals/requests", None),
            ("POST", "/v1/approvals/requests/apr_fake/approve", {}),
            ("POST", "/v1/approvals/requests/apr_fake/deny", {}),
            ("GET", "/v1/approvals/grants", None),
            ("GET", "/v1/hosts", None),
        ]:
            resp = await client.request(method, path, json=body, headers=osudo_headers)
            assert resp.status_code in (401, 403), f"{method} {path} returned {resp.status_code}"

        # Revoking osudo token invalidates it without disturbing the tunnel token.
        del_resp = await client.delete(f"/v1/hosts/{host_id}/osudo-token", headers=owner_headers)
        assert del_resp.status_code == 200
        assert host_store.resolve_osudo_token(host_id, osudo_token) is None
        assert host_store.resolve_tunnel_token(host_id, tunnel_token) is not None


async def test_sudo_passkey_flow_lasting_grant_and_writable_restrictions(tmp_path) -> None:
    app, broker, _host_store, owner_headers = _build_app(tmp_path)
    host_id = uuid.uuid4().hex
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
        passkey = await _enrol_passkey(client, owner_headers)
        osudo_resp = await client.post(
            f"/v1/hosts/{host_id}/osudo-token",
            json={"name": "example-host"},
            headers=owner_headers,
        )
        osudo_token = osudo_resp.json()["token"]
        osudo_headers = {
            "Origin": _ORIGIN,
            OSUDO_HOST_ID_HEADER: host_id,
            OSUDO_TOKEN_HEADER: osudo_token,
        }

        argv = ["/usr/bin/systemctl", "status", "nginx"]
        cwd = "/srv/app"
        nonce = secrets.token_hex(16)
        sha = "b" * 64

        # 1. Submit sudo request -> 202 pending.
        submit = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "caller_uid": 1000,
                "caller_pid": 4321,
                "unattributed": True,
                "request_nonce": nonce,
                "argv0_sha256": sha,
            },
            headers=osudo_headers,
        )
        assert submit.status_code == 202, submit.text
        req_id = submit.json()["request_id"]

        # Inbox card exposes exec_constraints and omits "everywhere" scope.
        pending = (await client.get("/v1/approvals/requests", headers=owner_headers)).json()[
            "data"
        ]
        assert len(pending) == 1
        card = pending[0]
        assert card["id"] == req_id
        assert card["action_kind"] == "sudo"
        assert card["host_id"] == host_id
        # The card carries the host's human-readable name beside the raw id.
        assert card["host_name"] == "example-host"
        assert card["exec_constraints"]["argv"] == argv
        assert card["exec_constraints"]["cwd"] == cwd
        assert "everywhere" not in card["available_scopes"]
        assert card["available_scopes"] == ["host"]

        # Everywhere scope and wildcard override are rejected.
        bad_scope = await client.post(
            f"/v1/approvals/requests/{req_id}/challenge",
            json={"duration": "1h", "scope": "everywhere"},
            headers=owner_headers,
        )
        assert bad_scope.status_code == 400
        bad_wild = await client.post(
            f"/v1/approvals/requests/{req_id}/challenge",
            json={"duration": "1h", "scope": "host", "target_pattern": "/usr/bin/systemctl *"},
            headers=owner_headers,
        )
        assert bad_wild.status_code == 400

        # Approve for 1h on this host while wait_for_request is polling.
        wait_task = asyncio.create_task(
            client.get(
                f"/v1/approvals/requests/{req_id}/wait",
                params={"timeout": 5.0},
                headers=osudo_headers,
            )
        )
        await poll_until_async(
            lambda: bool(broker._pending[req_id].future._callbacks),
            timeout_s=5.0,
            interval_s=0.01,
        )

        chal = await client.post(
            f"/v1/approvals/requests/{req_id}/challenge",
            json={"duration": "1h", "scope": "host"},
            headers=owner_headers,
        )
        assert chal.status_code == 200, chal.text
        assertion = passkey.authenticate(chal.json()["options"], origin=_ORIGIN)
        appr = await client.post(
            f"/v1/approvals/requests/{req_id}/approve",
            json={
                "challenge_id": chal.json()["challenge_id"],
                "duration": "1h",
                "scope": "host",
                "credential": assertion,
            },
            headers=owner_headers,
        )
        assert appr.status_code == 200, appr.text

        wait_resp = await wait_task
        assert wait_resp.status_code == 200
        wait_data = wait_resp.json()
        assert wait_data["status"] == "approved"
        assert wait_data["approved"] is True
        signed_token = wait_data["grant"]["signed_token"]

        # Verify grant offline using the server's published public key.
        pub_jwk = (await client.get("/v1/approvals/public-key")).json()["keys"][0]
        claims = verify_sudo_grant_offline(
            signed_token,
            public_key=pub_jwk,
            pinned_kid=broker.signer.kid,
            expected_host_id=host_id,
            expected_argv=argv,
            expected_cwd=cwd,
            expected_caller_uid=1000,
            expected_argv0_sha256=sha,
        )
        assert claims["dur"] == "1h"
        assert claims["scp"] == "host"
        assert claims["cuid"] == 1000

        # 2. Second identical (argv, cwd, host_id, cuid) call returns 200 granted immediately!
        repeat = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "caller_uid": 1000,
                "unattributed": True,
            },
            headers=osudo_headers,
        )
        assert repeat.status_code == 200
        assert repeat.json()["status"] == "granted"
        assert repeat.json()["approved"] is True

        # 2b. Different caller_uid does NOT match the lasting grant (202 pending).
        diff_uid = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "caller_uid": 1001,
                "unattributed": True,
            },
            headers=osudo_headers,
        )
        assert diff_uid.status_code == 202
        await client.post(
            f"/v1/approvals/requests/{diff_uid.json()['request_id']}/cancel",
            headers=osudo_headers,
        )

        # 3. Different cwd or different argv does NOT match the lasting grant (202 pending).
        diff_cwd = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": "/tmp",
                "caller_uid": 1000,
                "unattributed": True,
            },
            headers=osudo_headers,
        )
        assert diff_cwd.status_code == 202
        # Cancel clears the Inbox card immediately.
        cancel = await client.post(
            f"/v1/approvals/requests/{diff_cwd.json()['request_id']}/cancel",
            json={"reason": "Caller interrupted"},
            headers=osudo_headers,
        )
        assert cancel.status_code == 200
        assert cancel.json()["cancelled"] is True
        assert (await client.get("/v1/approvals/requests", headers=owner_headers)).json()[
            "data"
        ] == []

        # 4. Revoking the grant immediately blocks reuse.
        grant_id = appr.json()["grant"]["id"]
        rev = await client.delete(f"/v1/approvals/grants/{grant_id}", headers=owner_headers)
        assert rev.status_code == 200
        after_revoke = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "caller_uid": 1000,
                "unattributed": True,
            },
            headers=osudo_headers,
        )
        assert after_revoke.status_code == 202
        await client.post(
            f"/v1/approvals/requests/{after_revoke.json()['request_id']}/cancel",
            headers=osudo_headers,
        )

        # 5. Agent-writable path warning restricts available_durations to ["once"] and blocks 1h.
        writable_req = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": ["/tmp/agent-script.sh"],
                "cwd": "/tmp",
                "caller_uid": 1000,
                "unattributed": True,
                "risk_warnings": [
                    {
                        "code": "writable_executable",
                        "severity": "high",
                        "message": "Target executable is writable by caller",
                        "path": "/tmp/agent-script.sh",
                    }
                ],
            },
            headers=osudo_headers,
        )
        assert writable_req.status_code == 202
        w_id = writable_req.json()["request_id"]
        w_card = (await client.get("/v1/approvals/requests", headers=owner_headers)).json()[
            "data"
        ][0]
        assert w_card["available_durations"] == ["once"]
        assert len(w_card["risk_warnings"]) == 1

        bad_dur = await client.post(
            f"/v1/approvals/requests/{w_id}/challenge",
            json={"duration": "1h", "scope": "host"},
            headers=owner_headers,
        )
        assert bad_dur.status_code == 400


async def test_advisory_session_attribution_cannot_unlock_session_grant_or_widen_scope(
    tmp_path,
) -> None:
    app, _broker, _host_store, owner_headers = _build_app(tmp_path)
    host_id = uuid.uuid4().hex
    conv = app.state.test_conversation_store.create_conversation(
        host_id=host_id, workspace="/srv/app"
    )
    app.state.test_permission_store.grant("alice", conv.id, LEVEL_OWNER)
    victim_session_id = conv.id

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url=_ORIGIN) as client:
        passkey = await _enrol_passkey(client, owner_headers)
        osudo_resp = await client.post(
            f"/v1/hosts/{host_id}/osudo-token",
            json={"name": "example-host"},
            headers=owner_headers,
        )
        osudo_token = osudo_resp.json()["token"]
        osudo_headers = {
            "Origin": _ORIGIN,
            OSUDO_HOST_ID_HEADER: host_id,
            OSUDO_TOKEN_HEADER: osudo_token,
        }

        argv = ["/usr/bin/systemctl", "status", "nginx"]
        cwd = "/srv/app"

        # 1. Verified session attribution (isolated runner UID) can earn a session-scoped 1h grant.
        verified_submit = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "session_id": victim_session_id,
                "session_attribution_verified": True,
                "caller_uid": 1000,
                "caller_pid": 4321,
                "unattributed": False,
            },
            headers=osudo_headers,
        )
        assert verified_submit.status_code == 202, verified_submit.text
        v_req_id = verified_submit.json()["request_id"]
        v_list = (await client.get("/v1/approvals/requests", headers=owner_headers)).json()["data"]
        v_card = v_list[0]
        assert v_card["session_attribution_verified"] is True
        assert v_card["available_scopes"] == ["session", "host"]

        chal = await client.post(
            f"/v1/approvals/requests/{v_req_id}/challenge",
            json={"duration": "1h", "scope": "session"},
            headers=owner_headers,
        )
        assert chal.status_code == 200, chal.text
        assertion = passkey.authenticate(chal.json()["options"], origin=_ORIGIN)
        appr = await client.post(
            f"/v1/approvals/requests/{v_req_id}/approve",
            json={
                "challenge_id": chal.json()["challenge_id"],
                "duration": "1h",
                "scope": "session",
                "credential": assertion,
            },
            headers=owner_headers,
        )
        assert appr.status_code == 200, appr.text

        # 2. Same-UID attacker forges victim_session_id via ~/.omnigent/daemons/*.runners
        # (session_attribution_verified=False): MUST NOT match victim's session-scoped grant!
        forged_submit = await client.post(
            "/v1/approvals/requests",
            json={
                "action_kind": "sudo",
                "argv": argv,
                "cwd": cwd,
                "session_id": victim_session_id,
                "session_attribution_verified": False,
                "caller_uid": 1000,
                "caller_pid": 9999,
                "unattributed": False,
            },
            headers=osudo_headers,
        )
        assert forged_submit.status_code == 202, forged_submit.text
        f_req_id = forged_submit.json()["request_id"]

        # Inbox card keeps session_id as an advisory hint, marks verified=False,
        # and restricts scope to ["host"] only.
        f_list = (await client.get("/v1/approvals/requests", headers=owner_headers)).json()["data"]
        f_card = f_list[0]
        assert f_card["id"] == f_req_id
        assert f_card["session_id"] == victim_session_id
        assert f_card["session_attribution_verified"] is False
        assert f_card["available_scopes"] == ["host"]
        assert f_card["default_scope"] == "host"

        # Requesting scope="session" on an unverified sudo request fails with 400.
        bad_sess = await client.post(
            f"/v1/approvals/requests/{f_req_id}/challenge",
            json={"duration": "1h", "scope": "session"},
            headers=owner_headers,
        )
        assert bad_sess.status_code == 400
        assert "verified session attribution" in bad_sess.json()["detail"].lower()
