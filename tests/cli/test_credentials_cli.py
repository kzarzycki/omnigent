"""`omnigent credentials` push / list / revoke against an in-process server."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest
from click.testing import CliRunner
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from omnigent import cli_credentials
from omnigent.cli import cli
from omnigent.connections.harness import HarnessCredentialStore
from omnigent.errors import OmnigentError
from omnigent.server.routes.harness_credentials import create_harness_credentials_router
from omnigent.stores.credential_store.local_key_cipher import LocalKeySecretCipher
from tests.server.routes.test_harness_credentials import _HeaderAuthProvider, _sample_claude

API_KEY = "sk-openai-TOPSECRETKEY0123456789"


def _build_app(store: HarnessCredentialStore) -> FastAPI:
    app = FastAPI()

    @app.exception_handler(OmnigentError)
    async def _handle(_request: Any, exc: OmnigentError) -> JSONResponse:
        return JSONResponse(status_code=exc.http_status, content={"detail": exc.message})

    app.include_router(
        create_harness_credentials_router(store, None, auth_provider=_HeaderAuthProvider()),
        prefix="/v1",
    )
    return app


@pytest.fixture()
def store(db_uri: str, monkeypatch: pytest.MonkeyPatch) -> HarnessCredentialStore:
    store = HarnessCredentialStore(db_uri, LocalKeySecretCipher.from_raw_key(os.urandom(32)))
    app = _build_app(store)
    users = {"user": "alice@example.com"}
    monkeypatch.setattr(
        cli_credentials,
        "_client",
        lambda server: TestClient(app, headers={"X-Test-User": users["user"]}),
    )
    monkeypatch.setattr(store, "_test_users", users, raising=False)
    return store


def _run(*args: str, input: str | None = None) -> Any:
    return CliRunner().invoke(cli, ["credentials", *args], input=input)


def test_push_from_file_list_and_revoke_never_print_secrets(
    store: HarnessCredentialStore, tmp_path: Path
) -> None:
    claude = _sample_claude()
    login = tmp_path / "creds.json"
    login.write_text(json.dumps(claude), encoding="utf-8")

    pushed = _run("push", "claude", "--file", str(login))
    assert pushed.exit_code == 0, pushed.output
    assert "Enrolled claude" in pushed.output

    listed = _run("list")
    assert listed.exit_code == 0, listed.output
    claude_line = next(line for line in listed.output.splitlines() if line.startswith("claude"))
    assert "enrolled" in claude_line and "not enrolled" not in claude_line
    assert "not enrolled" in next(
        line for line in listed.output.splitlines() if line.startswith("codex")
    )

    as_json = _run("list", "--json")
    assert json.loads(as_json.output)["harnesses"]["claude"]["connected"] is True

    for out in (pushed.output, listed.output, as_json.output):
        assert claude["claudeAiOauth"]["accessToken"] not in out
        assert claude["claudeAiOauth"]["refreshToken"] not in out

    revoked = _run("revoke", "claude", "--yes")
    assert revoked.exit_code == 0 and "Revoked claude" in revoked.output
    again = _run("revoke", "claude", "--yes")
    assert "No claude credential was enrolled" in again.output


def test_push_default_file_uses_harness_location(
    store: HarnessCredentialStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / ".claude" / ".credentials.json"
    path.parent.mkdir()
    path.write_text(json.dumps(_sample_claude()), encoding="utf-8")
    monkeypatch.setattr(cli_credentials, "default_credential_file", lambda kind: path)
    assert _run("push", "claude").exit_code == 0
    missing = tmp_path / "nope.json"
    monkeypatch.setattr(cli_credentials, "default_credential_file", lambda kind: missing)
    result = _run("push", "claude")
    assert result.exit_code != 0 and "log in with the claude CLI first" in result.output


def test_push_api_key_from_stdin_and_prompt_stay_hidden(store: HarnessCredentialStore) -> None:
    result = _run(
        "push", "openai", "--stdin", "--base-url", "https://gw.example/v1", input=API_KEY + "\n"
    )
    assert result.exit_code == 0, result.output
    assert API_KEY not in result.output
    listed = _run("list", "--json")
    assert json.loads(listed.output)["api_keys"]["openai"]["connected"] is True
    assert API_KEY not in listed.output

    prompted = _run("push", "gemini", input="AIzaPROMPTEDSECRET\n")
    assert prompted.exit_code == 0, prompted.output
    assert "AIzaPROMPTEDSECRET" not in prompted.output


def test_rejects_bad_input_without_echoing_it(store: HarnessCredentialStore) -> None:
    bad_json = _run("push", "codex", "--stdin", input="not-json-SECRETISH")
    assert bad_json.exit_code != 0 and "SECRETISH" not in bad_json.output
    spaced = _run("push", "anthropic", "--stdin", input="two words")
    assert spaced.exit_code != 0 and "two words" not in spaced.output
    empty = _run("push", "claude", "--stdin", input="")
    assert empty.exit_code != 0
    wrong = _run("push", "claude", "--stdin", "--base-url", "https://x", input="{}")
    assert wrong.exit_code != 0
    both = _run("push", "claude", "--stdin", "--file", "x")
    assert both.exit_code != 0
    server_rejects = _run("push", "claude", "--stdin", input='{"unrelated": 1}')
    assert server_rejects.exit_code != 0 and "HTTP 400" in server_rejects.output


def test_user_isolation_through_cli(store: HarnessCredentialStore) -> None:
    users: dict[str, str] = store._test_users  # type: ignore[attr-defined]
    assert _run("push", "claude", "--stdin", input=json.dumps(_sample_claude())).exit_code == 0
    users["user"] = "bob@example.com"
    listed = json.loads(_run("list", "--json").output)
    assert listed["harnesses"]["claude"]["connected"] is False
    assert "No claude credential was enrolled" in _run("revoke", "claude", "-y").output
    users["user"] = "alice@example.com"
    assert json.loads(_run("list", "--json").output)["harnesses"]["claude"]["connected"] is True


def test_not_enabled_server_gives_actionable_error(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    monkeypatch.setattr(cli_credentials, "_client", lambda server: TestClient(app))
    result = _run("list")
    assert result.exit_code != 0 and "OMNIGENT_CREDENTIAL_CIPHER" in result.output


def test_revoke_asks_for_confirmation(store: HarnessCredentialStore) -> None:
    result = _run("revoke", "claude", input="n\n")
    assert result.exit_code != 0 and "Revoke your claude credential?" in result.output


def test_stdin_over_limit_is_rejected_not_truncated(store: HarnessCredentialStore) -> None:
    big = "x" * (cli_credentials._MAX_INPUT_BYTES + 10)
    result = _run("push", "openai", "--stdin", input=big)
    assert result.exit_code != 0
    assert "credential input is too large" in result.output
    assert "xxxxxxxx" not in result.output


SETUP_TOKEN = "sk-ant-oat01-CLISETUPSECRET0123456789"


def test_push_claude_setup_token_via_stdin_and_env_never_prints_secret(
    store: HarnessCredentialStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    via_stdin = _run("push", "claude", "--setup-token", "--stdin", input=SETUP_TOKEN + "\n")
    assert via_stdin.exit_code == 0, via_stdin.output
    assert SETUP_TOKEN not in via_stdin.output
    row = store.get_subscription("alice@example.com", "claude")
    assert row is not None and row.auth_kind == "setup_token"

    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", SETUP_TOKEN + "X")
    via_env = _run("push", "claude", "--setup-token")
    assert via_env.exit_code == 0, via_env.output
    assert SETUP_TOKEN not in via_env.output
    full = store.get_subscription(
        "alice@example.com", "claude", with_secret=True, reader_only=False
    )
    assert full is not None and full.payload is not None
    assert full.payload["claudeAiOauth"]["accessToken"] == SETUP_TOKEN + "X"
    assert "refreshToken" not in full.payload["claudeAiOauth"]


def test_push_claude_bare_token_file_is_detected(
    store: HarnessCredentialStore, tmp_path: Path
) -> None:
    token_file = tmp_path / "token.txt"
    token_file.write_text(SETUP_TOKEN + "\n", encoding="utf-8")
    result = _run("push", "claude", "--file", str(token_file))
    assert result.exit_code == 0, result.output
    row = store.get_subscription("alice@example.com", "claude")
    assert row is not None and row.auth_kind == "setup_token"


def test_setup_token_flag_is_claude_only_and_rejects_bad_tokens(
    store: HarnessCredentialStore,
) -> None:
    assert _run("push", "codex", "--setup-token", "--stdin", input="x").exit_code != 0
    bad = _run("push", "claude", "--setup-token", "--stdin", input="sk-ant-api03-WRONGSECRET")
    assert bad.exit_code != 0
    assert "WRONGSECRET" not in bad.output


def test_setup_token_flag_rejects_oauth_json_and_prefix_only(
    store: HarnessCredentialStore,
) -> None:
    """F6: --setup-token never silently enrolls an OAuth JSON login or the bare prefix."""
    oauth = json.dumps({"claudeAiOauth": {"accessToken": "a", "refreshToken": "r"}})
    assert _run("push", "claude", "--setup-token", "--stdin", input=oauth).exit_code != 0
    assert _run("push", "claude", "--setup-token", "--stdin", input="sk-ant-oat01-").exit_code != 0
    assert store.get_subscription("alice@example.com", "claude") is None
