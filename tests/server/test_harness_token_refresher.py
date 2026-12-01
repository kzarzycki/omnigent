"""Server-side OAuth refresh and ``claude setup-token`` enrollment for harness credentials."""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness import (
    HarnessCredentialError,
    HarnessCredentialStore,
    is_claude_setup_token_payload,
    normalize_claude_payload,
    reader_only_payload,
    validate_and_extract_metadata,
)
from omnigent.connections.harness.refresher import (
    SERVER_LEASE_HOLDER,
    STATUS_BUSY,
    STATUS_FAILED,
    STATUS_FRESH,
    STATUS_NEEDS_REAUTH,
    STATUS_REFRESHED,
    STATUS_SKIPPED,
    HarnessTokenRefresher,
    server_refresh_enabled,
)
from omnigent.db.utils import now_epoch
from omnigent.errors import OmnigentError
from omnigent.server.routes.harness_credentials import create_harness_credentials_router
from omnigent.stores.credential_store.local_key_cipher import LocalKeySecretCipher
from tests.server.routes.test_harness_credentials import (
    _HeaderAuthProvider,
    _make_jwt,
    _ManagedHost,
    _MultiHostStore,
    _sample_antigravity,
    _sample_claude,
    _sample_codex,
)

USER = "alice@example.com"
SETUP_TOKEN = "sk-ant-oat01-SETUPTOKENSECRET0123456789"


@pytest.fixture()
def store(db_uri: str) -> HarnessCredentialStore:
    return HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))


class _FakeProvider:
    """Records refresh calls and answers from a queue of canned responses."""

    def __init__(self, *responses: httpx.Response | Exception) -> None:
        self.responses = list(responses)
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def factory(self) -> Callable[[], httpx.Client]:
        return lambda: httpx.Client(transport=httpx.MockTransport(self))


def _near_expiry_claude(offset_s: int = 60) -> dict[str, Any]:
    return _sample_claude(now_epoch() + offset_s)


def _ok_claude() -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "access_token": "sk-ant-oat01-NEWACCESS",
            "refresh_token": "sk-ant-ort01-NEWREFRESH",
            "expires_in": 28800,
        },
    )


# -- setup-token enrollment ---------------------------------------------------------


def test_setup_token_is_normalized_and_flagged(store: HarnessCredentialStore) -> None:
    stored = store.upsert_subscription(USER, "claude", {"setup_token": f"  {SETUP_TOKEN}\n"})
    assert stored.auth_kind == "setup_token"
    assert stored.has_refresh_token is False
    assert stored.access_expires_at is None
    assert stored.status_dict()["expired"] is False
    full = store.get_subscription(USER, "claude", with_secret=True, reader_only=False)
    assert full is not None and full.payload is not None
    assert full.payload == {
        "claudeAiOauth": {"accessToken": SETUP_TOKEN, "scopes": ["user:inference"]}
    }
    assert is_claude_setup_token_payload(full.payload)
    # No refresh token exists, so vending is identical and nothing rotates.
    assert reader_only_payload("claude", full.payload) == full.payload


def test_setup_token_accepts_credentials_file_shape() -> None:
    meta = validate_and_extract_metadata("claude", {"claudeAiOauth": {"accessToken": SETUP_TOKEN}})
    assert meta["auth_kind"] == "setup_token"
    # A normal OAuth login with a refresh token stays a subscription.
    assert validate_and_extract_metadata("claude", _sample_claude())["auth_kind"] == "subscription"


@pytest.mark.parametrize("bad", ["", "   ", "sk-ant-api03-nope", "sk-ant-oat01-a b", 5])
def test_setup_token_rejects_malformed_without_echo(bad: Any) -> None:
    with pytest.raises(HarnessCredentialError) as exc:
        normalize_claude_payload({"setup_token": bad})
    assert str(bad).strip() not in str(exc.value) or not str(bad).strip()


def test_setup_token_not_accepted_for_other_harnesses(store: HarnessCredentialStore) -> None:
    with pytest.raises(HarnessCredentialError):
        store.upsert_subscription(USER, "codex", {"setup_token": SETUP_TOKEN})


def test_put_setup_token_never_echoes_secret(db_uri: str) -> None:
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_r: Any, exc: OmnigentError) -> Any:
        from fastapi.responses import JSONResponse

        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_harness_credentials_router(store, None, auth_provider=_HeaderAuthProvider()),
        prefix="/v1",
    )
    client = TestClient(app, headers={"X-Test-User": USER})
    ok = client.put(
        "/v1/credentials/harnesses/claude", json={"payload": {"setup_token": SETUP_TOKEN}}
    )
    assert ok.status_code == 200, ok.text
    assert ok.headers["cache-control"] == "no-store"
    assert SETUP_TOKEN not in ok.text
    assert ok.json()["auth_kind"] == "setup_token"
    bad = client.put(
        "/v1/credentials/harnesses/claude",
        json={"payload": {"setup_token": "sk-ant-api03-WRONGSECRET"}},
    )
    assert bad.status_code == 400
    assert "WRONGSECRET" not in bad.text
    listed = client.get("/v1/credentials/harnesses")
    assert SETUP_TOKEN not in listed.text
    assert listed.json()["harnesses"]["claude"]["needs_reauth"] is False


def test_setup_token_materializes_to_credentials_file(
    store: HarnessCredentialStore, tmp_path: Any
) -> None:
    from omnigent.host import harness_credentials as hc

    store.upsert_subscription(USER, "claude", {"setup_token": SETUP_TOKEN})
    hosts = _MultiHostStore({("h1", "tok"): USER})
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(store, hosts, auth_provider=_HeaderAuthProvider()),  # type: ignore[arg-type]
        prefix="/v1",
    )
    client = TestClient(app)

    def fake_get(url: str, **kw: Any) -> httpx.Response:
        path = url.split("/v1", 1)[1]
        resp = client.get("/v1" + path, headers=kw["headers"], params=kw.get("params"))
        return httpx.Response(resp.status_code, json=resp.json())

    import unittest.mock as mock

    with mock.patch.object(hc.httpx, "get", fake_get):
        out = hc.configure_host_harnesses(
            "http://srv",
            "h1",
            harnesses=("claude",),
            home=tmp_path,
            host_token="tok",
            require_sandbox=False,
        )
    assert out == {"claude": "materialized"}
    written = json.loads((tmp_path / ".claude" / ".credentials.json").read_text())
    assert written["claudeAiOauth"]["accessToken"] == SETUP_TOKEN
    assert "refreshToken" not in written["claudeAiOauth"]
    _ = _ManagedHost


# -- server-side refresh -------------------------------------------------------------


def test_refresh_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OMNIGENT_HARNESS_SERVER_REFRESH", raising=False)
    assert server_refresh_enabled() is False
    monkeypatch.setenv("OMNIGENT_HARNESS_SERVER_REFRESH", "1")
    assert server_refresh_enabled() is True


def test_claude_refresh_rotates_tokens_atomically(store: HarnessCredentialStore) -> None:
    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    provider = _FakeProvider(_ok_claude())
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    outcome = refresher.refresh_if_needed(USER, "claude")

    assert outcome.status == STATUS_REFRESHED and outcome.version == 2
    sent = json.loads(provider.requests[0].content)
    assert sent["grant_type"] == "refresh_token"
    assert sent["refresh_token"] == "sk-ant-ort01-example-refresh-token"
    full = store.get_subscription(USER, "claude", with_secret=True, reader_only=False)
    assert full is not None and full.payload is not None
    oauth = full.payload["claudeAiOauth"]
    assert oauth["accessToken"] == "sk-ant-oat01-NEWACCESS"
    assert oauth["refreshToken"] == "sk-ant-ort01-NEWREFRESH"
    assert oauth["subscriptionType"] == "max"  # unrelated fields preserved
    assert full.version == 2 and full.refresh_lease_host_id is None
    assert full.access_expires_at is not None and full.access_expires_at > now_epoch() + 28000
    # Hosts are vended the new access token only, never the refresh token.
    vended = store.get_subscription(USER, "claude", with_secret=True)
    assert vended is not None and vended.payload is not None
    assert vended.payload["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-NEWACCESS"
    assert "refreshToken" not in vended.payload["claudeAiOauth"]


def test_codex_refresh_rotates_tokens(store: HarnessCredentialStore) -> None:
    store.upsert_subscription(USER, "codex", _sample_codex(now_epoch() + 30))
    new_access = _make_jwt(now_epoch() + 3600)
    provider = _FakeProvider(
        httpx.Response(
            200,
            json={"access_token": new_access, "refresh_token": "rt_new", "id_token": "idt"},
        )
    )
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    assert refresher.refresh_if_needed(USER, "codex").status == STATUS_REFRESHED

    sent = json.loads(provider.requests[0].content)
    assert sent["refresh_token"] == "rt_example_codex_refresh_token"
    full = store.get_subscription(USER, "codex", with_secret=True, reader_only=False)
    assert full is not None and full.payload is not None
    assert full.payload["tokens"]["access_token"] == new_access
    assert full.payload["tokens"]["refresh_token"] == "rt_new"
    assert full.payload["tokens"]["account_id"] == "acct-example-123"
    assert full.access_expires_at is not None and full.access_expires_at > now_epoch() + 3000


def test_fresh_and_setup_token_credentials_are_not_refreshed(
    store: HarnessCredentialStore,
) -> None:
    provider = _FakeProvider()
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory(), lead_s=900)
    store.upsert_subscription(USER, "claude", _sample_claude(now_epoch() + 7200))
    assert refresher.refresh_if_needed(USER, "claude").status == STATUS_FRESH
    store.upsert_subscription(USER, "claude", {"setup_token": SETUP_TOKEN})
    skipped = refresher.refresh_if_needed(USER, "claude")
    assert skipped.status == STATUS_SKIPPED and skipped.detail == "no_refresh_token"
    assert refresher.refresh_if_needed(USER, "codex").detail == "not_enrolled"
    assert refresher.refresh_if_needed(USER, "antigravity").detail == "unsupported_harness"
    assert provider.requests == []


def test_invalid_grant_marks_needs_reauth_without_retry_storm(
    store: HarnessCredentialStore, caplog: pytest.LogCaptureFixture
) -> None:
    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    provider = _FakeProvider(
        httpx.Response(400, json={"error": "invalid_grant", "error_description": "SECRETLEAK"})
    )
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    with caplog.at_level(logging.DEBUG):
        first = refresher.refresh_if_needed(USER, "claude")
        again = [refresher.refresh_if_needed(USER, "claude") for _ in range(3)]
        counts = refresher.sweep()

    assert first.status == STATUS_NEEDS_REAUTH and first.detail == "invalid_grant"
    assert all(o.status == STATUS_SKIPPED and o.detail == "needs_reauth" for o in again)
    assert counts == {STATUS_SKIPPED: 1}
    assert len(provider.requests) == 1  # no retry storm
    row = store.get_subscription(USER, "claude")
    assert row is not None
    status = row.status_dict()
    assert status["needs_reauth"] is True and status["refresh_error"] == "invalid_grant"
    assert row.refresh_lease_host_id is None
    # The stored credential is kept (not wiped) and no secret reached the logs.
    full = store.get_subscription(USER, "claude", with_secret=True, reader_only=False)
    assert full is not None and full.payload is not None
    assert "SECRETLEAK" not in caplog.text
    assert "sk-ant-ort01-example-refresh-token" not in caplog.text
    # Re-enrolling clears the flag and refresh resumes.
    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    fresh_row = store.get_subscription(USER, "claude")
    assert fresh_row is not None and fresh_row.needs_reauth is False


def test_transient_failure_backs_off_exponentially(store: HarnessCredentialStore) -> None:
    store.upsert_subscription(USER, "codex", _sample_codex(now_epoch() + 30))
    provider = _FakeProvider(httpx.Response(503), httpx.ConnectError("boom"))
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    first = refresher.refresh_if_needed(USER, "codex")
    assert first.status == STATUS_FAILED
    row = store.get_subscription(USER, "codex")
    assert row is not None and row.needs_reauth is False
    assert row.next_refresh_attempt_at is not None
    assert row.next_refresh_attempt_at >= now_epoch() + 55
    assert row.refresh_lease_host_id is None
    # Within the backoff window nothing is sent.
    assert refresher.refresh_if_needed(USER, "codex").detail == "backoff"
    assert len(provider.requests) == 1


def test_lease_contention_skips_refresh(store: HarnessCredentialStore) -> None:
    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    other = store.acquire_refresh_lease(USER, "claude", host_id="other-worker", ttl_s=60)
    assert other is not None
    provider = _FakeProvider()
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    outcome = refresher.refresh_if_needed(USER, "claude")

    assert outcome.status == STATUS_BUSY
    assert provider.requests == []
    held = store.get_subscription(USER, "claude")
    assert held is not None and held.refresh_lease_host_id == "other-worker"


def test_concurrent_refreshers_spend_the_refresh_token_once(
    store: HarnessCredentialStore,
) -> None:
    from concurrent.futures import ThreadPoolExecutor

    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    provider = _FakeProvider(_ok_claude(), _ok_claude(), _ok_claude(), _ok_claude())
    refreshers = [
        HarnessTokenRefresher(
            store, client_factory=provider.factory(), holder_id=f"{SERVER_LEASE_HOLDER}-{i}"
        )
        for i in range(4)
    ]
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda r: r.refresh_if_needed(USER, "claude"), refreshers))
    # The lease serializes spenders; after the first refresh the credential is fresh.
    assert [r.status for r in results].count(STATUS_REFRESHED) == 1
    assert len(provider.requests) == 1
    row = store.get_subscription(USER, "claude")
    assert row is not None and row.version == 2


def test_cas_conflict_does_not_clobber_newer_credential(store: HarnessCredentialStore) -> None:
    store.upsert_subscription(USER, "claude", _near_expiry_claude())

    class _ReenrollMidRefresh(_FakeProvider):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            # The user re-enrolls while the provider call is in flight.
            store.upsert_subscription(USER, "claude", _sample_claude(now_epoch() + 99999))
            return super().__call__(request)

    provider = _ReenrollMidRefresh(_ok_claude())
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    outcome = refresher.refresh_if_needed(USER, "claude")

    assert outcome.status == STATUS_BUSY and outcome.detail == "cas_conflict"
    full = store.get_subscription(USER, "claude", with_secret=True, reader_only=False)
    assert full is not None and full.payload is not None
    assert full.payload["claudeAiOauth"]["accessToken"] != "sk-ant-oat01-NEWACCESS"


def test_sweep_refreshes_only_due_rows(store: HarnessCredentialStore) -> None:
    store.upsert_subscription("a@example.com", "claude", _near_expiry_claude())
    store.upsert_subscription("b@example.com", "claude", _sample_claude(now_epoch() + 99999))
    store.upsert_subscription("c@example.com", "codex", _sample_codex(now_epoch() + 10))
    provider = _FakeProvider(
        _ok_claude(),
        httpx.Response(200, json={"access_token": _make_jwt(now_epoch() + 3600)}),
    )
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())

    counts = refresher.sweep()

    assert counts == {STATUS_REFRESHED: 2, STATUS_FRESH: 1}
    assert len(provider.requests) == 2


def test_broker_refreshes_near_expiry_before_vending(db_uri: str) -> None:
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    provider = _FakeProvider(_ok_claude())
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())
    hosts = _MultiHostStore({("h1", "tok"): USER})
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),
            refresher=refresher,
        ),
        prefix="/v1",
    )
    client = TestClient(app)
    resp = client.get(
        "/v1/hosts/h1/credentials/harness/claude", headers={"X-Omnigent-Host-Token": "tok"}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["version"] == 2
    assert body["payload"]["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-NEWACCESS"
    assert "refreshToken" not in body["payload"]["claudeAiOauth"]
    assert "NEWREFRESH" not in resp.text


# -- review fixes F1-F7 (#2407) ------------------------------------------------------


def _blocking_provider(entered: Any, release: Any, *responses: httpx.Response) -> _FakeProvider:
    class _Blocking(_FakeProvider):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            entered.set()
            assert release.wait(timeout=10)
            return super().__call__(request)

    return _Blocking(*responses)


@pytest.mark.parametrize("shared_instance", [False, True])
def test_default_refreshers_never_double_spend_concurrently(
    store: HarnessCredentialStore, shared_instance: bool
) -> None:
    """F1: two replicas (default holder) or two calls on one instance spend the token once."""
    import threading
    from concurrent.futures import ThreadPoolExecutor

    store.upsert_subscription(USER, "claude", _near_expiry_claude())
    entered, release = threading.Event(), threading.Event()
    provider = _blocking_provider(entered, release, _ok_claude(), _ok_claude())
    first = HarnessTokenRefresher(store, client_factory=provider.factory())
    second = (
        first
        if shared_instance
        else HarnessTokenRefresher(store, client_factory=provider.factory())
    )
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(first.refresh_if_needed, USER, "claude")
        assert entered.wait(timeout=10)  # the first POST is in flight, holding the lease
        contender = second.refresh_if_needed(USER, "claude")
        release.set()
        winner = running.result(timeout=10)
    assert contender.status == STATUS_BUSY
    assert winner.status == STATUS_REFRESHED
    assert len(provider.requests) == 1


@pytest.mark.parametrize(
    "failure",
    [
        httpx.Response(400, json={"error": "invalid_grant"}),
        httpx.Response(503),
    ],
)
def test_stale_failure_does_not_poison_reenrolled_credential(
    store: HarnessCredentialStore, failure: httpx.Response
) -> None:
    """F3: a failure from a superseded version leaves the newer credential untouched."""
    store.upsert_subscription(USER, "claude", _near_expiry_claude())

    class _ReenrollThenFail(_FakeProvider):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            store.upsert_subscription(USER, "claude", _sample_claude(now_epoch() + 99999))
            return super().__call__(request)

    provider = _ReenrollThenFail(failure)
    refresher = HarnessTokenRefresher(store, client_factory=provider.factory())
    refresher.refresh_if_needed(USER, "claude")
    row = store.get_subscription(USER, "claude")
    assert row is not None and row.version == 2
    assert row.needs_reauth is False
    assert row.refresh_error is None
    assert row.next_refresh_attempt_at is None


def test_classify_error_codex_codes_and_waf_403() -> None:
    """F5: codex revocation codes need reauth; a bare 403 (edge block) is transient."""
    from omnigent.connections.harness.refresher import _classify_error

    for code in ("refresh_token_reused", "refresh_token_expired", "refresh_token_invalidated"):
        exc = _classify_error(httpx.Response(401, json={"error": {"code": code}}))
        assert exc.reauth is True and exc.code == code
    waf = _classify_error(httpx.Response(403, text="<html>Forbidden</html>"))
    assert waf.reauth is False


def test_prefix_only_setup_token_is_rejected() -> None:
    """F6: the bare prefix is not a token."""
    with pytest.raises(HarnessCredentialError):
        normalize_claude_payload({"setup_token": "sk-ant-oat01-"})


def test_setup_token_materialized_login_counts_as_authenticated(
    store: HarnessCredentialStore, tmp_path: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """F4: the refresh-less materialized file is recognized by the login detector."""
    from omnigent.onboarding import ambient
    from omnigent.onboarding.harness_readiness import _claude_code_login_configured

    test_setup_token_materializes_to_credentials_file(store, tmp_path)
    creds = tmp_path / ".claude" / ".credentials.json"
    assert ambient.claude_auth_has_credential(creds) is True
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr("pathlib.Path.home", classmethod(lambda cls: tmp_path))
    assert _claude_code_login_configured() is True


def test_server_refresh_blocks_host_refresh_for_rotating_harnesses(db_uri: str) -> None:
    """F2: with a refresher, include_refresh and write-back stay 403 for claude/codex."""
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    store.upsert_subscription(USER, "claude", _sample_claude(now_epoch() + 99999))
    store.upsert_subscription(USER, "codex", _sample_codex(now_epoch() + 99999))
    store.upsert_subscription(USER, "antigravity", _sample_antigravity())
    refresher = HarnessTokenRefresher(store, client_factory=_FakeProvider().factory())
    hosts = _MultiHostStore({("h1", "tok"): USER})
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),
            host_refresh_harnesses=("claude", "codex", "antigravity"),
            refresher=refresher,
        ),
        prefix="/v1",
    )
    client = TestClient(app)
    headers = {"X-Omnigent-Host-Token": "tok"}
    for harness in ("claude", "codex"):
        resp = client.get(
            f"/v1/hosts/h1/credentials/harness/{harness}?include_refresh=true", headers=headers
        )
        assert resp.status_code == 403, resp.text
        assert "refresh" not in resp.text.lower() or "NEWREFRESH" not in resp.text
        put = client.put(
            f"/v1/hosts/h1/credentials/harness/{harness}",
            headers=headers,
            json={"expected_version": 1, "payload": {}},
        )
        assert put.status_code == 403, put.text
    agy = client.get(
        "/v1/hosts/h1/credentials/harness/antigravity?include_refresh=true", headers=headers
    )
    assert agy.status_code == 200, agy.text


def test_http_exception_responses_are_no_store(db_uri: str) -> None:
    """F7: raised HTTPException 400s carry Cache-Control: no-store too."""
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(store, None, auth_provider=_HeaderAuthProvider()),
        prefix="/v1",
    )
    client = TestClient(app, headers={"X-Test-User": USER})
    bad = client.put(
        "/v1/credentials/harnesses/claude", json={"payload": {"setup_token": "sk-ant-oat01-"}}
    )
    assert bad.status_code == 400
    assert bad.headers["cache-control"] == "no-store"
