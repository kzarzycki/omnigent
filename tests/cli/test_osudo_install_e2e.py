"""Installer E2E for `omnigent host osudo install` as a real subprocess (#2478: #2470, #2474).

The real CLI runs as a normal (non-root) user against a loopback server stub that mints the
osudo token. A fake sudo on PATH behaves like the real one where it matters: it scrubs PATH down
to a secure_path that does not contain ~/.local/bin (where uv tool install puts omnigent) and
refuses a bare command that is not found there. It never changes the host: nothing is installed.
Asserted: the absolute executable path is what sudo is handed, the 0600 temp token file exists
while sudo runs and is gone afterwards (success, failure), --print-sudo hands the cleanup to the
root side, and a local install failure never prints the runner-tunnel "HTTP 401" recovery hint.
"""

from __future__ import annotations

import functools
import json
import os
import pty
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import httpx
import pytest
import uvicorn
import yaml
from click.testing import CliRunner, Result

import omnigent.host.osudo.installer as installer
from omnigent.cli import host_osudo_install
from tests.server.test_approval_sudo import _ORIGIN, _build_app

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="osudo is POSIX-only")

_SECURE_PATH = "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
_AS_ROOT = os.geteuid() == 0
_USER_UID = 1000 if _AS_ROOT else os.getuid()
_DROP: dict[str, int] = {"user": _USER_UID} if _AS_ROOT else {}
_TOKEN = "osudo-e2e-token-value"

_FAKE_SUDO = """#!/bin/sh
# Records what real sudo would be asked to run, under a secure_path without ~/.local/bin.
echo "$@" > "$FAKE_SUDO_LOG"
ls -l "$FAKE_SUDO_TOKEN_DIR" > "$FAKE_SUDO_LOG.tokens" 2>&1
PATH="__SECURE_PATH__"; export PATH
case "$1" in
  /*) [ -x "$1" ] || { echo "sudo: $1: command not found" >&2; exit 1; } ;;
  *) command -v "$1" >/dev/null 2>&1 || { echo "sudo: $1: command not found" >&2; exit 1; } ;;
esac
exit "$FAKE_SUDO_EXIT"
""".replace("__SECURE_PATH__", _SECURE_PATH)


class _Stub(BaseHTTPRequestHandler):
    status = 200

    def do_POST(self) -> None:
        body = json.dumps({"token": _TOKEN} if self.status == 200 else {"detail": "nope"}).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:
        return


@pytest.fixture
def server() -> Iterator[tuple[str, type[_Stub]]]:
    handler = type("Handler", (_Stub,), {"status": 200})
    httpd = HTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{httpd.server_port}", handler
    httpd.shutdown()


@pytest.fixture
def home() -> Iterator[Path]:
    """A world-traversable fake home with omnigent only in ~/.local/bin and a fake sudo."""
    root = Path(tempfile.mkdtemp(prefix="osudo-e2e-"))
    os.chmod(root, 0o755)
    local_bin = root / ".local" / "bin"
    local_bin.mkdir(parents=True)
    wrapper = local_bin / "omnigent"
    wrapper.write_text(f'#!/bin/sh\nexec {sys.executable} -m omnigent "$@"\n', encoding="utf-8")
    wrapper.chmod(0o755)
    (root / "fakebin").mkdir()
    sudo = root / "fakebin" / "sudo"
    sudo.write_text(_FAKE_SUDO, encoding="utf-8")
    sudo.chmod(0o755)
    (root / "tmp").mkdir()
    for sub in (root / ".config", root / ".local" / "share"):
        sub.mkdir(parents=True, exist_ok=True)
    if _AS_ROOT:
        for p in [root, *root.rglob("*")]:
            os.chown(p, _USER_UID, _USER_UID)
    yield root
    shutil.rmtree(root, ignore_errors=True)


def _env(home: Path, *, sudo_exit: int = 0) -> dict[str, str]:
    base = {k: v for k, v in os.environ.items() if not k.lower().endswith("_proxy")}
    return {
        **base,
        "HOME": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "OMNIGENT_CONFIG_HOME": str(home / ".config" / "omnigent"),
        "OMNIGENT_DATA_DIR": str(home / ".local" / "share" / "omnigent"),
        "TMPDIR": str(home / "tmp"),
        "PATH": f"{home / 'fakebin'}:{home / '.local' / 'bin'}:/usr/bin:/bin",
        "NO_PROXY": "127.0.0.1,localhost",
        "FAKE_SUDO_LOG": str(home / "sudo.log"),
        "FAKE_SUDO_TOKEN_DIR": str(home / "tmp"),
        "FAKE_SUDO_EXIT": str(sudo_exit),
    }


def _install_argv(url: str, *extra: str) -> list[str]:
    return [
        sys.executable, "-m", "omnigent", "host", "osudo", "install",
        "--server", url, "--host-id", "e2ehost", "--user", "alice",
        "--allow", "/usr/bin/systemctl *", *extra,
    ]  # fmt: skip


def _run(argv: list[str], env: dict[str, str], *, interactive: bool) -> tuple[int, str]:
    """Run the CLI; with a pty on stdin it sees an interactive shell and runs sudo itself."""
    master, slave = pty.openpty() if interactive else (None, None)
    try:
        proc = subprocess.run(
            argv,
            env=env,
            stdin=slave if interactive else subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
            **_DROP,
        )
    finally:
        for fd in (master, slave):
            if fd is not None:
                os.close(fd)
    return proc.returncode, proc.stdout + proc.stderr


def _leftover_tokens(home: Path) -> list[str]:
    return sorted(p.name for p in (home / "tmp").glob("omnigent-osudo-token-*"))


def test_single_command_install_hands_sudo_an_absolute_path_and_cleans_up(
    server: tuple[str, type[_Stub]], home: Path
) -> None:
    url, _ = server
    code, out = _run(_install_argv(url), _env(home), interactive=True)
    assert code == 0, out
    args = (home / "sudo.log").read_text(encoding="utf-8").split()
    # secure_path hides ~/.local/bin: sudo must be given the absolute path, never bare "omnigent".
    # `env PYTHONDONTWRITEBYTECODE=1` keeps root from writing root-owned __pycache__ (#2914).
    assert args[:2] == ["env", "PYTHONDONTWRITEBYTECODE=1"]
    assert args[2] == str(home / ".local" / "bin" / "omnigent")
    assert args[3:6] == ["host", "osudo", "install"]
    assert "--token-file" in args
    assert "--delete-token-file" not in args  # the CLI itself removes the file when it ran sudo
    listing = (home / "sudo.log.tokens").read_text(encoding="utf-8")
    assert "omnigent-osudo-token-" in listing and "-rw-------" in listing  # present, 0600, in use
    assert _leftover_tokens(home) == [], "temp token file must be gone after sudo exits"


def test_bare_omnigent_would_fail_under_secure_path(home: Path) -> None:
    """Guards the premise: the fake sudo really does hide ~/.local/bin like the real one."""
    proc = subprocess.run(
        [str(home / "fakebin" / "sudo"), "omnigent"],
        env=_env(home),
        capture_output=True,
        text=True,
        **_DROP,
    )
    assert proc.returncode == 1 and "command not found" in proc.stderr


@pytest.mark.parametrize("sudo_exit", [1, 3])
def test_failed_install_propagates_exit_code_and_still_removes_token(
    server: tuple[str, type[_Stub]], home: Path, sudo_exit: int
) -> None:
    url, _ = server
    code, out = _run(_install_argv(url), _env(home, sudo_exit=sudo_exit), interactive=True)
    assert code == sudo_exit, out
    assert _leftover_tokens(home) == []


def test_print_sudo_leaves_cleanup_to_the_root_side(
    server: tuple[str, type[_Stub]], home: Path
) -> None:
    url, _ = server
    code, out = _run(_install_argv(url, "--print-sudo"), _env(home), interactive=False)
    assert code == 0, out
    printed = next(line for line in out.splitlines() if line.strip().startswith("sudo "))
    exe = home / ".local" / "bin" / "omnigent"
    assert f"sudo env PYTHONDONTWRITEBYTECODE=1 {exe} host osudo install" in printed
    assert "--delete-token-file" in printed
    (leftover,) = _leftover_tokens(home)  # kept for the root side to consume and delete
    path = home / "tmp" / leftover
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert path.read_text(encoding="utf-8").strip() == _TOKEN
    assert str(path) in printed


def test_local_install_failure_never_blames_the_runner_tunnel(
    server: tuple[str, type[_Stub]], home: Path
) -> None:
    """#2474: a failed osudo install must not append the stale-host "HTTP 401" tunnel hint."""
    url, handler = server
    handler.status = 401
    code, out = _run(_install_argv(url, "--print-sudo"), _env(home), interactive=False)
    assert code != 0
    assert "Server refused osudo token creation (HTTP 401)" in out
    assert "tunnel" not in out.lower() and "stale" not in out.lower()
    assert _leftover_tokens(home) == []


def test_refresh_against_a_real_server_keeps_the_installed_token_accepted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3931: a refresh mints nothing, so the installed token stays valid on the server."""
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", _ORIGIN)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")
    app, _broker, host_store, owner_headers = _build_app(tmp_path)
    httpd = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    thread = threading.Thread(target=httpd.run, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 30
        while not httpd.started:
            assert thread.is_alive() and time.monotonic() < deadline, "server did not start"
            time.sleep(0.05)
        url = f"http://127.0.0.1:{httpd.servers[0].sockets[0].getsockname()[1]}"
        host_id = uuid.uuid4().hex
        minted = httpx.post(
            f"{url}/v1/hosts/{host_id}/osudo-token", json={}, headers=owner_headers
        )
        token = minted.json()["token"]

        # The root side installs for real, into a scratch tree instead of /etc and /usr.
        paths = installer.OsudoPaths(
            sudoers_path=tmp_path / "root" / "sudoers",
            config_path=tmp_path / "root" / "sudo-gate.yaml",
            gate_path=tmp_path / "root" / "gate",
            runtime_dir=tmp_path / "root" / "runtime",
            wrapper_path=tmp_path / "root" / "osudo",
            audit_log_path=tmp_path / "root" / "log" / "audit.jsonl",
            consumed_db_path=tmp_path / "root" / "state" / "consumed.db",
        )
        monkeypatch.setattr(installer, "DEFAULT_OSUDO_PATHS", paths)
        monkeypatch.setattr(
            installer,
            "install_osudo",
            functools.partial(
                installer.install_osudo,
                paths=paths,
                allowed_uid=1000,
                require_root=False,
                validate_sudoers=False,
            ),
        )
        monkeypatch.setattr(os, "geteuid", lambda: 0)
        token_file = tmp_path / "token"
        token_file.write_text(token + "\n", encoding="utf-8")

        def _root_install(*extra: str) -> Result:
            return CliRunner().invoke(
                host_osudo_install,
                ["--server", url, "--host-id", host_id, "--user", "alice", "--allow-all", *extra],
                obj={},
            )

        first = _root_install("--token-file", str(token_file))
        assert first.exit_code == 0, first.output

        refresh = _root_install()
        assert refresh.exit_code == 0, refresh.output
        config = yaml.safe_load(paths.user_config_path("alice").read_text(encoding="utf-8"))
        assert config["token"] == token
        assert host_store.resolve_osudo_token(host_id, token) is not None

        httpx.delete(f"{url}/v1/hosts/{host_id}/osudo-token", headers=owner_headers)
        revoked = _root_install()
        assert revoked.exit_code != 0 and "--new-token" in revoked.output
    finally:
        httpd.should_exit = True
        thread.join(timeout=30)
