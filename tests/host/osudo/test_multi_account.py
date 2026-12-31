"""Multi-account osudo unit and concurrent integration tests."""

from __future__ import annotations

import concurrent.futures
import http.server
import io
import json
import os
import sqlite3
import stat
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

from omnigent.host.osudo.constants import (
    EXIT_REFUSED,
    OSUDO_HOST_ID_HEADER,
    OSUDO_TOKEN_HEADER,
)
from omnigent.host.osudo.gate import resolve_gate_config_path, run_gate
from omnigent.host.osudo.installer import (
    OsudoPaths,
    has_installed_config,
    install_osudo,
    read_installed_token,
    status_osudo,
    uninstall_osudo,
)
from omnigent.host.osudo.security import SudoGateSecurityError
from omnigent.host.osudo.sudoers import (
    SudoersValidationError,
    config_path_for_user,
    find_visudo,
    sanitize_sudoers_username,
    sudoers_path_for_user,
    validate_username,
)
from omnigent.server.approval_signing import GrantSigner


def _make_paths(tmp_path: Path) -> OsudoPaths:
    return OsudoPaths(
        sudoers_path=tmp_path / "etc" / "sudoers.d" / "omnigent",
        config_path=tmp_path / "etc" / "omnigent" / "sudo-gate.yaml",
        gate_path=tmp_path / "usr" / "local" / "libexec" / "omnigent-sudo-gate",
        runtime_dir=tmp_path / "usr" / "local" / "lib" / "omnigent-sudo-gate",
        wrapper_path=tmp_path / "usr" / "local" / "bin" / "osudo",
        audit_log_path=tmp_path / "var" / "log" / "omnigent-sudo-gate" / "audit.jsonl",
        consumed_db_path=tmp_path / "var" / "lib" / "omnigent-sudo-gate" / "consumed.db",
    )


def _make_executable(path: Path, content: str = "#!/bin/sh\necho ok\n") -> Path:
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o755)
    return path


def _write_config_file(
    path: Path,
    signer: GrantSigner,
    *,
    server_url: str = "https://omnigent.example.com",
    host_id: str,
    token: str,
    allowed_uids: list[int],
    audit_log_path: Path,
    consumed_db_path: Path,
) -> Path:
    path.parent.mkdir(mode=0o755, parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {
                "server_url": server_url,
                "host_id": host_id,
                "token": token,
                "pinned_public_key": signer.public_jwk(),
                "pinned_kid": signer.kid,
                "allowed_uids": allowed_uids,
                "require_session_attribution": False,
                "allow_unattributed": True,
                "audit_log_path": str(audit_log_path),
                "consumed_db_path": str(consumed_db_path),
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


class _MockApprovalServer:
    """Real HTTP approval broker stub signing Ed25519 grants for one host/token."""

    def __init__(self, *, signer: GrantSigner, host_id: str, expected_token: str) -> None:
        self.signer = signer
        self.host_id = host_id
        self.expected_token = expected_token
        self.requests: list[dict[str, Any]] = []
        self._lock = threading.Lock()
        self._counter = 0

        server_ref = self

        class _Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format: str, *args: Any) -> None:
                _ = (format, args)

            def do_POST(self) -> None:
                if self.path != "/v1/approvals/requests":
                    self.send_response(404)
                    self.end_headers()
                    return
                tok = self.headers.get(OSUDO_TOKEN_HEADER)
                hid = self.headers.get(OSUDO_HOST_ID_HEADER)
                if tok != server_ref.expected_token or hid != server_ref.host_id:
                    body = json.dumps({"detail": "Unauthorized"}).encode("utf-8")
                    self.send_response(401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return

                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                with server_ref._lock:
                    server_ref._counter += 1
                    seq = server_ref._counter
                    server_ref.requests.append(payload)

                now = int(time.time())
                grant_id = f"grant_{server_ref.host_id[:8]}_{seq}"
                signed = server_ref.signer.sign_grant_claims(
                    grant_id=grant_id,
                    user_id=f"user_{server_ref.host_id[:6]}",
                    action_kind="sudo",
                    target_pattern=" ".join(payload["argv"]),
                    scope_type="host",
                    scope_value=server_ref.host_id,
                    duration_kind="once",
                    created_at=now,
                    expires_at=now + 120,
                    exec_constraints={
                        "hid": server_ref.host_id,
                        "argv": payload["argv"],
                        "cwd": payload["cwd"],
                        "ruid": 0,
                        "rgid": 0,
                        "cuid": payload["caller_uid"],
                        "nonce": payload["request_nonce"],
                        "argv0_sha256": payload["argv0_sha256"],
                    },
                )
                resp = json.dumps(
                    {
                        "request_id": f"apr_{server_ref.host_id[:8]}_{seq}",
                        "status": "approved",
                        "approved": True,
                        "grant": {"id": grant_id, "signed_token": signed},
                    }
                ).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(resp)))
                self.end_headers()
                self.wfile.write(resp)

        self._httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    @property
    def url(self) -> str:
        port = self._httpd.server_address[1]
        return f"http://127.0.0.1:{port}"

    def close(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def test_username_validation_and_sudoers_sanitization(tmp_path: Path) -> None:
    assert validate_username("alice") == "alice"
    assert validate_username("bob.smith") == "bob.smith"
    assert validate_username("svc_user-1") == "svc_user-1"

    assert sanitize_sudoers_username("alice") == "alice"
    assert sanitize_sudoers_username("bob.smith") == "bob_2esmith"
    assert sanitize_sudoers_username("a.b") == "a_2eb"
    assert sanitize_sudoers_username("a_b") == "a_5fb"
    assert sanitize_sudoers_username("a_2eb") == "a_5f2eb"
    assert (
        len(
            {
                sanitize_sudoers_username("a.b"),
                sanitize_sudoers_username("a_b"),
                sanitize_sudoers_username("a_2eb"),
            }
        )
        == 3
    )
    assert sudoers_path_for_user("bob.smith", sudoers_dir=tmp_path) == (
        tmp_path / "omnigent-bob_2esmith"
    )
    assert config_path_for_user("bob.smith", config_d_dir=tmp_path) == tmp_path / "bob.smith.yaml"

    for bad in (
        "",
        "root",
        "../alice",
        "alice/bob",
        "alice\\bob",
        "a..b",
        "alice\x00",
        "alice\nbob",
        "alice bob",
        ".alice",
        "-alice",
    ):
        with pytest.raises(SudoersValidationError):
            validate_username(bad)
        with pytest.raises(SudoersValidationError):
            config_path_for_user(bad, config_d_dir=tmp_path)
        with pytest.raises(SudoersValidationError):
            sudoers_path_for_user(bad, sudoers_dir=tmp_path)


def test_resolve_gate_config_path_per_user_legacy_fallback_and_fail_closed(
    tmp_path: Path,
) -> None:
    config_d = tmp_path / "sudo-gate.d"
    config_d.mkdir(mode=0o755)
    legacy = tmp_path / "sudo-gate.yaml"

    # Neither per-user nor legacy exists -> fail closed.
    with pytest.raises(SudoGateSecurityError, match="No sudo-gate config found"):
        resolve_gate_config_path(
            {"SUDO_USER": "alice"},
            config_d_dir=config_d,
            legacy_config_path=legacy,
            check_permissions=False,
        )

    # Legacy exists -> read-only fallback for bob.
    legacy_bytes = b"legacy: true\n"
    legacy.write_bytes(legacy_bytes)
    assert (
        resolve_gate_config_path(
            {"SUDO_USER": "bob"},
            config_d_dir=config_d,
            legacy_config_path=legacy,
            check_permissions=False,
        )
        == legacy
    )
    assert legacy.read_bytes() == legacy_bytes

    # Per-user config takes precedence over legacy for alice.
    alice_cfg = config_d / "alice.yaml"
    alice_cfg.write_text("user: alice\n", encoding="utf-8")
    assert (
        resolve_gate_config_path(
            {"SUDO_USER": "alice"},
            config_d_dir=config_d,
            legacy_config_path=legacy,
            check_permissions=False,
        )
        == alice_cfg
    )
    # Bob still falls back to legacy.
    assert (
        resolve_gate_config_path(
            {"SUDO_USER": "bob"},
            config_d_dir=config_d,
            legacy_config_path=legacy,
            check_permissions=False,
        )
        == legacy
    )

    # Missing or invalid SUDO_USER fails closed even when legacy exists.
    for bad_env in (
        {},
        {"SUDO_USER": ""},
        {"SUDO_USER": "root"},
        {"SUDO_USER": "../sudo-gate"},
        {"SUDO_USER": "alice/bob"},
        {"SUDO_USER": " alice"},
    ):
        with pytest.raises(SudoGateSecurityError):
            resolve_gate_config_path(
                bad_env,
                config_d_dir=config_d,
                legacy_config_path=legacy,
                check_permissions=False,
            )


def test_run_gate_fail_closed_on_missing_invalid_sudo_user_and_cross_user_uid(
    tmp_path: Path,
) -> None:
    signer = GrantSigner()
    exe = _make_executable(tmp_path / "cmd.sh")
    config_d = tmp_path / "sudo-gate.d"
    legacy = tmp_path / "sudo-gate.yaml"
    _write_config_file(
        config_d / "bob.yaml",
        signer,
        host_id="b" * 32,
        token="tok-bob",
        allowed_uids=[1001],
        audit_log_path=tmp_path / "audit.jsonl",
        consumed_db_path=tmp_path / "consumed.db",
    )

    # Missing SUDO_USER -> exit 126.
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1001", "SUDO_GID": "1001"},
        cwd=str(tmp_path),
        check_root=False,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "SUDO_USER" in err.getvalue()

    # Path traversal SUDO_USER -> exit 126.
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1001", "SUDO_GID": "1001", "SUDO_USER": "../bob"},
        cwd=str(tmp_path),
        check_root=False,
        stderr=err,
    )
    assert rc == EXIT_REFUSED

    # Alice (UID 1000) trying to use bob's config -> refused by allowed_uids.
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "bob"},
        cwd=str(tmp_path),
        check_root=False,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "allowed_uids" in err.getvalue()


def test_run_gate_rejects_symlink_and_unsafe_permissions_on_per_user_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = GrantSigner()
    config_d = tmp_path / "sudo-gate.d"
    config_d.mkdir(mode=0o755)
    legacy = tmp_path / "sudo-gate.yaml"

    # Symlinked per-user config is refused even when legacy exists.
    target = tmp_path / "real.yaml"
    _write_config_file(
        target,
        signer,
        host_id="a" * 32,
        token="tok-a",
        allowed_uids=[1000],
        audit_log_path=tmp_path / "audit.jsonl",
        consumed_db_path=tmp_path / "consumed.db",
    )
    _write_config_file(
        legacy,
        signer,
        host_id="l" * 32,
        token="tok-legacy",
        allowed_uids=[1000],
        audit_log_path=tmp_path / "audit.jsonl",
        consumed_db_path=tmp_path / "consumed.db",
    )
    link_cfg = config_d / "alice.yaml"
    link_cfg.symlink_to(target)

    # Bypass euid check and owner check so we test symlink/permission rejection as non-root.
    real_verify = __import__(
        "omnigent.host.osudo.security", fromlist=["verify_root_owned_path"]
    ).verify_root_owned_path
    monkeypatch.setattr(
        "omnigent.host.osudo.gate.verify_root_owned_path",
        lambda p, *, require_private=False, check_owner=True: real_verify(
            p, require_private=require_private, check_owner=False
        ),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    exe = _make_executable(tmp_path / "cmd.sh")
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=True,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "symlink" in err.getvalue().lower()

    # Replace symlink with 0644 file -> refused as unsafe permissions.
    link_cfg.unlink()
    _write_config_file(
        link_cfg,
        signer,
        host_id="a" * 32,
        token="tok-a",
        allowed_uids=[1000],
        audit_log_path=tmp_path / "audit.jsonl",
        consumed_db_path=tmp_path / "consumed.db",
    )
    os.chmod(link_cfg, 0o644)
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=True,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "unsafe permissions" in err.getvalue().lower()


def test_dual_user_install_status_and_uninstall_isolation(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    signer_a = GrantSigner()
    signer_b = GrantSigner()

    # Pre-existing legacy config and sudoers must never be clobbered.
    paths.config_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_cfg_bytes = yaml.safe_dump(
        {
            "server_url": "https://legacy.example.com",
            "host_id": "0" * 32,
            "token": "tok-legacy",
            "pinned_public_key": signer_a.public_jwk(),
            "allowed_uids": [999],
        }
    ).encode("utf-8")
    paths.config_path.write_bytes(legacy_cfg_bytes)
    paths.sudoers_path.parent.mkdir(parents=True, exist_ok=True)
    legacy_sudoers_bytes = b"# legacy single-account sudoers\n"
    paths.sudoers_path.write_bytes(legacy_sudoers_bytes)

    use_visudo = bool(find_visudo())

    res_alice = install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://server-a.example.com",
        host_id="a" * 32,
        token="tok-alice",
        pinned_public_key=signer_a.public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=use_visudo,
    )
    alice_cfg = paths.user_config_path("alice")
    alice_sudoers = paths.user_sudoers_path("alice")
    assert res_alice["config_path"] == str(alice_cfg)
    assert res_alice["sudoers_path"] == str(alice_sudoers)
    alice_cfg_snapshot = alice_cfg.read_bytes()
    alice_sudoers_snapshot = alice_sudoers.read_bytes()

    # Install second user with a dot in username -> sanitized sudoers filename.
    res_bob = install_osudo(
        username="bob.smith",
        allowed_uid=1001,
        allowed_commands=["/usr/bin/journalctl *"],
        server_url="https://server-b.example.com",
        host_id="b" * 32,
        token="tok-bob",
        pinned_public_key=signer_b.public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=use_visudo,
    )
    bob_cfg = paths.user_config_path("bob.smith")
    bob_sudoers = paths.user_sudoers_path("bob.smith")
    assert bob_sudoers.name == "omnigent-bob_2esmith"
    assert res_bob["config_path"] == str(bob_cfg)
    assert res_bob["sudoers_path"] == str(bob_sudoers)

    # Permissions check.
    assert stat.S_IMODE(os.stat(paths.resolved_config_d_dir).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(alice_cfg).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(bob_cfg).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(alice_sudoers).st_mode) == 0o440
    assert stat.S_IMODE(os.stat(bob_sudoers).st_mode) == 0o440

    # Installing bob did not touch alice or legacy files.
    assert alice_cfg.read_bytes() == alice_cfg_snapshot
    assert alice_sudoers.read_bytes() == alice_sudoers_snapshot
    assert paths.config_path.read_bytes() == legacy_cfg_bytes
    assert paths.sudoers_path.read_bytes() == legacy_sudoers_bytes

    # Per-user token lookup is isolated.
    assert has_installed_config(username="alice", paths=paths) is True
    assert has_installed_config(username="bob.smith", paths=paths) is True
    assert has_installed_config(username="carol", paths=paths) is False
    assert (
        read_installed_token(
            server_url="https://server-a.example.com",
            host_id="a" * 32,
            username="alice",
            paths=paths,
        )
        == "tok-alice"
    )
    assert (
        read_installed_token(
            server_url="https://server-b.example.com",
            host_id="b" * 32,
            username="bob.smith",
            paths=paths,
        )
        == "tok-bob"
    )

    # Status reports all users when username=None, and one user when username is given.
    st_all = status_osudo(paths=paths)
    assert st_all["installed"] is True
    assert set(st_all["users"]) == {"alice", "bob.smith"}
    assert st_all["users"]["alice"]["config"]["host_id"] == "a" * 32
    assert st_all["users"]["bob.smith"]["config"]["host_id"] == "b" * 32
    assert st_all["legacy_installed"] is True

    st_alice = status_osudo(username="alice", paths=paths)
    assert st_alice["installed"] is True
    assert st_alice["username"] == "alice"
    assert st_alice["config"]["host_id"] == "a" * 32
    assert st_alice["allowed_commands"] == ["/usr/bin/systemctl *"]

    # Uninstall alice: bob, legacy, and shared binaries/runtime remain intact.
    rm_alice = uninstall_osudo(username="alice", paths=paths, require_root=False)
    assert rm_alice["uninstalled"] is True
    assert rm_alice["shared_removed"] is False
    assert not alice_cfg.exists()
    assert not alice_sudoers.exists()
    assert bob_cfg.exists()
    assert bob_sudoers.exists()
    assert paths.gate_path.exists()
    assert paths.wrapper_path.exists()
    assert paths.runtime_dir.exists()
    assert paths.config_path.exists()
    assert paths.sudoers_path.exists()

    # Uninstall bob.smith: shared binaries STILL remain because legacy sudo-gate.yaml exists.
    rm_bob = uninstall_osudo(username="bob.smith", paths=paths, require_root=False)
    assert rm_bob["uninstalled"] is True
    assert rm_bob["shared_removed"] is False
    assert not bob_cfg.exists()
    assert not bob_sudoers.exists()
    assert paths.gate_path.exists()
    assert paths.wrapper_path.exists()
    assert paths.runtime_dir.exists()

    # Uninstall legacy: now nothing remains, so shared binaries and runtime are removed.
    rm_legacy = uninstall_osudo(username=None, paths=paths, require_root=False)
    assert rm_legacy["uninstalled"] is True
    assert rm_legacy["shared_removed"] is True
    assert not paths.config_path.exists()
    assert not paths.sudoers_path.exists()
    assert not paths.gate_path.exists()
    assert not paths.wrapper_path.exists()
    assert not paths.runtime_dir.exists()


def test_concurrent_two_user_gate_execution_against_distinct_servers(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    signer_a = GrantSigner()
    signer_b = GrantSigner()
    host_a = "a" * 32
    host_b = "b" * 32

    server_a = _MockApprovalServer(signer=signer_a, host_id=host_a, expected_token="tok-alice")
    server_b = _MockApprovalServer(signer=signer_b, host_id=host_b, expected_token="tok-bob")
    try:
        install_osudo(
            username="alice",
            allowed_uid=1000,
            allowed_commands=["/bin/true"],
            server_url=server_a.url,
            host_id=host_a,
            token="tok-alice",
            pinned_public_key=signer_a.public_jwk(),
            allow_unattributed=True,
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )
        install_osudo(
            username="bob",
            allowed_uid=1001,
            allowed_commands=["/bin/true"],
            server_url=server_b.url,
            host_id=host_b,
            token="tok-bob",
            pinned_public_key=signer_b.public_jwk(),
            allow_unattributed=True,
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )

        exe = _make_executable(tmp_path / "cmd.sh")
        per_user_calls = 6
        total_calls = per_user_calls * 2
        barrier = threading.Barrier(total_calls)

        def _invoke(user: str, uid: int, idx: int) -> tuple[str, int, str]:
            barrier.wait(timeout=10)
            err = io.StringIO()
            executed: list[list[str]] = []
            rc = run_gate(
                ["--", str(exe), f"--call={user}-{idx}"],
                config_d_dir=paths.resolved_config_d_dir,
                legacy_config_path=paths.config_path,
                env={
                    "SUDO_UID": str(uid),
                    "SUDO_GID": str(uid),
                    "SUDO_USER": user,
                },
                cwd=str(tmp_path),
                check_root=False,
                exec_fn=lambda _path, argv, _env: executed.append(argv),
                attribution_fn=lambda _u: None,
                stderr=err,
            )
            assert len(executed) == (1 if rc == 0 else 0)
            return user, rc, err.getvalue()

        with concurrent.futures.ThreadPoolExecutor(max_workers=total_calls) as pool:
            futures = [
                pool.submit(_invoke, "alice", 1000, idx) for idx in range(per_user_calls)
            ] + [pool.submit(_invoke, "bob", 1001, idx) for idx in range(per_user_calls)]
            results = [f.result(timeout=30) for f in futures]

        for user, rc, stderr_text in results:
            assert rc == 0, f"{user} failed: {stderr_text}"

        # Each mock server saw only its own user's requests.
        assert len(server_a.requests) == per_user_calls
        assert len(server_b.requests) == per_user_calls
        assert all(req["caller_uid"] == 1000 for req in server_a.requests)
        assert all(req["caller_uid"] == 1001 for req in server_b.requests)

        # Shared consumed.db recorded all 12 distinct grants cleanly in WAL mode.
        conn = sqlite3.connect(str(paths.consumed_db_path))
        try:
            mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
            assert mode.lower() == "wal"
            count = conn.execute("SELECT COUNT(*) FROM consumed_grants").fetchone()[0]
            assert count == total_calls
        finally:
            conn.close()

        # Shared audit.jsonl has 12 valid JSON lines with sudo_user and host_id.
        raw_lines = paths.audit_log_path.read_text(encoding="utf-8").strip().splitlines()
        assert len(raw_lines) == total_calls
        entries = [json.loads(line) for line in raw_lines]
        alice_entries = [e for e in entries if e.get("sudo_user") == "alice"]
        bob_entries = [e for e in entries if e.get("sudo_user") == "bob"]
        assert len(alice_entries) == per_user_calls
        assert len(bob_entries) == per_user_calls
        assert all(e["host_id"] == host_a and e["outcome"] == "exec" for e in alice_entries)
        assert all(e["host_id"] == host_b and e["outcome"] == "exec" for e in bob_entries)
    finally:
        server_a.close()
        server_b.close()


def _make_legacy_install(tmp_path: Path, *, user: str = "alice", uid: int = 1000) -> OsudoPaths:
    paths = _make_paths(tmp_path)
    install_osudo(
        username=user,
        allowed_uid=uid,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://legacy.example.com",
        host_id="1" * 32,
        token="tok-legacy-alice",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=False,
    )
    os.replace(paths.user_sudoers_path(user), paths.sudoers_path)
    os.replace(paths.user_config_path(user), paths.config_path)
    return paths


def test_legacy_single_account_lifecycle_status_refresh_and_uninstall(tmp_path: Path) -> None:
    paths = _make_legacy_install(tmp_path, user="alice", uid=1000)

    # Status recognizes alice's legacy install, but does not claim bob is installed.
    st_alice = status_osudo(username="alice", paths=paths)
    assert st_alice["installed"] is True
    assert st_alice["is_legacy"] is True
    assert st_alice["allowed_commands"] == ["/usr/bin/systemctl *"]
    assert st_alice["config"]["host_id"] == "1" * 32

    st_bob = status_osudo(username="bob", paths=paths)
    assert st_bob["installed"] is False

    # Refresh reuses legacy token for alice, never for bob.
    assert has_installed_config(username="alice", paths=paths) is True
    assert has_installed_config(username="bob", paths=paths) is False
    assert (
        read_installed_token(
            server_url="https://legacy.example.com",
            host_id="1" * 32,
            username="alice",
            paths=paths,
        )
        == "tok-legacy-alice"
    )

    # Uninstalling bob must not touch alice's legacy install.
    rm_bob = uninstall_osudo(username="bob", paths=paths, require_root=False)
    assert rm_bob["removed"] == []
    assert paths.sudoers_path.exists()
    assert paths.config_path.exists()

    # Uninstalling alice removes her legacy files and shared runtime when no other user exists.
    rm_alice = uninstall_osudo(username="alice", paths=paths, require_root=False)
    assert rm_alice["uninstalled"] is True
    assert rm_alice["shared_removed"] is True
    assert not paths.sudoers_path.exists()
    assert not paths.config_path.exists()
    assert not paths.gate_path.exists()


def test_same_user_reinstall_removes_own_legacy_grant_while_other_user_preserves_it(
    tmp_path: Path,
) -> None:
    paths = _make_legacy_install(tmp_path, user="alice", uid=1000)
    legacy_sudoers_before = paths.sudoers_path.read_bytes()
    legacy_cfg_before = paths.config_path.read_bytes()

    # Different user (bob) installing must leave alice's legacy files completely untouched.
    install_osudo(
        username="bob",
        allowed_uid=1001,
        allowed_commands=["/usr/bin/true"],
        server_url="https://bob.example.com",
        host_id="b" * 32,
        token="tok-bob",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=False,
    )
    assert paths.sudoers_path.read_bytes() == legacy_sudoers_before
    assert paths.config_path.read_bytes() == legacy_cfg_before

    # Same user (alice) reinstalling with narrower rules removes her old broad legacy grant.
    install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/true"],
        server_url="https://legacy.example.com",
        host_id="1" * 32,
        token="tok-legacy-alice",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=False,
    )
    assert "systemctl" not in paths.user_sudoers_path("alice").read_text(encoding="utf-8")
    assert not paths.sudoers_path.exists()
    assert not paths.config_path.exists()
    # Bob's per-user files are still intact.
    assert paths.user_sudoers_path("bob").exists()
    assert paths.user_config_path("bob").exists()


def test_sudoers_dropin_naming_has_no_dot_underscore_collision(tmp_path: Path) -> None:
    paths = _make_paths(tmp_path)
    install_osudo(
        username="a.b",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://server-a.example.com",
        host_id="a" * 32,
        token="tok-ab-dot",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=bool(find_visudo()),
    )
    install_osudo(
        username="a_b",
        allowed_uid=1001,
        allowed_commands=["/usr/bin/journalctl *"],
        server_url="https://server-b.example.com",
        host_id="b" * 32,
        token="tok-ab-under",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=False,
        validate_sudoers=bool(find_visudo()),
    )
    dot_sudoers = paths.user_sudoers_path("a.b")
    under_sudoers = paths.user_sudoers_path("a_b")
    assert dot_sudoers != under_sudoers
    assert "." not in dot_sudoers.name and "." not in under_sudoers.name
    assert "/usr/bin/systemctl *" in dot_sudoers.read_text(encoding="utf-8")
    assert "/usr/bin/journalctl *" in under_sudoers.read_text(encoding="utf-8")

    # Uninstalling a_b must not delete a.b's drop-in or config.
    rm = uninstall_osudo(username="a_b", paths=paths, require_root=False)
    assert rm["shared_removed"] is False
    assert dot_sudoers.exists()
    assert paths.user_config_path("a.b").exists()
    assert not under_sudoers.exists()


def test_shared_runtime_survives_with_only_per_user_configs_until_last_removed(
    tmp_path: Path,
) -> None:
    paths = _make_paths(tmp_path)
    assert not paths.config_path.exists()

    for user, uid, hid in (("alice", 1000, "a" * 32), ("bob", 1001, "b" * 32)):
        install_osudo(
            username=user,
            allowed_uid=uid,
            allowed_commands=["/usr/bin/true"],
            server_url="https://srv.example.com",
            host_id=hid,
            token=f"tok-{user}",
            pinned_public_key=GrantSigner().public_jwk(),
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )

    # Uninstalling alice with NO legacy config keeps shared binaries/runtime because bob remains.
    rm_alice = uninstall_osudo(username="alice", paths=paths, require_root=False)
    assert rm_alice["shared_removed"] is False
    assert not paths.user_config_path("alice").exists()
    assert paths.user_config_path("bob").exists()
    assert paths.gate_path.exists()
    assert paths.wrapper_path.exists()
    assert paths.runtime_dir.exists()

    # Uninstalling bob (the last remaining user) removes the shared runtime.
    rm_bob = uninstall_osudo(username="bob", paths=paths, require_root=False)
    assert rm_bob["shared_removed"] is True
    assert not paths.user_config_path("bob").exists()
    assert not paths.gate_path.exists()
    assert not paths.wrapper_path.exists()
    assert not paths.runtime_dir.exists()


def test_gate_refuses_unsafe_sudo_gate_d_directory_permissions_and_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    signer = GrantSigner()
    config_d = tmp_path / "sudo-gate.d"
    config_d.mkdir(mode=0o755)
    legacy = tmp_path / "sudo-gate.yaml"
    _write_config_file(
        config_d / "alice.yaml",
        signer,
        host_id="a" * 32,
        token="tok-a",
        allowed_uids=[1000],
        audit_log_path=tmp_path / "audit.jsonl",
        consumed_db_path=tmp_path / "consumed.db",
    )

    # Non-root owner check on sudo-gate.d fails closed when check_permissions=True.
    if os.getuid() != 0:
        with pytest.raises(SudoGateSecurityError, match="owned by root"):
            resolve_gate_config_path(
                {"SUDO_USER": "alice"},
                config_d_dir=config_d,
                legacy_config_path=legacy,
                check_permissions=True,
            )

    # World-writable / group-writable sudo-gate.d fails closed even if owner check is bypassed.
    os.chmod(config_d, 0o777)
    real_verify = __import__(
        "omnigent.host.osudo.security", fromlist=["verify_root_owned_path"]
    ).verify_root_owned_path
    monkeypatch.setattr(
        "omnigent.host.osudo.gate.verify_root_owned_path",
        lambda p, *, require_private=False, check_owner=True: real_verify(
            p, require_private=require_private, check_owner=False
        ),
    )
    monkeypatch.setattr(os, "geteuid", lambda: 0)

    exe = _make_executable(tmp_path / "cmd.sh")
    err = io.StringIO()
    rc = run_gate(
        ["--", str(exe)],
        config_d_dir=config_d,
        legacy_config_path=legacy,
        env={"SUDO_UID": "1000", "SUDO_GID": "1000", "SUDO_USER": "alice"},
        cwd=str(tmp_path),
        check_root=True,
        stderr=err,
    )
    assert rc == EXIT_REFUSED
    assert "unsafe permissions" in err.getvalue().lower()


def test_audit_append_uses_flock_and_installer_hardens_config_d_and_rolls_back_reinstall(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    import omnigent.host.osudo.gate as gate_mod
    import omnigent.host.osudo.installer as installer_mod

    # 1. Verify append_audit_entry acquires LOCK_EX and releases LOCK_UN via fcntl.flock.
    flock_ops: list[int] = []
    real_flock = fcntl.flock

    def _spy_flock(fd: int, op: int) -> None:
        flock_ops.append(op)
        real_flock(fd, op)

    monkeypatch.setattr(fcntl, "flock", _spy_flock)
    audit_path = tmp_path / "audit.jsonl"
    gate_mod.append_audit_entry(audit_path, {"outcome": "exec", "sudo_user": "alice"})
    assert flock_ops == [fcntl.LOCK_EX, fcntl.LOCK_UN]

    # 2. Verify install_osudo enforces 0755 on pre-existing permissive sudo-gate.d
    #    and calls chown(0, 0) on config_d_dir when running as root.
    paths = _make_paths(tmp_path)
    paths.resolved_config_d_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(paths.resolved_config_d_dir, 0o775)
    chowned: list[tuple[Path, int, int]] = []
    monkeypatch.setattr(os, "chown", lambda p, u, g: chowned.append((Path(p), u, g)))
    monkeypatch.setattr(os, "lchown", lambda p, u, g: chowned.append((Path(p), u, g)))
    monkeypatch.setattr(os, "geteuid", lambda: 0)
    install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/systemctl *"],
        server_url="https://srv.example.com",
        host_id="a" * 32,
        token="tok-v1",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths,
        require_root=True,
        verify_root_trust=False,
        provision_venv=False,
        validate_sudoers=False,
    )
    assert stat.S_IMODE(os.stat(paths.resolved_config_d_dir).st_mode) == 0o755
    assert (paths.resolved_config_d_dir, 0, 0) in chowned

    # 3. Failed reinstall restores pre-existing config (neither deletes it nor leaves mismatch).
    alice_cfg = paths.user_config_path("alice")
    alice_sudoers = paths.user_sudoers_path("alice")
    old_cfg_bytes = alice_cfg.read_bytes()
    old_sudoers_bytes = alice_sudoers.read_bytes()

    real_atomic = installer_mod._atomic_write_file

    def _fail_on_sudoers(
        path: Path, content: bytes, *, mode: int, chown_root: bool = False
    ) -> None:
        if path == alice_sudoers:
            raise OSError("disk full")
        real_atomic(path, content, mode=mode, chown_root=chown_root)

    monkeypatch.setattr(installer_mod, "_atomic_write_file", _fail_on_sudoers)
    with pytest.raises(installer_mod.OsudoInstallError, match="rolled back"):
        install_osudo(
            username="alice",
            allowed_uid=1000,
            allowed_commands=["/usr/bin/true"],
            server_url="https://srv.example.com",
            host_id="a" * 32,
            token="tok-v2-should-rollback",
            pinned_public_key=GrantSigner().public_jwk(),
            paths=paths,
            require_root=False,
            validate_sudoers=False,
        )
    assert alice_cfg.exists()
    assert alice_cfg.read_bytes() == old_cfg_bytes
    assert alice_sudoers.read_bytes() == old_sudoers_bytes


def test_non_root_unreadable_legacy_files_and_untraversable_sudoers_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Non-root refresh/status must fail-safe on 0440/0600 legacy files and 0750 sudoers.d.

    Injects ``PermissionError`` via ``monkeypatch`` on ``Path.exists`` / ``Path.read_text``
    so the checks are equally effective when tests run as uid 0 (root) in CI/cloud VMs.
    """
    import omnigent.host.osudo.installer as installer_mod

    real_exists = Path.exists
    real_read_text = Path.read_text

    # 1. Legacy install where sudoers and config raise PermissionError on read_text.
    legacy_paths = _make_legacy_install(tmp_path / "legacy", user="alice", uid=1000)
    unreadable_read = {legacy_paths.sudoers_path, legacy_paths.config_path}

    def _deny_read(self: Path, *args: Any, **kwargs: Any) -> str:
        if self in unreadable_read:
            raise PermissionError(f"Permission denied: {self}")
        return real_read_text(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "read_text", _deny_read)
        assert (
            installer_mod.installed_config_state("alice", legacy_paths) == "legacy_owner_unknown"
        )
        assert installer_mod.installed_config_state("bob", legacy_paths) == "legacy_owner_unknown"
        assert has_installed_config("alice", legacy_paths) is True
        st_alice = status_osudo(username="alice", paths=legacy_paths)
        assert st_alice["installed"] is False
        assert st_alice["legacy_owner_unknown"] is True
        assert st_alice["is_legacy"] is True
        st_bob = status_osudo(username="bob", paths=legacy_paths)
        assert st_bob["installed"] is False
        assert st_bob["legacy_owner_unknown"] is True

    # Root-side read_installed_token for a different user gives a clear --new-token error.
    with pytest.raises(installer_mod.OsudoInstallError, match=r"different user.*--new-token"):
        read_installed_token(
            server_url="https://legacy.example.com",
            host_id="1" * 32,
            username="bob",
            paths=legacy_paths,
        )

    # 2. Untraversable sudoers.d (0750 root:root) on a fresh host: exists() raises PermissionError.
    fresh_paths = _make_paths(tmp_path / "fresh")
    fresh_paths.sudoers_path.parent.mkdir(parents=True)
    untraversable_fresh = fresh_paths.sudoers_path.parent

    def _deny_exists_fresh(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self.parent == untraversable_fresh:
            raise PermissionError(f"Permission denied: {self}")
        return real_exists(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", _deny_exists_fresh)
        assert installer_mod.installed_config_state("alice", fresh_paths) == "not_installed"
        assert has_installed_config("alice", fresh_paths) is False
        st_fresh = status_osudo(username="alice", paths=fresh_paths)
        assert st_fresh["installed"] is False
        assert not st_fresh.get("legacy_owner_unknown")

    # 3. Untraversable sudoers.d on a legacy host where sudo-gate.yaml exists but is unreadable.
    legacy_untrav = _make_legacy_install(tmp_path / "legacy_untrav", user="alice", uid=1000)
    untraversable_legacy = legacy_untrav.sudoers_path.parent

    def _deny_exists_legacy(self: Path, *args: Any, **kwargs: Any) -> bool:
        if self.parent == untraversable_legacy:
            raise PermissionError(f"Permission denied: {self}")
        return real_exists(self, *args, **kwargs)

    def _deny_read_legacy_cfg(self: Path, *args: Any, **kwargs: Any) -> str:
        if self == legacy_untrav.config_path:
            raise PermissionError(f"Permission denied: {self}")
        return real_read_text(self, *args, **kwargs)

    with monkeypatch.context() as mp:
        mp.setattr(Path, "exists", _deny_exists_legacy)
        mp.setattr(Path, "read_text", _deny_read_legacy_cfg)
        assert (
            installer_mod.installed_config_state("alice", legacy_untrav) == "legacy_owner_unknown"
        )
        assert has_installed_config("alice", legacy_untrav) is True
        st_untrav = status_osudo(username="alice", paths=legacy_untrav)
        assert st_untrav["installed"] is False
        assert st_untrav["legacy_owner_unknown"] is True
        assert st_untrav["is_legacy"] is True


def test_exclusive_legacy_ownership_guard_blocks_multi_user_and_multi_uid_deletion(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Reinstalling one user must never delete a shared/multi-user legacy file."""
    import pwd
    from types import SimpleNamespace

    import omnigent.host.osudo.installer as installer_mod

    # 1. Legacy sudoers mentions both alice and bob -> users != {"alice"}.
    paths_multi = _make_legacy_install(tmp_path / "multi_sudoers", user="alice", uid=1000)
    extra_rule = f"bob ALL=(root) NOPASSWD: {paths_multi.gate_path} -- /usr/bin/true\n"
    os.chmod(paths_multi.sudoers_path, 0o640)
    paths_multi.sudoers_path.write_text(
        paths_multi.sudoers_path.read_text(encoding="utf-8") + extra_rule,
        encoding="utf-8",
    )
    os.chmod(paths_multi.sudoers_path, 0o440)
    assert installer_mod._legacy_belongs_to_user("alice", paths_multi) is False

    before_sudoers = paths_multi.sudoers_path.read_bytes()
    before_cfg = paths_multi.config_path.read_bytes()
    install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/true"],
        server_url="https://legacy.example.com",
        host_id="1" * 32,
        token="tok-alice-new",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths_multi,
        require_root=False,
        validate_sudoers=False,
    )
    assert paths_multi.sudoers_path.read_bytes() == before_sudoers
    assert paths_multi.config_path.read_bytes() == before_cfg

    # 2. Legacy config without legacy sudoers whose allowed_uids has 0, 2, or bool UIDs -> False.
    paths_uids = _make_legacy_install(tmp_path / "multi_uids", user="alice", uid=1000)
    paths_uids.sudoers_path.unlink()
    monkeypatch.setattr(pwd, "getpwnam", lambda name: SimpleNamespace(pw_uid=1))
    for bad_uids in ([], [1, 2], [True], [False]):
        raw = yaml.safe_load(paths_uids.config_path.read_text(encoding="utf-8"))
        raw["allowed_uids"] = bad_uids
        paths_uids.config_path.write_text(yaml.safe_dump(raw), encoding="utf-8")
        assert installer_mod._legacy_belongs_to_user("alice", paths_uids) is False

    # Reinstalling alice must not delete the multi-uid legacy config.
    before_multi_uid_cfg = paths_uids.config_path.read_bytes()
    install_osudo(
        username="alice",
        allowed_uid=1000,
        allowed_commands=["/usr/bin/true"],
        server_url="https://legacy.example.com",
        host_id="1" * 32,
        token="tok-new",
        pinned_public_key=GrantSigner().public_jwk(),
        paths=paths_uids,
        require_root=False,
        validate_sudoers=False,
    )
    assert paths_uids.config_path.read_bytes() == before_multi_uid_cfg
