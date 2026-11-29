"""Tests for the per-user harness credentials storage & broker spike (#2230)."""

from __future__ import annotations

import base64
import json
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from omnigent.connections.harness import (
    CredentialConflictError,
    HarnessCredentialError,
    HarnessCredentialStore,
    reader_only_payload,
)
from omnigent.host.harness_credentials import (
    configure_host_harnesses,
    harness_credential_path,
    push_refreshed_harness_credential,
)
from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.server.routes.harness_credentials import create_harness_credentials_router
from omnigent.stores.credential_store.local_key_cipher import (
    CREDENTIAL_KEY_FILE_ENV_VAR,
    LocalKeySecretCipher,
    load_local_keyring,
)
from omnigent.stores.credential_store.secret_cipher import (
    CREDENTIAL_CIPHER_ENV_VAR,
    build_secret_cipher,
)


def _make_jwt(exp: int, *, padding_bytes: int = 0) -> str:
    hdr = base64.urlsafe_b64encode(b'{"alg":"RS256","typ":"JWT"}').decode().rstrip("=")
    claims: dict[str, Any] = {"exp": exp, "sub": "user-example"}
    if padding_bytes > 0:
        claims["pad"] = "a" * padding_bytes
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    sig = base64.urlsafe_b64encode(b"sig-example-bytes").decode().rstrip("=")
    return f"{hdr}.{body}.{sig}"


def _sample_claude(exp_epoch_s: int = 1_900_000_000) -> dict[str, Any]:
    return {
        "claudeAiOauth": {
            "accessToken": "sk-ant-oat01-example-access",
            "refreshToken": "sk-ant-ort01-example-refresh",
            "expiresAt": exp_epoch_s * 1000,
            "refreshTokenExpiresAt": (exp_epoch_s + 86400 * 30) * 1000,
            "scopes": ["user:inference"],
            "subscriptionType": "max",
        }
    }


def _sample_codex(exp_epoch_s: int = 1_900_000_000, *, large: bool = False) -> dict[str, Any]:
    pad = 1500 if large else 0
    return {
        "auth_mode": "chatgpt",
        "OPENAI_API_KEY": None,
        "tokens": {
            "id_token": _make_jwt(exp_epoch_s, padding_bytes=pad),
            "access_token": _make_jwt(exp_epoch_s, padding_bytes=pad),
            "refresh_token": "rt_example_codex_refresh_token",
            "oauth_provenance": {
                "issuer": "https://auth.example.com",
                "client_id": "app_example_client",
            },
            "account_id": "acct-example-1234",
        },
        "last_refresh": "2026-11-29T12:00:00.000000Z",
    }


def _sample_antigravity(expiry_rfc3339: str = "2030-01-01T12:00:00.123456789Z") -> dict[str, Any]:
    return {
        "auth_method": "consumer",
        "id_token_email": "alice@example.com",
        "token": {
            "access_token": "ya29.example-access-token",
            "token_type": "Bearer",
            "refresh_token": "1//example-refresh-token",
            "expiry": expiry_rfc3339,
            "expires_in": 3599,
        },
    }


@dataclass
class _Managed:
    user_id: str


class _MultiHostStore:
    def __init__(self, hosts: dict[tuple[str, str], str]) -> None:
        self._hosts = hosts

    def resolve_launch_token(self, host_id: str, token: str) -> _Managed | None:
        owner = self._hosts.get((host_id, token))
        return _Managed(owner) if owner is not None else None


class _HeaderAuthProvider:
    """Test auth provider reading caller identity from ``X-Test-User``."""

    def get_user_id(self, request: Any) -> str | None:
        return request.headers.get("x-test-user")


# ── LocalKeySecretCipher ──────────────────────────────────────────────────────


def test_local_key_cipher_context_binding_rotation_and_large_payload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    key_v1 = os.urandom(32)
    key_v2 = os.urandom(32)
    ctx_alice = {"workspace_id": "0", "user_id": "alice@example.com", "provider": "harness:codex"}
    ctx_bob = {"workspace_id": "0", "user_id": "bob@example.com", "provider": "harness:codex"}

    cipher_v1 = LocalKeySecretCipher({"v1": key_v1}, primary_key_id="v1")
    large_codex_json = json.dumps(_sample_codex(large=True))
    assert len(large_codex_json.encode("utf-8")) > 4096

    ct = cipher_v1.encrypt(large_codex_json, context=ctx_alice)
    assert "rt_example_codex_refresh_token" not in ct
    assert cipher_v1.decrypt(ct, context=ctx_alice) == large_codex_json
    # Cross-user context mismatch degrades to None (never returns plaintext).
    assert cipher_v1.decrypt(ct, context=ctx_bob) is None

    # Key rotation: v2 is primary for writes, v1 stays readable for existing ciphertexts.
    keyring_file = tmp_path / "keyring.json"
    keyring_file.write_text(
        json.dumps(
            {
                "primary": "v2",
                "keys": {
                    "v1": base64.urlsafe_b64encode(key_v1).decode(),
                    "v2": base64.urlsafe_b64encode(key_v2).decode(),
                },
            }
        ),
        encoding="utf-8",
    )
    primary, loaded = load_local_keyring(keyring_file)
    assert primary == "v2"
    cipher_rotated = LocalKeySecretCipher(loaded, primary_key_id=primary)
    assert cipher_rotated.decrypt(ct, context=ctx_alice) == large_codex_json

    # Dropping v1 raises store-wide misconfiguration rather than masking as user disconnect.
    cipher_missing_v1 = LocalKeySecretCipher({"v2": key_v2}, primary_key_id="v2")
    with pytest.raises(ValueError, match="unknown key_id"):
        cipher_missing_v1.decrypt(ct, context=ctx_alice)

    # build_secret_cipher auto-detects OMNIGENT_CREDENTIAL_KEY_FILE.
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_KMS_KEY_ID", raising=False)
    monkeypatch.delenv("OMNIGENT_CREDENTIAL_VAULT_KEY", raising=False)
    monkeypatch.setenv(CREDENTIAL_CIPHER_ENV_VAR, "local_key")
    monkeypatch.setenv(CREDENTIAL_KEY_FILE_ENV_VAR, str(keyring_file))
    built = build_secret_cipher()
    assert isinstance(built, LocalKeySecretCipher)


# ── HarnessCredentialStore ────────────────────────────────────────────────────


def test_reader_only_strips_refresh_tokens_for_all_harnesses() -> None:
    claude = reader_only_payload("claude", _sample_claude())
    assert "refreshToken" not in claude["claudeAiOauth"]
    assert "refreshTokenExpiresAt" not in claude["claudeAiOauth"]
    assert claude["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-example-access"

    codex = reader_only_payload("codex", _sample_codex())
    assert codex["tokens"]["refresh_token"] == ""
    assert codex["tokens"]["access_token"]

    agy = reader_only_payload("antigravity", _sample_antigravity())
    assert "refresh_token" not in agy["token"]
    assert agy["token"]["access_token"] == "ya29.example-access-token"


def test_store_cas_refresh_lease_and_api_key_extensibility(db_uri: str) -> None:
    cipher = LocalKeySecretCipher.from_raw_key(os.urandom(32))
    store = HarnessCredentialStore(db_uri, cipher)

    stored = store.upsert_subscription("alice@example.com", "codex", _sample_codex(large=True))
    assert stored.version == 1
    assert stored.has_refresh_token is True

    # Default read strips refresh token.
    reader = store.get_subscription("alice@example.com", "codex", with_secret=True)
    assert reader is not None and reader.payload is not None
    assert reader.payload["tokens"]["refresh_token"] == ""

    # Single-writer refresh lease grants full credential to host-1, denies host-2.
    leased_1 = store.acquire_refresh_lease("alice@example.com", "codex", host_id="host-1")
    assert leased_1 is not None and leased_1.payload is not None
    assert leased_1.payload["tokens"]["refresh_token"] == "rt_example_codex_refresh_token"
    assert store.acquire_refresh_lease("alice@example.com", "codex", host_id="host-2") is None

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

    # Valid CAS write-back bumps version to 2 and releases the lease.
    updated = store.cas_update_subscription(
        "alice@example.com",
        "codex",
        expected_version=1,
        payload=_sample_codex(exp_epoch_s=1_900_010_000),
        host_id="host-1",
    )
    assert updated.version == 2
    assert updated.refresh_lease_host_id is None

    # Stale expected_version=1 now fails.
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
        "alice@example.com", "anthropic", "sk-ant-api03-example-12345678"
    )
    assert key_entry.key_hint == "sk-a...5678"
    assert store.get_api_key("alice@example.com", "anthropic", with_secret=True).api_key == (  # type: ignore[union-attr]
        "sk-ant-api03-example-12345678"
    )

    # Invalid payload is rejected before DB write.
    with pytest.raises(HarnessCredentialError):
        store.upsert_subscription("alice@example.com", "claude", {"claudeAiOauth": {}})


# ── Broker Routes + Per-User Isolation + Host Materializer ────────────────────


def test_broker_per_user_isolation_cas_and_revocation(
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

    app = FastAPI()
    app.include_router(
        create_harness_credentials_router(
            store,
            hosts,  # type: ignore[arg-type]
            auth_provider=_HeaderAuthProvider(),  # type: ignore[arg-type]
        ),
        prefix="/v1",
    )
    client = TestClient(app)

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
        assert resp.json()["connected"] is True

    # Status endpoint never leaks tokens.
    status_resp = client.get(
        "/v1/credentials/harnesses", headers={"X-Test-User": "alice@example.com"}
    )
    assert status_resp.status_code == 200
    assert "sk-ant-oat01" not in status_resp.text
    assert "rt_example_codex" not in status_resp.text

    # Bob's pod CANNOT read Alice's credentials.
    for harness in ("claude", "codex", "antigravity"):
        resp = client.get(
            f"/v1/hosts/host-bob-1/credentials/harness/{harness}",
            headers={MANAGED_HOST_TOKEN_HEADER: "tok-bob-1"},
        )
        assert resp.status_code == 200
        assert resp.json() == {"connected": False}

    # Invalid host token is rejected with 401.
    bad = client.get(
        "/v1/hosts/host-alice-1/credentials/harness/claude",
        headers={MANAGED_HOST_TOKEN_HEADER: "wrong-token"},
    )
    assert bad.status_code == 401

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

    pod_home = tmp_path / "pod-alice"
    pod_home.mkdir(mode=0o700)
    outcomes = configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        home=pod_home,
        host_token="tok-alice-1",
    )
    assert outcomes == {
        "claude": "materialized",
        "codex": "materialized",
        "antigravity": "materialized",
    }

    # All materialized files are 0600 and carry NO refresh tokens.
    for harness in ("claude", "codex", "antigravity"):
        fpath = harness_credential_path(harness, pod_home)
        assert fpath.exists()
        assert stat.S_IMODE(fpath.stat().st_mode) == 0o600
        content = json.loads(fpath.read_text(encoding="utf-8"))
        if harness == "claude":
            assert "refreshToken" not in content["claudeAiOauth"]
        elif harness == "codex":
            assert content["tokens"]["refresh_token"] == ""
        else:
            assert "refresh_token" not in content["token"]

    # CAS write-back from host-alice-1 bumps version; stale write gets 409; host-alice-2 sees v2.
    new_claude = _sample_claude(exp_epoch_s=1_900_050_000)
    new_claude["claudeAiOauth"]["accessToken"] = "sk-ant-oat01-refreshed-v2"
    code, body = push_refreshed_harness_credential(
        "http://broker.local",
        "host-alice-1",
        "claude",
        expected_version=1,
        payload=new_claude,
        host_token="tok-alice-1",
    )
    assert code == 200 and body is not None and body["version"] == 2

    stale_code, _ = push_refreshed_harness_credential(
        "http://broker.local",
        "host-alice-2",
        "claude",
        expected_version=1,
        payload=new_claude,
        host_token="tok-alice-2",
    )
    assert stale_code == 409

    v2_resp = client.get(
        "/v1/hosts/host-alice-2/credentials/harness/claude",
        headers={MANAGED_HOST_TOKEN_HEADER: "tok-alice-2"},
    )
    assert v2_resp.json()["version"] == 2
    assert v2_resp.json()["payload"]["claudeAiOauth"]["accessToken"] == "sk-ant-oat01-refreshed-v2"

    # Revocation deletes row and next host sync unlinks the materialized file on disk.
    del_resp = client.delete(
        "/v1/credentials/harnesses/claude", headers={"X-Test-User": "alice@example.com"}
    )
    assert del_resp.status_code == 200 and del_resp.json() == {"revoked": True}

    after_revoke = configure_host_harnesses(
        "http://broker.local",
        "host-alice-1",
        home=pod_home,
        host_token="tok-alice-1",
    )
    assert after_revoke["claude"] == "revoked"
    assert not harness_credential_path("claude", pod_home).exists()
    assert harness_credential_path("codex", pod_home).exists()
