"""Tests for ``omnigent-sudo-gate``, ``osudo``, and ``/etc/sudoers.d/omnigent``."""

from __future__ import annotations

import io
import json
import os
import stat
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.host.osudo.attribution import ProcessInfo, attribute_caller
from omnigent.host.osudo.constants import (
    DARWIN_SECURE_PATH,
    EXIT_NOT_FOUND,
    EXIT_REFUSED,
    LINUX_SECURE_PATH,
)
from omnigent.host.osudo.gate import run_gate
from omnigent.host.osudo.installer import (
    OsudoInstallError,
    OsudoPaths,
    install_osudo,
    status_osudo,
    uninstall_osudo,
)
from omnigent.host.osudo.security import (
    SudoGateSecurityError,
    detect_risk_warnings,
    parse_gate_argv,
    resolve_command_argv,
    sanitize_environment,
    snapshot_executable,
    verify_executable_unchanged,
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
        constraints = {
            "hid": self.host_id,
            "argv": payload["argv"],
            "cwd": payload["cwd"],
            "ruid": 0,
            "rgid": 0,
            "nonce": payload["request_nonce"],
            "argv0_sha256": payload["argv0_sha256"],
        }
        scope_type = "session" if payload.get("session_id") else "host"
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
    nonce = "abcdef0123456789abcdef0123456789"
    sha = "a" * 64

    def _mint(
        *,
        use_signer: GrantSigner = signer,
        hid: str = host_id,
        cmd: list[str] = argv,
        work_dir: str = cwd,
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
        expected_session_id="conv_1",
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
            expected_session_id="conv_1",
            expected_nonce=nonce,
            expected_argv0_sha256=sha,
            consumed_db_path=consumed_db,
            now=now + 2,
        )

    # Wrong host, wrong argv, wrong cwd, expired, tampered key, wrong nonce, everywhere scope,
    # and lasting grant on writable path all fail closed.
    bad_cases = [
        ("wrong host", _mint(hid="3" * 32, jti="g_host"), False),
        ("wrong argv", _mint(cmd=["/usr/bin/systemctl", "restart", "nginx"], jti="g_argv"), False),
        ("wrong cwd", _mint(work_dir="/tmp", jti="g_cwd"), False),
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
                expected_session_id="conv_1",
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
    my_uid = os.getuid()
    my_gid = os.getgid()
    script = _make_executable(tmp_path / "deploy.sh")

    # Non-root / caller-owned executable triggers warnings.
    warnings = detect_risk_warnings(
        [str(script)],
        cwd=str(tmp_path),
        caller_uid=my_uid if my_uid > 0 else 1000,
        caller_gid=my_gid if my_gid > 0 else 1000,
    )
    codes = {w["code"] for w in warnings}
    assert "writable_executable" in codes or "non_root_executable" in codes
    assert "writable_parent_dir" in codes

    # Interpreter executing a caller-writable script triggers writable_script_arg.
    py_script = tmp_path / "helper.py"
    py_script.write_text("print('hi')\n", encoding="utf-8")
    interp_warnings = detect_risk_warnings(
        ["/usr/bin/python3", "helper.py"],
        cwd=str(tmp_path),
        caller_uid=my_uid if my_uid > 0 else 1000,
        caller_gid=my_gid if my_gid > 0 else 1000,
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

    # Leading ':' in TZ is rejected.
    tz_attack = sanitize_environment(
        {"TZ": ":/etc/shadow"}, system="Linux", caller_uid=1000, caller_gid=1000
    )
    assert "TZ" not in tz_attack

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
    assert stat.S_IMODE(os.stat(paths.sudoers_path).st_mode) == 0o440
    assert stat.S_IMODE(os.stat(paths.config_path).st_mode) == 0o600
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

    removed = uninstall_osudo(paths=paths, require_root=False)
    assert removed["uninstalled"] is True
    assert not paths.sudoers_path.exists()
    assert not paths.gate_path.exists()
    assert not paths.wrapper_path.exists()
    assert not paths.config_path.exists()
    assert not paths.runtime_dir.exists()
