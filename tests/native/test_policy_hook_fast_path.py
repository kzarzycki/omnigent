"""The policy hooks' fast paths: what they import, and what their shell guards answer."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.harnesses.claude_native import hook_state
from omnigent.native import native_policy_hook, policy_allow_cache
from omnigent.native.native_policy_hook import post_relay_evaluate

_POSIX = pytest.mark.skipif(sys.platform == "win32", reason="the guards are POSIX shell")
_ALLOW = '{"decision": "allow"}\n'
_DENY_FAILED = "Omnigent policy hook failed closed."


class _Relay(BaseHTTPRequestHandler):
    """A tool relay that answers each POST with the next queued status."""

    statuses: list[int] = []
    bodies: list[dict[str, object]] = []

    def do_POST(self) -> None:
        length = int(self.headers["Content-Length"])
        self.bodies.append(json.loads(self.rfile.read(length)))
        status = self.statuses.pop(0) if self.statuses else 200
        raw = b'{"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 15.0}'
        self.send_response(status)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_message(self, *args: object) -> None:
        del args


@pytest.fixture()
def relay_url() -> Iterator[str]:
    _Relay.statuses, _Relay.bodies = [], []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
    threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True).start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
    server.server_close()


@pytest.mark.parametrize(
    ("module", "argv", "payload"),
    [
        (
            "omnigent.harnesses.antigravity_native.hook",
            [],
            {"toolCall": {"name": "run_command", "args": {}}},
        ),
        (
            "omnigent.harnesses.claude_native.hook",
            ["evaluate-policy"],
            {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {}},
        ),
    ],
    ids=["antigravity", "claude"],
)
def test_relay_evaluation_imports_no_heavy_module(
    tmp_path: Path,
    relay_url: str,
    module: str,
    argv: list[str],
    payload: dict[str, object],
) -> None:
    """A whole fallback evaluation loads neither a bridge, omnigent.spec nor httpx."""
    (tmp_path / "bridge.json").write_text(json.dumps({"active_session_id": "conv_1"}))
    (tmp_path / "tool_relay.json").write_text(
        json.dumps({"url": relay_url, "token": "t", "session_id": "conv_1"})
    )
    script = (
        "import json, os, runpy, sys\n"
        "os._exit = lambda code: None\n"  # claude's hook skips teardown with it
        f"sys.argv = ['hook', *{argv!r}, '--bridge-dir', {str(tmp_path)!r}]\n"
        "try:\n"
        f"    runpy.run_module({module!r}, run_name='__main__')\n"
        "except SystemExit:\n"
        "    pass\n"
        # httpx._main is the placeholder _skip_httpx_cli_import installs.
        "heavy = [m for m in sys.modules if m != 'httpx._main' and m.split('.')[0] == 'httpx'"
        " or m.startswith('omnigent.spec') or (m != 'httpx._main' and m.endswith('.bridge'))]\n"
        "print(json.dumps(heavy), file=sys.stderr)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        check=True,
    )

    assert len(_Relay.bodies) == 1, done.stderr
    assert json.loads(done.stderr.strip().splitlines()[-1]) == []
    # The answer's window is recorded for the shell guard.
    assert int((tmp_path / "policy_allow_until").read_text().split()[0]) > time.time()


def test_hook_state_matches_the_bridge(tmp_path: Path) -> None:
    for name in (
        "BRIDGE_ID_LABEL_KEY",
        "CLAUDE_STARTUP_CONTEXT_FILE",
        "CLAUDE_FRAMEWORK_CONTEXT_FILE",
        "_CLAUDE_POLICY_HOOK_TIMEOUT_S",
        "_CONFIG_FILE",
        "_CONTEXT_FILE",
        "_PERMISSION_HOOK_FILE",
    ):
        assert getattr(hook_state, name) == getattr(claude_bridge, name), name
    (tmp_path / "bridge.json").write_text('{"conversation_id": "conv_legacy"}')
    (tmp_path / "context.json").write_text('{"model": "m1"}')
    (tmp_path / "permission_hook.json").write_text('{"ap_server_url": "http://x"}')
    for reader in ("read_active_session_id", "read_claude_status_model"):
        assert getattr(hook_state, reader)(tmp_path) == getattr(claude_bridge, reader)(tmp_path)
    assert hook_state.read_permission_hook_config(
        tmp_path
    ) == claude_bridge.read_permission_hook_config(tmp_path)
    assert hook_state.url_component("a/b c") == claude_bridge.url_component("a/b c")


def _open_window(bridge_dir: Path) -> None:
    policy_allow_cache.record(
        bridge_dir,
        policy_allow_cache.generation(bridge_dir),
        {"result": "POLICY_ACTION_ALLOW", "allow_cache_seconds": 60.0},
        time.time(),
    )


def _agy(bridge_dir: Path, payload: str, command: str, shell: str = "sh") -> str:
    """Run the agy guard around *command* and return its stdout."""
    line = policy_allow_cache.guarded_agy_hook_command(bridge_dir, command)
    done = subprocess.run(
        [shell, "-c", line], input=payload, capture_output=True, text=True, check=True
    )
    return done.stdout


def _call(name: str, args: dict[str, object] | None = None, **kwargs: object) -> str:
    return json.dumps({"toolCall": {"id": "t1", "name": name, "args": args or {}}}, **kwargs)


# Stands in for the Python hook, so an answer shows whether it ran.
_HOOK = """printf '%s' '{"decision": "deny", "reason": "asked"}'"""
_ASKED = '{"decision": "deny", "reason": "asked"}\n'
_SHELLS = [shell for shell in ("sh", "dash", "bash") if shutil.which(shell)]


@_POSIX
@pytest.mark.parametrize("shell", _SHELLS)
@pytest.mark.parametrize("separators", [(",", ":"), (", ", ": ")], ids=["compact", "spaced"])
def test_agy_guard_allows_omnigent_mcp_tools_without_python(
    tmp_path: Path, shell: str, separators: tuple[str, str]
) -> None:
    payload = _call("mcp__omnigent__sys_session_send", {"text": "x"}, separators=separators)

    out = _agy(tmp_path, payload, "false", shell)

    assert out == _ALLOW
    assert json.loads(out) == {"decision": "allow"}


@_POSIX
@pytest.mark.parametrize(
    "payload",
    [
        _call("run_command", {"name": "mcp__omnigent__x"}),
        _call("run_command", {"toolCall": {"name": "mcp__omnigent__x"}}),
        json.dumps({"toolCall": {"args": {"name": "mcp__omnigent__x"}, "name": "run_command"}}),
        json.dumps({"meta": {"toolCall": {"name": "mcp__omnigent__x"}}, "toolCall": None}),
        json.dumps({"cwd": '"toolCall":{"name":"mcp__omnigent__x"}'}),
        _call('mcp__omnigent__x" ; rm'),
        _call("mcp__github__create"),
        "not json",
        "",
    ],
)
def test_agy_guard_asks_for_anything_else(tmp_path: Path, payload: str) -> None:
    """A name the model can put inside arguments never short-circuits the hook."""
    assert _agy(tmp_path, payload, _HOOK) == _ASKED


@_POSIX
def test_agy_guard_window_follows_invalidation(tmp_path: Path) -> None:
    """An open window allows; a policy change makes the very next call ask."""
    payload = _call("run_command", {"CommandLine": "ls"})
    assert _agy(tmp_path, payload, _HOOK) == _ASKED
    _open_window(tmp_path)
    assert _agy(tmp_path, payload, "false") == _ALLOW

    policy_allow_cache.invalidate(tmp_path)

    assert _agy(tmp_path, payload, _HOOK) == _ASKED


@_POSIX
@pytest.mark.parametrize("state", ["0 gen 0", "garbage", "1 gen 0", "revoked"])
def test_agy_guard_asks_when_the_cache_is_stale_or_unreadable(tmp_path: Path, state: str) -> None:
    _open_window(tmp_path)
    if state == "revoked":
        (tmp_path / "policy_allow_until.revoked").touch()
    else:
        (tmp_path / "policy_allow_until").write_text(state + "\n")

    assert _agy(tmp_path, _call("run_command"), _HOOK) == _ASKED


@_POSIX
@pytest.mark.parametrize("command", ["false", "true", "exit 3", "/nonexistent/python"])
def test_agy_guard_denies_when_the_hook_gives_no_answer(tmp_path: Path, command: str) -> None:
    out = _agy(tmp_path, _call("run_command"), command)

    assert json.loads(out) == {"decision": "deny", "reason": _DENY_FAILED}


@_POSIX
@pytest.mark.parametrize("event", ["PreToolUse", "UserPromptSubmit"])
def test_claude_and_codex_guard_window_follows_invalidation(tmp_path: Path, event: str) -> None:
    line = policy_allow_cache.guarded_hook_command(tmp_path, "echo asked")
    payload = json.dumps({"hook_event_name": event, "tool_name": "Bash"})

    def run() -> str:
        return subprocess.run(
            ["sh", "-c", line], input=payload, capture_output=True, text=True, check=True
        ).stdout

    _open_window(tmp_path)
    assert run() == ""

    policy_allow_cache.invalidate(tmp_path)

    assert run() == "asked\n"


@pytest.mark.parametrize(
    ("statuses", "posts", "succeeds"),
    [([], 1, True), ([502, 429], 3, True), ([403], 1, False), ([302], 1, False)],
)
def test_relay_post_retries_only_transient_failures(
    relay_url: str,
    monkeypatch: pytest.MonkeyPatch,
    statuses: list[int],
    posts: int,
    succeeds: bool,
) -> None:
    monkeypatch.setattr(native_policy_hook, "_EVALUATE_POLICY_RETRY_INITIAL_BACKOFF_S", 0.0)
    _Relay.statuses = list(statuses)

    response, error = post_relay_evaluate(
        f"{relay_url}/policies/evaluate", {}, {"event": {}}, 5.0, "test hook"
    )

    assert (response is not None) is succeeds
    assert (error is None) is succeeds
    assert len(_Relay.bodies) == posts
    # One elicitation id, so a retry re-attaches to a parked approval.
    assert len({body["_omnigent_elicitation_id"] for body in _Relay.bodies}) == 1


def test_relay_post_refuses_a_non_loopback_url() -> None:
    response, error = post_relay_evaluate("http://example.com/x", {}, {}, 1.0, "test hook")

    assert response is None
    assert error is not None
