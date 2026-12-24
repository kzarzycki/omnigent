"""Egress ask-owner on the approval broker: canonical targets, cards, grants and fail-closed rules.

A sandboxed session's egress proxy submits a request no rule allows with the owner's runner
token. The card defaults to one hour for this session, offers the exact request or the whole
host for the *same method*, and only a step-up approval mints a grant.
"""

from __future__ import annotations

import contextlib
import secrets

import httpx
import pytest

from omnigent.db.account_authority import account_authority_scope
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.approval_broker import ApprovalBroker
from omnigent.server.approval_matching import canonical_egress_target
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
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests.server._reauth_test_helper import approval, reauth_proof
from tests.server.helpers import create_test_session

_ORIGIN = "https://omnigent.example.test"
_RP_ID = "omnigent.example.test"
_PASSWORD = "correct-horse-battery-staple"  # pragma: allowlist secret
_SUBMIT = "/v1/approvals/egress-requests"


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch):
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)


# ── canonical targets ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("method", "host", "path", "target", "exact_only"),
    [
        ("get", "API.GitHub.com", "/repos/x/y", "GET api.github.com/repos/x/y", False),
        ("GET", "a.test", "/p?q=1#frag", "GET a.test/p", False),
        ("GET", "a.test", "", "GET a.test/", False),
        ("GET", "a.test", "/a/./b/../c", "GET a.test/a/c", False),
        ("GET", "a.test", "/a/b/..", "GET a.test/a/", False),
        ("GET", "a.test.", "/x", "GET a.test/x", False),
        # Encoded separators and dots can be asked exactly but never match a wildcard grant.
        ("GET", "a.test", "/a/..%2fb", "GET a.test/a/..%2fb", True),
        ("GET", "a.test", "/a/%2E%2e/b", "GET a.test/a/%2E%2e/b", True),
        ("GET", "a.test", "/a%2Fb", "GET a.test/a%2Fb", True),
        # A literal star would read as a wildcard, so it is escaped and exact-only.
        ("GET", "a.test", "/a*b", "GET a.test/a%2Ab", True),
    ],
)
def test_canonical_egress_target(method, host, path, target, exact_only) -> None:
    result = canonical_egress_target(method, host, path)
    assert result.target == target
    assert result.exact_only is exact_only
    assert result.host_wildcard == f"{method.upper()} {host.lower().rstrip('.')}/*"


@pytest.mark.parametrize(
    ("method", "host", "path"),
    [
        ("G ET", "a.test", "/"),
        ("GET", "a.test/evil", "/"),
        ("GET", "a b.test", "/"),
        ("GET", "a.test", "/a b"),
        ("GET", "a.test", "/a\nb"),
        ("GET", "a.test", "/" + "x" * 600),
    ],
)
def test_canonical_egress_target_rejects_malformed(method, host, path) -> None:
    with pytest.raises(ValueError):
        canonical_egress_target(method, host, path)


# ── app harness ─────────────────────────────────────────────────


def _build_app(
    tmp_path, *, egress: bool = True, broker_on: bool = True, timeout_seconds: float = 5.0
):
    db_uri = f"sqlite:///{tmp_path / 'egress.db'}"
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
    for user in ("alice", "mallory"):
        account_store.create_user_with_password(
            user, password_hash=hash_password(_PASSWORD), is_admin=True
        )
    permission_store = SqlAlchemyPermissionStore(db_uri)
    broker = ApprovalBroker(
        SqlAlchemyApprovalStore(db_uri),
        GrantSigner(),
        WebAuthnService(origin=_ORIGIN, rp_id=_RP_ID),
        default_timeout_seconds=timeout_seconds,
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
    features = ({Feature.APPROVAL_BROKER} if broker_on else set()) | (
        {Feature.EGRESS_ASK_OWNER} if egress else set()
    )
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        permission_store=permission_store,
        auth_provider=auth_provider,
        account_store=account_store,
        approval_broker=broker,
        feature_flags=FeatureFlags(frozenset(features)),
    )
    app.state.test_conversation_store = conversation_store
    app.state.test_permission_store = permission_store

    def headers_for(user: str, *, runner: bool) -> dict[str, str]:
        _hash, generation = account_store.login_snapshot(user)
        if runner:
            with account_authority_scope(user, generation):
                token = auth_provider.mint_runner_token(user, ttl_seconds=600)
            assert token is not None
            return {"Origin": _ORIGIN, "Authorization": f"Bearer {token}"}
        cookie = mint_session_cookie(
            user, cookie_secret, 8, "accounts", account_generation=generation
        )
        return {"Origin": _ORIGIN, "Cookie": f"{accounts_cfg.session_cookie_name}={cookie}"}

    return app, broker, headers_for


@contextlib.asynccontextmanager
async def _clients(app, headers_for, *, runner_user="alice"):
    """An owner (cookie) client and a runner-token client, as separate callers."""
    transport = httpx.ASGITransport(app=app)
    async with (
        httpx.AsyncClient(
            transport=transport, base_url=_ORIGIN, headers=headers_for("alice", runner=False)
        ) as owner_client,
        httpx.AsyncClient(
            transport=transport, base_url=_ORIGIN, headers=headers_for(runner_user, runner=True)
        ) as runner_client,
    ):
        yield owner_client, runner_client


class _Harness:
    def __init__(self, owner_client, runner_client, broker, session_id):
        self.owner_client = owner_client
        self.runner_client = runner_client
        self.broker = broker
        self.session_id = session_id

    async def submit(self, method="GET", host="api.example.test", path="/v1/x", session_id=None):
        return await self.runner_client.post(
            _SUBMIT,
            json={
                "method": method,
                "host": host,
                "path": path,
                "session_id": session_id or self.session_id,
            },
        )

    async def cards(self):
        resp = await self.owner_client.get("/v1/approvals/requests")
        assert resp.status_code == 200
        return resp.json()["data"]

    async def approve(self, request_id, *, pattern, duration="1h", scope="session"):
        """Approve with the account password; a grant the card can't give is refused at once."""
        choice = {"duration": duration, "scope": scope, "target_pattern": pattern}
        begun = await self.owner_client.post(
            "/auth/reauth/begin", json=approval(request_id, **choice)
        )
        if begun.status_code != 200:
            return begun
        proof = await reauth_proof(
            self.owner_client, approval(request_id, **choice), password=_PASSWORD
        )
        return await self.owner_client.post(
            f"/v1/approvals/requests/{request_id}/approve",
            json={**choice, "reauth_proof": proof},
        )

    async def wait(self, request_id, timeout=1.0):
        return await self.runner_client.get(
            f"/v1/approvals/requests/{request_id}/wait", params={"timeout": timeout}
        )


@pytest.fixture
async def harness(tmp_path):
    app, broker, headers_for = _build_app(tmp_path)
    async with _clients(app, headers_for) as (owner_client, runner_client):
        session = await create_test_session(owner_client, name="egress")
        yield _Harness(owner_client, runner_client, broker, session["id"])


# ── the route ───────────────────────────────────────────────────


async def test_route_is_off_without_the_feature(tmp_path) -> None:
    app, _broker, headers_for = _build_app(tmp_path, egress=False)
    async with _clients(app, headers_for) as (owner_client, runner_client):
        session = await create_test_session(owner_client, name="egress")
        resp = await runner_client.post(
            _SUBMIT,
            json={"method": "GET", "host": "a.test", "path": "/", "session_id": session["id"]},
        )
        assert resp.status_code == 404


async def test_route_needs_the_approval_broker_too(tmp_path) -> None:
    app, _broker, headers_for = _build_app(tmp_path, egress=True, broker_on=False)
    async with _clients(app, headers_for) as (owner_client, runner_client):
        session = await create_test_session(owner_client, name="egress")
        resp = await runner_client.post(
            _SUBMIT,
            json={"method": "GET", "host": "a.test", "path": "/", "session_id": session["id"]},
        )
        assert resp.status_code == 404
        assert app.state.egress_ask_owner_available() is False


async def test_card_defaults_to_one_hour_this_session_and_offers_same_method_only(harness) -> None:
    resp = await harness.submit(path="/repos/x/y?token=1")
    assert resp.status_code == 202, resp.text
    assert resp.json()["target"] == "GET api.example.test/repos/x/y"
    (card,) = await harness.cards()
    assert card["action_kind"] == "egress"
    assert card["target"] == "GET api.example.test/repos/x/y"
    assert card["session_id"] == harness.session_id
    assert card["default_duration"] == "1h"
    assert card["default_scope"] == "session"
    assert card["available_scopes"] == ["session", "everywhere"]
    assert card["target_options"] == [
        {
            "kind": "exact",
            "label": "This request",
            "target_pattern": "GET api.example.test/repos/x/y",
        },
        {
            "kind": "host",
            "label": "Any GET to api.example.test",
            "target_pattern": "GET api.example.test/*",
        },
    ]
    # A card for another action keeps the epic default.
    assert all(option["target_pattern"].startswith("GET ") for option in card["target_options"])


async def test_exact_only_path_offers_no_wildcard(harness) -> None:
    resp = await harness.submit(path="/a/..%2fb")
    assert resp.status_code == 202
    (card,) = await harness.cards()
    assert [option["kind"] for option in card["target_options"]] == ["exact"]


async def test_approve_exact_then_same_request_passes_without_a_card(harness) -> None:
    submitted = await harness.submit()
    request_id = submitted.json()["request_id"]
    approved = await harness.approve(request_id, pattern="GET api.example.test/v1/x")
    assert approved.status_code == 200, approved.text
    waited = (await harness.wait(request_id)).json()
    assert waited["status"] == "approved" and waited["approved"] is True

    again = await harness.submit()
    assert again.status_code == 200
    assert again.json()["status"] == "granted" and again.json()["approved"] is True
    assert await harness.cards() == []
    # An exact grant covers neither another path nor another method.
    assert (await harness.submit(path="/v1/y")).status_code == 202
    assert (await harness.submit(method="POST")).status_code == 202


async def test_host_wildcard_grant_is_same_method_same_host_same_session(harness) -> None:
    request_id = (await harness.submit()).json()["request_id"]
    assert (await harness.approve(request_id, pattern="GET api.example.test/*")).status_code == 200

    # Another GET to the host passes.
    other_path = await harness.submit(path="/other/path")
    assert other_path.status_code == 200 and other_path.json()["approved"] is True
    # A wider method does not: POST needs its own card.
    post = await harness.submit(method="POST", path="/other/path")
    assert post.status_code == 202
    # Neither does another host, a host that merely starts with the same name, or another session.
    assert (await harness.submit(host="evil.example.test")).status_code == 202
    assert (await harness.submit(host="api.example.test.evil.test")).status_code == 202
    second = await create_test_session(harness.owner_client, name="other")
    assert (await harness.submit(session_id=second["id"])).status_code == 202


async def test_wildcard_grant_never_matches_an_exact_only_path(harness) -> None:
    request_id = (await harness.submit()).json()["request_id"]
    await harness.approve(request_id, pattern="GET api.example.test/*")
    sneaky = await harness.submit(path="/v1/..%2f..%2fadmin")
    assert sneaky.status_code == 202, "an encoded dot-segment must raise its own card"
    dotted = await harness.submit(path="/v1/../admin")
    assert dotted.status_code == 200, "a literal dot-segment is resolved, then matches"
    assert dotted.json()["target"] == "GET api.example.test/admin"


async def test_revoking_a_grant_takes_effect_on_the_next_request(harness) -> None:
    request_id = (await harness.submit()).json()["request_id"]
    await harness.approve(request_id, pattern="GET api.example.test/*")
    assert (await harness.submit(path="/a")).status_code == 200
    (grant,) = (await harness.owner_client.get("/v1/approvals/grants")).json()["data"]
    assert grant["action_kind"] == "egress"
    assert grant["target_pattern"] == "GET api.example.test/*"
    revoked = await harness.owner_client.delete(f"/v1/approvals/grants/{grant['id']}")
    assert revoked.status_code == 200
    assert (await harness.submit(path="/a")).status_code == 202


async def test_runner_token_cannot_approve(harness) -> None:
    request_id = (await harness.submit()).json()["request_id"]
    choice = {"duration": "1h", "scope": "session"}
    # Not even with a proof the owner really made.
    owners_proof = await reauth_proof(
        harness.owner_client, approval(request_id, **choice), password=_PASSWORD
    )
    for proof in (None, "proof_forged", owners_proof):
        resp = await harness.runner_client.post(
            f"/v1/approvals/requests/{request_id}/approve", json={**choice, "reauth_proof": proof}
        )
        assert resp.status_code == 403
    begun = await harness.runner_client.post(
        "/auth/reauth/begin", json=approval(request_id, **choice)
    )
    assert begun.status_code == 403
    assert harness.broker.list_live_grants("alice") == []
    # Submitting alone never creates a grant.
    assert (await harness.submit()).status_code == 202


async def test_deny_is_remembered_and_identical_requests_share_one_card(harness) -> None:
    first = (await harness.submit()).json()["request_id"]
    again = (await harness.submit()).json()["request_id"]
    assert first == again
    assert len(await harness.cards()) == 1

    denied = await harness.owner_client.post(f"/v1/approvals/requests/{first}/deny", json={})
    assert denied.status_code == 200
    retry = await harness.submit()
    assert retry.status_code == 200
    assert retry.json()["approved"] is False and retry.json()["status"] == "denied"
    assert await harness.cards() == []
    # Only that exact request is remembered.
    assert (await harness.submit(path="/v1/other")).status_code == 202


async def test_pending_egress_cards_per_session_are_capped(harness) -> None:
    for index in range(10):
        assert (await harness.submit(path=f"/p{index}")).status_code == 202
    assert (await harness.submit(path="/p10")).status_code == 429


async def test_session_must_belong_to_the_caller(tmp_path) -> None:
    app, _broker, headers_for = _build_app(tmp_path)
    async with _clients(app, headers_for, runner_user="mallory") as (owner_client, mallory):
        session = await create_test_session(owner_client, name="alices")
        body = {"method": "GET", "host": "a.test", "path": "/", "session_id": session["id"]}
        assert (await mallory.post(_SUBMIT, json=body)).status_code == 403
        missing = {**body, "session_id": "conv_does_not_exist"}
        # A session that does not exist is refused like one that is not hers.
        resp = await mallory.post(_SUBMIT, json=missing)
        assert resp.status_code in (403, 404), resp.text


async def test_session_bound_to_a_host_needs_that_host(tmp_path) -> None:
    app, _broker, headers_for = _build_app(tmp_path)
    host_id = "11" * 16
    async with _clients(app, headers_for) as (owner_client, runner):
        bound = app.state.test_conversation_store.create_conversation(
            host_id=host_id, workspace="/srv/app"
        )
        app.state.test_permission_store.grant("alice", bound.id, LEVEL_OWNER)
        body = {"method": "GET", "host": "a.test", "path": "/", "session_id": bound.id}
        assert (await runner.post(_SUBMIT, json=body)).status_code == 403
        wrong = await runner.post(_SUBMIT, json={**body, "host_id": "22" * 16})
        assert wrong.status_code == 403
        right = await runner.post(_SUBMIT, json={**body, "host_id": host_id})
        assert right.status_code == 202, right.text
        (card,) = (await owner_client.get("/v1/approvals/requests")).json()["data"]
        assert card["host_id"] == host_id
        # An unbound session cannot claim a host.
        unbound = await create_test_session(owner_client, name="unbound")
        claim = {**body, "session_id": unbound["id"], "host_id": host_id}
        assert (await runner.post(_SUBMIT, json=claim)).status_code == 403


async def test_malformed_target_is_a_400(harness) -> None:
    resp = await harness.submit(host="not a host")
    assert resp.status_code == 400


async def test_broker_timeout_leaves_no_card(tmp_path) -> None:
    app, _broker, headers_for = _build_app(tmp_path, timeout_seconds=1)
    async with _clients(app, headers_for) as (owner_client, runner):
        session = await create_test_session(owner_client, name="t")
        body = {"method": "GET", "host": "a.test", "path": "/", "session_id": session["id"]}
        request_id = (await runner.post(_SUBMIT, json=body)).json()["request_id"]
        waited = await runner.get(
            f"/v1/approvals/requests/{request_id}/wait", params={"timeout": 3}
        )
        assert waited.json()["status"] == "timed_out"
        assert waited.json()["approved"] is False
        assert (await owner_client.get("/v1/approvals/requests")).json()["data"] == []


@pytest.mark.parametrize(
    "pattern",
    [
        "*",
        "GET *",
        "GET api.*",
        "POST api.example.test/*",
        "GET evil.example.test/*",
        "GET api.example.test/v*",
    ],
)
async def test_a_grant_never_widens_beyond_the_card(harness, pattern) -> None:
    request_id = (await harness.submit()).json()["request_id"]
    choice = {"duration": "1h", "scope": "session", "target_pattern": pattern}
    for url, body in (
        ("/auth/reauth/begin", approval(request_id, **choice)),
        (f"/v1/approvals/requests/{request_id}/approve", {**choice, "reauth_proof": "proof_x"}),
    ):
        resp = await harness.owner_client.post(url, json=body)
        assert resp.status_code == 400, (url, resp.text)
    assert harness.broker.list_live_grants("alice") == []


async def test_exact_only_request_cannot_be_approved_for_the_host(harness) -> None:
    request_id = (await harness.submit(path="/a/..%2fb")).json()["request_id"]
    wide = await harness.approve(request_id, pattern="GET api.example.test/*")
    assert wide.status_code == 400
    exact = await harness.approve(request_id, pattern="GET api.example.test/a/..%2fb")
    assert exact.status_code == 200, exact.text


async def test_expired_pending_cards_do_not_wedge_the_session(harness) -> None:
    import time

    for index in range(10):
        assert (await harness.submit(path=f"/p{index}")).status_code == 202
    assert (await harness.submit(path="/p10")).status_code == 429
    for pending in harness.broker._pending.values():
        pending.expires_at = int(time.time()) - 1
    again = await harness.submit(path="/p0")
    assert again.status_code == 202, again.text
    assert (await harness.submit(path="/p11")).status_code == 202
