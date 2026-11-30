"""User-scoped credential enrollment API: kinds, caller isolation, and secret non-leakage."""

from __future__ import annotations

import json
import logging
import os
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent.connections.harness import HarnessCredentialStore
from omnigent.errors import OmnigentError
from omnigent.server.routes.harness_credentials import create_harness_credentials_router
from omnigent.stores.credential_store.local_key_cipher import LocalKeySecretCipher
from tests.server.routes.test_harness_credentials import (
    _HeaderAuthProvider,
    _sample_antigravity,
    _sample_claude,
)

ALICE = {"X-Test-User": "alice@example.com"}
BOB = {"X-Test-User": "bob@example.com"}
API_KEY = "sk-ant-api03-SUPERSECRETVALUE0123456789"


@pytest.fixture()
def client(db_uri: str) -> TestClient:
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_harness_credentials_router(store, None, auth_provider=_HeaderAuthProvider()),
        prefix="/v1",
    )
    return TestClient(app)


def test_requires_authentication(client: TestClient) -> None:
    assert client.get("/v1/credentials/harnesses").status_code == 401
    assert client.put("/v1/credentials/harnesses/claude", json={"payload": {}}).status_code == 401
    assert client.delete("/v1/credentials/harnesses/openai").status_code == 401


def test_unknown_kind_is_404(client: TestClient) -> None:
    assert (
        client.put(
            "/v1/credentials/harnesses/nope", headers=ALICE, json={"payload": {}}
        ).status_code
        == 404
    )
    assert client.delete("/v1/credentials/harnesses/nope", headers=ALICE).status_code == 404


def test_api_key_kind_roundtrip_on_unified_route(client: TestClient) -> None:
    put = client.put(
        "/v1/credentials/harnesses/anthropic",
        headers=ALICE,
        json={"payload": {"api_key": API_KEY, "base_url": "https://gw.example/v1"}},
    )
    assert put.status_code == 200, put.text
    assert API_KEY not in put.text
    listing = client.get("/v1/credentials/harnesses", headers=ALICE)
    entry = listing.json()["api_keys"]["anthropic"]
    assert entry["connected"] is True
    assert API_KEY not in listing.text
    assert client.get("/v1/credentials/harnesses", headers=BOB).json()["api_keys"][
        "anthropic"
    ] == {
        "family": "anthropic",
        "connected": False,
    }
    deleted = client.delete("/v1/credentials/harnesses/anthropic", headers=ALICE)
    assert deleted.json() == {"revoked": True}
    assert client.delete("/v1/credentials/harnesses/anthropic", headers=ALICE).json() == {
        "revoked": False
    }


@pytest.mark.parametrize(
    "payload",
    [{}, {"api_key": ""}, {"api_key": "   "}, {"api_key": 7}, {"api_key": "k", "base_url": 3}],
)
def test_api_key_payload_validation(client: TestClient, payload: dict[str, Any]) -> None:
    resp = client.put("/v1/credentials/harnesses/openai", headers=ALICE, json={"payload": payload})
    assert resp.status_code == 400


def test_invalid_subscription_payload_is_400(client: TestClient) -> None:
    resp = client.put(
        "/v1/credentials/harnesses/claude", headers=ALICE, json={"payload": {"unrelated": 1}}
    )
    assert resp.status_code == 400


def test_users_cannot_read_overwrite_or_revoke_each_other(client: TestClient) -> None:
    assert (
        client.put(
            "/v1/credentials/harnesses/claude", headers=ALICE, json={"payload": _sample_claude()}
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/v1/credentials/harnesses/anthropic",
            headers=ALICE,
            json={"payload": {"api_key": API_KEY}},
        ).status_code
        == 200
    )

    bob = client.get("/v1/credentials/harnesses", headers=BOB).json()
    assert bob["harnesses"]["claude"]["connected"] is False
    assert bob["api_keys"]["anthropic"]["connected"] is False

    # Bob's revoke is a no-op against Alice's rows.
    assert client.delete("/v1/credentials/harnesses/claude", headers=BOB).json() == {
        "revoked": False
    }
    assert client.delete("/v1/credentials/harnesses/anthropic", headers=BOB).json() == {
        "revoked": False
    }

    # Bob enrolling his own antigravity does not touch Alice's claude row.
    assert (
        client.put(
            "/v1/credentials/harnesses/antigravity",
            headers=BOB,
            json={"payload": _sample_antigravity()},
        ).status_code
        == 200
    )
    alice = client.get("/v1/credentials/harnesses", headers=ALICE).json()
    assert alice["harnesses"]["claude"]["connected"] is True
    assert alice["harnesses"]["antigravity"]["connected"] is False
    assert alice["api_keys"]["anthropic"]["connected"] is True


def test_no_secret_in_any_response_or_log(
    client: TestClient, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    claude = _sample_claude()
    secrets = [
        claude["claudeAiOauth"]["accessToken"],
        claude["claudeAiOauth"]["refreshToken"],
        API_KEY,
    ]
    responses = [
        client.put("/v1/credentials/harnesses/claude", headers=ALICE, json={"payload": claude}),
        client.put(
            "/v1/credentials/harnesses/anthropic",
            headers=ALICE,
            json={"payload": {"api_key": API_KEY}},
        ),
        client.get("/v1/credentials/harnesses", headers=ALICE),
        client.delete("/v1/credentials/harnesses/claude", headers=ALICE),
    ]
    # Rejected payloads must not echo the secret back in validation errors either.
    responses.append(
        client.put(
            "/v1/credentials/harnesses/openai",
            headers=ALICE,
            json={"payload": {"api_key": 7, "x": API_KEY}},
        )
    )
    for resp in responses:
        if resp.status_code == 200:
            assert resp.headers["cache-control"] == "no-store"
        blob = resp.text + json.dumps(dict(resp.headers))
        for secret in secrets:
            assert secret not in blob
    log_text = "\n".join(r.getMessage() for r in caplog.records)
    for secret in secrets:
        assert secret not in log_text
