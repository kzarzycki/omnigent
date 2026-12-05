"""Token refresh is serialised across bridge processes and survives a transient failure."""

import importlib.util
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

BRIDGE = Path(__file__).with_name("claude_cloud_acp.py")
_spec = importlib.util.spec_from_file_location("claude_cloud_acp_lock", BRIDGE)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp_lock"] = bridge
_spec.loader.exec_module(bridge)


def login(token: str, ttl_s: float) -> dict:
    return {"accessToken": token, "expiresAt": int((time.time() + ttl_s) * 1000)}


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "state" / "sessions.json")
    monkeypatch.setattr(bridge, "_last_refresh", -1e9)
    monkeypatch.setattr(bridge, "REFRESH_RETRY_WAIT_S", 0.0)
    monkeypatch.setattr(bridge, "log", lambda *_: None)
    monkeypatch.delenv("CLAUDE_CLOUD_TOKEN", raising=False)


def test_lock_file_is_created_beside_state_file(monkeypatch):
    logins = iter([login("old", 60), login("old", 60), login("new", 3600)])
    monkeypatch.setattr(bridge, "_read_login", lambda: next(logins))
    monkeypatch.setattr(
        subprocess, "run", lambda cmd, **_: subprocess.CompletedProcess(cmd, 0, b"", b"")
    )
    assert bridge.access_token() == "new"
    assert (bridge.STATE_FILE.parent / "refresh.lock").exists()


def test_fresh_login_under_lock_skips_the_cli(monkeypatch):
    """Another process refreshed while this one waited: no CLI run, its token is used."""
    logins = iter([login("stale", 60), login("fresh", 3600)])
    monkeypatch.setattr(bridge, "_read_login", lambda: next(logins))
    runs = []
    monkeypatch.setattr(subprocess, "run", lambda cmd, **_: runs.append(cmd))
    assert bridge.access_token() == "fresh"
    assert runs == []


def test_transient_failure_succeeds_on_retry(monkeypatch):
    runs = []
    state = {"login": login("old", 60)}

    def run(cmd, **_):
        runs.append(cmd)
        if len(runs) == 2:  # the first attempt left the login alone
            state["login"] = login("new", 3600)
        return subprocess.CompletedProcess(cmd, 1 if len(runs) == 1 else 0, b"", b"boom")

    monkeypatch.setattr(bridge, "_read_login", lambda: state["login"])
    monkeypatch.setattr(subprocess, "run", run)
    waits = []
    monkeypatch.setattr(time, "sleep", waits.append)
    monkeypatch.setattr(bridge, "REFRESH_RETRY_WAIT_S", 2.0)
    assert bridge.access_token() == "new"
    assert len(runs) == 2 and waits == [2.0]


def test_late_write_after_wait_needs_no_second_run(monkeypatch):
    state = {"login": login("old", 60)}
    runs = []

    def run(cmd, **_):
        runs.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    def sleep(_):
        state["login"] = login("late", 3600)

    monkeypatch.setattr(bridge, "_read_login", lambda: state["login"])
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(time, "sleep", sleep)
    assert bridge.access_token() == "late"
    assert len(runs) == 1


def test_refresh_retried_once_then_expired_login_raises(monkeypatch):
    runs = []
    dead = login("dead", -10)
    monkeypatch.setattr(bridge, "_read_login", lambda: dead)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_: runs.append(cmd) or subprocess.CompletedProcess(cmd, 1, b"", b""),
    )
    with pytest.raises(RuntimeError, match="login has expired"):
        bridge.access_token()
    assert len(runs) == 2


def test_unexpired_login_kept_when_refresh_keeps_failing(monkeypatch):
    runs = []
    fixed = login("still-ok", 60)
    monkeypatch.setattr(bridge, "_read_login", lambda: fixed)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda cmd, **_: runs.append(cmd) or subprocess.CompletedProcess(cmd, 1, b"", b""),
    )
    assert bridge.access_token() == "still-ok"
    assert len(runs) == 2


def test_cli_found_on_path_is_left_alone(monkeypatch):
    monkeypatch.setattr(bridge.shutil, "which", lambda name: "/usr/bin/" + name)
    assert bridge._resolve_cli("claude") == "claude"


def test_cli_falls_back_to_local_bin(monkeypatch, tmp_path):
    local = tmp_path / ".local" / "bin"
    local.mkdir(parents=True)
    cli = local / "claude"
    cli.write_text("#!/bin/sh\n")
    cli.chmod(0o755)
    monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert bridge._resolve_cli("claude") == str(cli)
    monkeypatch.setattr(bridge, "REFRESH_CMD", ["claude", "-p", "ok"])
    assert bridge._refresh_cmd() == [str(cli), "-p", "ok"]


def test_cli_missing_everywhere_stays_bare(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    assert bridge._resolve_cli("claude") == "claude"


def test_explicit_cli_path_is_not_searched(monkeypatch):
    monkeypatch.setattr(bridge.shutil, "which", lambda _name: None)
    assert bridge._resolve_cli("/opt/x/claude") == "/opt/x/claude"


WORKER = textwrap.dedent(
    """
    import importlib.util, sys
    from pathlib import Path
    spec = importlib.util.spec_from_file_location("b", sys.argv[1])
    b = importlib.util.module_from_spec(spec); spec.loader.exec_module(b)
    home = Path(sys.argv[2])
    b.STATE_FILE = home / "state" / "sessions.json"
    b.REFRESH_CMD = [str(home / "fake-claude")]
    b.REFRESH_RETRY_WAIT_S = 0
    b.log = lambda *_: None
    print(b.access_token())
    """
)


def test_concurrent_processes_run_the_cli_once(tmp_path):
    """Two bridges near expiry: only one runs the CLI, both get the refreshed token."""
    creds = tmp_path / ".claude" / ".credentials.json"
    creds.parent.mkdir()
    near = int((time.time() + 60) * 1000)
    creds.write_text(json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": near}}))
    counter = tmp_path / "runs"
    fake = tmp_path / "fake-claude"
    fake.write_text(
        "#!/bin/sh\n"
        f"echo x >> {counter}\n"
        "sleep 1\n"
        f'printf \'{{"claudeAiOauth":{{"accessToken":"rotated","expiresAt":%s}}}}\' '
        f"{near + 3_600_000} > {creds}\n"
    )
    fake.chmod(0o755)
    env = {"HOME": str(tmp_path), "PATH": "/usr/bin:/bin", "USER": "t"}
    procs = [
        subprocess.Popen(
            [sys.executable, "-I", "-c", WORKER, str(BRIDGE), str(tmp_path)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    outs = [p.communicate(timeout=60) for p in procs]
    assert [p.returncode for p in procs] == [0, 0], outs
    assert [o[0].strip() for o in outs] == ["rotated", "rotated"], outs
    assert len(counter.read_text().split()) == 1
