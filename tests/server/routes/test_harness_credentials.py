"""Unit and FastAPI integration tests for per-user harness credentials and broker routes."""

from __future__ import annotations

import base64
import json
import os
import stat
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness import (
    CredentialConflictError,
    HarnessCredentialError,
    HarnessCredentialStore,
    reader_only_payload,
)
from omnigent.db.utils import get_or_create_engine, now_epoch
from omnigent.host.harness_credentials import (
    configure_host_harnesses,
    harness_credential_path,
    push_refreshed_harness_credential,
)
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.app import create_app
from omnigent.server.auth import AuthProvider
from omnigent.server.routes.harness_credentials import create_harness_credentials_router
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.credential_store.local_key_cipher import LocalKeySecretCipher
from omnigent.stores.credential_store.secret_cipher import KmsSecretCipher
from omnigent.stores.host_store import HostStore


def _make_jwt(exp_epoch_s: int, extra_padding: int = 0) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode().rstrip("=")
    claims: dict[str, Any] = {"sub": "user-example", "exp": exp_epoch_s}
    if extra_padding:
        claims["pad"] = "p" * extra_padding
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(b"sig-example").decode().rstrip("=")
    return f"{header}.{payload}.{sig}"


def _sample_claude(exp_epoch_s: int = 1_900_000_000) -> dict[str, Any]:
    return {
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-example-access-token",
            "refreshToken": "sk-ant-ort01-example-refresh-token",
            "expiresAt": exp_epoch_s * 1000,
            "refreshTokenExpiresAt": (exp_epoch_s + 86_400) * 1000,
            "subscriptionType": "max",
        }
    }


def _sample_codex(exp_epoch_s: int = 1_900_000_000, *, large: bool = False) -> dict[str, Any]:
    # Real Codex auth.json is ~4,353 bytes (> 4096 B direct KMS Encrypt limit).
    pad = 2200 if large else 0
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": _make_jwt(exp_epoch_s, extra_padding=pad),
            "access_token": _make_jwt(exp_epoch_s, extra_padding=pad),
            "refresh_token": "rt_example_codex_refresh_token",
            "account_id": "acct-example-123",
        },
        "last_refresh": "2026-11-29T00:00:00Z",
    }


def _sample_antigravity(expiry_rfc3339: str = "2030-03-14T12:00:00.123456789Z") -> dict[str, Any]:
    return {
        "auth_method": "oauth",
        "token": {
            "access_token": "ya29.example-access-token",
            "refresh_token": "1//example-refresh-token",
            "token_type": "Bearer",
            "expiry": expiry_rfc3339,
        },
    }


class _FakeKmsClient:
    """In-memory KMS stand-in supporting direct encrypt and GenerateDataKey envelope."""

    def __init__(self) -> None:
        self.store: dict[bytes, tuple[str, dict[str, str], bytes]] = {}
        self._n = 0

    def encrypt(self, *, KeyId: str, Plaintext: bytes, EncryptionContext: dict[str, str]) -> Any:
        assert len(Plaintext) <= 4096
        self._n += 1
        blob = f"ct-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), Plaintext)
        return {"CiphertextBlob": blob, "KeyId": KeyId}

    def generate_data_key(
        self, *, KeyId: str, KeySpec: str, EncryptionContext: dict[str, str]
    ) -> Any:
        assert KeySpec == "AES_256"
        dek = os.urandom(32)
        self._n += 1
        blob = f"dek-{self._n}".encode()
        self.store[blob] = (KeyId, dict(EncryptionContext), dek)
        return {"Plaintext": dek, "CiphertextBlob": blob, "KeyId": KeyId}

    def decrypt(
        self, *, CiphertextBlob: bytes, EncryptionContext: dict[str, str], KeyId: str | None = None
    ) -> Any:
        entry = self.store.get(CiphertextBlob)
        if entry is None or entry[1] != dict(EncryptionContext):
            raise ClientError(
                {"Error": {"Code": "InvalidCiphertextException", "Message": "mismatch"}},
                "Decrypt",
            )
        return {"Plaintext": entry[2], "KeyId": entry[0]}


class _HeaderAuthProvider(AuthProvider):
    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("x-test-user")


@dataclass
class _ManagedHost:
    user_id: str


class _MultiHostStore:
    def __init__(self, pairs: dict[tuple[str, str], str]) -> None:
        self._pairs = pairs

    def resolve_launch_token(self, host_id: str, token: str) -> _ManagedHost | None:
        owner = self._pairs.get((host_id, token))
        return _ManagedHost(owner) if owner is not None else None


# ── HarnessCredentialStore: stripping, leases, CAS, >4 KB KMS & LocalKey ──────


def test_reader_only_payload_strips_refresh_tokens_safely() -> None:
    claude = _sample_claude()
    claude_ro = reader_only_payload("claude", claude)
    assert "refreshToken" not in claude_ro["claudeAiOauth"]
    assert "refreshTokenExpiresAt" not in claude_ro["claudeAiOauth"]
    assert claude["claudeAiOauth"]["refreshToken"] == "sk-ant-ort01-example-refresh-token"

    codex = _sample_codex()
    codex_ro = reader_only_payload("codex", codex)
    assert codex_ro["tokens"]["refresh_token"] == ""
    assert codex["tokens"]["refresh_token"] == "rt_example_codex_refresh_token"

    agy = _sample_antigravity()
    agy_ro = reader_only_payload("antigravity", agy)
    assert "refresh_token" not in agy_ro["token"]
    assert agy["token"]["refresh_token"] == "1//example-refresh-token"


@pytest.mark.parametrize("cipher_kind", ["local_key", "kms_envelope"])
def test_store_large_codex_lease_cas_and_api_keys(db_uri: str, cipher_kind: str) -> None:
    cipher: Any = (
        LocalKeySecretCipher.from_raw_key(os.urandom(32))
        if cipher_kind == "local_key"
        else KmsSecretCipher(
            "alias/omnigent-test",
            client=_FakeKmsClient(),
            envelope_writes_enabled=lambda: True,
        )
    )
    store = HarnessCredentialStore(db_uri, cipher)

    codex_large = _sample_codex(exp_epoch_s=1_900_000_000, large=True)
    assert len(json.dumps(codex_large).encode("utf-8")) > 4096

    stored = store.upsert_subscription("alice@example.com", "codex", codex_large)
    assert stored.version == 1
    assert stored.access_expires_at == 1_900_000_000
    assert stored.has_refresh_token is True

    # At-rest DB column must contain encrypted envelope, never plaintext tokens.
    with get_or_create_engine(db_uri).connect() as conn:
        raw_enc = conn.execute(
            sa.text("SELECT secret_enc FROM connections WHERE provider = 'harness:codex'")
        ).scalar_one()
    assert "rt_example_codex_refresh_token" not in raw_enc
    if cipher_kind == "kms_envelope":
        assert raw_enc.startswith("kms-envelope-v1:")
    else:
        assert raw_enc.startswith("oslocalv1:")

    # Reader-only view preserves Codex's required empty string for refresh_token.
    reader = store.get_subscription("alice@example.com", "codex", with_secret=True)
    assert reader is not None and reader.payload is not None
    assert reader.payload["tokens"]["refresh_token"] == ""

    # Single-writer refresh lease grants full credential to host-1, denies host-2.
    leased_1 = store.acquire_refresh_lease("alice@example.com", "codex", host_id="host-1")
    assert leased_1 is not None and leased_1.payload is not None
    assert leased_1.payload["tokens"]["refresh_token"] == "rt_example_codex_refresh_token"
    assert store.acquire_refresh_lease("alice@example.com", "codex", host_id="host-2") is None
    # Same host can renew its own active lease.
    renewed = store.acquire_refresh_lease("alice@example.com", "codex", host_id="host-1")
    assert renewed is not None and renewed.refresh_lease_host_id == "host-1"

    # Non-lease-holder cannot write back while host-1 holds active lease.
    with pytest.raises(CredentialConflictError, match="lease"):
        store.cas_update_subscription(
            "alice@example.com",
            "codex",
            expected_version=1,
            payload=_sample_codex(exp_epoch_s=1_900_005_000),
            host_id="host-2",
        )

    # Expiry regression is rejected.
    with pytest.raises(CredentialConflictError, match="regressed"):
        store.cas_update_subscription(
            "alice@example.com",
            "codex",
            expected_version=1,
            payload=_sample_codex(exp_epoch_s=1_899_000_000),
            host_id="host-1",
        )

    # Valid CAS write-back bumps version to 2 and clears the lease.
    updated = store.cas_update_subscription(
        "alice@example.com",
        "codex",
        expected_version=1,
        payload=_sample_codex(exp_epoch_s=1_900_010_000),
        host_id="host-1",
    )
    assert updated.version == 2
    assert updated.refresh_lease_host_id is None

    # Stale expected_version=1 now fails with current_version=2.
    with pytest.raises(CredentialConflictError) as exc_info:
        store.cas_update_subscription(
            "alice@example.com",
            "codex",
            expected_version=1,
            payload=_sample_codex(exp_epoch_s=1_900_020_000),
            host_id="host-1",
        )
    assert exc_info.value.current_version == 2

    # API key extensibility shares the exact same table and cipher.
    key_entry = store.upsert_api_key(
        "alice@example.com",
        "anthropic",
        "sk-ant-api03-example-12345678",
        base_url="https://api.example.com",
    )
    assert key_entry.key_hint == "sk-a...5678"
    assert key_entry.base_url == "https://api.example.com"
    loaded_key = store.get_api_key("alice@example.com", "anthropic", with_secret=True)
    # pragma: allowlist nextline secret
    assert loaded_key is not None and loaded_key.api_key == "sk-ant-api03-example-12345678"

    # Invalid payload is rejected before DB write.
    with pytest.raises(HarnessCredentialError):
        store.upsert_subscription("alice@example.com", "claude", {"claudeAiOauth": {}})


def test_concurrent_refresh_lease_and_cas_are_atomic(db_uri: str) -> None:
    """Exactly one host wins a concurrent lease race and exactly one wins a CAS race."""
    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    store = HarnessCredentialStore(db_uri, cipher)
    store.upsert_subscription("alice@example.com", "antigravity", _sample_antigravity())

    def _try_lease(idx: int) -> bool:
        return (
            store.acquire_refresh_lease("alice@example.com", "antigravity", host_id=f"host-{idx}")
            is not None
        )

    with ThreadPoolExecutor(max_workers=6) as pool:
        lease_results = list(pool.map(_try_lease, range(6)))
    assert sum(lease_results) == 1

    # Unleased host write-back is rejected even on matching expected_version.
    v2 = store.upsert_subscription("alice@example.com", "antigravity", _sample_antigravity())
    assert v2.version == 2
    with pytest.raises(CredentialConflictError, match="lease"):
        store.cas_update_subscription(
            "alice@example.com",
            "antigravity",
            expected_version=2,
            payload=_sample_antigravity(expiry_rfc3339="2031-03-14T12:00:00Z"),
            host_id="host-unleased",
        )

    # Race server-side CAS updates (host_id=None) on expected_version=2: exactly one wins.
    def _try_cas(idx: int) -> str:
        try:
            store.cas_update_subscription(
                "alice@example.com",
                "antigravity",
                expected_version=2,
                payload=_sample_antigravity(expiry_rfc3339=f"2031-03-14T12:00:0{idx}Z"),
                host_id=None,
            )
            return "ok"
        except CredentialConflictError:
            return "conflict"

    with ThreadPoolExecutor(max_workers=6) as pool:
        cas_results = list(pool.map(_try_cas, range(6)))
    assert cas_results.count("ok") == 1
    assert cas_results.count("conflict") == 5


# ── Broker Routes + Per-User Isolation + Host Materializer ────────────────────


def test_broker_per_user_isolation_leases_cas_and_revocation(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    store = HarnessCredentialStore(db_uri, cipher)
    hosts = _MultiHostStore(
        {
            ("host-alice-1", "tok-alice-1"): "alice@example.com",
            ("host-alice-2", "tok-alice-2"): "alice@example.com",
            ("host-bob-1", "tok-bob-1"): "bob@example.com",
        }
    )

    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError

    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle_omnigent_error(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    # Unauthenticated requests fail 401 before revealing supported harnesses/families.
    assert client.get("/v1/credentials/harnesses").status_code == 401
    assert client.put("/v1/credentials/harnesses/unknown", json={"payload": {}}).status_code == 401
    assert client.delete("/v1/credentials/api-keys/unknown").status_code == 401

    # Authenticated unknown harness/family returns 404.
    assert (
        client.delete(
            "/v1/credentials/harnesses/unknown",
            headers={"X-Test-User": "alice@example.com"},
        ).status_code
        == 404
    )
    assert (
        client.delete(
            "/v1/credentials/api-keys/unknown",
            headers={"X-Test-User": "alice@example.com"},
        ).status_code
        == 404
    )

    # Alice stores all three subscription harnesses + an API key.
    for harness, payload in (
        ("claude", _sample_claude()),
        ("codex", _sample_codex(large=True)),
        ("antigravity", _sample_antigravity()),
    ):
        resp = client.put(
            f"/v1/credentials/harnesses/{harness}",
            headers={"X-Test-User": "alice@example.com"},
            json={"payload": payload},
        )
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json()["connected"] is True

    key_resp = client.put(
        "/v1/credentials/api-keys/openai",
        headers={"X-Test-User": "alice@example.com"},
        # pragma: allowlist nextline secret
        json={"api_key": "sk-proj-example-99887766", "base_url": "https://api.example.com/v1"},
    )
    assert key_resp.status_code == 200
    assert key_resp.json()["key_hint"] == "sk-p...7766"
    assert "sk-proj-example-99887766" not in key_resp.text

    # Status endpoint never leaks tokens or raw API keys.
    status_resp = client.get(
        "/v1/credentials/harnesses", headers={"X-Test-User": "alice@example.com"}
    )
    assert status_resp.status_code == 200
    assert status_resp.headers.get("cache-control") == "no-store"
    assert "sk-ant-oat01" not in status_resp.text
    assert "rt_example_codex" not in status_resp.text
    assert "sk-proj-example-99887766" not in status_resp.text

    # Bob's dynamic host CANNOT read Alice's harnesses or API keys.
    for harness in ("claude", "codex", "antigravity"):
        resp = client.get(
            f"/v1/hosts/host-bob-1/credentials/harness/{harness}",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-bob-1"},
        )
        assert resp.status_code == 200
        assert resp.headers.get("cache-control") == "no-store"
        assert resp.json() == {"connected": False}

    bob_key = client.get(
        "/v1/hosts/host-bob-1/credentials/apikey/openai",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-bob-1"},
    )
    assert bob_key.status_code == 200 and bob_key.json() == {"connected": False}

    # Alice's dynamic host CAN read her API key.
    alice_key = client.get(
        "/v1/hosts/host-alice-1/credentials/apikey/openai",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
    )
    assert alice_key.status_code == 200
    # pragma: allowlist nextline secret
    assert alice_key.json()["api_key"] == "sk-proj-example-99887766"
    assert alice_key.json()["base_url"] == "https://api.example.com/v1"

    # Invalid/missing host token is rejected with 401 before revealing unknown harnesses.
    assert client.get("/v1/hosts/host-alice-1/credentials/harness/unknown").status_code == 401
    bad = client.get(
        "/v1/hosts/host-alice-1/credentials/harness/claude",
        headers={MANAGED_HOST_TOKEN_HEADER: "wrong-token"},
    )
    assert bad.status_code == 401

    # Single-writer lease via ?include_refresh=true: host-1 gets full payload, host-2 falls back.
    lease_1 = client.get(
        "/v1/hosts/host-alice-1/credentials/harness/antigravity?include_refresh=true",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
    )
    assert lease_1.status_code == 200
    assert lease_1.json()["lease_granted"] is True
    assert lease_1.json()["payload"]["token"]["refresh_token"] == "1//example-refresh-token"

    lease_2 = client.get(
        "/v1/hosts/host-alice-2/credentials/harness/antigravity?include_refresh=true",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-2"},
    )
    assert lease_2.status_code == 200
    assert lease_2.json()["lease_granted"] is False
    assert "refresh_token" not in lease_2.json()["payload"]["token"]

    # Route httpx calls in host materializer through FastAPI TestClient.
    def _fake_get(url: str, *, params=None, headers=None, timeout=None):
        path = url.split("http://broker.local", 1)[1]
        return client.get(path, params=params, headers=headers)

    def _fake_put(url: str, *, json=None, headers=None, timeout=None):
        path = url.split("http://broker.local", 1)[1]
        return client.put(path, json=json, headers=headers)

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(httpx, "put", _fake_put)
    monkeypatch.setenv("IS_SANDBOX", "1")

    host_home = tmp_path / "host-alice"
    host_home.mkdir(mode=0o700)
    outcomes = configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        home=host_home,
        host_token="tok-alice-1",
    )
    assert outcomes == {
        "claude": "materialized",
        "codex": "materialized",
        "antigravity": "materialized",
    }

    # All materialized files are 0600 and carry NO refresh tokens.
    for harness in ("claude", "codex", "antigravity"):
        fpath = harness_credential_path(harness, host_home)
        assert fpath.exists()
        assert stat.S_IMODE(fpath.stat().st_mode) == 0o600
        content = json.loads(fpath.read_text(encoding="utf-8"))
        if harness == "claude":
            assert "refreshToken" not in content["claudeAiOauth"]
        elif harness == "codex":
            assert content["tokens"]["refresh_token"] == ""
        else:
            assert "refresh_token" not in content["token"]

    # Rotating-token harnesses (claude, codex) reject ?include_refresh=true and PUT by default.
    for rotating_harness in ("claude", "codex"):
        deny_lease = client.get(
            f"/v1/hosts/host-alice-1/credentials/harness/{rotating_harness}?include_refresh=true",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
        )
        assert deny_lease.status_code == 403
        deny_put = client.put(
            f"/v1/hosts/host-alice-1/credentials/harness/{rotating_harness}",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
            json={
                "expected_version": 1,
                "payload": _sample_claude() if rotating_harness == "claude" else _sample_codex(),
            },
        )
        assert deny_put.status_code == 403

    # CAS write-back on leased antigravity from host-alice-1 bumps version; stale write gets 409.
    new_agy = _sample_antigravity(expiry_rfc3339="2031-03-14T12:00:00.000000Z")
    new_agy["token"]["access_token"] = "ya29.refreshed-v2"
    code, body = push_refreshed_harness_credential(
        "http://broker.local",
        "host-alice-1",
        "antigravity",
        expected_version=1,
        payload=new_agy,
        host_token="tok-alice-1",
    )
    assert code == 200 and body is not None and body["version"] == 2

    stale_code, stale_body = push_refreshed_harness_credential(
        "http://broker.local",
        "host-alice-2",
        "antigravity",
        expected_version=1,
        payload=new_agy,
        host_token="tok-alice-2",
    )
    assert stale_code == 409
    assert stale_body is not None and stale_body["detail"]["current_version"] == 2

    v2_resp = client.get(
        "/v1/hosts/host-alice-2/credentials/harness/antigravity",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-2"},
    )
    assert v2_resp.json()["version"] == 2
    assert v2_resp.json()["payload"]["token"]["access_token"] == "ya29.refreshed-v2"
    assert "refresh_token" not in v2_resp.json()["payload"]["token"]

    # Revocation deletes row and next host sync unlinks the materialized file on disk.
    del_resp = client.delete(
        "/v1/credentials/harnesses/claude", headers={"X-Test-User": "alice@example.com"}
    )
    assert del_resp.status_code == 200 and del_resp.json() == {"revoked": True}

    after_revoke = configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        home=host_home,
        host_token="tok-alice-1",
    )
    assert after_revoke["claude"] == "revoked"
    assert not harness_credential_path("claude", host_home).exists()
    assert harness_credential_path("codex", host_home).exists()


def test_broker_operational_error_returns_503_and_preserves_host_files(
    db_uri: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Operational/decrypt failures return HTTP 503 and never trigger active revocation wiping."""
    from omnigent.host import harness_credentials as hc

    key_v1 = os.urandom(32)
    key_v2 = os.urandom(32)
    cipher_v1 = LocalKeySecretCipher({"v1": key_v1}, primary_key_id="v1")
    store = HarnessCredentialStore(db_uri, cipher_v1)
    store.upsert_subscription("alice@example.com", "claude", _sample_claude())
    store.upsert_api_key("alice@example.com", "openai", "sk-proj-example-99887766")

    hosts = _MultiHostStore({("host-alice-1", "tok-alice-1"): "alice@example.com"})
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    def _fake_get(url: str, *, params=None, headers=None, timeout=None):
        path = url.split("http://broker.local", 1)[1]
        return client.get(path, params=params, headers=headers)

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(hc, "_RETRY_BACKOFF_S", (0.0,))
    monkeypatch.setenv("IS_SANDBOX", "1")

    host_home = tmp_path / "host-alice"
    host_home.mkdir(mode=0o700)
    assert configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        harnesses=("claude",),
        home=host_home,
        host_token="tok-alice-1",
    ) == {"claude": "materialized"}
    claude_file = harness_credential_path("claude", host_home)
    assert claude_file.exists()

    # Simulate key file repointing that drops v1: decrypt raises ValueError (operational).
    store._store._cipher = LocalKeySecretCipher({"v2": key_v2}, primary_key_id="v2")

    harness_resp = client.get(
        "/v1/hosts/host-alice-1/credentials/harness/claude",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
    )
    assert harness_resp.status_code == 503

    api_key_resp = client.get(
        "/v1/hosts/host-alice-1/credentials/apikey/openai",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
    )
    assert api_key_resp.status_code == 503

    # Host sync treats 503 as unavailable and preserves the materialized credential on disk.
    during_outage = configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        harnesses=("claude",),
        home=host_home,
        host_token="tok-alice-1",
    )
    assert during_outage == {"claude": "unavailable"}
    assert claude_file.exists()


def test_cas_update_enforces_active_lease_refresh_token_and_expiry_invariants(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host CAS write-back requires an active lease, preserves refresh tokens and expiry."""
    from omnigent.connections import harness as harness_mod

    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    store = HarnessCredentialStore(db_uri, cipher)
    store.upsert_subscription("alice@example.com", "antigravity", _sample_antigravity())

    # 1. No lease held -> rejected.
    with pytest.raises(CredentialConflictError, match="active refresh lease"):
        store.cas_update_subscription(
            "alice@example.com",
            "antigravity",
            expected_version=1,
            payload=_sample_antigravity(expiry_rfc3339="2031-03-14T12:00:00Z"),
            host_id="host-1",
        )

    # 2. Expired lease -> rejected.
    t0 = 1_700_000_000
    monkeypatch.setattr(harness_mod, "now_epoch", lambda: t0)
    assert store.acquire_refresh_lease(
        "alice@example.com", "antigravity", host_id="host-1", ttl_s=10
    )
    monkeypatch.setattr(harness_mod, "now_epoch", lambda: t0 + 10)
    with pytest.raises(CredentialConflictError, match="active refresh lease"):
        store.cas_update_subscription(
            "alice@example.com",
            "antigravity",
            expected_version=1,
            payload=_sample_antigravity(expiry_rfc3339="2031-03-14T12:00:00Z"),
            host_id="host-1",
        )

    # Re-acquire active lease for host-1.
    monkeypatch.setattr(harness_mod, "now_epoch", lambda: t0 + 20)
    assert store.acquire_refresh_lease(
        "alice@example.com", "antigravity", host_id="host-1", ttl_s=60
    )

    # 3. Dropping stored refresh token -> rejected; stored refresh token stays intact.
    no_refresh = {
        "auth_method": "oauth",
        "token": {
            "access_token": "ya29.poisoned-no-refresh",
            "expiry": "2031-03-14T12:00:00Z",
        },
    }
    with pytest.raises(CredentialConflictError, match="refresh token"):
        store.cas_update_subscription(
            "alice@example.com",
            "antigravity",
            expected_version=1,
            payload=no_refresh,
            host_id="host-1",
        )

    # 4. Omitting access_expires_at when stored token has one -> rejected.
    no_expiry = {
        "auth_method": "oauth",
        "token": {
            "access_token": "ya29.missing-expiry",
            "refresh_token": "1//example-refresh-token",
        },
    }
    with pytest.raises(CredentialConflictError, match="access_expires_at"):
        store.cas_update_subscription(
            "alice@example.com",
            "antigravity",
            expected_version=1,
            payload=no_expiry,
            host_id="host-1",
        )

    # Stored row remains untouched at version 1 with refresh token & expiry intact.
    current = store.get_subscription("alice@example.com", "antigravity", with_secret=False)
    assert current is not None
    assert current.version == 1
    assert current.has_refresh_token is True
    assert current.access_expires_at is not None


def test_host_refresh_allowlist_default_and_server_config_opt_in(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Host refresh defaults to antigravity only and supports explicit server config opt-in."""
    from omnigent.connections.harness import (
        HOST_REFRESH_HARNESSES_ENV_VAR,
        resolve_host_refresh_harnesses,
    )

    monkeypatch.delenv(HOST_REFRESH_HARNESSES_ENV_VAR, raising=False)
    assert resolve_host_refresh_harnesses() == frozenset({"antigravity"})
    assert resolve_host_refresh_harnesses(
        server_config={"harness_host_refresh_harnesses": ["claude", "antigravity"]}
    ) == frozenset({"claude", "antigravity"})
    assert (
        resolve_host_refresh_harnesses(server_config={"harness_host_refresh_harnesses": []})
        == frozenset()
    )

    monkeypatch.setenv(HOST_REFRESH_HARNESSES_ENV_VAR, "none")
    assert resolve_host_refresh_harnesses() == frozenset()
    monkeypatch.delenv(HOST_REFRESH_HARNESSES_ENV_VAR, raising=False)

    with pytest.raises(HarnessCredentialError):
        resolve_host_refresh_harnesses(["unknown-harness"])

    # Opt-in via server_config permits claude lease + write-back on the broker route.
    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    store = HarnessCredentialStore(db_uri, cipher)
    store.upsert_subscription("alice@example.com", "claude", _sample_claude())
    hosts = _MultiHostStore({("host-alice-1", "tok-alice-1"): "alice@example.com"})
    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),
            server_config={"harness_host_refresh_harnesses": ["antigravity", "claude"]},
        ),
        prefix="/v1",
    )
    client = TestClient(app)

    lease = client.get(
        "/v1/hosts/host-alice-1/credentials/harness/claude?include_refresh=true",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
    )
    assert lease.status_code == 200
    assert lease.json()["lease_granted"] is True
    assert lease.json()["payload"]["claudeAiOauth"]["refreshToken"] == (
        "sk-ant-ort01-example-refresh-token"
    )
    # codex is still not in the allowlist -> 403.
    assert (
        client.get(
            "/v1/hosts/host-alice-1/credentials/harness/codex?include_refresh=true",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
        ).status_code
        == 403
    )

    refreshed = _sample_claude(exp_epoch_s=1_900_050_000)
    put_resp = client.put(
        "/v1/hosts/host-alice-1/credentials/harness/claude",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-1"},
        json={"expected_version": 1, "payload": refreshed},
    )
    assert put_resp.status_code == 200 and put_resp.json()["version"] == 2


def test_acquire_refresh_lease_single_decrypt_and_verifies_post_read_ownership(
    db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """acquire_refresh_lease decrypts once on grant, 0 on contention, and verifies ownership."""

    class _CountingCipher:
        def __init__(self, inner: LocalKeySecretCipher) -> None:
            self._inner = inner
            self.decrypt_calls = 0

        def encrypt(self, plaintext: str, *, context: Any) -> str:
            return self._inner.encrypt(plaintext, context=context)

        def decrypt(self, ciphertext: str, *, context: Any) -> str | None:
            self.decrypt_calls += 1
            return self._inner.decrypt(ciphertext, context=context)

    spy_cipher = _CountingCipher(LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    store = HarnessCredentialStore(db_uri, spy_cipher)
    store.upsert_subscription("alice@example.com", "antigravity", _sample_antigravity())

    # Granting a lease performs exactly 1 decrypt RPC (no pre-claim probe decrypt).
    leased = store.acquire_refresh_lease("alice@example.com", "antigravity", host_id="host-1")
    assert leased is not None and leased.refresh_lease_host_id == "host-1"
    assert spy_cipher.decrypt_calls == 1

    # Contention by another host performs 0 decrypt RPCs.
    contended = store.acquire_refresh_lease("alice@example.com", "antigravity", host_id="host-2")
    assert contended is None
    assert spy_cipher.decrypt_calls == 1

    # Missing row performs 0 decrypt RPCs.
    missing = store.acquire_refresh_lease("bob@example.com", "antigravity", host_id="host-1")
    assert missing is None
    assert spy_cipher.decrypt_calls == 1

    # Concurrent user upsert clearing the lease between claim and post-read must return None.
    real_get = store._store.get
    cleared_once = False

    def _racy_get(*args: Any, **kwargs: Any) -> Any:
        nonlocal cleared_once
        if not cleared_once and kwargs.get("with_secret"):
            cleared_once = True
            store.upsert_subscription("alice@example.com", "antigravity", _sample_antigravity())
        return real_get(*args, **kwargs)

    monkeypatch.setattr(store._store, "get", _racy_get)
    raced = store.acquire_refresh_lease("alice@example.com", "antigravity", host_id="host-1")
    assert raced is None
    monkeypatch.setattr(store._store, "get", real_get)

    # Corrupt row (soft-fail decrypt -> None) returns None and clears its own lease.
    with get_or_create_engine(db_uri).begin() as conn:
        conn.execute(
            sa.text(
                # pragma: allowlist nextline secret
                "UPDATE connections SET secret_enc = 'corrupt-envelope' "
                "WHERE provider = 'harness:antigravity'"
            )
        )
    corrupt = store.acquire_refresh_lease("alice@example.com", "antigravity", host_id="host-1")
    assert corrupt is None
    meta_after = store.get_subscription("alice@example.com", "antigravity", with_secret=False)
    assert meta_after is not None and meta_after.refresh_lease_host_id is None


def test_create_app_wires_harness_credentials_and_rejects_external_host_tokens(
    db_uri: str, tmp_path: Path
) -> None:
    """Full create_app wiring: managed dynamic host tokens work, external tokens fail 401."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    host_store = HostStore(db_uri)
    conv_store = SqlAlchemyConversationStore(db_uri)
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    harness_store = HarnessCredentialStore(db_uri, cipher)

    external_id = "22222222333344445555666677778888"
    dynamic_id = "66666666777788889999000011112222"
    host_store.set_host_token(external_id, "alice@example.com", "external-tok", name="workstation")
    host_store.register_managed_host(
        host_id=dynamic_id,
        name="dynamic-host",
        user_id="alice@example.com",
        token="dynamic-tok",
        provider="docker",
        sandbox_id="ctr-1",
        token_expires_at=now_epoch() + 3600,
    )

    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        host_store=host_store,
        auth_provider=_HeaderAuthProvider(),
        harness_credential_store=harness_store,
    )
    client = TestClient(app)

    # Unauthenticated user call returns 401 through create_app's error handler.
    assert client.get("/v1/credentials/harnesses").status_code == 401

    put_resp = client.put(
        "/v1/credentials/harnesses/codex",
        headers={"X-Test-User": "alice@example.com"},
        json={"payload": _sample_codex(large=True)},
    )
    assert put_resp.status_code == 200

    # Managed dynamic host (regardless of provider: docker, vm, k8s, etc.) succeeds.
    ok_resp = client.get(
        f"/v1/hosts/{dynamic_id}/credentials/harness/codex",
        headers={MANAGED_HOST_TOKEN_HEADER: "dynamic-tok"},
    )
    assert ok_resp.status_code == 200
    assert ok_resp.json()["connected"] is True
    assert ok_resp.json()["payload"]["tokens"]["refresh_token"] == ""

    # Existing generic host credential route stays unshadowed (404 for unknown provider).
    other_resp = client.get(
        f"/v1/hosts/{dynamic_id}/credentials/unknown-provider",
        headers={MANAGED_HOST_TOKEN_HEADER: "dynamic-tok"},
    )
    assert other_resp.status_code == 404

    # External (non-managed) host token fails closed with 401.
    ext_resp = client.get(
        f"/v1/hosts/{external_id}/credentials/harness/codex",
        headers={MANAGED_HOST_TOKEN_HEADER: "external-tok"},
    )
    assert ext_resp.status_code == 401


def _validation_app(tmp_db: str) -> FastAPI:
    from fastapi.responses import JSONResponse

    from omnigent.errors import OmnigentError

    store = HarnessCredentialStore(tmp_db, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_harness_credentials_router(store, None, auth_provider=_HeaderAuthProvider()),
        prefix="/v1",
    )
    return app


@pytest.mark.parametrize(
    ("method_path", "body"),
    [
        # pragma: allowlist nextline secret
        ("/v1/credentials/api-keys/openai", {"api_key": "sk-test-secret", "base_url": 5}),
        ("/v1/credentials/api-keys/openai", {"api_key": 12345, "extra": "sk-test-secret"}),
        ("/v1/credentials/harnesses/claude", {"payload": "sk-test-secret"}),
    ],
)
def test_malformed_credential_bodies_never_echo_secrets(
    db_uri: str, method_path: str, body: dict[str, Any]
) -> None:
    client = TestClient(_validation_app(db_uri))
    unauth = client.put(method_path, json=body)
    assert unauth.status_code == 401
    authed = client.put(method_path, json=body, headers={"x-test-user": "alice"})
    assert authed.status_code == 422
    for resp in (unauth, authed):
        assert resp.headers["cache-control"] == "no-store"
        assert "sk-test-secret" not in resp.text
        assert "input" not in resp.text


def test_unified_put_enforces_length_bounds_without_echo(db_uri: str) -> None:
    client = TestClient(_validation_app(db_uri))
    headers = {"x-test-user": "alice"}
    long_key = "sk-" + "a" * 16000
    resp = client.put(
        "/v1/credentials/harnesses/openai",
        json={"payload": {"api_key": long_key}},
        headers=headers,
    )
    assert resp.status_code == 400 and long_key not in resp.text
    resp = client.put(
        "/v1/credentials/harnesses/openai",
        # pragma: allowlist nextline secret
        json={"payload": {"api_key": "sk-ok", "base_url": "h" * 3000}},
        headers=headers,
    )
    assert resp.status_code == 400 and "h" * 100 not in resp.text
