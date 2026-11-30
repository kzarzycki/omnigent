"""Materialize and keep fresh per-user harness credentials on dynamic hosts.

Provider-agnostic across every managed/dynamic execution host backend
(Kubernetes, Docker/Compose, burst VMs, cloud sandboxes, and warm pools).
Mirrors :func:`omnigent.git_credential_github.configure_host_gh` and
:func:`omnigent.git_credential_github.start_host_gh_refresh`: gated to
``IS_SANDBOX=1`` by default, authenticates back to the Omnigent server using
``OMNIGENT_HOST_TOKEN`` or ``OMNIGENT_HOST_TOKEN_FILE``, fetches
access-token-only payloads for each configured harness, and writes ``0600``
credential files atomically into ``$HOME``:

- ``claude``      → ``~/.claude/.credentials.json``
- ``codex``       → ``~/.codex/auth.json``
- ``antigravity`` → ``~/.gemini/antigravity-cli/antigravity-oauth-token``

Active revocation: a non-secret manifest
(``~/.omnigent/.broker-managed-harnesses.json``) tracks which files were
written by the broker. When the broker returns a definitive
``{"connected": false}`` on a subsequent sync, the stale broker-managed file is
unlinked immediately without touching user-managed ambient files. Transient
broker errors (timeouts, 5xx, bad JSON) leave existing files intact.

See ``designs/PER_USER_HARNESS_CREDENTIALS.md``.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import os
import sys
import tempfile
import threading
import time
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

import httpx

from omnigent.host.identity import MANAGED_HOST_TOKEN_HEADER
from omnigent.host.identity_env import in_managed_sandbox, resolve_host_token
from omnigent.telemetry.request_headers import client_identity_headers

_logger = logging.getLogger(__name__)

SUPPORTED_SUBSCRIPTION_HARNESSES: tuple[str, ...] = ("claude", "codex", "antigravity")

_TIMEOUT_S = 15.0
_RETRY_BACKOFF_S: tuple[float, ...] = (0.5, 1.0)
_REFRESH_INTERVAL_ENV_VAR = "OMNIGENT_HARNESS_REFRESH_INTERVAL_S"
SYNC_ENV_VAR = "OMNIGENT_HARNESS_CREDENTIAL_SYNC"
_TRUTHY = frozenset({"1", "true", "yes", "on"})
_FALSY = frozenset({"0", "false", "no", "off"})
_REFRESH_DEFAULT_S = 600


def harness_sync_enabled(*, require_sandbox: bool = True) -> bool:
    """Return whether this host should pull and materialize per-user harness credentials.

    ``OMNIGENT_HARNESS_CREDENTIAL_SYNC`` is an explicit operator switch: ``1`` turns sync on
    for dynamic/ephemeral hosts that are not marked ``IS_SANDBOX=1`` (for example a plain
    Docker or burst-VM host launched with a host token); ``0`` turns it off even in a managed
    sandbox. Unset keeps the default: on in managed sandboxes only. The caller must also hold
    a host token, so a developer workstation without one never syncs.
    """
    if not require_sandbox:
        return True
    override = (os.environ.get(SYNC_ENV_VAR) or "").strip().lower()
    if override in _FALSY:
        return False
    if override in _TRUTHY:
        return True
    return in_managed_sandbox()


def harness_credential_path(harness: str, home: Path | None = None) -> Path:
    """Return the host credential file path for *harness* under *home*."""
    root = Path.home() if home is None else home
    if harness == "claude":
        return root / ".claude" / ".credentials.json"
    if harness == "codex":
        return root / ".codex" / "auth.json"
    if harness == "antigravity":
        return root / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
    raise ValueError(f"Unsupported harness {harness!r}")


def _managed_manifest_path(home: Path | None = None) -> Path:
    root = Path.home() if home is None else home
    return root / ".omnigent" / ".broker-managed-harnesses.json"


def _load_managed_versions(home: Path | None = None) -> dict[str, int]:
    path = _managed_manifest_path(home)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {
        str(k): int(v)
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool)
    }


def _save_managed_versions(versions: Mapping[str, int], home: Path | None = None) -> None:
    _write_private_json(_managed_manifest_path(home), dict(versions))


def _write_private_json(path: Path, payload: Mapping[str, Any]) -> bool:
    """Atomically write *payload* as JSON with ``0600`` file and ``0700`` parent permissions."""
    tmp_path: str | None = None
    try:
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(dict(payload), handle, separators=(",", ":"))
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
        return True
    except OSError:
        if tmp_path is not None:
            with contextlib.suppress(OSError):
                os.unlink(tmp_path)
        return False


def _credential_url(server_url: str, host_id: str, harness: str) -> str:
    return f"{server_url.rstrip('/')}/v1/hosts/{host_id}/credentials/harness/{harness}"


def _fetch_harness(
    server_url: str,
    host_id: str,
    host_token: str,
    harness: str,
    *,
    include_refresh: bool = False,
) -> dict[str, Any] | None:
    """Fetch the broker JSON for *harness*; ``None`` on transient/HTTP failure."""
    url = _credential_url(server_url, host_id, harness)
    params = {"include_refresh": "true"} if include_refresh else None
    deadline = time.monotonic() + _TIMEOUT_S
    for attempt in range(len(_RETRY_BACKOFF_S) + 1):
        if attempt:
            pause = _RETRY_BACKOFF_S[attempt - 1]
            if time.monotonic() + pause >= deadline:
                return None
            time.sleep(pause)
        try:
            resp = httpx.get(
                url,
                params=params,
                headers={**client_identity_headers(), MANAGED_HOST_TOKEN_HEADER: host_token},
                timeout=max(deadline - time.monotonic(), 0.1),
            )
        except httpx.TransportError:
            continue
        except httpx.HTTPError:
            return None
        if resp.status_code == 429 or resp.status_code >= 500:
            continue
        if resp.status_code != 200:
            return None
        try:
            data = resp.json()
        except ValueError:
            return None
        return data if isinstance(data, dict) else None
    return None


def push_refreshed_harness_credential(
    server_url: str,
    host_id: str,
    harness: str,
    *,
    expected_version: int,
    payload: Mapping[str, Any],
    host_token: str | None = None,
) -> tuple[int, dict[str, Any] | None]:
    """Push a refreshed credential back to the broker with CAS ``expected_version``.

    Returns ``(status_code, response_json_or_none)``; ``200`` means persisted,
    ``409`` means another host/user already updated the credential.
    """
    token = (host_token or resolve_host_token() or "").strip()
    if not token:
        return 0, None
    try:
        resp = httpx.put(
            _credential_url(server_url, host_id, harness),
            json={"expected_version": expected_version, "payload": dict(payload)},
            headers={**client_identity_headers(), MANAGED_HOST_TOKEN_HEADER: token},
            timeout=_TIMEOUT_S,
        )
    except httpx.HTTPError:
        return 0, None
    try:
        body = resp.json()
    except ValueError:
        body = None
    return resp.status_code, body if isinstance(body, dict) else None


def configure_host_harnesses(
    server_url: str,
    host_id: str,
    *,
    harnesses: Iterable[str] = SUPPORTED_SUBSCRIPTION_HARNESSES,
    home: Path | None = None,
    host_token: str | None = None,
    require_sandbox: bool = True,
) -> dict[str, str]:
    """Pull and materialize per-user harness credentials on a managed/dynamic host.

    Returns a per-harness outcome map: ``"materialized"``, ``"revoked"``,
    ``"unconnected"``, or ``"unavailable"``.
    """
    if not harness_sync_enabled(require_sandbox=require_sandbox):
        return {}
    token = (host_token or resolve_host_token() or "").strip()
    if not token:
        return {}

    managed = _load_managed_versions(home)
    outcomes: dict[str, str] = {}
    manifest_changed = False

    for harness in harnesses:
        data = _fetch_harness(server_url, host_id, token, harness)
        if data is None:
            outcomes[harness] = "unavailable"
            continue
        if not data.get("connected"):
            if harness in managed:
                target = harness_credential_path(harness, home)
                with contextlib.suppress(OSError):
                    target.unlink()
                managed.pop(harness, None)
                manifest_changed = True
                outcomes[harness] = "revoked"
                _logger.info("Harness credential %s revoked; removed %s", harness, target)
            else:
                outcomes[harness] = "unconnected"
            continue
        payload = data.get("payload")
        if not isinstance(payload, dict):
            outcomes[harness] = "unavailable"
            continue
        target = harness_credential_path(harness, home)
        if _write_private_json(target, payload):
            managed[harness] = int(data.get("version") or 1)
            manifest_changed = True
            outcomes[harness] = "materialized"
        else:
            outcomes[harness] = "unavailable"

    if manifest_changed:
        _save_managed_versions(managed, home)
    return outcomes


def _refresh_interval_s() -> int:
    raw = (os.environ.get(_REFRESH_INTERVAL_ENV_VAR) or "").strip()
    if not raw:
        return _REFRESH_DEFAULT_S
    try:
        return int(raw)
    except ValueError:
        return _REFRESH_DEFAULT_S


def start_host_harness_refresh(
    server_url: str,
    host_id: str,
    *,
    home: Path | None = None,
    host_token: str | None = None,
    interval_s: float | None = None,
    require_sandbox: bool = True,
    stop_event: threading.Event | None = None,
) -> threading.Thread | None:
    """Keep materialized dynamic-host harness credentials fresh and enforce revocation."""
    if not harness_sync_enabled(require_sandbox=require_sandbox):
        return None
    interval = float(_refresh_interval_s()) if interval_s is None else float(interval_s)
    if interval <= 0:
        return None

    def _loop() -> None:
        while True:
            if stop_event is not None:
                if stop_event.wait(interval):
                    return
            else:
                time.sleep(interval)
            with contextlib.suppress(Exception):
                configure_host_harnesses(
                    server_url,
                    host_id,
                    home=home,
                    host_token=host_token,
                    require_sandbox=require_sandbox,
                )

    thread = threading.Thread(target=_loop, name="harness-cred-refresh", daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for ``python3 -m omnigent.host.harness_credentials sync``."""
    parser = argparse.ArgumentParser(prog="omnigent.host.harness_credentials")
    parser.add_argument("operation", choices=("sync",))
    parser.add_argument("--server", required=True)
    parser.add_argument("--host-id", required=True)
    args = parser.parse_args(argv)
    if args.operation == "sync":
        outcomes = configure_host_harnesses(args.server, args.host_id)
        sys.stdout.write(json.dumps(outcomes, sort_keys=True) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
