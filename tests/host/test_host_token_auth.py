"""Unit tests for per-host token resolution and runner environment isolation."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.host.connect import _RUNNER_ENV_ALLOWLIST, HostProcess
from omnigent.host.identity import (
    HOST_TOKEN_ENV_VAR,
    HOST_TOKEN_FILE_ENV_VAR,
    MANAGED_HOST_TOKEN_HEADER,
    HostIdentity,
    resolve_host_token,
)


def test_resolve_host_token_prefers_env_then_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "host.token"
    token_file.write_text("file-token-v1\n", encoding="utf-8")

    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.delenv(HOST_TOKEN_FILE_ENV_VAR, raising=False)
    assert resolve_host_token() is None

    monkeypatch.setenv(HOST_TOKEN_FILE_ENV_VAR, str(token_file))
    assert resolve_host_token() == "file-token-v1"

    # Re-read on subsequent calls picks up rotated token without restart.
    token_file.write_text("file-token-v2\n", encoding="utf-8")
    assert resolve_host_token() == "file-token-v2"

    # Direct env var takes precedence over file.
    monkeypatch.setenv(HOST_TOKEN_ENV_VAR, "direct-token")
    assert resolve_host_token() == "direct-token"


def test_resolve_host_token_missing_file_returns_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv(HOST_TOKEN_FILE_ENV_VAR, str(tmp_path / "does-not-exist.token"))
    assert resolve_host_token() is None


def test_host_connect_headers_use_token_file_and_runners_never_inherit_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_file = tmp_path / "host.token"
    token_file.write_text("secret-host-token\n", encoding="utf-8")
    monkeypatch.delenv(HOST_TOKEN_ENV_VAR, raising=False)
    monkeypatch.setenv(HOST_TOKEN_FILE_ENV_VAR, str(token_file))

    daemon = HostProcess(
        server_url="https://omnigent.example.com",
        identity=HostIdentity(host_id="11111111222233334444555566667777", name="dev-box"),
    )
    headers = daemon._build_connect_headers()
    assert headers[MANAGED_HOST_TOKEN_HEADER] == "secret-host-token"
    assert "Authorization" not in headers
    assert daemon._current_auth_token() is None

    # Neither token env var may leak into spawned runner environments.
    assert HOST_TOKEN_ENV_VAR not in _RUNNER_ENV_ALLOWLIST
    assert HOST_TOKEN_FILE_ENV_VAR not in _RUNNER_ENV_ALLOWLIST


def test_cli_host_token_create_and_revoke(monkeypatch: pytest.MonkeyPatch) -> None:
    """`omnigent host token create` and `revoke` call the token endpoints cleanly."""
    import httpx
    from click.testing import CliRunner

    from omnigent.cli import cli

    host_id = "11111111222233334444555566667777"
    seen: list[tuple[str, str]] = []

    def _fake_post(url: str, **kwargs):
        seen.append(("POST", url))
        return httpx.Response(
            200,
            json={"host_id": host_id, "token": "minted-tok-123", "expires_at": None},
            request=httpx.Request("POST", url),
        )

    def _fake_delete(url: str, **kwargs):
        seen.append(("DELETE", url))
        return httpx.Response(
            200,
            json={"host_id": host_id, "revoked": True},
            request=httpx.Request("DELETE", url),
        )

    monkeypatch.setattr(httpx, "post", _fake_post)
    monkeypatch.setattr(httpx, "delete", _fake_delete)

    runner = CliRunner()
    created = runner.invoke(
        cli,
        [
            "host",
            "token",
            "create",
            "--server",
            "https://omnigent.example.com",
            "--host-id",
            host_id,
        ],
    )
    assert created.exit_code == 0, created.output
    assert "minted-tok-123" in created.output

    revoked = runner.invoke(
        cli,
        [
            "host",
            "token",
            "revoke",
            "--server",
            "https://omnigent.example.com",
            "--host-id",
            host_id,
        ],
    )
    assert revoked.exit_code == 0, revoked.output
    assert seen == [
        ("POST", f"https://omnigent.example.com/v1/hosts/{host_id}/token"),
        ("DELETE", f"https://omnigent.example.com/v1/hosts/{host_id}/token"),
    ]
