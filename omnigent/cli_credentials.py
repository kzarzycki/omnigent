"""``omnigent credentials`` — enroll, inspect and revoke per-user harness credentials.

Talks to the user-scoped REST API (``/v1/credentials/harnesses``) of the Omnigent
server. The server encrypts what is pushed and dynamic hosts pull it back through
the host credential broker (see ``designs/PER_USER_HARNESS_CREDENTIALS.md``).

Secret hygiene: credential material is read from a local file or stdin, sent over
the request body only, and never echoed, logged, or included in error output. The
server only ever returns non-secret status, which is all this command prints.
"""

from __future__ import annotations

import getpass
import hashlib
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import click

# Mirrors omnigent.connections.harness (kept as plain tuples so the CLI does not import the
# DB layer just to validate an argument; the server remains the source of truth).
SUBSCRIPTION_KINDS: tuple[str, ...] = ("claude", "codex", "antigravity")
API_KEY_KINDS: tuple[str, ...] = ("anthropic", "openai", "gemini")
ALL_KINDS: tuple[str, ...] = (*SUBSCRIPTION_KINDS, *API_KEY_KINDS)

_MAX_INPUT_BYTES = 1_000_000
#: Prefix of the long-lived token printed by `claude setup-token` (mirrors the server).
CLAUDE_SETUP_TOKEN_PREFIX = "sk-ant-oat01-"
SETUP_TOKEN_ENV_VAR = "CLAUDE_CODE_OAUTH_TOKEN"
_MACOS_CLAUDE_KEYCHAIN_SERVICE = "Claude Code-credentials"
_KEYCHAIN_TIMEOUT_S = 10.0


def _credentials_error(message: str) -> click.ClickException:
    """A CLI error for ``omnigent credentials``; ``omnigent stop`` cannot fix these."""
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    exc = click.ClickException(message)
    setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
    return exc


def default_credential_file(kind: str) -> Path:
    """Return where the local harness CLI keeps its login for subscription *kind*."""
    from omnigent.host.harness_credentials import harness_credential_path

    return harness_credential_path(kind)


def _macos_claude_keychain_service() -> str:
    """Return the macOS Keychain service name Claude Code uses for the active config dir."""
    config_dir = os.environ.get("CLAUDE_CONFIG_DIR")
    if config_dir:
        suffix = hashlib.sha256(config_dir.encode("utf-8")).hexdigest()[:8]
        return f"{_MACOS_CLAUDE_KEYCHAIN_SERVICE}-{suffix}"
    return _MACOS_CLAUDE_KEYCHAIN_SERVICE


def _current_username() -> str | None:
    try:
        user = getpass.getuser()
    except (OSError, KeyError):
        user = os.environ.get("USER") or ""
    return user.strip() or None


def _read_macos_claude_keychain() -> str | None:
    """Read Claude Code's OAuth JSON from the macOS Keychain, or ``None`` if unavailable."""
    cmd = ["security", "find-generic-password", "-s", _macos_claude_keychain_service()]
    account = _current_username()
    if account:
        cmd.extend(["-a", account])
    cmd.append("-w")
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=_KEYCHAIN_TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    raw = result.stdout
    if len(raw) > _MAX_INPUT_BYTES:
        raise _credentials_error("macOS Keychain credential is too large")
    if not raw.strip():
        return None
    return raw


def build_payload(
    kind: str, raw: str, *, base_url: str | None = None, setup_token: bool = False
) -> dict[str, Any]:
    """Turn the text read from a file or stdin into the API's ``payload`` object.

    Subscription kinds take the harness's own login JSON. API-key kinds take the bare key
    (or a JSON object with an ``api_key`` field). Errors never quote the input.
    """
    text = raw.strip()
    if not text:
        raise _credentials_error("no credential data was provided")
    if setup_token and not (
        text.startswith(CLAUDE_SETUP_TOKEN_PREFIX) and len(text) > len(CLAUDE_SETUP_TOKEN_PREFIX)
    ):
        raise _credentials_error(
            f"--setup-token expects the token printed by `claude setup-token` "
            f"(starts with {CLAUDE_SETUP_TOKEN_PREFIX})"
        )
    if kind == "claude" and text.startswith(CLAUDE_SETUP_TOKEN_PREFIX):
        # A bare long-lived token from `claude setup-token` (never JSON).
        if any(ch.isspace() for ch in text):
            raise _credentials_error("the setup token must be a single token without whitespace")
        return {"setup_token": text}
    if kind in SUBSCRIPTION_KINDS:
        try:
            data = json.loads(text)
        except ValueError:
            raise _credentials_error(
                f"the {kind} credential must be the JSON login file written by the {kind} CLI"
            ) from None
        if not isinstance(data, dict):
            raise _credentials_error(f"the {kind} credential must be a JSON object")
        return data
    api_key = text
    if text.startswith("{"):
        try:
            data = json.loads(text)
        except ValueError:
            data = None
        if isinstance(data, dict):
            candidate = data.get("api_key")
            if not isinstance(candidate, str):
                raise _credentials_error("JSON input for an API key needs an `api_key` string")
            api_key = candidate.strip()
            if base_url is None and isinstance(data.get("base_url"), str):
                base_url = data["base_url"]
    if not api_key or any(ch.isspace() for ch in api_key):
        raise _credentials_error("the API key must be a single token without whitespace")
    payload: dict[str, Any] = {"api_key": api_key}
    if base_url:
        payload["base_url"] = base_url
    return payload


def _reject_if_expired(kind: str, payload: dict[str, Any]) -> None:
    """Refuse to push a subscription credential whose access token is already expired."""
    if kind not in SUBSCRIPTION_KINDS:
        return
    from omnigent.connections.harness import (
        HarnessCredentialError,
        validate_and_extract_metadata,
    )

    try:
        meta = validate_and_extract_metadata(kind, payload)
    except HarnessCredentialError:
        return
    expires_at = meta.get("access_expires_at")
    if (
        isinstance(expires_at, (int, float))
        and not isinstance(expires_at, bool)
        and expires_at <= time.time()
    ):
        raise _credentials_error(
            f"the {kind} access token expired at {_fmt_time(expires_at)}; "
            f"log in again with the {kind} CLI before pushing"
        )


def read_input(kind: str, file: Path | None, use_stdin: bool, *, setup_token: bool = False) -> str:
    """Read credential text from stdin, an explicit file, macOS Keychain, or default file.

    With *setup_token* (claude only) and no file/stdin, the token is read from
    ``CLAUDE_CODE_OAUTH_TOKEN`` when set, else from a hidden prompt.
    """
    if setup_token and file is None and not use_stdin:
        env_token = (os.environ.get(SETUP_TOKEN_ENV_VAR) or "").strip()
        if env_token:
            return env_token
        return click.prompt("claude setup-token value", hide_input=True, err=True)
    if use_stdin:
        raw = sys.stdin.read(_MAX_INPUT_BYTES + 1)
        if len(raw) > _MAX_INPUT_BYTES:
            raise _credentials_error("credential input is too large")
        return raw
    path = file
    if path is None:
        if kind not in SUBSCRIPTION_KINDS:
            # Hidden prompt: the key is not echoed and not kept in shell history.
            return click.prompt(f"{kind} API key", hide_input=True, err=True)
        if kind == "claude" and sys.platform == "darwin":
            keychain_raw = _read_macos_claude_keychain()
            if keychain_raw is not None:
                return keychain_raw
        path = default_credential_file(kind)
    try:
        if path.stat().st_size > _MAX_INPUT_BYTES:
            raise _credentials_error(f"{path} is too large to be a credential file")
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise _credentials_error(
            f"{path} not found; log in with the {kind} CLI first, or pass --file/--stdin"
        ) from None
    except (OSError, UnicodeDecodeError) as exc:
        raise _credentials_error(f"cannot read {path}: {type(exc).__name__}") from None


def _fmt_time(epoch: Any) -> str:
    if not isinstance(epoch, (int, float)) or isinstance(epoch, bool):
        return "-"
    import datetime as _dt

    return _dt.datetime.fromtimestamp(epoch, tz=_dt.UTC).strftime("%Y-%m-%d %H:%M UTC")


def render_status_rows(report: dict[str, Any]) -> list[tuple[str, str, str, str]]:
    """Flatten the list response into ``(kind, status, expires, detail)`` rows."""
    rows: list[tuple[str, str, str, str]] = []
    for section, kinds in (("harnesses", SUBSCRIPTION_KINDS), ("api_keys", API_KEY_KINDS)):
        entries = report.get(section)
        entries = entries if isinstance(entries, dict) else {}
        for kind in kinds:
            entry = entries.get(kind)
            entry = entry if isinstance(entry, dict) else {}
            if not entry.get("connected"):
                rows.append((kind, "not enrolled", "-", ""))
                continue
            detail = str(entry.get("account_label") or entry.get("key_hint") or "")
            rows.append((kind, "enrolled", _fmt_time(entry.get("access_expires_at")), detail))
    return rows


def _client(server: str | None) -> Any:  # httpx.Client
    import httpx

    from omnigent import cli as _cli
    from omnigent.chat import _remote_headers
    from omnigent.host.local_server import ensure_local_omnigent_server

    cfg = _cli._load_effective_config()
    base_url = _cli._resolve_attach_server(server, cfg.get("server"))
    if base_url is None:
        base_url = ensure_local_omnigent_server().url
    base_url = base_url.rstrip("/")
    return httpx.Client(
        base_url=base_url,
        headers=_remote_headers(server_url=base_url, host_id=None),
        timeout=30.0,
        trust_env=_cli._trust_env_for(base_url),
    )


def _fail(resp: Any, action: str) -> click.ClickException:
    """Build a secret-free error from a failed response (status + server detail only)."""
    detail = ""
    try:
        body = resp.json()
        raw = body.get("detail") if isinstance(body, dict) else None
        detail = raw if isinstance(raw, str) else ""
    except ValueError:
        pass
    if resp.status_code == 404 and detail in ("", "Not Found"):
        detail = (
            "credential storage is not enabled on this server (set OMNIGENT_CREDENTIAL_CIPHER)"
        )
    if resp.status_code == 401:
        detail = detail or "not logged in; run `omnigent login`"
    return _credentials_error(f"could not {action}: HTTP {resp.status_code} {detail}".rstrip())


_server_option = click.option(
    "--server",
    default=None,
    help="Omnigent server URL. Defaults to the configured server or a running local server.",
)


@click.group("credentials")
def credentials_grp() -> None:
    """Enroll your coding-harness logins so new hosts start signed in.

    Credentials are encrypted on the server and only ever handed back, access
    token only, to hosts that you own. Nothing secret is printed.
    """


@credentials_grp.command("list")
@_server_option
@click.option("--json", "as_json", is_flag=True, help="Emit the (non-secret) status as JSON.")
def credentials_list(server: str | None, as_json: bool) -> None:
    """Show which credentials are enrolled, and when they expire."""
    with _client(server) as client:
        resp = client.get("/v1/credentials/harnesses")
    if resp.status_code != 200:
        raise _fail(resp, "list credentials")
    report = resp.json()
    if as_json:
        click.echo(json.dumps(report, indent=2, sort_keys=True))
        return
    rows = render_status_rows(report)
    width = max(len(r[0]) for r in rows)
    for kind, status, expires, detail in rows:
        suffix = f"  {detail}" if detail else ""
        click.echo(f"{kind:<{width}}  {status:<12}  expires {expires}{suffix}")


@credentials_grp.command("push")
@click.argument("kind", type=click.Choice(ALL_KINDS))
@click.option(
    "--file",
    "file",
    type=click.Path(path_type=Path, dir_okay=False),
    default=None,
    help="Read the credential from this file (default: the harness CLI's own login file).",
)
@click.option("--stdin", "use_stdin", is_flag=True, help="Read the credential from stdin.")
@click.option(
    "--setup-token",
    "setup_token",
    is_flag=True,
    help=(
        "claude only: enroll the long-lived token from `claude setup-token` (read from "
        "$CLAUDE_CODE_OAUTH_TOKEN, --stdin, or a hidden prompt) instead of the OAuth login file."
    ),
)
@click.option("--base-url", default=None, help="Custom API base URL (API-key kinds only).")
@_server_option
def credentials_push(
    kind: str,
    file: Path | None,
    use_stdin: bool,
    setup_token: bool,
    base_url: str | None,
    server: str | None,
) -> None:
    """Upload the login for KIND (claude, codex, antigravity, anthropic, openai, gemini)."""
    if file is not None and use_stdin:
        raise click.UsageError("use either --file or --stdin, not both")
    if setup_token and kind != "claude":
        raise click.UsageError("--setup-token only applies to the claude kind")
    if setup_token and file is not None:
        raise click.UsageError("use either --setup-token or --file, not both")
    if base_url is not None and kind in SUBSCRIPTION_KINDS:
        raise click.UsageError("--base-url only applies to API-key kinds")
    payload = build_payload(
        kind,
        read_input(kind, file, use_stdin, setup_token=setup_token),
        base_url=base_url,
        setup_token=setup_token,
    )
    _reject_if_expired(kind, payload)
    with _client(server) as client:
        resp = client.put(f"/v1/credentials/harnesses/{kind}", json={"payload": payload})
    if resp.status_code != 200:
        raise _fail(resp, f"push {kind} credential")
    status = resp.json()
    version = status.get("version")
    click.echo(f"Enrolled {kind} credential" + (f" (version {version})." if version else "."))


@credentials_grp.command("revoke")
@click.argument("kind", type=click.Choice(ALL_KINDS))
@click.option("--yes", "-y", is_flag=True, help="Do not ask for confirmation.")
@_server_option
def credentials_revoke(kind: str, yes: bool, server: str | None) -> None:
    """Delete the stored KIND credential; your hosts remove their copy on the next sync."""
    if not yes:
        click.confirm(f"Revoke your {kind} credential?", abort=True)
    with _client(server) as client:
        resp = client.delete(f"/v1/credentials/harnesses/{kind}")
    if resp.status_code != 200:
        raise _fail(resp, f"revoke {kind} credential")
    revoked = bool(resp.json().get("revoked"))
    click.echo(f"Revoked {kind} credential." if revoked else f"No {kind} credential was enrolled.")
