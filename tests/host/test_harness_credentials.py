"""Unit tests for the provider-agnostic host harness credential materializer & refresher."""

from __future__ import annotations

import json
import stat
import threading
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.host import harness_credentials as hc
from omnigent.host.identity_env import HOST_TOKEN_FILE_ENV_VAR, MANAGED_SANDBOX_ENV_VAR


def test_noop_outside_managed_sandbox_and_without_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(MANAGED_SANDBOX_ENV_VAR, raising=False)
    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    monkeypatch.delenv(HOST_TOKEN_FILE_ENV_VAR, raising=False)

    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=tmp_path) == {}
    assert hc.start_host_harness_refresh("https://srv.example", "h-1", home=tmp_path) is None

    # Inside sandbox, still a no-op if no host token is configured.
    monkeypatch.setenv(MANAGED_SANDBOX_ENV_VAR, "1")
    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=tmp_path) == {}


def test_materializes_using_host_token_file_and_protects_ambient_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "host.token"
    token_file.write_text("file-backed-launch-token\n", encoding="utf-8")
    monkeypatch.setenv(MANAGED_SANDBOX_ENV_VAR, "1")
    monkeypatch.delenv("OMNIGENT_HOST_TOKEN", raising=False)
    monkeypatch.setenv(HOST_TOKEN_FILE_ENV_VAR, str(token_file))

    home = tmp_path / "home"
    home.mkdir(mode=0o700)

    # Pre-existing user-managed codex file (NOT in broker manifest) must survive unconnected reply.
    ambient_codex = hc.harness_credential_path("codex", home)
    ambient_codex.parent.mkdir(parents=True, mode=0o700)
    ambient_codex.write_text('{"ambient":true}', encoding="utf-8")

    seen_tokens: list[str] = []

    def _fake_get(url: str, *, params=None, headers=None, timeout=None) -> httpx.Response:
        seen_tokens.append((headers or {}).get("X-Omnigent-Host-Token", ""))
        if url.endswith("/claude"):
            return httpx.Response(
                200,
                json={
                    "connected": True,
                    "version": 1,
                    "payload": {"claudeAiOauth": {"accessToken": "tok-1"}},
                },
            )
        if url.endswith("/codex"):
            return httpx.Response(200, json={"connected": False})
        return httpx.Response(503, text="unavailable")

    monkeypatch.setattr(httpx, "get", _fake_get)
    monkeypatch.setattr(hc, "_RETRY_BACKOFF_S", (0.0,))

    outcomes = hc.configure_host_harnesses("https://srv.example", "host-1", home=home)
    assert outcomes == {
        "claude": "materialized",
        "codex": "unconnected",
        "antigravity": "unavailable",
    }
    assert all(tok == "file-backed-launch-token" for tok in seen_tokens)

    claude_path = hc.harness_credential_path("claude", home)
    assert claude_path.exists()
    assert stat.S_IMODE(claude_path.stat().st_mode) == 0o600
    assert json.loads(claude_path.read_text(encoding="utf-8")) == {
        "claudeAiOauth": {"accessToken": "tok-1"}
    }
    # Ambient codex file was NOT touched.
    assert json.loads(ambient_codex.read_text(encoding="utf-8")) == {"ambient": True}

    # Transient outage on a subsequent tick must NOT wipe materialized claude file.
    def _transient_fail(url: str, *, params=None, headers=None, timeout=None) -> httpx.Response:
        return httpx.Response(502, text="bad gateway")

    monkeypatch.setattr(httpx, "get", _transient_fail)
    outage_outcomes = hc.configure_host_harnesses(
        "https://srv.example", "host-1", harnesses=("claude",), home=home
    )
    assert outage_outcomes == {"claude": "unavailable"}
    assert claude_path.exists()

    # Definitive connected=False DOES wipe the broker-managed claude file.
    def _revoked(url: str, *, params=None, headers=None, timeout=None) -> httpx.Response:
        return httpx.Response(200, json={"connected": False})

    monkeypatch.setattr(httpx, "get", _revoked)
    revoked_outcomes = hc.configure_host_harnesses(
        "https://srv.example", "host-1", harnesses=("claude",), home=home
    )
    assert revoked_outcomes == {"claude": "revoked"}
    assert not claude_path.exists()


def test_background_refresher_ticks_and_stops_cleanly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(MANAGED_SANDBOX_ENV_VAR, "1")
    called = threading.Event()
    calls: list[tuple[str, str]] = []

    def _fake_configure(server_url: str, host_id: str, **kwargs: Any) -> dict[str, str]:
        calls.append((server_url, host_id))
        called.set()
        return {"claude": "materialized"}

    monkeypatch.setattr(hc, "configure_host_harnesses", _fake_configure)
    stop_event = threading.Event()
    thread = hc.start_host_harness_refresh(
        "https://srv.example",
        "host-9",
        home=tmp_path,
        interval_s=0.01,
        stop_event=stop_event,
    )
    assert thread is not None
    assert called.wait(timeout=2.0)
    stop_event.set()
    thread.join(timeout=2.0)
    assert not thread.is_alive()
    assert calls[0] == ("https://srv.example", "host-9")


def test_sync_switch_enables_non_sandbox_hosts_and_can_disable_sandbox_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OMNIGENT_HARNESS_CREDENTIAL_SYNC opts plain ephemeral hosts in/out of the sync."""
    monkeypatch.setenv("OMNIGENT_HOST_TOKEN", "launch-token")
    monkeypatch.delenv(MANAGED_SANDBOX_ENV_VAR, raising=False)
    monkeypatch.delenv(hc.SYNC_ENV_VAR, raising=False)
    seen: list[str] = []

    def _fake_get(url: str, *, params=None, headers=None, timeout=None) -> httpx.Response:
        seen.append(url)
        return httpx.Response(
            200,
            json={"connected": True, "version": 3, "payload": {"tokens": {"access_token": "a"}}},
        )

    monkeypatch.setattr(hc.httpx, "get", _fake_get)
    home = tmp_path / "home"
    home.mkdir()

    # Default: neither sandbox nor switch -> no-op, no network.
    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=home) == {}
    assert seen == []

    # Operator opt-in for a plain Docker/VM host.
    monkeypatch.setenv(hc.SYNC_ENV_VAR, "1")
    outcomes = hc.configure_host_harnesses("https://srv.example", "h-1", home=home)
    assert set(outcomes.values()) == {"materialized"}
    target = hc.harness_credential_path("codex", home)
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    assert json.loads(target.read_text()) == {"tokens": {"access_token": "a"}}

    # Explicit off beats IS_SANDBOX=1.
    seen.clear()
    monkeypatch.setenv(MANAGED_SANDBOX_ENV_VAR, "1")
    monkeypatch.setenv(hc.SYNC_ENV_VAR, "0")
    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=home) == {}
    assert hc.start_host_harness_refresh("https://srv.example", "h-1", home=home) is None
    assert seen == []


def test_revocation_wipes_only_broker_managed_files_on_opted_in_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_HOST_TOKEN", "launch-token")
    monkeypatch.delenv(MANAGED_SANDBOX_ENV_VAR, raising=False)
    monkeypatch.setenv(hc.SYNC_ENV_VAR, "1")
    home = tmp_path / "home"
    home.mkdir()
    state = {"connected": True}

    def _fake_get(url: str, *, params=None, headers=None, timeout=None) -> httpx.Response:
        if not url.endswith("/claude"):
            return httpx.Response(200, json={"connected": False})
        if state["connected"]:
            return httpx.Response(
                200, json={"connected": True, "version": 1, "payload": {"claudeAiOauth": {}}}
            )
        return httpx.Response(200, json={"connected": False})

    monkeypatch.setattr(hc.httpx, "get", _fake_get)
    ambient = hc.harness_credential_path("codex", home)
    ambient.parent.mkdir(parents=True)
    ambient.write_text("{}", encoding="utf-8")

    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=home)["claude"] == (
        "materialized"
    )
    claude_file = hc.harness_credential_path("claude", home)
    assert claude_file.exists()
    state["connected"] = False  # user revoked in the UI/CLI
    assert hc.configure_host_harnesses("https://srv.example", "h-1", home=home)["claude"] == (
        "revoked"
    )
    assert not claude_file.exists()
    assert ambient.exists()
