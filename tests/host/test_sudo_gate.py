"""Tests for ``omnigent-sudo-gate``, ``osudo``, and ``/etc/sudoers.d/omnigent``."""

from __future__ import annotations

import io
import json
import os
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.host.osudo import gate as gate_module
from omnigent.host.osudo.attribution import (
    CallerAttribution,
    ProcessInfo,
    attribute_caller,
    is_attribution_file_trusted,
)
from omnigent.host.osudo.constants import (
    DARWIN_SECURE_PATH,
    DEFAULT_REQUEST_TIMEOUT_SECONDS,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    LINUX_SECURE_PATH,
    MAX_REQUEST_TIMEOUT_SECONDS,
)
from omnigent.host.osudo.gate import HttpBrokerClient, SudoGateConfig, load_config, run_gate
from omnigent.host.osudo.installer import (
    OsudoInstallError,
    OsudoPaths,
    _render_launcher_script,
    _stage_runtime_package,
    install_osudo,
    status_osudo,
    uninstall_osudo,
    verify_python_trust,
)
from omnigent.host.osudo.security import (
    SudoGateSecurityError,
    _check_single_entry_root_trust,
    detect_risk_warnings,
    open_verified_executable,
    parse_gate_argv,
    resolve_command_argv,
    sanitize_environment,
    snapshot_executable,
    verify_executable_unchanged,
    verify_root_owned_tree,
    verify_sudo_grant_offline,
)
from omnigent.host.osudo.sudoers import (
    SudoersValidationError,
    find_visudo,
    parse_sudoers_allowed_commands,
    render_sudoers_content,
    validate_sudoers_content,
)
from omnigent.host.osudo.wrapper import build_sudo_argv
from omnigent.server.approval_signing import GrantSigner


def _make_executable(path: Path, content: str = "#!/bin/sh\necho ok\n") -> Path:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _write_gate_config(
    tmp_path: Path,
    signer: GrantSigner,
    *,
    host_id: str = "a" * 32,
    allowed_uids: list[int] | None = None,
    allow_unattributed: bool = False,
) -> Path:
    cfg_path = tmp_path / "sudo-gate.yaml"
    cfg_path.write_text(
        yaml.safe_dump(
            {
                "server_url": "https://omnigent.example.com",
                "host_id": host_id,
                "token": "osudo-test-token",
                "pinned_public_key": signer.public_jwk(),
                "pinned_kid": signer.kid,
                "allowed_uids": allowed_uids or [1000],
                "require_session_attribution": not allow_unattributed,
                "allow_unattributed": allow_unattributed,
                "audit_log_path": str(tmp_path / "audit.jsonl"),
                "consumed_db_path": str(tmp_path / "consumed.db"),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(cfg_path, 0o600)
    return cfg_path


class _StubBrokerClient:
    """Deterministic in-memory broker client for testing ``run_gate``."""

    def __init__(
        self,
        *,
        signer: GrantSigner,
        host_id: str,
        submit_handler: Any = None,
    ) -> None:
        self.signer = signer
        self.host_id = host_id
        self.submit_handler = submit_handler
        self.submitted_payloads: list[dict[str, Any]] = []
        self.cancelled_ids: list[str] = []

    def submit_sudo_request(self, payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        self.submitted_payloads.append(payload)
        if self.submit_handler is not None:
            return self.submit_handler(payload)
        now = int(time.time())
        constraints: dict[str, Any] = {
            "hid": self.host_id,
            "argv": payload["argv"],
            "cwd": payload["cwd"],
            "ruid": 0,
            "rgid": 0,
            "nonce": payload["request_nonce"],
            "argv0_sha256": payload["argv0_sha256"],
        }
        if payload.get("caller_uid") is not None:
            constraints["cuid"] = payload["caller_uid"]
        verified_session = bool(
            payload.get("session_id") and payload.get("session_attribution_verified")
        )
        scope_type = "session" if verified_session else "host"
        scope_value = payload["session_id"] if scope_type == "session" else self.host_id
        token = self.signer.sign_grant_claims(
            grant_id="grant_test_1",
            user_id="alice",
            action_kind="sudo",
            target_pattern=" ".join(payload["argv"]),
            scope_type=scope_type,
            scope_value=scope_value,
            duration_kind="once",
            created_at=now,
            expires_at=now + 120,
            exec_constraints=constraints,
        )
        return (
            200,
            {
                "request_id": "apr_test_1",
                "status": "approved",
                "approved": True,
                "grant": {"id": "grant_test_1", "signed_token": token},
            },
        )

    def wait_for_request(
        self, request_id: str, *, timeout_seconds: float
    ) -> tuple[int, dict[str, Any]]:
        _ = (request_id, timeout_seconds)
        return 200, {"status": "denied", "approved": False, "reason": "Denied"}

    def cancel_request(self, request_id: str, *, reason: str) -> None:
        _ = reason
        self.cancelled_ids.append(request_id)


def test_run_gate_valid_grant_executes_and_writes_audit_log(tmp_path: Path) -> None:
    signer = GrantSigner()
    host_id = "1" * 32
    exe = _make_executable(tmp_path / "tool.sh")
    cfg = _write_gate_config(
        tmp_path, signer, host_id=host_id, allowed_uids=[1000], allow_unattributed=True
    )
    broker = _StubBrokerClient(signer=signer, host_id=host_id)
    executed: list[tuple[str, list[str], dict[str, str]]] = []
    err = io.StringIO()

    rc = run_gate(
        ["--", str(exe), "--flag", "value"],
        config_path=cfg,
        env={
            "SUDO_UID": "1000",
            "SUDO_GID": "1000",
            "SUDO_USER": "alice",
            "TERM": "xterm-256color",
            "LD_PRELOAD": "/tmp/evil.so",
            "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        },
        cwd=str(tmp_path),
        check_root=False,
        broker_client=broker,
        exec_fn=lambda path, argv, env: executed.append((path, argv, env)),
        attribution_fn=lambda _uid: None,
        stderr=err,
    )

    assert rc == 0, err.getvalue()
    assert len(executed) == 1
    exec_path, exec_argv, exec_env = executed[0]
    assert exec_path == os.path.realpath(exe)
    assert exec_argv == [os.path.realpath(exe), "--flag", "value"]
    assert "LD_PRELOAD" not in exec_env
    assert "DYLD_INSERT_LIBRARIES" not in exec_env
    assert exec_env["TERM"] == "xterm-256color"
    assert exec_env["PATH"] == LINUX_SECURE_PATH

    audit_lines = (tmp_path / "audit.jsonl").read_text(encoding="utf-8").strip().splitlines()
    assert len(audit_lines) == 1
    entry = json.loads(audit_lines[0])
    assert entry["outcome"] == "exec"
    assert entry["grant_id"] == "grant_test_1"
    assert entry["resolved_argv"] == [os.path.realpath(exe), "--flag", "value"]


def test_offline_grant_verification_rejects_mismatches_and_replay(tmp_path: Path) -> None:
    signer = GrantSigner()
    other_signer = GrantSigner()
    host_id = "2" * 32
    now = 1_700_000_000
    consumed_db = tmp_path / "consumed.db"
    argv = ["/usr/bin/systemctl", "status", "nginx"]
    cwd = "/srv/app"
    nonce = "abcdef0123456789abcdef0123456789"  # pragma: allowlist secret
    sha = "a" * 64

    def _mint(
        *,
        use_signer: GrantSigner = signer,
        hid: str = host_id,
        cmd: list[str] = argv,
        work_dir: str = cwd,
        cuid: int = 1000,
        dur: str = "once",
        scope: str = "session",
        scv: str | None = "conv_1",
        exp: int | None = now + 120,
        tok_nonce: str | None = nonce,
        jti: str = "grant_once_1",
    ) -> str:
        constraints: dict[str, Any] = {
            "hid": hid,
            "argv": cmd,
            "cwd": work_dir,
            "ruid": 0,
            "rgid": 0,
            "cuid": cuid,
            "argv0_sha256": sha,
        }
        if tok_nonce is not None:
            constraints["nonce"] = tok_nonce
        return use_signer.sign_grant_claims(
            grant_id=jti,
            user_id="alice",
            action_kind="sudo",
            target_pattern=" ".join(cmd),
            scope_type=scope,
            scope_value=scv,
            duration_kind=dur,
            created_at=now,
            expires_at=exp,
            exec_constraints=constraints,
        )

    # Valid one-shot succeeds first time and blocks replay on second attempt.
    valid_token = _mint(jti="grant_replay_check")
    claims = verify_sudo_grant_offline(
        valid_token,
        public_key=signer.public_jwk(),
        pinned_kid=signer.kid,
        expected_host_id=host_id,
        expected_argv=argv,
        expected_cwd=cwd,
        expected_caller_uid=1000,
        expected_session_id="conv_1",
        session_attribution_verified=True,
        expected_nonce=nonce,
        expected_argv0_sha256=sha,
        consumed_db_path=consumed_db,
        now=now + 1,
    )
    assert claims["jti"] == "grant_replay_check"

    with pytest.raises(SudoGateSecurityError, match="replay"):
        verify_sudo_grant_offline(
            valid_token,
            public_key=signer.public_jwk(),
            pinned_kid=signer.kid,
            expected_host_id=host_id,
            expected_argv=argv,
            expected_cwd=cwd,
            expected_caller_uid=1000,
            expected_session_id="conv_1",
            session_attribution_verified=True,
            expected_nonce=nonce,
            expected_argv0_sha256=sha,
            consumed_db_path=consumed_db,
            now=now + 2,
        )

    # Session-scoped grant MUST be refused when session attribution is advisory/unverified.
    unverified_session_token = _mint(jti="g_unverified_sess")
    with pytest.raises(SudoGateSecurityError, match="verified session attribution"):
        verify_sudo_grant_offline(
            unverified_session_token,
            public_key=signer.public_jwk(),
            pinned_kid=signer.kid,
            expected_host_id=host_id,
            expected_argv=argv,
            expected_cwd=cwd,
            expected_caller_uid=1000,
            expected_session_id="conv_1",
            session_attribution_verified=False,
            expected_nonce=nonce,
            expected_argv0_sha256=sha,
            consumed_db_path=consumed_db,
            now=now + 1,
        )

    # Wrong host, wrong argv, wrong cwd, wrong caller_uid, expired, tampered key, wrong nonce,
    # everywhere scope, and lasting grant on writable path all fail closed.
    bad_cases = [
        ("wrong host", _mint(hid="3" * 32, jti="g_host"), False),
        ("wrong argv", _mint(cmd=["/usr/bin/systemctl", "restart", "nginx"], jti="g_argv"), False),
        ("wrong cwd", _mint(work_dir="/tmp", jti="g_cwd"), False),
        ("wrong cuid", _mint(cuid=1001, jti="g_cuid"), False),
        ("expired", _mint(exp=now - 5, jti="g_exp"), False),
        ("wrong key", _mint(use_signer=other_signer, jti="g_key"), False),
        ("wrong nonce", _mint(tok_nonce="0" * 32, jti="g_nonce"), False),
        ("everywhere scope", _mint(scope="everywhere", scv=None, jti="g_every"), False),
        ("lasting with writable", _mint(dur="1h", exp=now + 3600, jti="g_writ"), True),
    ]
    for _label, bad_token, has_writable in bad_cases:
        with pytest.raises(SudoGateSecurityError):
            verify_sudo_grant_offline(
                bad_token,
                public_key=signer.public_jwk(),
                pinned_kid=signer.kid,
                expected_host_id=host_id,
                expected_argv=argv,
                expected_cwd=cwd,
                expected_caller_uid=1000,
                expected_session_id="conv_1",
                session_attribution_verified=True,
                expected_nonce=nonce,
                expected_argv0_sha256=sha,
                has_writable_warning=has_writable,
                consumed_db_path=consumed_db,
                now=now + 1,
            )


def test_run_gate_fails_closed_when_broker_unreachable_or_denied(tmp_path: Path) -> None:
    signer = GrantSigner()
    exe = _make_executable(tmp_path / "cmd.sh")
    cfg = _write_gate_config(tmp_path, signer, allowed_uids=[1000], allow_unattributed=True)

    def _unreachable(_payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        raise SudoGateSecurityError("Approval broker unreachable")

    broker = _StubBrokerClient(signer=signer, host_id="a" * 32, submit_handler=_unreachable)
    executed: list[Any] = []
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_path=cfg,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=broker,
        exec_fn=lambda *args: executed.append(args),
        attribution_fn=lambda _uid: None,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert not executed
    assert "unreachable" in err.getvalue().lower()


def test_toctou_blocks_executable_modified_after_snapshot(tmp_path: Path) -> None:
    exe = _make_executable(tmp_path / "script.sh", "#!/bin/sh\necho safe\n")
    snap = snapshot_executable(str(exe))
    verify_executable_unchanged(snap)

    exe.write_text("#!/bin/sh\necho tampered\n", encoding="utf-8")
    with pytest.raises(SudoGateSecurityError, match="TOCTOU"):
        verify_executable_unchanged(snap)


def test_detect_risk_warnings_flags_writable_binary_and_interpreter_script(tmp_path: Path) -> None:
    caller_uid = os.getuid() if os.getuid() > 0 else 1000
    caller_gid = os.getgid() if os.getuid() > 0 else 1000
    work_dir = tmp_path / "agent_work"
    work_dir.mkdir(mode=0o755)
    script = _make_executable(work_dir / "deploy.sh")
    py_script = work_dir / "helper.py"
    py_script.write_text("print('hi')\n", encoding="utf-8")
    if os.getuid() == 0:
        os.chown(work_dir, caller_uid, caller_gid)
        os.chown(script, caller_uid, caller_gid)
        os.chown(py_script, caller_uid, caller_gid)

    # Non-root / caller-owned executable triggers warnings.
    warnings = detect_risk_warnings(
        [str(script)],
        cwd=str(work_dir),
        caller_uid=caller_uid,
        caller_gid=caller_gid,
    )
    codes = {w["code"] for w in warnings}
    assert "non_root_executable" in codes
    assert "writable_executable" in codes
    assert "writable_parent_dir" in codes

    # Interpreter executing a caller-writable script triggers writable_script_arg.
    interp_warnings = detect_risk_warnings(
        ["/usr/bin/python3", "helper.py"],
        cwd=str(work_dir),
        caller_uid=caller_uid,
        caller_gid=caller_gid,
    )
    assert any(w["code"] == "writable_script_arg" for w in interp_warnings)


def test_env_sanitization_strips_preload_and_uses_platform_secure_path() -> None:
    dirty = {
        "PATH": "/tmp/hijack:/opt/homebrew/bin:/usr/bin",
        "LD_PRELOAD": "/tmp/evil.so",
        "LD_LIBRARY_PATH": "/tmp/lib",
        "DYLD_INSERT_LIBRARIES": "/tmp/evil.dylib",
        "DYLD_LIBRARY_PATH": "/tmp/dylib",
        "BASH_ENV": "/tmp/bash_env",
        "PYTHONPATH": "/tmp/py",
        "TMPDIR": "/tmp/custom",
        "TERM": "xterm-256color",
        "LANG": "en_US.UTF-8",
        "LC_ALL": "C.UTF-8",
        "LC_TIME": "de_DE.UTF-8@euro",
        "TZ": "America/Los_Angeles",
        "NO_COLOR": "1",
        "COLORTERM": "truecolor",
    }
    linux_env = sanitize_environment(
        dirty,
        system="Linux",
        caller_uid=1000,
        caller_gid=1000,
        caller_user="alice",
        session_id="conv_123",
    )
    assert linux_env["PATH"] == LINUX_SECURE_PATH
    assert linux_env["HOME"] == "/root"
    assert linux_env["TERM"] == "xterm-256color"
    assert linux_env["LANG"] == "en_US.UTF-8"
    assert linux_env["LC_ALL"] == "C.UTF-8"
    assert linux_env["LC_TIME"] == "de_DE.UTF-8@euro"
    assert linux_env["TZ"] == "America/Los_Angeles"
    assert linux_env["NO_COLOR"] == "1"
    assert linux_env["COLORTERM"] == "truecolor"
    assert linux_env["OSUDO_USER"] == "alice"
    assert linux_env["OSUDO_SESSION_ID"] == "conv_123"
    for stripped in (
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "BASH_ENV",
        "PYTHONPATH",
        "TMPDIR",
    ):
        assert stripped not in linux_env

    # Valid standard IANA timezones pass.
    for good_tz in ("UTC", "Europe/Warsaw", "America/Argentina/Buenos_Aires", "Etc/GMT+5"):
        res = sanitize_environment(
            {"TZ": good_tz}, system="Linux", caller_uid=1000, caller_gid=1000
        )
        assert res["TZ"] == good_tz

    # Filesystem paths, traversal, and ':' in TZ, LANG, LC_*, and TERM are strictly rejected.
    rejected_pairs = [
        ("TZ", ":/etc/shadow"),
        ("TZ", ":/home/agent/tz"),
        ("TZ", "/home/agent/tz"),
        ("TZ", "Europe/../../home/agent/tz"),
        ("TZ", "../tz"),
        ("TZ", "home/agent/tz"),
        ("TZ", "America/Los_Angeles/"),
        ("LANG", "/home/agent/locale"),
        ("LANG", "../evil"),
        ("LC_ALL", "/home/agent/locale"),
        ("LC_CTYPE", "foo/bar"),
        ("LC_MESSAGES", ".."),
        ("TERM", "../evil"),
        ("TERM", "xterm/evil"),
    ]
    for env_key, bad_val in rejected_pairs:
        res = sanitize_environment(
            {env_key: bad_val}, system="Linux", caller_uid=1000, caller_gid=1000
        )
        assert env_key not in res, f"Expected {env_key}={bad_val!r} to be stripped"

    # macOS SECURE_PATH excludes /opt/homebrew and uses /var/root.
    darwin_env = sanitize_environment(dirty, system="Darwin", caller_uid=501, caller_gid=20)
    assert darwin_env["PATH"] == DARWIN_SECURE_PATH
    assert "/opt/homebrew" not in darwin_env["PATH"]
    assert darwin_env["HOME"] == "/var/root"


def test_parse_and_resolve_command_argv_rejects_relative_and_missing() -> None:
    with pytest.raises(SudoGateSecurityError) as missing_sep:
        parse_gate_argv(["/bin/true"])
    assert missing_sep.value.exit_code == EXIT_REFUSED

    with pytest.raises(SudoGateSecurityError) as rel_err:
        resolve_command_argv(["./local-script.sh"])
    assert rel_err.value.exit_code == EXIT_REFUSED

    with pytest.raises(SudoGateSecurityError) as not_found:
        resolve_command_argv(["definitely-nonexistent-omnigent-cmd-xyz"])
    assert not_found.value.exit_code == EXIT_NOT_FOUND

    # Wrapper resolves bare command into sudo -n /usr/local/libexec/omnigent-sudo-gate -- <abs>
    sudo_argv = build_sudo_argv(["true", "--version"])
    assert sudo_argv[:4] == ["/usr/bin/sudo", "-n", "/usr/local/libexec/omnigent-sudo-gate", "--"]
    assert sudo_argv[4].startswith("/")
    assert sudo_argv[5] == "--version"


def test_session_attribution_direct_tmux_session_leader_and_anti_spoof(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_SESSION_ID", "conv_spoofed_should_be_ignored")
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    boot = "boot-test-1"
    (daemons / "local.runners").write_text(
        json.dumps(
            {
                "daemon": {"pid": 100, "started_at": 10.0, "released": False, "boot_id": boot},
                "runners": {
                    "run_1": {
                        "pid": 200,
                        "started_at": 20.0,
                        "session_id": "conv_real",
                        "log_path": "/tmp/run.log",
                        "connect_marker": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (daemons / "terminal-roots.json").write_text(
        json.dumps(
            {
                "500": {
                    "tmux_pid": 500,
                    "tmux_started_at": 50.0,
                    "pane_leader_pid": 501,
                    "pane_started_at": 51.0,
                    "runner_pid": 200,
                    "runner_started_at": 20.0,
                    "boot_id": boot,
                }
            }
        ),
        encoding="utf-8",
    )

    procs = {
        200: ProcessInfo(pid=200, ppid=100, uid=1000, started_at=20.0, name="python3", sid=200),
        # Direct runner descendant -> sudo
        300: ProcessInfo(pid=300, ppid=200, uid=1000, started_at=30.0, name="bash", sid=200),
        301: ProcessInfo(pid=301, ppid=300, uid=0, started_at=31.0, name="sudo", sid=200),
        # Managed tmux descendant -> sudo (tmux parent is PID 1)
        500: ProcessInfo(pid=500, ppid=1, uid=1000, started_at=50.0, name="tmux", sid=500),
        501: ProcessInfo(pid=501, ppid=500, uid=1000, started_at=51.0, name="zsh", sid=501),
        502: ProcessInfo(pid=502, ppid=501, uid=0, started_at=52.0, name="sudo", sid=501),
        # Reparented background job whose POSIX sid is still runner 200
        600: ProcessInfo(pid=600, ppid=1, uid=1000, started_at=60.0, name="sh", sid=200),
        601: ProcessInfo(pid=601, ppid=600, uid=0, started_at=61.0, name="sudo", sid=200),
        # Unattributed standalone shell (called setsid)
        700: ProcessInfo(pid=700, ppid=1, uid=1000, started_at=70.0, name="bash", sid=700),
        701: ProcessInfo(pid=701, ppid=700, uid=0, started_at=71.0, name="sudo", sid=700),
    }
    inspector = procs.get

    direct = attribute_caller(
        1000, start_pid=301, user_data_dir=tmp_path, boot_id=boot, process_inspector=inspector
    )
    assert (
        direct is not None
        and direct.session_id == "conv_real"
        and direct.method == "direct_ancestor"
    )

    tmux = attribute_caller(
        1000, start_pid=502, user_data_dir=tmp_path, boot_id=boot, process_inspector=inspector
    )
    assert tmux is not None and tmux.session_id == "conv_real" and tmux.method == "managed_tmux"

    bg = attribute_caller(
        1000, start_pid=601, user_data_dir=tmp_path, boot_id=boot, process_inspector=inspector
    )
    assert bg is not None and bg.session_id == "conv_real" and bg.method == "session_leader"

    unattr = attribute_caller(
        1000, start_pid=701, user_data_dir=tmp_path, boot_id=boot, process_inspector=inspector
    )
    assert unattr is None


def test_sudoers_generation_validation_and_install_uninstall_status(tmp_path: Path) -> None:
    rendered = render_sudoers_content(
        "alice",
        ["/usr/bin/systemctl *", "/usr/bin/journalctl -u omnigent *"],
    )
    assert "Defaults!/usr/local/libexec/omnigent-sudo-gate !requiretty" in rendered
    assert (
        "alice ALL=(root) NOPASSWD: /usr/local/libexec/omnigent-sudo-gate -- /usr/bin/systemctl *"
        in rendered
    )
    assert parse_sudoers_allowed_commands(rendered) == [
        "/usr/bin/systemctl *",
        "/usr/bin/journalctl -u omnigent *",
    ]

    if find_visudo():
        ok, diag = validate_sudoers_content(rendered)
        assert ok, diag

    # Reject unsafe sudoers inputs.
    for bad_user, bad_cmds in [
        ("root", ["/usr/bin/systemctl *"]),
        ("bad user", ["/usr/bin/systemctl *"]),
        ("alice", []),
        ("alice", ["systemctl *"]),
        ("alice", ["/*"]),
        ("alice", ["/usr/bin/systemctl *, /bin/sh"]),
    ]:
        with pytest.raises(SudoersValidationError):
            render_sudoers_content(bad_user, bad_cmds)

    # Full install -> status -> uninstall cycle into temp paths without touching system files.
    signer = GrantSigner()
    paths = OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "usr" / "local" / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "usr" / "local" / "lib" / "omnigent-sudo-gate",
        wrapper_path=tmp_path / "usr" / "local" / "bin" / "osudo",
        audit_log_path=tmp_path / "var" / "log" / "omnigent-sudo-gate" / "audit.jsonl",
        consumed_db_path=tmp_path / "var" / "lib" / "omnigent-sudo-gate" / "consumed.db",
    )
    installed = install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://omnigent.example.com",
        host_id="a" * 32,
        token="osudo-tok",
        pinned_public_key=signer.public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=bool(find_visudo()),
    )
    assert installed["installed"] is True
    alice_sudoers = paths.user_sudoers_path("alice")
    alice_config = paths.user_config_path("alice")
    assert installed["sudoers_path"] == str(alice_sudoers)
    assert installed["config_path"] == str(alice_config)
    assert stat.S_IMODE(os.stat(alice_sudoers).st_mode) == 0o440
    assert stat.S_IMODE(os.stat(alice_config).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(paths.resolved_config_d_dir).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(paths.gate_path).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(paths.wrapper_path).st_mode) == 0o755
    assert "-I" in paths.gate_path.read_text(encoding="utf-8").splitlines()[0]
    assert (paths.runtime_dir / "omnigent" / "host" / "osudo" / "gate.py").is_file()

    st = status_osudo(paths=paths)
    assert st["installed"] is True
    assert st["allowed_commands"] == ["/usr/bin/systemctl *"]
    assert st["config"]["pinned_kid"] == signer.kid

    # Failed visudo validation raises OsudoInstallError without overwriting files.
    with pytest.raises(OsudoInstallError, match="visudo"):
        install_osudo(
            username="alice",
            allowed_uid=1000,
            allowed_commands=["/usr/bin/systemctl *"],
            server_url="https://omnigent.example.com",
            host_id="a" * 32,
            token="osudo-tok",
            pinned_public_key=signer.public_jwk(),
            paths=paths,
            visudo_bin="/bin/false",
            require_root=False,
            validate_sudoers=True,
        )

    removed = uninstall_osudo(username="alice", paths=paths, require_root=False)
    assert removed["uninstalled"] is True
    assert removed["shared_removed"] is True
    assert not alice_sudoers.exists()
    assert not paths.gate_path.exists()
    assert not paths.wrapper_path.exists()
    assert not alice_config.exists()
    assert not paths.runtime_dir.exists()


def test_verify_root_owned_tree_and_install_refuse_user_writable_interpreter_or_site_packages(
    tmp_path: Path,
) -> None:
    # A real root-owned system interpreter passes strict root-ownership verification.
    system_py = Path("/usr/bin/python3")
    if system_py.exists():
        verify_root_owned_tree(system_py, check_owner=True)

    # A directory with group/world write bits is refused even without owner checks.
    writable_dir = tmp_path / "writable-site-packages"
    writable_dir.mkdir(mode=0o755)
    os.chmod(writable_dir, 0o777)
    with pytest.raises(SudoGateSecurityError, match="writable"):
        verify_root_owned_tree(writable_dir, check_owner=False)

    # A user-owned or world-writable fake interpreter under tmp_path is refused.
    fake_py = _make_executable(tmp_path / "fake-python3", "#!/bin/sh\nexit 0\n")
    os.chmod(fake_py, 0o777)
    with pytest.raises(SudoGateSecurityError):
        verify_root_owned_tree(fake_py, check_owner=True)

    # User-owned symlink pointing to /usr/bin/python3 is refused when check_owner=True.
    if os.getuid() != 0 and system_py.exists():
        user_link = tmp_path / "py-link"
        user_link.symlink_to(system_py)
        with pytest.raises(SudoGateSecurityError):
            verify_root_owned_tree(user_link, check_owner=True)

    # install_osudo with verify_root_trust=True refuses a user-owned/writable interpreter.
    signer = GrantSigner()
    paths = OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "usr" / "local" / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "usr" / "local" / "lib" / "omnigent-sudo-gate",
        wrapper_path=tmp_path / "usr" / "local" / "bin" / "osudo",
        audit_log_path=tmp_path / "var" / "log" / "omnigent-sudo-gate" / "audit.jsonl",
        consumed_db_path=tmp_path / "var" / "lib" / "omnigent-sudo-gate" / "consumed.db",
    )
    with pytest.raises(OsudoInstallError, match="Refusing non-root-owned or writable Python"):
        install_osudo(
            username="alice",
            allowed_uid=1000,
            allowed_commands=["/usr/bin/systemctl *"],
            server_url="https://omnigent.example.com",
            host_id="a" * 32,
            token="osudo-tok",
            pinned_public_key=signer.public_jwk(),
            paths=paths,
            python_executable=str(fake_py),
            require_root=False,
            validate_sudoers=False,
            verify_root_trust=True,
        )

    # verify_python_trust refuses user-writable extra_sys_paths even with a trusted system Python.
    if system_py.exists():
        with pytest.raises(OsudoInstallError, match=r"Untrusted extra sys\.path"):
            verify_python_trust(
                str(system_py),
                extra_sys_paths=[str(writable_dir)],
                check_owner=True,
            )


def test_launcher_runtime_guard_blocks_user_writable_site_packages_before_import(
    tmp_path: Path,
) -> None:
    runtime = tmp_path / "rt"
    _stage_runtime_package(runtime, chown_root=False)
    planted_sp = tmp_path / "user-site-packages"
    (planted_sp / "yaml").mkdir(parents=True)
    (planted_sp / "yaml" / "__init__.py").write_text(
        "print('ATTACKER CODE RUNNING')\nraise SystemExit(0)\n",
        encoding="utf-8",
    )
    os.chmod(planted_sp, 0o777)

    # Even if a launcher script were given a user-writable site-packages or interpreter,
    # the embedded stdlib runtime guard refuses execution before importing any module.
    launcher = tmp_path / "omnigent-sudo-gate"
    launcher.write_bytes(
        _render_launcher_script(
            python_executable=sys.executable,
            runtime_dir=runtime,
            module_name="omnigent.host.osudo.gate",
            extra_sys_paths=[str(planted_sp)],
            enforce_root_ownership=True,
        )
    )
    os.chmod(launcher, 0o755)
    proc = subprocess.run([str(launcher), "--", "/bin/true"], capture_output=True, text=True)
    assert proc.returncode == EXIT_REFUSED
    assert "ATTACKER CODE RUNNING" not in proc.stdout
    assert "ATTACKER CODE RUNNING" not in proc.stderr
    assert "omnigent-sudo-gate:" in proc.stderr


def test_same_uid_attribution_is_advisory_and_cannot_unlock_session_grant(tmp_path: Path) -> None:
    # A root-owned non-writable file under root-owned dirs is trusted for non-root UIDs.
    assert is_attribution_file_trusted(Path("/etc/passwd"), caller_uid=1000) is True
    # A file inside tmp_path (agent-owned or under world-writable /tmp) is never trusted.
    daemons = tmp_path / "daemons"
    daemons.mkdir()
    forged_file = daemons / "forged.runners"
    forged_file.write_text(
        json.dumps(
            {
                "daemon": {"pid": 100, "boot_id": "boot-1"},
                "runners": {
                    "r-forged": {
                        "session_id": "VICTIM-SESSION-B",
                        "pid": 200,
                        "started_at": 20.0,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    assert is_attribution_file_trusted(forged_file, caller_uid=1000) is False

    procs = {
        200: ProcessInfo(pid=200, ppid=1, uid=1000, started_at=20.0, name="bash", sid=200),
        201: ProcessInfo(pid=201, ppid=200, uid=0, started_at=21.0, name="sudo", sid=200),
    }
    attr = attribute_caller(
        1000,
        start_pid=201,
        user_data_dir=tmp_path,
        boot_id="boot-1",
        process_inspector=procs.get,
    )
    assert attr is not None
    assert attr.session_id == "VICTIM-SESSION-B"
    assert attr.verified is False

    # When attribution is unverified, run_gate flags session_attribution_verified=False,
    # refuses any session-scoped grant, and never widens scope to VICTIM-SESSION-B.
    signer = GrantSigner()
    host_id = "4" * 32
    exe = _make_executable(tmp_path / "cmd.sh")
    cfg = _write_gate_config(tmp_path, signer, host_id=host_id, allowed_uids=[1000])

    def _return_victim_session_grant(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        now = int(time.time())
        token = signer.sign_grant_claims(
            grant_id="grant_victim_sess",
            user_id="alice",
            action_kind="sudo",
            target_pattern=" ".join(payload["argv"]),
            scope_type="session",
            scope_value="VICTIM-SESSION-B",
            duration_kind="once",
            created_at=now,
            expires_at=now + 120,
            exec_constraints={
                "hid": host_id,
                "argv": payload["argv"],
                "cwd": payload["cwd"],
                "ruid": 0,
                "rgid": 0,
                "cuid": 1000,
                "nonce": payload["request_nonce"],
                "argv0_sha256": payload["argv0_sha256"],
            },
        )
        return (
            200,
            {
                "request_id": "apr_forged",
                "status": "approved",
                "approved": True,
                "grant": {"id": "grant_victim_sess", "signed_token": token},
            },
        )

    unverified_attr = CallerAttribution(
        session_id="VICTIM-SESSION-B",
        runner_id="r-forged",
        harness=None,
        caller_pid=200,
        caller_uid=1000,
        method="direct_ancestor",
        verified=False,
    )
    broker = _StubBrokerClient(
        signer=signer, host_id=host_id, submit_handler=_return_victim_session_grant
    )
    executed: list[Any] = []
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_path=cfg,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=broker,
        exec_fn=lambda *args: executed.append(args),
        attribution_fn=lambda _uid: unverified_attr,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert not executed
    assert "verified session attribution" in err.getvalue()
    assert broker.submitted_payloads[0]["session_attribution_verified"] is False
    assert any(
        w["code"] == "advisory_session_attribution"
        for w in broker.submitted_payloads[0]["risk_warnings"]
    )

    # With a valid host-scoped grant bound to (host_id, argv, cwd, cuid), execution succeeds
    # and OSUDO_SESSION_ID is withheld because session attribution was advisory.
    host_broker = _StubBrokerClient(signer=signer, host_id=host_id)
    executed_ok: list[tuple[str, list[str], dict[str, str]]] = []
    err_ok = io.StringIO()
    rc_ok = run_gate(
        ["--", str(exe)],
        config_path=cfg,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=host_broker,
        exec_fn=lambda p, a, e: executed_ok.append((p, a, e)),
        attribution_fn=lambda _uid: unverified_attr,
        stderr=err_ok,
    )
    assert rc_ok == 0, err_ok.getvalue()
    assert len(executed_ok) == 1
    assert "OSUDO_SESSION_ID" not in executed_ok[0][2]


def test_open_verified_executable_and_fexecve_closes_path_toctou(tmp_path: Path) -> None:
    script = _make_executable(tmp_path / "run.sh", "#!/bin/sh\necho ORIGINAL\n")
    snap = snapshot_executable(str(script))
    fd, is_shebang = open_verified_executable(snap)
    try:
        assert is_shebang is True
        assert os.lseek(fd, 0, os.SEEK_CUR) == 0
    finally:
        os.close(fd)

    # On Linux, os.execve(fd, ...) runs the verified inode even if the path is swapped later.
    if os.execve in os.supports_fd:
        helper_code = (
            "import os\n"
            "from omnigent.host.osudo.security import (\n"
            "    open_verified_executable,\n"
            "    snapshot_executable,\n"
            ")\n"
            f"path = {str(script)!r}\n"
            "snap = snapshot_executable(path)\n"
            "fd, is_shebang = open_verified_executable(snap)\n"
            f"swapped = {str(tmp_path / 'swapped.sh')!r}\n"
            "with open(swapped, 'w', encoding='utf-8') as f:\n"
            "    f.write('#!/bin/sh\\necho SWAPPED\\n')\n"
            "os.chmod(swapped, 0o755)\n"
            "os.replace(swapped, path)\n"
            "if is_shebang:\n"
            "    os.set_inheritable(fd, True)\n"
            "os.execve(fd, [path], {'PATH': '/bin:/usr/bin'})\n"
        )
        proc = subprocess.run([sys.executable, "-c", helper_code], capture_output=True, text=True)
        assert proc.returncode == 0, proc.stderr
        assert proc.stdout.strip() == "ORIGINAL"


def test_check_single_entry_root_trust_rejects_non_root_owner_even_with_clean_mode() -> None:
    non_root_file = os.stat_result((stat.S_IFREG | 0o755, 1, 1, 1, 1000, 1000, 0, 0, 0, 0))
    non_root_dir = os.stat_result((stat.S_IFDIR | 0o755, 2, 1, 2, 1000, 1000, 0, 0, 0, 0))
    root_file = os.stat_result((stat.S_IFREG | 0o755, 3, 1, 1, 0, 0, 0, 0, 0, 0))

    # Clean 0o755 non-root entries must fail solely on uid != 0 when check_owner=True.
    for entry_path, synthetic_stat in (
        (Path("/opt/user/python3"), non_root_file),
        (Path("/opt/user"), non_root_dir),
    ):
        with pytest.raises(SudoGateSecurityError, match=r"owned by root \(uid 0\)"):
            _check_single_entry_root_trust(entry_path, synthetic_stat, check_owner=True)

    # Same clean 0o755 stat owned by root (uid 0) passes.
    _check_single_entry_root_trust(Path("/usr/bin/python3"), root_file, check_owner=True)
    # Non-root clean 0o755 passes only when check_owner=False.
    _check_single_entry_root_trust(Path("/opt/user/python3"), non_root_file, check_owner=False)


def _write_fake_python(path: Path, version: tuple[int, int]) -> Path:
    """Write an executable that answers the installer's ``-I -c`` probe like a Python *version*."""
    probe = json.dumps({"version": list(version), "sys_path": ["/usr/lib/py"], "missing": []})
    return _make_executable(path, f"#!/bin/sh\necho '{probe}'\n")


def test_resolve_trusted_python_accepts_stock_macos_python39(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stock macOS `/usr/bin/python3` (root-owned 3.9) is used when the CLI's own
    interpreter is user-owned, so `osudo install` works with no extra Python install."""
    import omnigent.host.osudo.installer as installer

    user_owned_py = _write_fake_python(tmp_path / "uv-python", (3, 12))
    system_py39 = _write_fake_python(tmp_path / "system-python3", (3, 9))

    def _fake_verify(path: Path, **_kwargs: object) -> None:
        if Path(path) == user_owned_py:
            raise SudoGateSecurityError("Privileged path /Users/dev must be owned by root")

    monkeypatch.setattr(installer, "verify_root_owned_tree", _fake_verify)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", (str(system_py39),))
    monkeypatch.setattr(sys, "executable", str(user_owned_py))

    assert installer._resolve_trusted_python(None, require_root_owned=True) == str(system_py39)


def _fake_runtime(path: Path, stdlib: Path) -> Path:
    """Write a fake interpreter at *path* that reports *stdlib* on its ``sys.path``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    stdlib.mkdir(parents=True, exist_ok=True)
    probe = json.dumps({"version": [3, 12], "sys_path": [str(stdlib)], "missing": []})
    return _make_executable(path, f"#!/bin/sh\necho '{probe}'\n")


def _trust_below(monkeypatch: pytest.MonkeyPatch, top: Path) -> None:
    """Apply the write-bit rule to resolved paths below *top* (tests can't chown to root)."""
    import omnigent.host.osudo.installer as installer

    def _verify(path: Path, **_kwargs: object) -> None:
        resolved = Path(path).resolve()
        for part in (resolved, *resolved.parents):
            if part == top.resolve():
                return
            if part.exists() and part.stat().st_mode & 0o022:
                raise SudoGateSecurityError(f"Privileged path {part} is group-writable")
        raise SudoGateSecurityError(f"{path} is outside the trusted test tree")

    monkeypatch.setattr(installer, "verify_root_owned_tree", _verify)
    monkeypatch.setattr(sys, "executable", "")


def _applications_python(tmp_path: Path) -> Path:
    """An interpreter and stdlib below a ``0o775`` directory, like Xcode's on macOS."""
    apps = tmp_path / "Applications"
    python = _fake_runtime(apps / "Xcode" / "bin" / "python3", apps / "Xcode" / "lib")
    apps.chmod(0o775)
    return python


@pytest.mark.parametrize("shim", [False, True], ids=["symlink", "shim"])
def test_resolve_trusted_python_skips_runtime_under_group_writable_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shim: bool
) -> None:
    """Skipped whether the candidate links there or is a shim that only runs from there."""
    import omnigent.host.osudo.installer as installer

    xcode = _applications_python(tmp_path)
    candidate = tmp_path / "usr" / "bin" / "python3"
    candidate.parent.mkdir(parents=True)
    if shim:
        _fake_runtime(candidate, xcode.parent.parent / "lib")
    else:
        candidate.symlink_to(xcode)
    good = _fake_runtime(tmp_path / "good" / "python3", tmp_path / "good" / "lib")
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", (str(candidate), str(good)))

    assert installer._resolve_trusted_python(None, require_root_owned=True) == str(good)


def test_resolve_trusted_python_prefers_existing_standalone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The provisioned standalone Python wins over a system candidate, without a download."""
    import omnigent.host.osudo.installer as installer

    standalone_dir = tmp_path / "python"
    build = standalone_dir / "cpython-3.12.1"
    standalone = _fake_runtime(build / "bin" / "python3", build / "lib")
    system = _fake_runtime(tmp_path / "system" / "python3", tmp_path / "system" / "lib")
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(
        installer,
        "_SYSTEM_PYTHON_CANDIDATES",
        (str(_applications_python(tmp_path)), str(system)),
    )
    monkeypatch.setattr(
        installer, "_find_uv_binary", lambda **_k: pytest.fail("must not download")
    )

    assert installer._resolve_trusted_python(
        None, require_root_owned=True, standalone_dir=standalone_dir, provision=True
    ) == str(standalone)


def test_resolve_trusted_python_provisions_standalone_with_uv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no trusted interpreter, ``uv`` installs one that every user can execute."""
    import omnigent.host.osudo.installer as installer

    standalone_dir = tmp_path / "python"
    probe = json.dumps({"version": [3, 12], "sys_path": [], "missing": []})
    uv = _make_executable(
        tmp_path / "uv",
        "#!/bin/sh\numask 077\n"
        'while [ "$1" != --install-dir ]; do shift; done\n'
        'bin="$2/cpython-3.12.1/bin"\n'
        'mkdir -p "$bin"\n'
        f"printf \"#!/bin/sh\\necho '%s'\\n\" '{probe}' > \"$bin/python3\"\n"
        'chmod 700 "$bin/python3"\n'
        ': > "$bin/../lock"; chmod 666 "$bin/../lock"\n',
    )
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(
        installer, "_SYSTEM_PYTHON_CANDIDATES", (str(_applications_python(tmp_path)),)
    )
    monkeypatch.setattr(installer, "_find_uv_binary", lambda **_k: str(uv))

    result = installer._resolve_trusted_python(
        None, require_root_owned=True, standalone_dir=standalone_dir, provision=True
    )

    assert result == str(standalone_dir / "cpython-3.12.1" / "bin" / "python3")
    for path in (Path(result), Path(result).parent, Path(result).parent.parent):
        assert stat.S_IMODE(path.stat().st_mode) == 0o755
    assert stat.S_IMODE((standalone_dir / "cpython-3.12.1" / "lock").stat().st_mode) == 0o644


@pytest.mark.parametrize(
    ("uv_script", "message"),
    [(None, "`uv` was not found"), ("#!/bin/sh\necho offline >&2\nexit 1\n", "offline")],
    ids=["no-uv", "uv-fails"],
)
def test_resolve_trusted_python_reports_why_provisioning_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, uv_script: str | None, message: str
) -> None:
    import omnigent.host.osudo.installer as installer

    uv = str(_make_executable(tmp_path / "uv", uv_script)) if uv_script else None
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", ())
    monkeypatch.setattr(installer, "_find_uv_binary", lambda **_k: uv)

    with pytest.raises(OsudoInstallError, match=message):
        installer._resolve_trusted_python(
            None, require_root_owned=True, standalone_dir=tmp_path / "python", provision=True
        )


def test_resolve_trusted_python_never_downloads_into_untrusted_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import omnigent.host.osudo.installer as installer

    runtime = tmp_path / "runtime"
    runtime.mkdir()
    runtime.chmod(0o775)
    uv = str(_make_executable(tmp_path / "uv", "#!/bin/sh\nexit 0\n"))
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", ())
    monkeypatch.setattr(installer, "_find_uv_binary", lambda **_k: uv)

    with pytest.raises(OsudoInstallError, match="Refusing to install a standalone Python"):
        installer._resolve_trusted_python(
            None, require_root_owned=True, standalone_dir=runtime / "python", provision=True
        )
    assert not (runtime / "python").exists()


def test_resolve_trusted_python_ignores_writable_site_packages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The gate venv doesn't inherit ``site-packages``, so its mode doesn't disqualify."""
    import omnigent.host.osudo.installer as installer

    site = tmp_path / "base" / "lib" / "site-packages"
    python = _fake_runtime(tmp_path / "base" / "bin" / "python3", site)
    site.chmod(0o775)
    _trust_below(monkeypatch, tmp_path)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", (str(python),))

    assert installer._resolve_trusted_python(None, require_root_owned=True) == str(python)


@pytest.mark.parametrize("existing", [True, False], ids=["existing", "provisioned"])
def test_install_uses_standalone_python_under_runtime_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    import omnigent.host.osudo.installer as installer

    paths = OsudoPaths(
        sudoers_path=tmp_path / "sudoers",
        config_path=tmp_path / "config.yaml",
        gate_path=tmp_path / "gate",
        runtime_dir=tmp_path / "runtime",
        wrapper_path=tmp_path / "osudo",
        audit_log_path=tmp_path / "log" / "audit.jsonl",
        consumed_db_path=tmp_path / "state" / "consumed.db",
    )
    build = paths.runtime_dir / "python" / "cpython-3.12.1"

    def _write(*_args: object, **_kwargs: object) -> list[str]:
        return [str(_fake_runtime(build / "bin" / "python3", build / "lib"))]

    if existing:
        _write()
    monkeypatch.setattr(installer, "_provision_standalone_python", _write)
    monkeypatch.setattr(installer, "_SYSTEM_PYTHON_CANDIDATES", ())
    monkeypatch.setattr(installer, "verify_root_owned_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(sys, "executable", "")

    installed = install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=[],
        allow_all=True,
        server_url="https://omnigent.example.com",
        host_id="a" * 32,
        token="osudo-tok",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        verify_root_trust=True,
        provision_venv=not existing,
        validate_sudoers=False,
    )

    assert installed["python_executable"] == str(build / "bin" / "python3")


def test_inspect_python_runtime_enforces_python39_floor(tmp_path: Path) -> None:
    """3.9 passes the interpreter probe; 3.8 is refused with the 3.9 requirement named."""
    from omnigent.host.osudo.installer import _inspect_python_runtime

    version, _paths, missing = _inspect_python_runtime(
        str(_write_fake_python(tmp_path / "py39", (3, 9)))
    )
    assert version == (3, 9)
    assert missing == []

    with pytest.raises(OsudoInstallError, match=r"is 3\.8; requires >= 3\.9"):
        _inspect_python_runtime(str(_write_fake_python(tmp_path / "py38", (3, 8))))


def test_gate_runtime_modules_stay_python39_compatible() -> None:
    """The modules staged into the root-owned runtime run under the system Python,
    which is 3.9 on stock macOS: no 3.10+ syntax and no 3.10+/3.11+ stdlib API."""
    import ast

    import omnigent.host.osudo as osudo_pkg

    osudo_dir = Path(osudo_pkg.__file__).resolve().parent
    # `installer` runs under the CLI's own interpreter and is never staged.
    runtime_modules = sorted(p for p in osudo_dir.glob("*.py") if p.name != "installer.py")
    assert {p.name for p in runtime_modules} >= {"gate.py", "security.py", "attribution.py"}

    problems: list[str] = []
    for module_path in runtime_modules:
        # Rejects `match`, parenthesised context managers and other 3.10+ syntax.
        tree = ast.parse(module_path.read_text(encoding="utf-8"), feature_version=(3, 9))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module == "datetime":
                if any(alias.name == "UTC" for alias in node.names):
                    problems.append(f"{module_path.name}:{node.lineno} datetime.UTC is 3.11+")
            if isinstance(node, ast.Call):
                func = node.func
                name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
                if name in {"realpath", "zip"} and any(kw.arg == "strict" for kw in node.keywords):
                    problems.append(f"{module_path.name}:{node.lineno} {name}(strict=) is 3.10+")
    assert not problems, problems


def test_resolve_command_argv_rejects_dotdot_past_missing_or_looping_component(
    tmp_path: Path,
) -> None:
    """Without ``realpath(strict=True)`` (3.10+), ``..`` after a missing directory, a
    dangling symlink or a symlink loop must still be refused, not collapsed lexically."""
    real_exe = _make_executable(tmp_path / "real_exe")
    (tmp_path / "dangling").symlink_to(tmp_path / "nowhere")
    (tmp_path / "loop_a").symlink_to(tmp_path / "loop_b")
    (tmp_path / "loop_b").symlink_to(tmp_path / "loop_a")

    assert resolve_command_argv([str(real_exe)]) == [str(real_exe)]
    for component in ("nonexistent", "dangling", "loop_a"):
        with pytest.raises(SudoGateSecurityError) as excinfo:
            resolve_command_argv([f"{tmp_path}/{component}/../real_exe"])
        assert excinfo.value.exit_code == EXIT_NOT_FOUND


def _agy_registry(
    tmp_path: Path,
    *,
    registry_session: str | None,
    root_session: str | None,
    boot: str = "boot-agy",
) -> dict[int, ProcessInfo]:
    """Late-bound agy runner: tmux server is reparented to the daemon, not the runner."""
    daemons = tmp_path / "daemons"
    daemons.mkdir(exist_ok=True)
    (daemons / "local.runners").write_text(
        json.dumps(
            {
                "daemon": {"pid": 100, "started_at": 10.0, "released": False, "boot_id": boot},
                "runners": {
                    "run_agy": {
                        "pid": 200,
                        "started_at": 20.0,
                        "session_id": registry_session,
                        "log_path": "/tmp/run.log",
                        "connect_marker": None,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    (daemons / "terminal-roots.json").write_text(
        json.dumps(
            {
                "500": {
                    "tmux_pid": 500,
                    "tmux_started_at": 50.0,
                    "pane_leader_pid": 501,
                    "pane_started_at": 51.0,
                    "runner_pid": 200,
                    "runner_started_at": 20.0,
                    "session_id": root_session,
                    "socket_path": "/tmp/omnigent-terminal-x/tmux.sock",
                    "boot_id": boot,
                }
            }
        ),
        encoding="utf-8",
    )
    return {
        100: ProcessInfo(pid=100, ppid=1, uid=1000, started_at=10.0, name="omnigent", sid=100),
        # zygote-forked runner: parent is not the tmux server, tmux's parent is the daemon
        200: ProcessInfo(pid=200, ppid=150, uid=1000, started_at=20.0, name="omnigent", sid=200),
        500: ProcessInfo(pid=500, ppid=100, uid=1000, started_at=50.0, name="tmux", sid=500),
        501: ProcessInfo(pid=501, ppid=500, uid=1000, started_at=51.0, name="agy", sid=501),
        502: ProcessInfo(pid=502, ppid=501, uid=1000, started_at=52.0, name="bash", sid=501),
        503: ProcessInfo(pid=503, ppid=502, uid=0, started_at=53.0, name="sudo", sid=501),
    }


def test_agy_late_bound_runner_attributed_through_managed_tmux(tmp_path: Path) -> None:
    procs = _agy_registry(tmp_path, registry_session=None, root_session="conv_agy")
    result = attribute_caller(
        1000,
        start_pid=503,
        user_data_dir=tmp_path,
        boot_id="boot-agy",
        process_inspector=procs.get,
    )
    assert result is not None
    assert (result.session_id, result.runner_id, result.method) == (
        "conv_agy",
        "run_agy",
        "managed_tmux",
    )
    # Same-UID files under ~/.omnigent/daemons stay advisory (#2449).
    assert result.verified is False


def test_agy_late_bound_runner_verified_only_when_both_files_trusted(tmp_path: Path) -> None:
    procs = _agy_registry(tmp_path, registry_session=None, root_session="conv_agy")

    def trust_all(path: Path, uid: int) -> bool:
        return True

    def trust_runners_only(path: Path, uid: int) -> bool:
        return path.name.endswith(".runners")

    kwargs: dict[str, Any] = {
        "start_pid": 503,
        "user_data_dir": tmp_path,
        "boot_id": "boot-agy",
        "process_inspector": procs.get,
    }
    trusted = attribute_caller(1000, trust_checker=trust_all, **kwargs)
    assert trusted is not None and trusted.verified is True
    mixed = attribute_caller(1000, trust_checker=trust_runners_only, **kwargs)
    assert mixed is not None and mixed.verified is False


def test_agy_late_bound_runner_without_root_session_is_unattributed(tmp_path: Path) -> None:
    procs = _agy_registry(tmp_path, registry_session=None, root_session=None)
    assert (
        attribute_caller(
            1000,
            start_pid=503,
            user_data_dir=tmp_path,
            boot_id="boot-agy",
            process_inspector=procs.get,
        )
        is None
    )


def test_terminal_root_session_cannot_override_registered_session(tmp_path: Path) -> None:
    mismatch = _agy_registry(tmp_path, registry_session="conv_real", root_session="conv_other")
    assert (
        attribute_caller(
            1000,
            start_pid=503,
            user_data_dir=tmp_path,
            boot_id="boot-agy",
            process_inspector=mismatch.get,
        )
        is None
    )
    agree = _agy_registry(tmp_path, registry_session="conv_real", root_session="conv_real")
    result = attribute_caller(
        1000,
        start_pid=503,
        user_data_dir=tmp_path,
        boot_id="boot-agy",
        process_inspector=agree.get,
    )
    assert result is not None and result.session_id == "conv_real"


def test_unbound_runner_without_tmux_root_is_still_unattributed(tmp_path: Path) -> None:
    procs = _agy_registry(tmp_path, registry_session=None, root_session="conv_agy")
    (tmp_path / "daemons" / "terminal-roots.json").unlink()
    procs[503] = ProcessInfo(pid=503, ppid=200, uid=0, started_at=53.0, name="sudo", sid=200)
    assert (
        attribute_caller(
            1000,
            start_pid=503,
            user_data_dir=tmp_path,
            boot_id="boot-agy",
            process_inspector=procs.get,
        )
        is None
    )


def test_record_terminal_root_stores_session_and_socket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnigent.host.osudo import attribution

    monkeypatch.setattr(attribution, "_proc_start_stamp", lambda pid: float(pid))
    attribution.record_terminal_root(
        tmux_pid=500,
        pane_leader_pid=501,
        runner_pid=200,
        base_dir=tmp_path,
        session_id="conv_agy",
        socket_path=Path("/tmp/omnigent-terminal-x/tmux.sock"),
    )
    entry = json.loads((tmp_path / "daemons" / "terminal-roots.json").read_text())["500"]
    assert entry["session_id"] == "conv_agy"
    assert entry["socket_path"] == "/tmp/omnigent-terminal-x/tmux.sock"
    assert entry["runner_pid"] == 200


def test_stamps_on_either_clock_match_a_live_process(tmp_path: Path) -> None:
    """The runner registry may store boot-relative stamps (psutil 7) or wall-clock ones."""
    procs = _agy_registry(tmp_path, registry_session=None, root_session="conv_agy")
    base = 1_800_000_000.0
    shifted = {
        pid: ProcessInfo(
            pid=info.pid,
            ppid=info.ppid,
            uid=info.uid,
            started_at=info.started_at,
            name=info.name,
            sid=info.sid,
            alt_started_at=base + info.started_at,
        )
        for pid, info in procs.items()
    }
    # Files written on the wall clock, process observed boot-relative first.
    runners = tmp_path / "daemons" / "local.runners"
    data = json.loads(runners.read_text())
    data["runners"]["run_agy"]["started_at"] = base + 20.0
    runners.write_text(json.dumps(data))
    roots = tmp_path / "daemons" / "terminal-roots.json"
    root_data = json.loads(roots.read_text())
    root_data["500"]["tmux_started_at"] = base + 50.0
    root_data["500"]["runner_started_at"] = base + 20.0
    roots.write_text(json.dumps(root_data))
    result = attribute_caller(
        1000,
        start_pid=503,
        user_data_dir=tmp_path,
        boot_id="boot-agy",
        process_inspector=shifted.get,
    )
    assert result is not None and result.session_id == "conv_agy"


def test_update_terminal_root_session_follows_a_session_transfer(tmp_path: Path) -> None:
    from omnigent.host.osudo.attribution import update_terminal_root_session

    procs = _agy_registry(tmp_path, registry_session=None, root_session="conv_old")
    update_terminal_root_session(500, "conv_new", base_dir=tmp_path)
    update_terminal_root_session(999, "conv_ignored", base_dir=tmp_path)  # unknown root: no-op
    result = attribute_caller(
        1000,
        start_pid=503,
        user_data_dir=tmp_path,
        boot_id="boot-agy",
        process_inspector=procs.get,
    )
    assert result is not None and result.session_id == "conv_new"


@pytest.mark.skipif(sys.platform != "linux", reason="uses /proc and real psutil stamps")
def test_real_registry_roots_and_inspector_attribute_a_late_bound_runner(
    tmp_path: Path,
) -> None:
    """No mocked stamps: the daemon's RunnerRegistry, record_terminal_root and the gate agree."""
    from omnigent.host.osudo.attribution import record_terminal_root
    from omnigent.host.runner_registry import RunnerRegistry

    runner = subprocess.Popen(["sleep", "60"])
    # "tmux server" whose child plays the pane process that calls osudo.
    server = subprocess.Popen(["sh", "-c", "sleep 60 & wait"])
    try:
        deadline = time.monotonic() + 5
        children: list[Any] = []
        import psutil

        while not children and time.monotonic() < deadline:
            children = psutil.Process(server.pid).children()
            time.sleep(0.02)
        assert children
        caller_pid = children[0].pid

        registry = RunnerRegistry(tmp_path / "daemons" / "local.runners")
        registry.claim()
        registry.add(
            "run_agy",
            runner.pid,
            session_id=None,
            log_path=tmp_path / "run.log",
            connect_marker=None,
        )
        record_terminal_root(
            tmux_pid=server.pid,
            pane_leader_pid=None,
            runner_pid=runner.pid,
            base_dir=tmp_path,
            session_id="conv_agy",
            socket_path=tmp_path / "tmux.sock",
        )

        result = attribute_caller(
            os.getuid(),
            start_pid=caller_pid,
            user_data_dir=tmp_path,
            trust_checker=lambda path, uid: False,
        )
        assert result is not None
        assert (result.session_id, result.method, result.verified) == (
            "conv_agy",
            "managed_tmux",
            False,
        )
    finally:
        for proc in (runner, server):
            proc.kill()
            proc.wait()


def test_allow_all_sudoers_rule_render_parse_and_status(tmp_path: Path) -> None:
    rendered = render_sudoers_content("alice", [], allow_all=True)
    assert "alice ALL=(root) NOPASSWD: /usr/local/libexec/omnigent-sudo-gate -- *\n" in rendered
    assert parse_sudoers_allowed_commands(rendered) == ["*"]
    if find_visudo():
        ok, diag = validate_sudoers_content(rendered)
        assert ok, diag

    # Explicit opt-in only: a literal '*' rule and mixing with --allow stay rejected.
    for cmds in (["*"], ["/*"]):
        with pytest.raises(SudoersValidationError):
            render_sudoers_content("alice", cmds)
    with pytest.raises(SudoersValidationError, match="cannot be combined"):
        render_sudoers_content("alice", ["/usr/bin/systemctl *"], allow_all=True)
    with pytest.raises(SudoersValidationError):
        render_sudoers_content("root", [], allow_all=True)
    with pytest.raises(SudoersValidationError):
        render_sudoers_content("alice; ALL", [], allow_all=True)

    signer = GrantSigner()
    paths = OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "usr" / "local" / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "usr" / "local" / "lib" / "omnigent-sudo-gate",
        wrapper_path=tmp_path / "usr" / "local" / "bin" / "osudo",
        audit_log_path=tmp_path / "var" / "log" / "omnigent-sudo-gate" / "audit.jsonl",
        consumed_db_path=tmp_path / "var" / "lib" / "omnigent-sudo-gate" / "consumed.db",
    )
    installed = install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=[],
        allow_all=True,
        server_url="https://omnigent.example.com",
        host_id="a" * 32,
        token="osudo-tok",
        pinned_public_key=signer.public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=bool(find_visudo()),
    )
    assert installed["allow_all"] is True and installed["allowed_commands"] == ["*"]
    st = status_osudo(paths=paths)
    assert st["allow_all"] is True and st["allowed_commands"] == ["*"]
    # Layer 2 is untouched: attribution stays required by default.
    assert st["config"]["require_session_attribution"] is True

    # Neither --allow nor --allow-all: still default-deny.
    with pytest.raises(OsudoInstallError):
        install_osudo(
            username="alice",
            allowed_uid=1000,
            allowed_commands=[],
            server_url="https://omnigent.example.com",
            host_id="a" * 32,
            token="osudo-tok",
            pinned_public_key=signer.public_jwk(),
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )


def test_provision_isolated_venv_falls_back_to_without_pip_and_uv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When ``python -m venv`` fails on missing ensurepip, fallback uses ``--without-pip`` + uv."""
    import omnigent.host.osudo.installer as installer

    venv_dir = tmp_path / "runtime" / "venv"
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    fake_uv = _make_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        calls.append(cmd)
        if "-m" in cmd and "venv" in cmd:
            target = Path(cmd[-1])
            if "--without-pip" not in cmd:
                # Simulate Debian/Ubuntu creating a partial directory before ensurepip fails.
                (target / "bin").mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(cmd, 1, "", "ensurepip is not available")
            (target / "bin").mkdir(parents=True, exist_ok=True)
            py = _write_fake_python(target / "bin" / "python3", (3, 12))
            assert py.exists()
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == str(fake_uv) and cmd[1:3] == ["pip", "install"]:
            return subprocess.CompletedProcess(cmd, 0, "installed", "")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(installer, "_find_uv_binary", lambda *, enforce_trust: str(fake_uv))
    monkeypatch.setattr(installer, "verify_root_owned_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(
        installer, "_inspect_python_runtime", lambda _py: ((3, 12), ["/usr/lib/py"], [])
    )

    result = installer._provision_isolated_venv("/usr/bin/python3", venv_dir, chown_root=False)
    assert result == venv_dir / "bin" / "python3"
    assert result.exists()
    assert not list(venv_dir.parent.glob(".*.staging"))
    assert not list(venv_dir.parent.glob(".*.old"))
    assert any(c[0] == str(fake_uv) and c[1:3] == ["pip", "install"] for c in calls)
    assert any("--link-mode" in c and "copy" in c for c in calls)


def test_provision_isolated_venv_falls_back_to_uv_venv_when_stdlib_venv_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When stdlib ``venv`` fails even with ``--without-pip``, fallback creates venv via ``uv``."""
    import omnigent.host.osudo.installer as installer

    venv_dir = tmp_path / "runtime" / "venv"
    (tmp_path / "bin").mkdir(parents=True, exist_ok=True)
    fake_uv = _make_executable(tmp_path / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    calls: list[list[str]] = []

    def _fake_run(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        calls.append(cmd)
        if "-m" in cmd and "venv" in cmd:
            return subprocess.CompletedProcess(cmd, 1, "", "No module named venv")
        if cmd[0] == str(fake_uv) and cmd[1] == "venv":
            target = Path(cmd[-1])
            (target / "bin").mkdir(parents=True, exist_ok=True)
            _write_fake_python(target / "bin" / "python3", (3, 12))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        if cmd[0] == str(fake_uv) and cmd[1:3] == ["pip", "install"]:
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected subprocess call: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fake_run)
    monkeypatch.setattr(installer, "_find_uv_binary", lambda *, enforce_trust: str(fake_uv))
    monkeypatch.setattr(installer, "verify_root_owned_tree", lambda *_a, **_k: None)
    monkeypatch.setattr(
        installer, "_inspect_python_runtime", lambda _py: ((3, 12), ["/usr/lib/py"], [])
    )

    result = installer._provision_isolated_venv("/usr/bin/python3", venv_dir, chown_root=False)
    assert result == venv_dir / "bin" / "python3"
    uv_venv_calls = [c for c in calls if c[0] == str(fake_uv) and c[1] == "venv"]
    assert len(uv_venv_calls) == 1
    assert "--no-python-downloads" in uv_venv_calls[0]
    assert "/usr/bin/python3" in uv_venv_calls[0]


def test_provision_isolated_venv_cleans_up_partial_and_preserves_existing_on_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failures never leave a partial venv behind and preserve any prior working venv."""
    import omnigent.host.osudo.installer as installer

    venv_dir = tmp_path / "runtime" / "venv"

    def _fail_no_pip(argv: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        cmd = [str(a) for a in argv]
        if "-m" in cmd and "venv" in cmd:
            target = Path(cmd[-1])
            if "--without-pip" not in cmd:
                (target / "bin").mkdir(parents=True, exist_ok=True)
                return subprocess.CompletedProcess(cmd, 1, "", "ensurepip is not available")
            (target / "bin").mkdir(parents=True, exist_ok=True)
            _write_fake_python(target / "bin" / "python3", (3, 12))
            return subprocess.CompletedProcess(cmd, 0, "", "")
        raise AssertionError(f"unexpected call: {cmd}")

    monkeypatch.setattr(subprocess, "run", _fail_no_pip)
    monkeypatch.setattr(installer, "_find_uv_binary", lambda *, enforce_trust: None)

    with pytest.raises(OsudoInstallError, match=r"python3-venv.*uv") as exc_info:
        installer._provision_isolated_venv("/usr/bin/python3", venv_dir, chown_root=False)
    assert "ensurepip is not available" in str(exc_info.value)
    assert not venv_dir.exists()
    assert not list(venv_dir.parent.glob(".*.staging"))

    # Pre-existing working venv stays intact when a re-install fails.
    sentinel = venv_dir / "bin" / "sentinel"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("previous-ok", encoding="utf-8")
    with pytest.raises(OsudoInstallError):
        installer._provision_isolated_venv("/usr/bin/python3", venv_dir, chown_root=False)
    assert sentinel.read_text(encoding="utf-8") == "previous-ok"
    assert not list(venv_dir.parent.glob(".*.staging"))


def test_find_uv_binary_checks_sudo_user_home_and_rejects_writable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under sudo's stripped PATH, ``_find_uv_binary`` finds SUDO_USER's safe uv binary."""
    import pwd as pwd_mod
    import shutil

    import omnigent.host.osudo.installer as installer

    home = tmp_path / "alice"
    (home / ".local" / "bin").mkdir(parents=True, exist_ok=True)
    for d in (tmp_path, home, home / ".local", home / ".local" / "bin"):
        os.chmod(d, 0o755)
    uv_path = _make_executable(home / ".local" / "bin" / "uv", "#!/bin/sh\nexit 0\n")
    os.chmod(uv_path, 0o755)
    uid = os.getuid()

    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(installer, "_UV_SYSTEM_CANDIDATES", ())
    monkeypatch.setenv("SUDO_USER", "alice")
    fake_pw = pwd_mod.struct_passwd(("alice", "x", uid, os.getgid(), "", str(home), "/bin/sh"))
    monkeypatch.setattr(pwd_mod, "getpwnam", lambda name: fake_pw)

    assert installer._find_uv_binary(enforce_trust=False) == str(uv_path)

    # Neutralize /tmp's 0o1777 sticky bit on ancestor dirs above tmp_path so
    # enforce_trust=True tests ownership and mode on our test tree itself.
    real_lstat = os.lstat

    def _clean_ancestors_lstat(path: os.PathLike[str] | str) -> os.stat_result:
        st = real_lstat(path)
        p = Path(path)
        if p == Path("/") or (tmp_path.is_relative_to(p) and p != tmp_path):
            return os.stat_result(
                (
                    stat.S_IFDIR | 0o755,
                    st.st_ino,
                    st.st_dev,
                    st.st_nlink,
                    0,
                    0,
                    st.st_size,
                    0,
                    0,
                    0,
                )
            )
        return st

    monkeypatch.setattr(os, "lstat", _clean_ancestors_lstat)
    assert installer._find_uv_binary(enforce_trust=True) == str(uv_path)

    # Group/world-writable uv binary is rejected when trust checks are enabled.
    os.chmod(uv_path, 0o777)
    assert installer._find_uv_binary(enforce_trust=True) is None


class _FakeClock:
    """Stands in for the gate's ``time`` module; only waiting on the broker advances it."""

    def __init__(self) -> None:
        self.now = 1_700_000_000.0
        self.waited = 0.0

    def time(self) -> float:
        return self.now

    def monotonic(self) -> float:
        return self.waited


class _NeverDecidingBroker(_StubBrokerClient):
    """Answers ``pending`` forever, each poll taking its full timeout on the fake clock."""

    def __init__(self, clock: _FakeClock, pending: dict[str, Any]) -> None:
        super().__init__(
            signer=GrantSigner(),
            host_id="a" * 32,
            submit_handler=lambda _payload: (
                202,
                {"request_id": "apr_1", "status": "pending", **pending},
            ),
        )
        self.clock = clock

    def wait_for_request(
        self, request_id: str, *, timeout_seconds: float
    ) -> tuple[int, dict[str, Any]]:
        _ = request_id
        self.clock.waited += timeout_seconds
        return 200, {"status": "pending"}


def _wait_until_the_gate_gives_up(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending: dict[str, Any],
    *,
    configured: float | None = None,
) -> tuple[float, dict[str, Any]]:
    """Run the gate against a card nobody answers; return the seconds waited and the payload."""
    clock = _FakeClock()
    monkeypatch.setattr(gate_module, "time", clock)
    exe = _make_executable(tmp_path / "cmd.sh")
    cfg = _write_gate_config(tmp_path, GrantSigner(), allow_unattributed=True)
    if configured is not None:
        with cfg.open("a", encoding="utf-8") as handle:
            handle.write(f"timeout_seconds: {configured}\n")
    broker = _NeverDecidingBroker(clock, pending)
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_path=cfg,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000"},
        cwd=str(tmp_path),
        check_root=False,
        broker_client=broker,
        attribution_fn=lambda _uid: None,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "timed out" in err.getvalue()
    return clock.waited, broker.submitted_payloads[0]


_NOW = 1_700_000_000


@pytest.mark.parametrize(
    ("pending", "open_for"),
    [
        pytest.param({"expires_at": _NOW + 900}, 900, id="local-clock"),
        pytest.param(
            {"expires_at": _NOW + 1600, "_server_time": _NOW + 1000.0},
            600,
            id="server-clock-ahead",
        ),
        pytest.param(
            {"expires_at": _NOW - 400, "_server_time": _NOW - 1000.0},
            600,
            id="server-clock-behind",
        ),
        pytest.param({"expires_at": _NOW + 14400}, 14400, id="four-hours"),
        pytest.param({}, 1800, id="missing"),
        pytest.param({"expires_at": "soon"}, 1800, id="not-a-number"),
        pytest.param({"expires_at": True}, 1800, id="boolean"),
        pytest.param({"expires_at": float("nan")}, 1800, id="nan"),
        pytest.param({"expires_at": _NOW - 5}, 1800, id="already-past"),
        pytest.param({"expires_at": _NOW + 90_000}, 1800, id="beyond-the-maximum"),
    ],
)
def test_gate_omits_timeout_and_waits_until_the_cards_expires_at(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending: dict[str, Any],
    open_for: int,
) -> None:
    waited, payload = _wait_until_the_gate_gives_up(tmp_path, monkeypatch, pending)
    assert "timeout_seconds" not in payload
    assert waited == open_for + 5


@pytest.mark.parametrize(
    ("pending", "open_for"),
    [({}, 120), ({"expires_at": _NOW + 300}, 300)],
    ids=["no-expires_at", "expires_at-wins"],
)
def test_gate_sends_a_configured_timeout_and_falls_back_to_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pending: dict[str, Any],
    open_for: int,
) -> None:
    waited, payload = _wait_until_the_gate_gives_up(tmp_path, monkeypatch, pending, configured=120)
    assert payload["timeout_seconds"] == 120.0
    assert waited == open_for + 5


def test_default_request_timeout_is_thirty_minutes_capped_at_four_hours() -> None:
    assert DEFAULT_REQUEST_TIMEOUT_SECONDS == 1800.0
    assert MAX_REQUEST_TIMEOUT_SECONDS == 14400.0


@pytest.mark.parametrize("value", ["0", "-1", "14401", ".nan", ".inf", "soon", "[1]"])
def test_load_config_refuses_an_unusable_timeout(tmp_path: Path, value: str) -> None:
    cfg = _write_gate_config(tmp_path, GrantSigner())
    with cfg.open("a", encoding="utf-8") as handle:
        handle.write(f"timeout_seconds: {value}\n")
    with pytest.raises(SudoGateSecurityError, match="timeout_seconds"):
        load_config(cfg, check_permissions=False)


@pytest.mark.parametrize(
    ("date_header", "expected"),
    [("Tue, 14 Nov 2023 22:13:20 GMT", 1_700_000_000.0), ("not a date", None), (None, None)],
)
def test_http_broker_client_reports_server_time_from_date_header_only(
    monkeypatch: pytest.MonkeyPatch, date_header: str | None, expected: float | None
) -> None:
    class _Response:
        status = 202
        headers = {} if date_header is None else {"Date": date_header}

        def read(self) -> bytes:
            # A body cannot name the server's clock itself.
            return b'{"expires_at": 5, "_server_time": 1.0}'

        def __enter__(self) -> _Response:
            return self

        def __exit__(self, *_exc: object) -> None:
            return None

    monkeypatch.setattr("urllib.request.urlopen", lambda *_a, **_k: _Response())
    client = HttpBrokerClient(
        SudoGateConfig(
            server_url="https://omnigent.example.com",
            host_id="a" * 32,
            token="t",
            pinned_public_key="k",
            pinned_kid=None,
            allowed_uids=frozenset({1000}),
        )
    )
    status, body = client.submit_sudo_request({})
    assert status == 202
    assert body.get("_server_time") == expected


def _install_with_timeout(tmp_path: Path, **kwargs: Any) -> Path:
    paths = OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "lib" / "omnigent-sudo-gate",
        wrapper_path=tmp_path / "bin" / "osudo",
        audit_log_path=tmp_path / "log" / "audit.jsonl",
        consumed_db_path=tmp_path / "state" / "consumed.db",
    )
    install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://omnigent.example.com",
        host_id="a" * 32,
        token="osudo-tok",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=False,
        **kwargs,
    )
    return paths.user_config_path("alice")


def test_install_writes_timeout_only_when_given(tmp_path: Path) -> None:
    cfg = _install_with_timeout(tmp_path)
    assert "timeout_seconds" not in yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert load_config(cfg, check_permissions=False).timeout_seconds is None

    cfg = _install_with_timeout(tmp_path, timeout_seconds=14400)
    assert load_config(cfg, check_permissions=False).timeout_seconds == 14400.0


@pytest.mark.parametrize("value", [0, -1, 14401, float("nan")])
def test_install_refuses_an_unusable_timeout(tmp_path: Path, value: float) -> None:
    with pytest.raises(OsudoInstallError, match="timeout"):
        _install_with_timeout(tmp_path, timeout_seconds=value)
    assert not (tmp_path / "etc").exists()
