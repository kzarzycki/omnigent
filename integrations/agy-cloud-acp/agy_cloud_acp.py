#!/usr/bin/env python3
"""ACP bridge: one Omnigent session drives one Google Antigravity Remote Agent session.

The agent runs inside a Google-managed Devbox VM via Google Antigravity Remote Agents
(``aicode.googleapis.com/v1alpha/remote:*``) on the user's Google AI Pro/Ultra login,
while the conversation appears in Omnigent as a standard ``acp:<slug>`` agent:

* the first ``session/prompt`` creates a remote conversation via
  ``agy --remote-agent --project=<id> --model=<model> -i <prompt>`` on a short-lived
  pseudo-terminal, discovers its ``cascadeId`` via ``GET remote:listConversations``
  under a local create lock, and terminates the local CLI view; the cloud session
  keeps running on Google's infrastructure;
* subsequent turns post directly to ``POST remote:sendUserCascadeMessage`` (with
  per-turn ``configOverrides.model``, enabling mid-session model/effort switches);
* live progress streams from ``POST remote:streamAgentStateUpdates`` (falling back to
  ``GET remote:getConversation`` for catch-up) and maps ``CortexTrajectoryStep``
  updates into ACP ``session/update`` notifications and per-turn token usage;
* ``session/cancel`` posts ``POST remote:cancelCascade``; ``_omnigent/session_ended``
  deletes the remote conversation via ``POST remote:deleteConversation``;
* host-side Omnigent MCP servers (``session/new.mcpServers``) run locally on the bridge
  host (hiding ``sys_os_*``) and are bridged into the remote Devbox over Google's own
  ``POST remote:fetchSandboxPort`` HTTP tunnel to a loopback broker started by
  ``ProjectConfig.setupScript`` — requiring zero inbound ports, zero tailnet, and
  zero Omnigent credentials inside the remote VM.

Standard library only. Run ``python3 agy_cloud_acp.py --self-check`` for offline checks.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime
import fcntl
import hashlib
import http.client
import json
import os
import pty
import queue
import re
import select
import signal
import struct
import subprocess
import sys
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path

API_BASE = os.environ.get("AGY_CLOUD_API_BASE", "https://aicode.googleapis.com/v1alpha")
AGY_CLI = os.environ.get("AGY_CLOUD_CLI", "agy")
USER_AGENT = os.environ.get("AGY_CLOUD_USER_AGENT", "antigravity-cli/1.5.20")
TOKEN_FILE = Path(
    os.environ.get(
        "AGY_CLOUD_TOKEN_FILE",
        str(Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"),
    )
)
STATE_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / (
    "agy-cloud-acp/sessions.json"
)
CREATE_LOCK_FILE = STATE_FILE.parent / "create.lock"

PROTOCOL_VERSION = 1
API_CALL_TIMEOUT_S = 30
STREAM_IDLE_S = 90
RECONNECT_MAX_S = 30
CREATE_TIMEOUT_S = 90
STALL_TIMEOUT_S = float(os.environ.get("AGY_CLOUD_STALL_TIMEOUT_S", "1800"))
IDLE_EXIT_S = float(os.environ.get("AGY_CLOUD_IDLE_EXIT_S", "60"))
IDLE_EXIT_STATUS = 75
KEEPALIVE_S = 60
LIFETIME_POLL_S = 1.0
CHILD_GRACE_S = 1.0
LEAVE_BOUND_S = float(os.environ.get("AGY_CLOUD_LEAVE_BOUND_S", "3"))
REFRESH_WINDOW_S = 300
REFRESH_EVERY_S = 60
MCP_BROKER_PORT = int(os.environ.get("AGY_CLOUD_MCP_PORT", "18765"))
MCP_POLL_INTERVAL_S = float(os.environ.get("AGY_CLOUD_MCP_POLL_S", "0.35"))

SESSION_ENDED_METHOD = "_omnigent/session_ended"
MARKER = "cloud session: antigravity-remote://"
MARKER_RE = re.compile(re.escape(MARKER) + r"([^\s]+)")
REPLAY_HEAD = "Conversation so far:\nuser: "
REPLAY_TAIL = (
    "Respond to the latest user message, using the conversation above as context.\n\nuser: "
)

# Models are resolved dynamically from GET /v1alpha/remote:listAvailableModels.
FALLBACK_MODELS: list[dict[str, str]] = []

# Loopback broker + CLI installed into the Google Devbox via ProjectConfig.setupScript.
# Listens only on 127.0.0.1 so only the Devbox's own shell and Google's fetchSandboxPort
# RPC can reach it; carries zero Omnigent credentials.
DEVBOX_SETUP_SCRIPT = f"""#!/bin/bash
set -u
PORT={MCP_BROKER_PORT}
cat <<'PYEOF' > /tmp/omni-mcp-broker.py
import http.server, json, queue, socketserver, threading, uuid

pending = queue.Queue()
waiters = {{}}
waiters_lock = threading.Lock()
tools_cache = {{"tools": []}}

class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass

    def _read_json(self):
        n = int(self.headers.get("Content-Length") or "0")
        return json.loads(self.rfile.read(n).decode("utf-8")) if n > 0 else {{}}

    def _send_json(self, code, obj):
        raw = json.dumps(obj).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path == "/health":
            self._send_json(200, {{"ok": True}})
        elif self.path == "/tools":
            self._send_json(200, tools_cache)
        elif self.path == "/pending":
            items = []
            while True:
                try:
                    items.append(pending.get_nowait())
                except queue.Empty:
                    break
            self._send_json(200, {{"requests": items}})
        else:
            self._send_json(404, {{"error": "not found"}})

    def do_POST(self):
        body = self._read_json()
        if self.path == "/tools":
            tools_cache["tools"] = body.get("tools") or []
            self._send_json(200, {{"ok": True}})
        elif self.path == "/call":
            req_id = body.get("id") or str(uuid.uuid4())
            ev = threading.Event()
            holder = {{}}
            with waiters_lock:
                waiters[req_id] = (ev, holder)
            pending.put(
                {{
                    "id": req_id,
                    "server": body.get("server", ""),
                    "tool": body.get("tool", ""),
                    "arguments": body.get("arguments") or {{}},
                }}
            )
            timeout = float(body.get("timeout", 300))
            if not ev.wait(timeout=timeout):
                with waiters_lock:
                    waiters.pop(req_id, None)
                msg = f"timed out waiting for host MCP bridge after {{timeout}}s"
                self._send_json(504, {{"error": msg}})
                return
            self._send_json(200, holder.get("result") or {{}})
        elif self.path.startswith("/reply/"):
            req_id = self.path.split("/reply/", 1)[1]
            with waiters_lock:
                entry = waiters.pop(req_id, None)
            if entry is not None:
                ev, holder = entry
                holder["result"] = body
                ev.set()
            self._send_json(200, {{"ok": True}})
        else:
            self._send_json(404, {{"error": "not found"}})

class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    allow_reuse_address = True
    daemon_threads = True

Server(("127.0.0.1", {MCP_BROKER_PORT}), Handler).serve_forever()
PYEOF

cat <<'PYEOF' > /tmp/omni-mcp
#!/usr/bin/env python3
import json, sys, urllib.error, urllib.request

BASE = "http://127.0.0.1:{MCP_BROKER_PORT}"

def _req(path, payload=None, timeout=310):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method="POST" if data is not None else "GET",
        headers={{"Content-Type": "application/json"}} if data is not None else {{}},
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))

def main():
    args = sys.argv[1:]
    if not args or args[0] == "list":
        res = _req("/tools", timeout=10)
        for t in res.get("tools") or []:
            desc = (t.get("description") or "").splitlines()
            first_line = desc[0] if desc else ""
            print(f"{{t.get('server', '')}}:{{t.get('name', '')}} - {{first_line}}")
        return
    if args[0] == "schema" and len(args) >= 2:
        wanted = args[1]
        for t in (_req("/tools", timeout=10).get("tools") or []):
            if t.get("name") == wanted or f"{{t.get('server')}}:{{t.get('name')}}" == wanted:
                print(json.dumps(t, indent=2))
                return
        sys.exit(f"tool not found: {{wanted}}")
    if args[0] == "call" and len(args) >= 2:
        name = args[1]
        server, tool = name.split(":", 1) if ":" in name else ("", name)
        raw_args = args[2] if len(args) >= 3 else "{{}}"
        try:
            parsed = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            sys.exit(f"invalid JSON arguments: {{exc}}")
        res = _req("/call", {{"server": server, "tool": tool, "arguments": parsed}})
        print(json.dumps(res, indent=2))
        if res.get("isError") or res.get("error"):
            sys.exit(1)
        return
    sys.exit("usage: omni-mcp list | schema <tool> | call <tool> '<json>'")

if __name__ == "__main__":
    main()
PYEOF
chmod 0755 /tmp/omni-mcp
if command -v sudo >/dev/null 2>&1; then
  sudo install -m 0755 /tmp/omni-mcp /usr/local/bin/omni-mcp 2>/dev/null || true
fi
mkdir -p "$HOME/.local/bin" && cp /tmp/omni-mcp "$HOME/.local/bin/omni-mcp"
pgrep -f "/tmp/omni-mcp-broker.py" >/dev/null 2>&1 \\
  || nohup python3 /tmp/omni-mcp-broker.py >/tmp/omni-mcp-broker.log 2>&1 &
"""

_write_lock = threading.Lock()
_last_sent = 0.0
_last_refresh = -float(REFRESH_EVERY_S)
_models_cache: tuple[float, list[dict[str, str]]] = (0.0, [])
_spawn_lock = threading.Lock()
_shutting_down = threading.Event()
_replies: dict[str, queue.Queue[dict]] = {}
_last_activity = time.monotonic()
_lifecycle = threading.Lock()
_prompts_accepted = 0
_leaving = False


def send(msg: dict) -> None:
    global _last_sent
    with _write_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()
        _last_sent = time.monotonic()


def log(text: str) -> None:
    line = f"[agy-cloud-acp {os.getpid()}] {time.strftime('%H:%M:%S')} {text}"
    print(line, file=sys.stderr, flush=True)
    with contextlib.suppress(OSError):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with (STATE_FILE.parent / "bridge.log").open("a") as out:
            out.write(line + "\n")


def update(acp_id: str, upd: dict) -> None:
    send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": acp_id, "update": upd},
        }
    )


def thought(acp_id: str, text: str) -> None:
    update(
        acp_id,
        {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}},
    )


def keepalive(acp_id: str, turn_done: threading.Event) -> None:
    while not turn_done.is_set():
        idle = time.monotonic() - _last_sent
        if idle >= KEEPALIVE_S:
            thought(acp_id, "")
        else:
            turn_done.wait(KEEPALIVE_S - idle)


# ── Auth & REST client ─────────────────────────────────────


def _parse_expiry(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
        # Handle nanosecond ISO timestamps such as 2026-11-29T09:56:43.482795145+01:00
        cleaned = re.sub(r"(\.\d{6})\d+", r"\1", raw.replace("Z", "+00:00"))
        return datetime.datetime.fromisoformat(cleaned).timestamp()
    except ValueError:
        return None


def _refresh_token() -> None:
    global _last_refresh
    now = time.monotonic()
    if now - _last_refresh < REFRESH_EVERY_S:
        return
    _last_refresh = now
    log("refreshing agy OAuth token via `agy models`")
    subprocess.run(
        [AGY_CLI, "models"],
        capture_output=True,
        timeout=30,
        check=False,
        env={**os.environ, "AGY_CLI_FORCE_FILE_TOKEN_STORAGE": "1"},
    )


def load_access_token(*, force_refresh: bool = False) -> str:
    """Read the access token without ever logging or exposing its value."""
    if env_tok := os.environ.get("AGY_CLOUD_TOKEN", "").strip():
        return env_tok
    if force_refresh:
        _refresh_token()
    if not TOKEN_FILE.is_file():
        raise RuntimeError(
            f"No Antigravity OAuth token at {TOKEN_FILE}. Run `agy` once to sign in."
        )
    data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
    tok_obj = data.get("token") if isinstance(data, dict) else None
    if not isinstance(tok_obj, dict) or not tok_obj.get("access_token"):
        raise RuntimeError(f"Unrecognized Antigravity token file structure at {TOKEN_FILE}.")
    exp = _parse_expiry(tok_obj.get("expiry"))
    if exp is not None and exp - time.time() < REFRESH_WINDOW_S and not force_refresh:
        _refresh_token()
        data = json.loads(TOKEN_FILE.read_text(encoding="utf-8"))
        tok_obj = data.get("token") or {}
    return str(tok_obj["access_token"])


def _headers(*, force_refresh: bool = False) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {load_access_token(force_refresh=force_refresh)}",
        "Content-Type": "application/json",
        "User-Agent": USER_AGENT,
    }


def call_api(
    method_path: str,
    payload: dict | None = None,
    *,
    timeout: float = API_CALL_TIMEOUT_S,
) -> dict:
    """Invoke a REST endpoint on ``aicode.googleapis.com/v1alpha`` with one 401 refresh retry."""
    url = f"{API_BASE}/{method_path.lstrip('/')}"
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    verb = "POST" if payload is not None else "GET"
    for attempt in range(2):
        req = urllib.request.Request(
            url, data=data, method=verb, headers=_headers(force_refresh=attempt > 0)
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as exc:
            if exc.code == 401 and attempt == 0:
                continue
            detail = exc.read().decode("utf-8", "replace")[:300]
            raise RuntimeError(f"{method_path} failed ({exc.code}): {detail}") from exc
    raise RuntimeError(f"{method_path} failed after token refresh")


def list_models(*, refresh: bool = False) -> list[dict[str, str]]:
    global _models_cache
    ts, cached = _models_cache
    if not refresh and cached and time.monotonic() - ts < 300:
        return cached
    try:
        resp = call_api("remote:listAvailableModels", timeout=15)
        parsed = [
            {
                "modelId": str(m.get("modelId") or ""),
                "model": str(m.get("model") or ""),
                "displayName": str(m.get("displayName") or m.get("modelId") or ""),
            }
            for m in (resp.get("models") or [])
            if isinstance(m, dict) and m.get("modelId") and m.get("model")
        ]
        if parsed:
            _models_cache = (time.monotonic(), parsed)
            return parsed
    except Exception as exc:  # noqa: BLE001 — fall back when offline
        log(f"listAvailableModels failed, using fallback catalog: {exc}")
    return list(FALLBACK_MODELS)


def resolve_proto_model(model_pick: str | None) -> str | None:
    """Map an ACP model id (e.g. ``gemini-4-neon-high``) to its proto enum."""
    if not model_pick:
        return None
    if model_pick.startswith("MODEL_"):
        return model_pick
    for entry in list_models():
        if entry["modelId"] == model_pick or entry["displayName"] == model_pick:
            return entry["model"]
    return None


def resolve_cli_model(model_pick: str | None) -> str | None:
    if not model_pick:
        return None
    if not model_pick.startswith("MODEL_"):
        return model_pick
    for entry in list_models():
        if entry["model"] == model_pick:
            return entry["modelId"]
    return None


# ── Remote project & session lifecycle ─────────────────────


def ensure_project(project_title: str, setup_script: str) -> str:
    """Return a remote project id with *setup_script*, creating or updating it when needed."""
    if pinned := os.environ.get("AGY_CLOUD_PROJECT_ID", "").strip():
        return pinned
    projs = (call_api("remote:listProjects").get("projects")) or []
    for proj in projs:
        if proj.get("title") == project_title and not proj.get("archived"):
            pid = str(proj["projectId"])
            if (proj.get("setupScript") or "").strip() != setup_script.strip():
                call_api(
                    "remote:updateProject",
                    {
                        "project": {
                            "projectId": pid,
                            "title": project_title,
                            "setupScript": setup_script,
                        },
                        "updateMask": "setup_script",
                    },
                )
            return pid
    created = call_api(
        "remote:createProject",
        {"project": {"title": project_title, "setupScript": setup_script}},
    )
    return str(created["project"]["projectId"])


def create_remote_conversation(
    prompt: str,
    cwd: str,
    *,
    project_id: str,
    model: str | None = None,
) -> str:
    """Start a remote conversation via ``agy --remote-agent -i`` and return its ``cascadeId``.

    Serialized by a host lock so concurrent session creations unambiguously identify
    their own new conversation in ``remote:listConversations``.
    """
    CREATE_LOCK_FILE.parent.mkdir(parents=True, exist_ok=True)
    with CREATE_LOCK_FILE.open("w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        before = {
            c.get("trajectoryId")
            for c in (call_api("remote:listConversations").get("conversations") or [])
            if isinstance(c, dict)
        }
        cmd = [AGY_CLI, "--remote-agent", f"--project={project_id}"]
        if cli_model := resolve_cli_model(model):
            cmd.extend(["--model", cli_model])
        cmd.extend(["-i", prompt])

        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
        proc = subprocess.Popen(
            cmd,
            cwd=cwd if Path(cwd).is_dir() else str(Path.home()),
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        os.close(slave)
        try:
            deadline = time.monotonic() + CREATE_TIMEOUT_S
            while time.monotonic() < deadline:
                if select.select([master], [], [], 0.4)[0]:
                    with contextlib.suppress(OSError):
                        os.read(master, 16384)
                convs = call_api("remote:listConversations").get("conversations") or []
                for conv in convs:
                    tid = conv.get("trajectoryId") if isinstance(conv, dict) else None
                    if tid and tid not in before:
                        return str(tid)
                if proc.poll() is not None:
                    raise RuntimeError(
                        f"`agy --remote-agent` exited with code {proc.returncode} "
                        "before creating a conversation"
                    )
            raise RuntimeError(
                f"timed out after {CREATE_TIMEOUT_S}s waiting for remote conversation"
            )
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
            os.close(master)


def send_turn(cascade_id: str, text: str, model: str | None = None) -> dict:
    body: dict = {
        "cascadeId": cascade_id,
        "messageText": text,
        "clientMessageId": str(uuid.uuid4()),
    }
    overrides: dict = {"permissionPreset": "AGENT_PERMISSION_PRESET_TURBO"}
    if proto_model := resolve_proto_model(model):
        overrides["model"] = proto_model
    body["configOverrides"] = overrides
    return call_api("remote:sendUserCascadeMessage", body)


def get_conversation(cascade_id: str) -> dict:
    encoded = urllib.parse.quote(cascade_id, safe="")
    return call_api(f"remote:getConversation?conversationId={encoded}")


def cancel_cascade(cascade_id: str) -> None:
    call_api(
        "remote:cancelCascade",
        {"cascadeId": cascade_id, "reason": "cancelled by client", "killBackgroundTasks": True},
    )


def delete_conversation(cascade_id: str) -> None:
    call_api("remote:deleteConversation", {"conversationId": cascade_id})


def fetch_sandbox_port(
    cascade_id: str,
    *,
    port: int,
    method: str,
    path: str,
    body: bytes | None = None,
    background_poll: bool = False,
    timeout: float = 15.0,
) -> tuple[int, bytes]:
    """Tunnel an HTTP request to ``127.0.0.1:<port>`` inside the Google Devbox VM."""
    payload: dict = {
        "conversationId": cascade_id,
        "port": port,
        "method": method,
        "path": path,
        "backgroundPoll": background_poll,
    }
    if body is not None:
        payload["headers"] = [{"name": "Content-Type", "value": "application/json"}]
        payload["body"] = base64.b64encode(body).decode("ascii")
    resp = call_api("remote:fetchSandboxPort", payload, timeout=timeout)
    status = int(resp.get("statusCode") or 0)
    raw_b64 = resp.get("body") or ""
    raw = base64.b64decode(raw_b64) if raw_b64 else b""
    return status, raw


def stream_agent_updates(cascade_id: str) -> Iterator[dict | Exception]:
    """Stream ``AgentStateUpdate`` envelopes from ``POST remote:streamAgentStateUpdates``."""
    wait = 1.0
    decoder = json.JSONDecoder()
    while True:
        try:
            req = urllib.request.Request(
                f"{API_BASE}/remote:streamAgentStateUpdates",
                data=json.dumps({"conversationId": cascade_id}).encode("utf-8"),
                method="POST",
                headers=_headers(),
            )
            with urllib.request.urlopen(req, timeout=STREAM_IDLE_S) as resp:
                wait = 1.0
                buf = ""
                while True:
                    chunk = resp.read1(16384)
                    if not chunk:
                        break
                    buf += chunk.decode("utf-8", "replace")
                    while True:
                        buf = buf.lstrip(" \t\r\n[,")
                        if not buf or buf[0] == "]":
                            break
                        try:
                            obj, end = decoder.raw_decode(buf)
                        except json.JSONDecodeError:
                            break
                        buf = buf[end:]
                        if isinstance(obj, dict):
                            yield obj
        except (
            OSError,
            http.client.HTTPException,
            urllib.error.HTTPError,
            ValueError,
            RuntimeError,
        ) as exc:
            yield exc
        time.sleep(wait)
        wait = min(wait * 2, RECONNECT_MAX_S)


# ── Host-side MCP server & fetchSandboxPort tunnel ─────────


class McpStdioProxy:
    """One host-side stdio MCP server child from ``session/new.mcpServers``."""

    def __init__(self, spec: dict) -> None:
        self.name = str(spec["name"])
        self.command = str(spec["command"])
        self.args = [str(a) for a in (spec.get("args") or [])]
        self.env = {
            e["name"]: e["value"]
            for e in (spec.get("env") or [])
            if isinstance(e, dict) and "name" in e and "value" in e
        }
        self.proc: subprocess.Popen[bytes] | None = None
        self._lock = threading.Lock()
        self._next_id = 1
        self.tools: list[dict] = []

    def start(self) -> None:
        with _spawn_lock:
            if _shutting_down.is_set() or self.proc is not None:
                return
            self.proc = subprocess.Popen(
                [self.command, *self.args],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env={**os.environ, **self.env},
            )
        init_res = self._rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "agy-cloud-acp", "version": "0.1"},
            },
        )
        if "error" in init_res:
            raise RuntimeError(f"MCP initialize failed for {self.name}: {init_res['error']}")
        self._notify("notifications/initialized", {})
        listed = self._rpc("tools/list", {})
        raw_tools = (listed.get("result") or {}).get("tools") or []
        # Hide host-local sys_os_* tools; the cloud Devbox has its own shell & filesystem.
        self.tools = [
            t
            for t in raw_tools
            if isinstance(t, dict) and not str(t.get("name", "")).startswith("sys_os_")
        ]

    def _notify(self, method: str, params: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        line = json.dumps({"jsonrpc": "2.0", "method": method, "params": params}) + "\n"
        self.proc.stdin.write(line.encode("utf-8"))
        self.proc.stdin.flush()

    def _rpc(self, method: str, params: dict) -> dict:
        with self._lock:
            assert (
                self.proc is not None
                and self.proc.stdin is not None
                and self.proc.stdout is not None
            )
            req_id = self._next_id
            self._next_id += 1
            msg = {"jsonrpc": "2.0", "id": req_id, "method": method, "params": params}
            self.proc.stdin.write((json.dumps(msg) + "\n").encode("utf-8"))
            self.proc.stdin.flush()
            while True:
                raw = self.proc.stdout.readline()
                if not raw:
                    raise RuntimeError(f"MCP server {self.name} closed stdout")
                parsed = json.loads(raw.decode("utf-8"))
                if parsed.get("id") == req_id:
                    return parsed

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        res = self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        if "error" in res:
            return {"isError": True, "error": res["error"]}
        return res.get("result") or {}


class McpTunnel:
    """Polls the Devbox loopback broker over ``fetchSandboxPort`` and executes calls locally."""

    def __init__(self, cascade_id: str, proxies: dict[str, McpStdioProxy]) -> None:
        self.cascade_id = cascade_id
        self.proxies = proxies
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._executed: dict[str, dict] = {}
        self._synced_tools = False

    def tool_catalog(self) -> list[dict]:
        catalog: list[dict] = []
        for name, proxy in self.proxies.items():
            for tool in proxy.tools:
                catalog.append(
                    {
                        "server": name,
                        "name": tool.get("name", ""),
                        "description": tool.get("description", ""),
                        "inputSchema": tool.get("inputSchema") or {},
                    }
                )
        return catalog

    def prompt_preamble(self) -> str:
        tools = self.tool_catalog()
        if not tools:
            return ""
        names = ", ".join(t["name"] for t in tools)
        return (
            "[omnigent-tools] Host-bridged Omnigent tools are available via the `omni-mcp` CLI "
            "(run in bash: `omni-mcp list`, `omni-mcp schema <tool>`, "
            "`omni-mcp call <tool> '<json>'`). "
            f"Available tools: {names}.\n\n"
        )

    def start(self) -> None:
        if not self.proxies or self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="mcp-tunnel", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None

    def _dispatch(self, item: dict) -> dict:
        req_id = str(item.get("id") or "")
        if req_id and req_id in self._executed:
            return self._executed[req_id]
        server = str(item.get("server") or "")
        tool = str(item.get("tool") or "")
        arguments = item.get("arguments") or {}
        target: McpStdioProxy | None = None
        if server and server in self.proxies:
            target = self.proxies[server]
        else:
            for proxy in self.proxies.values():
                if any(t.get("name") == tool for t in proxy.tools):
                    target = proxy
                    break
        if target is None:
            result = {"isError": True, "error": f"unknown MCP tool: {tool}"}
        else:
            try:
                result = target.call_tool(tool, arguments if isinstance(arguments, dict) else {})
            except Exception as exc:  # noqa: BLE001
                result = {"isError": True, "error": str(exc)}
        if req_id:
            self._executed[req_id] = result
        return result

    def _loop(self) -> None:
        catalog_bytes = json.dumps({"tools": self.tool_catalog()}).encode("utf-8")
        while not self._stop.is_set():
            try:
                if not self._synced_tools:
                    st, _ = fetch_sandbox_port(
                        self.cascade_id,
                        port=MCP_BROKER_PORT,
                        method="POST",
                        path="/tools",
                        body=catalog_bytes,
                        background_poll=True,
                        timeout=10.0,
                    )
                    if st == 200:
                        self._synced_tools = True
                st, raw = fetch_sandbox_port(
                    self.cascade_id,
                    port=MCP_BROKER_PORT,
                    method="GET",
                    path="/pending",
                    background_poll=True,
                    timeout=10.0,
                )
                if st == 200 and raw:
                    items = (json.loads(raw.decode("utf-8")).get("requests")) or []
                    for item in items:
                        req_id = str(item.get("id") or "")
                        if not req_id:
                            continue
                        reply = self._dispatch(item)
                        fetch_sandbox_port(
                            self.cascade_id,
                            port=MCP_BROKER_PORT,
                            method="POST",
                            path=f"/reply/{urllib.parse.quote(req_id, safe='')}",
                            body=json.dumps(reply).encode("utf-8"),
                            background_poll=False,
                            timeout=15.0,
                        )
            except Exception as exc:  # noqa: BLE001 — broker may still be starting
                log(f"mcp tunnel poll note ({self.cascade_id[:24]}): {exc}")
            self._stop.wait(MCP_POLL_INTERVAL_S)


# ── Step → ACP event mapping & usage ───────────────────────


def _step_tool_name(step: dict) -> str:
    meta = step.get("metadata") or {}
    tc = meta.get("toolCall") if isinstance(meta, dict) else None
    if isinstance(tc, dict) and tc.get("name"):
        return str(tc["name"])
    stype = str(step.get("type") or "")
    return stype.removeprefix("CORTEX_STEP_TYPE_").lower() or "tool"


def _step_tool_summary(step: dict) -> tuple[dict, str]:
    """Extract (rawInput, outputText) from a Cortex tool step."""
    stype = str(step.get("type") or "")
    if stype == "CORTEX_STEP_TYPE_RUN_COMMAND":
        rc = step.get("runCommand") or {}
        raw_in = {"command": rc.get("commandLine") or "", "cwd": rc.get("cwd") or ""}
        out = rc.get("combinedOutput") or {}
        text = out.get("full") if isinstance(out, dict) else str(out or "")
        return raw_in, str(text or "")
    meta = step.get("metadata") or {}
    tc = meta.get("toolCall") if isinstance(meta, dict) else None
    raw_in: dict = {}
    if isinstance(tc, dict) and isinstance(tc.get("argumentsJson"), str):
        with contextlib.suppress(json.JSONDecodeError):
            parsed = json.loads(tc["argumentsJson"])
            if isinstance(parsed, dict):
                raw_in = parsed
    # Generic fallback for typed bodies (viewFile, writeToFile, etc.)
    words = stype.removeprefix("CORTEX_STEP_TYPE_").split("_")
    body_key = "".join(w.lower() if i == 0 else w.capitalize() for i, w in enumerate(words))
    body = step.get(body_key)
    if isinstance(body, dict):
        if not raw_in:
            raw_in = {k: v for k, v in body.items() if isinstance(v, (str, int, float, bool))}
        summary = body.get("content") or body.get("output") or body.get("result") or ""
        return raw_in, str(summary)[:4000]
    return raw_in, ""


class StepProjector:
    """Projects streaming ``AgentStateUpdate`` step dicts into incremental ACP updates."""

    def __init__(self, start_step_index: int = 0) -> None:
        self.start_step_index = start_step_index
        self.thinking_len: dict[int, int] = {}
        self.text_len: dict[int, int] = {}
        self.started_tools: set[int] = set()
        self.finished_tools: set[int] = set()
        self.steps: dict[int, dict] = {}

    def apply(self, update_obj: dict) -> list[dict]:
        """Apply one ``AgentStateUpdate`` dict and return newly produced ACP updates."""
        mtu = update_obj.get("mainTrajectoryUpdate") or {}
        su = mtu.get("stepsUpdate") or {}
        indices = su.get("indices") or []
        steps = su.get("steps") or []
        acp_updates: list[dict] = []

        for raw_idx, step in zip(indices, steps, strict=False):
            if not isinstance(step, dict):
                continue
            idx = int(raw_idx)
            self.steps[idx] = step
            if idx < self.start_step_index:
                continue
            stype = str(step.get("type") or "")
            status = str(step.get("status") or "")

            if stype == "CORTEX_STEP_TYPE_PLANNER_RESPONSE":
                pr = step.get("plannerResponse") or {}
                th = pr.get("thinking") or ""
                if isinstance(th, str) and len(th) > self.thinking_len.get(idx, 0):
                    delta = th[self.thinking_len.get(idx, 0) :]
                    self.thinking_len[idx] = len(th)
                    acp_updates.append(
                        {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": delta},
                        }
                    )
                resp = pr.get("response") or ""
                if isinstance(resp, str) and len(resp) > self.text_len.get(idx, 0):
                    delta = resp[self.text_len.get(idx, 0) :]
                    self.text_len[idx] = len(resp)
                    acp_updates.append(
                        {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": delta},
                        }
                    )
            elif stype not in ("", "CORTEX_STEP_TYPE_USER_INPUT", "CORTEX_STEP_TYPE_CHECKPOINT"):
                call_id = f"agy-step-{idx}"
                raw_in, out_text = _step_tool_summary(step)
                if idx not in self.started_tools:
                    self.started_tools.add(idx)
                    acp_updates.append(
                        {
                            "sessionUpdate": "tool_call",
                            "toolCallId": call_id,
                            "title": _step_tool_name(step),
                            "kind": "other",
                            "status": "in_progress",
                            "rawInput": raw_in,
                        }
                    )
                if (
                    status in ("CORTEX_STEP_STATUS_DONE", "CORTEX_STEP_STATUS_ERROR")
                    and idx not in self.finished_tools
                ):
                    self.finished_tools.add(idx)
                    acp_updates.append(
                        {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": call_id,
                            "status": "failed"
                            if status == "CORTEX_STEP_STATUS_ERROR"
                            else "completed",
                            "content": [
                                {
                                    "type": "content",
                                    "content": {"type": "text", "text": out_text},
                                }
                            ],
                        }
                    )
        return acp_updates

    def turn_usage(self) -> dict | None:
        """Aggregate ``metadata.modelUsage`` across this turn's planner steps."""
        inp = out = cached = 0
        found = False
        for idx, step in self.steps.items():
            if idx < self.start_step_index:
                continue
            meta = step.get("metadata") or {}
            mu = meta.get("modelUsage") if isinstance(meta, dict) else None
            if not isinstance(mu, dict):
                continue
            found = True
            inp += int(mu.get("inputTokens") or 0)
            out += int(mu.get("outputTokens") or 0)
            cached += int(mu.get("cacheReadTokens") or 0)
        if not found:
            return None
        usage: dict[str, int] = {
            "inputTokens": inp,
            "outputTokens": out,
            "totalTokens": inp + out,
        }
        if cached:
            usage["cachedReadTokens"] = cached
        return usage


# ── Replay & durable state ─────────────────────────────────


def recall() -> dict[str, str]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remember(key: str, value: str | None) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    data = recall()
    if value is None:
        data.pop(key, None)
    else:
        data[key] = value
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
    tmp.replace(STATE_FILE)


def first_prompt_key(cwd: str, prompt: str) -> str:
    digest = hashlib.sha256(f"{cwd}\0{prompt}".encode()).hexdigest()[:24]
    return f"first:{digest}"


def split_replay(text: str, cwd: str) -> tuple[str | None, str]:
    """Adopt an existing remote session from Omnigent's replayed transcript or state file."""
    if match := MARKER_RE.search(text):
        cloud_id = match.group(1)
        if REPLAY_TAIL in text:
            return cloud_id, text.rsplit(REPLAY_TAIL, 1)[1]
        cleaned = MARKER_RE.sub("", text, count=1).lstrip("\n ")
        return cloud_id, cleaned or text
    if text.startswith(REPLAY_HEAD) and REPLAY_TAIL in text:
        body = text[len(REPLAY_HEAD) :]
        first_user = body.split("\n", 1)[0]
        if saved := recall().get(first_prompt_key(cwd, first_user)):
            return saved, text.rsplit(REPLAY_TAIL, 1)[1]
    elif saved := recall().get(first_prompt_key(cwd, text)):
        return saved, text
    return None, text


# ── ACP Session & Server ───────────────────────────────────


class Session:
    def __init__(self, cwd: str, acp_id: str) -> None:
        self.cwd = cwd
        self.acp_id = acp_id
        self.cloud_id: str | None = recall().get(acp_id)
        self.project_id: str | None = None
        self.model: str | None = None
        self.marked = False
        self.running = False
        self.deleted = False
        self.cancelled = threading.Event()
        self.mcp: dict[str, McpStdioProxy] = {}
        self.tunnel: McpTunnel | None = None


SESSIONS: dict[str, Session] = {}


def session_for(acp_id: str) -> Session:
    if acp_id not in SESSIONS:
        SESSIONS[acp_id] = Session(os.getcwd(), acp_id)
    return SESSIONS[acp_id]


def prompt_text(blocks: list) -> str:
    parts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    return "\n".join(p for p in parts if p)


def _current_step_count(cascade_id: str) -> int:
    conv = get_conversation(cascade_id)
    upd = conv.get("update") or {}
    steps = ((upd.get("mainTrajectoryUpdate") or {}).get("stepsUpdate") or {}).get("steps") or []
    return len(steps)


def run_turn(acp_id: str, text: str) -> tuple[str, dict | None]:
    s = session_for(acp_id)
    s.cancelled.clear()
    s.running = True
    turn_done = threading.Event()
    beat = threading.Thread(target=keepalive, args=(acp_id, turn_done), daemon=True)
    beat.start()
    try:
        if s.cloud_id is None:
            s.cloud_id, text = split_replay(text, s.cwd)

        baseline_steps = 0
        if s.cloud_id is None:
            proj_name = os.environ.get("AGY_CLOUD_PROJECT_TITLE", "Omnigent Cloud")
            s.project_id = ensure_project(proj_name, DEVBOX_SETUP_SCRIPT)
            first_text = text
            if s.mcp:
                preamble = McpTunnel("", s.mcp).prompt_preamble()
                first_text = preamble + text
            s.cloud_id = create_remote_conversation(
                first_text, s.cwd, project_id=s.project_id, model=s.model
            )
            remember(acp_id, s.cloud_id)
            remember(first_prompt_key(s.cwd, text), s.cloud_id)
            log(f"created remote conversation {s.cloud_id}")
        else:
            baseline_steps = _current_step_count(s.cloud_id)
            send_turn(s.cloud_id, text, model=s.model)

        if not s.marked:
            thought(acp_id, f"[cloud] {MARKER}{s.cloud_id}\n")
            update(
                acp_id,
                {
                    "sessionUpdate": "agent_message_chunk",
                    "content": {"type": "text", "text": f"{MARKER}{s.cloud_id}\n\n"},
                },
            )
            s.marked = True

        if s.mcp:
            if s.tunnel is None:
                s.tunnel = McpTunnel(s.cloud_id, s.mcp)
            s.tunnel.start()

        projector = StepProjector(start_step_index=baseline_steps)
        deadline = time.monotonic() + STALL_TIMEOUT_S
        saw_progress = False

        for frame in stream_agent_updates(s.cloud_id):
            if s.cancelled.is_set():
                with contextlib.suppress(Exception):
                    cancel_cascade(s.cloud_id)
                return "cancelled", projector.turn_usage()
            if isinstance(frame, Exception):
                if time.monotonic() > deadline:
                    raise RuntimeError(f"stream stalled: {frame}") from frame
                continue
            upd = frame.get("update")
            if not isinstance(upd, dict):
                continue
            for acp_upd in projector.apply(upd):
                update(acp_id, acp_upd)
                deadline = time.monotonic() + STALL_TIMEOUT_S
                saw_progress = True
            status = upd.get("status")
            fully_idle = bool(upd.get("fullyIdle"))
            # Turn completes when idle AND we saw at least one new step past baseline.
            has_new_steps = any(i >= baseline_steps for i in projector.steps)
            if (
                fully_idle
                and status == "CASCADE_RUN_STATUS_IDLE"
                and (has_new_steps or saw_progress)
            ):
                return "end_turn", projector.turn_usage()
            if status in ("CASCADE_RUN_STATUS_ERROR", "CASCADE_RUN_STATUS_CANCELLED"):
                return (
                    "cancelled" if status == "CASCADE_RUN_STATUS_CANCELLED" else "end_turn"
                ), projector.turn_usage()
            if time.monotonic() > deadline:
                raise RuntimeError(f"remote turn timed out after {STALL_TIMEOUT_S:g}s")
        return "end_turn", projector.turn_usage()
    finally:
        if s.tunnel is not None:
            s.tunnel.stop()
        turn_done.set()
        beat.join(timeout=2.0)
        s.running = False
        touch()


def touch() -> None:
    global _last_activity
    _last_activity = time.monotonic()


def accept_prompt() -> bool:
    global _prompts_accepted
    with _lifecycle:
        if _leaving:
            return False
        _prompts_accepted += 1
        return True


def prompt_done() -> None:
    global _prompts_accepted
    with _lifecycle:
        _prompts_accepted -= 1
    touch()


def end_children() -> None:
    with _spawn_lock:
        _shutting_down.set()
        procs = [
            proxy.proc
            for session in list(SESSIONS.values())
            for proxy in list(session.mcp.values())
            if proxy.proc is not None and proxy.proc.poll() is None
        ]
    for proc in procs:
        proc.terminate()
    deadline = time.monotonic() + CHILD_GRACE_S
    for proc in procs:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(max(0.0, deadline - time.monotonic()))
        if proc.poll() is None:
            proc.kill()


def watch_lifetime(parent_pid: int) -> None:
    global _leaving
    while True:
        time.sleep(LIFETIME_POLL_S)
        with _lifecycle:
            if os.getppid() != parent_pid:
                _leaving = True
                end_children()
                os._exit(0)
            if (
                IDLE_EXIT_S > 0
                and not _prompts_accepted
                and not any(s.running for s in SESSIONS.values())
                and time.monotonic() - _last_activity >= IDLE_EXIT_S
            ):
                _leaving = True
                log(f"leaving: idle for {IDLE_EXIT_S:g}s")
                end_children()
                os._exit(IDLE_EXIT_STATUS)


def handle_prompt(msg: dict) -> None:
    params = msg.get("params") or {}
    acp_id = str(params["sessionId"])
    try:
        stop, usage = run_turn(acp_id, prompt_text(params.get("prompt") or []))
        result: dict = {"stopReason": stop}
        if usage is not None:
            result["usage"] = usage
        send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
    except Exception as exc:  # noqa: BLE001
        log(f"turn failed: {exc}")
        send({"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32000, "message": str(exc)}})
    finally:
        prompt_done()


def handle_session_ended(params: dict) -> dict:
    acp_id = params.get("sessionId")
    targets = [session_for(str(acp_id))] if acp_id else list(SESSIONS.values())
    deleted: list[str] = []
    for s in targets:
        if s.cloud_id and not s.deleted:
            try:
                delete_conversation(s.cloud_id)
                s.deleted = True
                deleted.append(s.cloud_id)
            except Exception as exc:  # noqa: BLE001
                log(f"deleteConversation({s.cloud_id}) failed: {exc}")
    return {"deleted": deleted}


def new_session_result(acp_id: str) -> dict:
    models = [{"modelId": m["modelId"], "name": m["displayName"]} for m in list_models()]
    return {
        "sessionId": acp_id,
        "models": {"availableModels": models},
    }


def serve() -> None:
    parent_pid = os.getppid()
    threading.Thread(target=watch_lifetime, args=(parent_pid,), daemon=True).start()

    def _on_sigterm(_signum: int, _frame: object) -> None:
        end_children()
        os._exit(0)

    signal.signal(signal.SIGTERM, _on_sigterm)

    for raw in sys.stdin:
        line = raw.strip()
        if not line:
            continue
        touch()
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = msg.get("method")
        msg_id = msg.get("id")
        params = msg.get("params") or {}

        if method is None and msg_id is not None and str(msg_id) in _replies:
            _replies[str(msg_id)].put(msg)
            continue

        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "agentInfo": {"name": "agy-cloud-acp", "version": "0.1.0"},
                        "agentCapabilities": {
                            "omnigentIdleExit": {"status": IDLE_EXIT_STATUS},
                            "omnigentSessionEnded": {"method": SESSION_ENDED_METHOD},
                        },
                    },
                }
            )
        elif method == "session/new":
            acp_id = str(uuid.uuid4())
            cwd = str(params.get("cwd") or os.getcwd())
            s = Session(cwd, acp_id)
            for srv in params.get("mcpServers") or []:
                if isinstance(srv, dict) and srv.get("command") and srv.get("name"):
                    proxy = McpStdioProxy(srv)
                    try:
                        proxy.start()
                        s.mcp[proxy.name] = proxy
                    except Exception as exc:  # noqa: BLE001
                        log(f"failed to start MCP server {srv.get('name')}: {exc}")
            SESSIONS[acp_id] = s
            send({"jsonrpc": "2.0", "id": msg_id, "result": new_session_result(acp_id)})
        elif method == "session/set_model":
            session_for(str(params["sessionId"])).model = params.get("modelId")
            send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        elif method == "session/set_config_option":
            send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
        elif method == "session/prompt":
            if not accept_prompt():
                sys.exit(IDLE_EXIT_STATUS)
            threading.Thread(target=handle_prompt, args=(msg,), daemon=True).start()
        elif method == "session/cancel":
            s = session_for(str(params.get("sessionId") or ""))
            s.cancelled.set()
            if s.cloud_id:
                with contextlib.suppress(Exception):
                    cancel_cascade(s.cloud_id)
        elif method == SESSION_ENDED_METHOD:
            res = handle_session_ended(params)
            send({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif msg_id is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"unsupported method: {method}"},
                }
            )
    end_children()


# ── Offline self-check ─────────────────────────────────────


def self_check() -> None:
    # 1. Step projection: incremental thinking + text + tool call + usage
    proj = StepProjector(start_step_index=1)
    u1 = {
        "mainTrajectoryUpdate": {
            "stepsUpdate": {
                "indices": [0, 1, 2],
                "steps": [
                    {"type": "CORTEX_STEP_TYPE_USER_INPUT", "status": "CORTEX_STEP_STATUS_DONE"},
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_RUNNING",
                        "plannerResponse": {"thinking": "Checking ", "response": "Hello"},
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                        "status": "CORTEX_STEP_STATUS_RUNNING",
                        "runCommand": {"commandLine": "echo hi", "cwd": "/home/antigravity"},
                    },
                ],
            }
        }
    }
    out1 = proj.apply(u1)
    assert [u["sessionUpdate"] for u in out1] == [
        "agent_thought_chunk",
        "agent_message_chunk",
        "tool_call",
    ], out1
    assert out1[0]["content"]["text"] == "Checking "
    assert out1[1]["content"]["text"] == "Hello"
    assert out1[2]["title"] == "run_command"

    u2 = {
        "mainTrajectoryUpdate": {
            "stepsUpdate": {
                "indices": [1, 2],
                "steps": [
                    {
                        "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "plannerResponse": {"thinking": "Checking env", "response": "Hello world"},
                        "metadata": {"modelUsage": {"inputTokens": "1200", "outputTokens": "45"}},
                    },
                    {
                        "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                        "status": "CORTEX_STEP_STATUS_DONE",
                        "runCommand": {
                            "commandLine": "echo hi",
                            "cwd": "/home/antigravity",
                            "combinedOutput": {"full": "hi\n"},
                        },
                    },
                ],
            }
        }
    }
    out2 = proj.apply(u2)
    assert [u["sessionUpdate"] for u in out2] == [
        "agent_thought_chunk",
        "agent_message_chunk",
        "tool_call_update",
    ], out2
    assert out2[0]["content"]["text"] == "env"
    assert out2[1]["content"]["text"] == " world"
    assert out2[2]["status"] == "completed"
    assert out2[2]["content"][0]["content"]["text"] == "hi\n"
    assert proj.turn_usage() == {"inputTokens": 1200, "outputTokens": 45, "totalTokens": 1245}

    # 2. Replay splitting
    cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
    replayed = f"{REPLAY_HEAD}hi\nassistant: {MARKER}{cid}\n\nok\n{REPLAY_TAIL}follow up"
    found_id, latest = split_replay(replayed, "/tmp")
    assert found_id == cid and latest == "follow up", (found_id, latest)

    # 3. MCP Tunnel dispatch + at-most-once guard
    calls: list[tuple[str, dict]] = []

    class FakeProxy:
        def __init__(self) -> None:
            self.name = "omnigent"
            self.tools = [
                {"name": "sys_session_list", "description": "List sessions", "inputSchema": {}}
            ]

        def call_tool(self, tool_name: str, arguments: dict) -> dict:
            calls.append((tool_name, arguments))
            return {"content": [{"type": "text", "text": "ok"}]}

    tunnel = McpTunnel(cid, {"omnigent": FakeProxy()})  # type: ignore[dict-item]
    r1 = tunnel._dispatch({"id": "req-1", "tool": "sys_session_list", "arguments": {"limit": 5}})
    r2 = tunnel._dispatch({"id": "req-1", "tool": "sys_session_list", "arguments": {"limit": 5}})
    assert r1 == r2 and len(calls) == 1, (r1, r2, calls)
    assert "sys_session_list" in tunnel.prompt_preamble()

    # 4. Model resolution against cached catalog
    global _models_cache
    _models_cache = (
        time.monotonic(),
        [
            {
                "modelId": "example-model-high",
                "model": "MODEL_EXAMPLE_1",
                "displayName": "Example Model (High)",
            }
        ],
    )
    assert resolve_proto_model("example-model-high") == "MODEL_EXAMPLE_1"
    assert resolve_cli_model("MODEL_EXAMPLE_1") == "example-model-high"
    print("self-check ok")


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agy_cloud_acp.py")
    parser.add_argument("--self-check", action="store_true", help="Run offline checks and exit")
    parser.add_argument(
        "--delete", nargs="+", metavar="CASCADE_ID", help="Delete remote conversation(s)"
    )
    parser.add_argument("--list-models", action="store_true", help="List available remote models")
    args = parser.parse_args(argv)
    if args.self_check:
        self_check()
        return
    if args.list_models:
        for m in list_models(refresh=True):
            print(f"{m['modelId']:32s} {m['model']:28s} {m['displayName']}")
        return
    if args.delete:
        for cid in args.delete:
            delete_conversation(cid)
            print(f"deleted {cid}")
        return
    serve()


if __name__ == "__main__":
    main()
