"""Tests for the Android Digital Asset Links statement."""

from __future__ import annotations

import httpx
import pytest

from omnigent.server.android_asset_links import (
    ASSET_LINKS_PACKAGE_ENV,
    ASSET_LINKS_SHA256_ENV,
    android_apk_key_hash_origins,
    build_asset_links,
    normalize_fingerprint,
)

FP = ":".join(["AB"] * 32)


def test_normalize_accepts_colon_and_bare_hex() -> None:
    assert normalize_fingerprint(FP.lower()) == FP
    assert normalize_fingerprint("ab" * 32) == FP
    assert normalize_fingerprint("nope") is None
    assert normalize_fingerprint("AB:CD") is None


def test_unconfigured_returns_none() -> None:
    assert build_asset_links({}) is None
    assert build_asset_links({ASSET_LINKS_SHA256_ENV: "garbage"}) is None


def test_builds_statement_with_default_package_and_dedupes() -> None:
    doc = build_asset_links({ASSET_LINKS_SHA256_ENV: f"{FP}, {FP.lower()}\n{'CD' * 32}"})
    assert doc is not None
    target = doc[0]["target"]
    assert target["package_name"] == "ai.omnigent.android"  # type: ignore[index]
    assert target["sha256_cert_fingerprints"] == [FP, ":".join(["CD"] * 32)]  # type: ignore[index]
    assert "delegate_permission/common.get_login_creds" in doc[0]["relation"]  # type: ignore[operator]


def test_custom_and_invalid_package() -> None:
    env = {ASSET_LINKS_SHA256_ENV: FP, ASSET_LINKS_PACKAGE_ENV: "ai.omnigent.android.debug"}
    doc = build_asset_links(env)
    assert doc is not None and doc[0]["target"]["package_name"] == "ai.omnigent.android.debug"  # type: ignore[index]
    assert build_asset_links({**env, ASSET_LINKS_PACKAGE_ENV: "bad package!"}) is None


def test_apk_key_hash_origins_are_unpadded_base64url() -> None:
    assert android_apk_key_hash_origins({}) == []
    assert android_apk_key_hash_origins({ASSET_LINKS_SHA256_ENV: f"garbage {FP} {'FB' * 32}"}) == [
        "android:apk-key-hash:q6urq6urq6urq6urq6urq6urq6urq6urq6urq6urq6s",
        "android:apk-key-hash:-_v7-_v7-_v7-_v7-_v7-_v7-_v7-_v7-_v7-_v7-_s",
    ]


@pytest.mark.asyncio
async def test_route_404_then_200(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(ASSET_LINKS_SHA256_ENV, raising=False)
    resp = await client.get("/.well-known/assetlinks.json", headers={"Cookie": ""})
    assert resp.status_code == 404
    monkeypatch.setenv(ASSET_LINKS_SHA256_ENV, FP)
    resp = await client.get("/.well-known/assetlinks.json", headers={"Cookie": ""})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    assert resp.json()[0]["target"]["sha256_cert_fingerprints"] == [FP]
