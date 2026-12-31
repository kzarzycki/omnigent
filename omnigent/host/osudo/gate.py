"""Main runtime for ``omnigent-sudo-gate`` invoked via stock ``sudo``."""

from __future__ import annotations

import fcntl
import json
import os
import pwd
import secrets
import signal
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Protocol

import yaml

from omnigent.host.osudo.attribution import CallerAttribution, attribute_caller
from omnigent.host.osudo.constants import (
    DEFAULT_AUDIT_LOG_PATH,
    DEFAULT_CONFIG_D_DIR,
    DEFAULT_CONFIG_PATH,
    DEFAULT_CONSUMED_DB_PATH,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    DEFAULT_WAIT_POLL_SECONDS,
    EXIT_REFUSED,
    MAX_REQUEST_TIMEOUT_SECONDS,
    OSUDO_HOST_ID_HEADER,
    OSUDO_TEMPLATES_HEADER,
    OSUDO_TOKEN_HEADER,
    WRITABLE_WARNING_CODES,
)
from omnigent.host.osudo.security import (
    SudoGateSecurityError,
    detect_risk_warnings,
    open_verified_executable,
    parse_gate_argv,
    resolve_command_argv,
    sanitize_environment,
    snapshot_executable,
    verify_root_owned_path,
    verify_sudo_grant_offline,
)
from omnigent.host.osudo.sudoers import (
    SudoersValidationError,
    config_path_for_user,
    validate_username,
)
from omnigent.host.osudo.templates import COMMAND_TEMPLATES

# Added by ``HttpBrokerClient`` to a response body: the server's clock, from ``Date``.
_SERVER_TIME_KEY = "_server_time"


@dataclass(frozen=True)
class SudoGateConfig:
    """Root-owned configuration loaded from ``/etc/omnigent/sudo-gate.yaml``."""

    server_url: str
    host_id: str
    token: str
    pinned_public_key: dict[str, Any] | str
    pinned_kid: str | None
    allowed_uids: frozenset[int]
    require_session_attribution: bool = True
    audit_log_path: Path = DEFAULT_AUDIT_LOG_PATH
    consumed_db_path: Path = DEFAULT_CONSUMED_DB_PATH
    # None: the server's own default decides how long the card stays open.
    timeout_seconds: float | None = None
    poll_interval_seconds: float = DEFAULT_WAIT_POLL_SECONDS
    ca_bundle: str | None = None


class BrokerClientProtocol(Protocol):
    """Protocol for talking to the Omnigent approval broker endpoints."""

    def submit_sudo_request(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...

    def wait_for_request(
        self, request_id: str, *, timeout_seconds: float
    ) -> tuple[int, dict[str, Any]]: ...

    def cancel_request(self, request_id: str, *, reason: str) -> None: ...


class HttpBrokerClient:
    """Verified-TLS stdlib HTTP client for ``omnigent-sudo-gate``."""

    def __init__(self, config: SudoGateConfig) -> None:
        base_url = config.server_url.rstrip("/")
        parsed = urllib.parse.urlparse(base_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise SudoGateSecurityError(f"Unsupported approval broker URL: {base_url!r}")
        self._base_url = base_url
        self._headers = {
            OSUDO_TOKEN_HEADER: config.token,
            OSUDO_HOST_ID_HEADER: config.host_id,
            OSUDO_TEMPLATES_HEADER: ",".join(COMMAND_TEMPLATES),
            "Accept": "application/json",
        }
        self._ssl_context = (
            ssl.create_default_context(cafile=config.ca_bundle)
            if config.ca_bundle
            else ssl.create_default_context()
        )

    def _request_json(
        self,
        method: str,
        url: str,
        *,
        body: dict[str, Any] | None = None,
        timeout: float,
    ) -> tuple[int, dict[str, Any]]:
        headers = dict(self._headers)
        data: bytes | None = None
        if body is not None:
            data = json.dumps(body, separators=(",", ":")).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=self._ssl_context) as resp:
                payload = _safe_json_bytes(resp.read())
                payload.pop(_SERVER_TIME_KEY, None)
                server_time = _parse_http_date(resp.headers.get("Date"))
                if server_time is not None:
                    payload[_SERVER_TIME_KEY] = server_time
                return int(resp.status), payload
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read()
            except OSError:
                raw = b""
            return int(exc.code), _safe_json_bytes(raw)

    def submit_sudo_request(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        try:
            return self._request_json(
                "POST",
                f"{self._base_url}/v1/approvals/requests",
                body=payload,
                timeout=20.0,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SudoGateSecurityError(
                f"Approval broker unreachable at {self._base_url}: {exc}"
            ) from exc

    def wait_for_request(
        self, request_id: str, *, timeout_seconds: float
    ) -> tuple[int, dict[str, Any]]:
        clamped = max(1.0, min(timeout_seconds, 30.0))
        quoted_id = urllib.parse.quote(request_id, safe="")
        query = urllib.parse.urlencode({"timeout": clamped})
        try:
            return self._request_json(
                "GET",
                f"{self._base_url}/v1/approvals/requests/{quoted_id}/wait?{query}",
                timeout=clamped + 10.0,
            )
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise SudoGateSecurityError(
                f"Approval broker wait failed at {self._base_url}: {exc}"
            ) from exc

    def cancel_request(self, request_id: str, *, reason: str) -> None:
        quoted_id = urllib.parse.quote(request_id, safe="")
        try:
            self._request_json(
                "POST",
                f"{self._base_url}/v1/approvals/requests/{quoted_id}/cancel",
                body={"reason": reason},
                timeout=5.0,
            )
        except (urllib.error.URLError, TimeoutError, OSError):
            return


def _parse_http_date(value: str | None) -> float | None:
    """Return an HTTP ``Date`` header as a Unix timestamp, or ``None`` if unreadable."""
    if not value:
        return None
    try:
        return parsedate_to_datetime(value).timestamp()
    except (TypeError, ValueError, OverflowError):
        return None


def _safe_json_bytes(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else {}
    except (ValueError, UnicodeDecodeError):
        return {"detail": raw.decode("utf-8", errors="replace").strip()}


def resolve_gate_config_path(
    env: Mapping[str, str],
    *,
    config_d_dir: Path = DEFAULT_CONFIG_D_DIR,
    legacy_config_path: Path = DEFAULT_CONFIG_PATH,
    check_permissions: bool = True,
) -> Path:
    """Resolve the root-owned config for ``SUDO_USER``, with read-only legacy fallback.

    1. Validate ``SUDO_USER`` (set by ``sudo`` from the real invoking UID); fail closed if
       missing or invalid.
    2. If ``<config_d_dir>/<SUDO_USER>.yaml`` exists (or is a symlink), return it after
       verifying ``config_d_dir`` is root-owned and not group/world-writable.
    3. Otherwise fall back read-only to ``legacy_config_path`` if it exists.
    4. Fail closed (exit 126) if neither exists.
    """
    raw_user = env.get("SUDO_USER")
    if raw_user is None or not raw_user or raw_user != raw_user.strip():
        raise SudoGateSecurityError(
            "SUDO_USER is missing or invalid; omnigent-sudo-gate must be invoked via sudo"
        )
    try:
        valid_user = validate_username(raw_user)
        per_user_path = config_path_for_user(valid_user, config_d_dir=config_d_dir)
    except SudoersValidationError as exc:
        raise SudoGateSecurityError(f"Invalid SUDO_USER: {raw_user!r}") from exc

    if os.path.lexists(per_user_path):
        if check_permissions:
            verify_root_owned_path(config_d_dir, require_private=False, check_owner=True)
        return per_user_path

    if os.path.lexists(legacy_config_path):
        return legacy_config_path

    raise SudoGateSecurityError(
        f"No sudo-gate config found for user {valid_user!r} at {per_user_path} "
        f"or legacy {legacy_config_path}"
    )


def load_config(
    config_path: Path = DEFAULT_CONFIG_PATH,
    *,
    check_permissions: bool = True,
) -> SudoGateConfig:
    """Load and validate ``/etc/omnigent/sudo-gate.yaml``."""
    if check_permissions:
        verify_root_owned_path(config_path, require_private=True, check_owner=True)

    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise SudoGateSecurityError(f"Failed to read config {config_path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise SudoGateSecurityError(f"Invalid sudo-gate config at {config_path}")

    server_url = str(raw.get("server_url") or "").strip().rstrip("/")
    host_id = str(raw.get("host_id") or "").strip()
    if not server_url or not host_id:
        raise SudoGateSecurityError("Config must specify non-empty 'server_url' and 'host_id'")

    token = str(raw.get("token") or "").strip()
    token_file = raw.get("token_file")
    if not token and isinstance(token_file, str) and token_file.strip():
        token_path = Path(token_file.strip())
        if check_permissions:
            verify_root_owned_path(token_path, require_private=True, check_owner=True)
        try:
            token = token_path.read_text(encoding="utf-8").strip()
        except OSError as exc:
            raise SudoGateSecurityError(f"Failed to read token_file {token_path}: {exc}") from exc
    if not token:
        raise SudoGateSecurityError("Config is missing 'token' or readable 'token_file'")

    pinned_key = raw.get("pinned_public_key") or raw.get("pinned_public_key_pem")
    if not isinstance(pinned_key, (dict, str)) or not pinned_key:
        raise SudoGateSecurityError("Config is missing 'pinned_public_key'")
    pinned_kid = raw.get("pinned_kid")
    if pinned_kid is None and isinstance(pinned_key, dict):
        pinned_kid = pinned_key.get("kid")

    raw_uids = raw.get("allowed_uids")
    if not isinstance(raw_uids, list) or not raw_uids:
        raise SudoGateSecurityError("Config must define a non-empty 'allowed_uids' list")
    allowed_uids: set[int] = set()
    for item in raw_uids:
        if isinstance(item, bool) or not isinstance(item, int) or item <= 0:
            raise SudoGateSecurityError(
                f"Invalid UID {item!r} in allowed_uids (must be positive non-root integer)"
            )
        allowed_uids.add(item)

    allow_unattributed = bool(raw.get("allow_unattributed", False))
    require_attribution = bool(raw.get("require_session_attribution", not allow_unattributed))

    audit_log_path = Path(str(raw.get("audit_log_path") or DEFAULT_AUDIT_LOG_PATH))
    consumed_db_path = Path(str(raw.get("consumed_db_path") or DEFAULT_CONSUMED_DB_PATH))
    timeout_seconds = _parse_timeout(raw.get("timeout_seconds"))
    poll_interval = float(raw.get("poll_interval_seconds") or DEFAULT_WAIT_POLL_SECONDS)
    ca_bundle = str(raw["ca_bundle"]).strip() if raw.get("ca_bundle") else None

    return SudoGateConfig(
        server_url=server_url,
        host_id=host_id,
        token=token,
        pinned_public_key=pinned_key,
        pinned_kid=str(pinned_kid) if pinned_kid else None,
        allowed_uids=frozenset(allowed_uids),
        require_session_attribution=require_attribution,
        audit_log_path=audit_log_path,
        consumed_db_path=consumed_db_path,
        timeout_seconds=timeout_seconds,
        poll_interval_seconds=poll_interval,
        ca_bundle=ca_bundle,
    )


def _parse_timeout(value: object) -> float | None:
    """Return the configured approval timeout, or ``None`` when the config sets none."""
    if value is None:
        return None
    try:
        seconds = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        seconds = 0.0
    if not 0 < seconds <= MAX_REQUEST_TIMEOUT_SECONDS:
        raise SudoGateSecurityError(
            f"Invalid timeout_seconds {value!r} in config "
            f"(must be > 0 and <= {MAX_REQUEST_TIMEOUT_SECONDS:.0f})"
        )
    return seconds


def _seconds_until_expiry(
    response_body: Mapping[str, Any], *, now: float, fallback: float
) -> float:
    """Seconds the approval card stays open, from the broker's ``expires_at``.

    ``expires_at`` is on the server's clock, so it is compared with the server's own
    time from the same response when there is one, and with ``now`` otherwise.
    A missing or implausible value gives ``fallback``.
    """
    expires_at = response_body.get("expires_at")
    server_time = response_body.get(_SERVER_TIME_KEY)
    if not isinstance(expires_at, (int, float)):
        return fallback
    reference = server_time if isinstance(server_time, float) else now
    remaining = expires_at - reference
    # One second of slack: ``Date`` is truncated to whole seconds.
    if not 0 < remaining <= MAX_REQUEST_TIMEOUT_SECONDS + 1:
        return fallback
    return float(remaining)


def append_audit_entry(audit_log_path: Path, entry: dict[str, Any]) -> None:
    """Append one structured JSONL audit record (best-effort dir creation with ``0750``)."""
    payload = {
        # `datetime.UTC` is 3.11+; the gate runs under stock macOS Python 3.9.
        "ts": datetime.now(timezone.utc).isoformat(),  # noqa: UP017
        **entry,
    }
    line = (json.dumps(payload, sort_keys=True, separators=(",", ":")) + "\n").encode("utf-8")
    try:
        audit_log_path.parent.mkdir(mode=0o750, parents=True, exist_ok=True)
        fd = os.open(
            audit_log_path,
            os.O_CREAT | os.O_WRONLY | os.O_APPEND | getattr(os, "O_CLOEXEC", 0),
            0o640,
        )
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            try:
                os.write(fd, line)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except OSError:
        return


def _parse_caller_identity(env: Mapping[str, str]) -> tuple[int, int, str | None, list[int]]:
    raw_uid = (env.get("SUDO_UID") or "").strip()
    if not raw_uid:
        raise SudoGateSecurityError(
            "SUDO_UID is missing; omnigent-sudo-gate must be invoked via sudo"
        )
    try:
        caller_uid = int(raw_uid)
    except ValueError as exc:
        raise SudoGateSecurityError(f"Invalid SUDO_UID: {raw_uid!r}") from exc
    if caller_uid <= 0:
        raise SudoGateSecurityError("Refusing root or invalid SUDO_UID")

    raw_gid = (env.get("SUDO_GID") or "").strip()
    caller_gid = caller_uid
    if raw_gid:
        try:
            caller_gid = int(raw_gid)
        except ValueError as exc:
            raise SudoGateSecurityError(f"Invalid SUDO_GID: {raw_gid!r}") from exc

    caller_user = (env.get("SUDO_USER") or "").strip() or None
    groups: list[int] = [caller_gid]
    try:
        pw = pwd.getpwuid(caller_uid)
        if not caller_user:
            caller_user = pw.pw_name
        groups.append(pw.pw_gid)
        if hasattr(os, "getgrouplist") and caller_user:
            groups.extend(os.getgrouplist(caller_user, pw.pw_gid))
    except (KeyError, OSError):
        pass
    return caller_uid, caller_gid, caller_user, sorted(set(groups))


def run_gate(
    raw_argv: Sequence[str],
    *,
    config_path: Path | None = None,
    config_d_dir: Path = DEFAULT_CONFIG_D_DIR,
    legacy_config_path: Path = DEFAULT_CONFIG_PATH,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    check_root: bool = True,
    broker_client: BrokerClientProtocol | None = None,
    exec_fn: Callable[[str, list[str], dict[str, str]], None] | None = None,
    attribution_fn: Callable[[int], CallerAttribution | None] | None = None,
    now_fn: Callable[[], int] | None = None,
    system: str | None = None,
    stderr: Any = None,
) -> int:
    """Execute the full ``omnigent-sudo-gate`` verification pipeline and ``execve`` on approval."""
    err_stream = stderr if stderr is not None else sys.stderr
    source_env = os.environ if env is None else env
    now_clock = now_fn or (lambda: int(time.time()))

    audit_path = DEFAULT_AUDIT_LOG_PATH
    audit_base: dict[str, Any] = {
        "raw_argv": list(raw_argv),
    }

    def _refuse(message: str, *, exit_code: int = EXIT_REFUSED, **extra: Any) -> int:
        append_audit_entry(
            audit_path, {**audit_base, "outcome": "refused", "reason": message, **extra}
        )
        print(f"omnigent-sudo-gate: {message}", file=err_stream)
        return exit_code

    if check_root and os.geteuid() != 0:
        return _refuse("must run with euid 0 via /usr/bin/sudo")

    try:
        resolved_config_path = (
            config_path
            if config_path is not None
            else resolve_gate_config_path(
                source_env,
                config_d_dir=config_d_dir,
                legacy_config_path=legacy_config_path,
                check_permissions=check_root,
            )
        )
        config = load_config(resolved_config_path, check_permissions=check_root)
        audit_path = config.audit_log_path
        audit_base["host_id"] = config.host_id

        caller_uid, caller_gid, caller_user, caller_groups = _parse_caller_identity(source_env)
        audit_base["caller_uid"] = caller_uid
        audit_base["caller_user"] = caller_user
        audit_base["sudo_user"] = caller_user
        if caller_uid not in config.allowed_uids:
            raise SudoGateSecurityError(f"Calling UID {caller_uid} is not in allowed_uids")

        cmd_argv = parse_gate_argv(raw_argv)
        resolved_argv = resolve_command_argv(cmd_argv, system=system)
        audit_base["resolved_argv"] = resolved_argv

        resolved_cwd = os.path.realpath(cwd if cwd is not None else os.getcwd())
        if not resolved_cwd.startswith("/") or "\x00" in resolved_cwd:
            raise SudoGateSecurityError("Working directory must be a valid absolute path")
        audit_base["cwd"] = resolved_cwd

        exe_snapshot = snapshot_executable(resolved_argv[0])
        audit_base["argv0_sha256"] = exe_snapshot.sha256

        attr_resolver = attribution_fn or (lambda uid: attribute_caller(uid))
        attribution = attr_resolver(caller_uid)
        unattributed = attribution is None
        attribution_verified = bool(attribution is not None and attribution.verified)
        if unattributed and config.require_session_attribution:
            raise SudoGateSecurityError(
                "Could not attribute caller to an active Omnigent session; refusing execution"
            )
        session_id = attribution.session_id if attribution is not None else None
        caller_pid = attribution.caller_pid if attribution is not None else os.getppid()
        audit_base["session_id"] = session_id
        audit_base["session_attribution_verified"] = attribution_verified
        audit_base["caller_pid"] = caller_pid
        audit_base["unattributed"] = unattributed

        risk_warnings = detect_risk_warnings(
            resolved_argv,
            cwd=resolved_cwd,
            caller_uid=caller_uid,
            caller_gid=caller_gid,
            caller_groups=caller_groups,
        )
        if unattributed:
            risk_warnings.append(
                {
                    "code": "unattributed_caller",
                    "severity": "warning",
                    "message": (
                        f"Caller uid={caller_uid} pid={caller_pid} could not be traced to "
                        "an Omnigent session"
                    ),
                }
            )
        elif not attribution_verified:
            risk_warnings.append(
                {
                    "code": "advisory_session_attribution",
                    "severity": "warning",
                    "message": (
                        f"Session attribution for uid={caller_uid} came from a caller-writable "
                        "registry and is advisory only (not used for grant scoping)"
                    ),
                }
            )
        audit_base["risk_warnings"] = risk_warnings
        has_writable_warning = any(w.get("code") in WRITABLE_WARNING_CODES for w in risk_warnings)

        request_nonce = secrets.token_hex(16)
        client = broker_client or HttpBrokerClient(config)
        submit_payload: dict[str, Any] = {
            "action_kind": "sudo",
            "argv": resolved_argv,
            "cwd": resolved_cwd,
            "session_id": session_id,
            "session_attribution_verified": attribution_verified,
            "harness": attribution.harness if attribution is not None else None,
            "reason": f"Sudo requested by {caller_user or caller_uid}",
            "run_as_uid": 0,
            "run_as_gid": 0,
            "caller_uid": caller_uid,
            "caller_pid": caller_pid,
            "unattributed": unattributed,
            "request_nonce": request_nonce,
            "argv0_sha256": exe_snapshot.sha256,
            "risk_warnings": risk_warnings,
        }
        if config.timeout_seconds is not None:
            submit_payload["timeout_seconds"] = config.timeout_seconds

        status_code, response_body = client.submit_sudo_request(submit_payload)
        if status_code not in (200, 202):
            detail = (
                response_body.get("detail") or response_body.get("reason") or f"HTTP {status_code}"
            )
            raise SudoGateSecurityError(
                f"Approval broker rejected request ({status_code}): {detail}"
            )

        request_id = response_body.get("request_id")
        if request_id:
            audit_base["request_id"] = request_id

        if status_code == 202 or response_body.get("status") == "pending":
            if not isinstance(request_id, str) or not request_id:
                raise SudoGateSecurityError("Broker returned pending without a request_id")
            response_body = _wait_for_approval(
                client,
                request_id=request_id,
                poll_interval=config.poll_interval_seconds,
                timeout_seconds=_seconds_until_expiry(
                    response_body,
                    now=time.time(),
                    fallback=config.timeout_seconds or DEFAULT_REQUEST_TIMEOUT_SECONDS,
                ),
            )

        decision_status = response_body.get("status")
        if not response_body.get("approved") or decision_status not in ("approved", "granted"):
            reason = str(response_body.get("reason") or f"Request {decision_status or 'denied'}")
            return _refuse(reason, status=decision_status)

        grant_obj = response_body.get("grant")
        if not isinstance(grant_obj, dict) or not isinstance(grant_obj.get("signed_token"), str):
            raise SudoGateSecurityError("Broker approved request without a signed grant token")

        signed_token = grant_obj["signed_token"]
        claims = verify_sudo_grant_offline(
            signed_token,
            public_key=config.pinned_public_key,
            pinned_kid=config.pinned_kid,
            expected_host_id=config.host_id,
            expected_argv=resolved_argv,
            expected_cwd=resolved_cwd,
            expected_ruid=0,
            expected_rgid=0,
            expected_caller_uid=caller_uid,
            expected_session_id=session_id,
            session_attribution_verified=attribution_verified,
            expected_nonce=request_nonce,
            expected_argv0_sha256=exe_snapshot.sha256,
            has_writable_warning=has_writable_warning,
            consumed_db_path=config.consumed_db_path,
            now=now_clock(),
        )
        audit_base["grant_id"] = claims.get("jti")
        audit_base["duration"] = claims.get("dur")
        audit_base["scope"] = claims.get("scp")
        template_id = claims.get("template_id")
        audit_base["template_id"] = template_id

        verified_fd, is_shebang = open_verified_executable(exe_snapshot)
        try:
            clean_env = sanitize_environment(
                source_env,
                system=system,
                caller_uid=caller_uid,
                caller_gid=caller_gid,
                caller_user=caller_user,
                session_id=session_id if attribution_verified else None,
            )
            if template_id is not None:
                clean_env.update(COMMAND_TEMPLATES[template_id].env)
            append_audit_entry(audit_path, {**audit_base, "outcome": "exec"})

            if exec_fn is not None:
                exec_fn(resolved_argv[0], resolved_argv, clean_env)
                return 0

            os.umask(0o022)
            os.chdir(resolved_cwd)
            if os.execve in os.supports_fd:
                if is_shebang:
                    # Linux fexecve passes #! scripts as /dev/fd/<N>, requiring CLOEXEC cleared.
                    os.set_inheritable(verified_fd, True)
                os.execve(verified_fd, resolved_argv, clean_env)
            else:
                os.close(verified_fd)
                verified_fd = -1
                os.execve(resolved_argv[0], resolved_argv, clean_env)
            return 0
        finally:
            if verified_fd >= 0:
                os.close(verified_fd)
    except SudoGateSecurityError as exc:
        return _refuse(str(exc), exit_code=exc.exit_code)
    except KeyboardInterrupt:
        return _refuse("Interrupted while waiting for approval", exit_code=130)


def _wait_for_approval(
    client: BrokerClientProtocol,
    *,
    request_id: str,
    poll_interval: float,
    timeout_seconds: float,
) -> dict[str, Any]:
    interrupted_sig: list[int] = []

    def _on_signal(signum: int, _frame: Any) -> None:
        interrupted_sig.append(signum)
        raise KeyboardInterrupt()

    prev_int = signal.getsignal(signal.SIGINT)
    prev_term = signal.getsignal(signal.SIGTERM)
    try:
        try:
            signal.signal(signal.SIGINT, _on_signal)
            signal.signal(signal.SIGTERM, _on_signal)
        except ValueError:
            # Running in a non-main thread (e.g. unit test).
            pass

        deadline = time.monotonic() + max(1.0, timeout_seconds) + 5.0
        while time.monotonic() < deadline:
            remaining = max(1.0, deadline - time.monotonic())
            wait_code, wait_body = client.wait_for_request(
                request_id, timeout_seconds=min(poll_interval, remaining)
            )
            if wait_code != 200:
                detail = wait_body.get("detail") or wait_body.get("reason") or f"HTTP {wait_code}"
                raise SudoGateSecurityError(f"Approval wait failed ({wait_code}): {detail}")
            if wait_body.get("status") != "pending":
                return wait_body
        raise SudoGateSecurityError("Approval request timed out")
    except KeyboardInterrupt:
        client.cancel_request(request_id, reason="Caller interrupted")
        raise
    finally:
        try:
            signal.signal(signal.SIGINT, prev_int)
            signal.signal(signal.SIGTERM, prev_term)
        except ValueError:
            pass


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for ``/usr/local/libexec/omnigent-sudo-gate``."""
    args = sys.argv[1:] if argv is None else list(argv)
    return run_gate(args)


if __name__ == "__main__":
    raise SystemExit(main())
