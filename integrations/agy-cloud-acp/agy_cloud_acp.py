#!/usr/bin/env python3
"""ACP bridge: one Omnigent session drives one Google Antigravity Remote Agent session.

The agent runs inside a Google-managed Devbox VM via Google Antigravity Remote Agents
(``aicode.googleapis.com/v1alpha/remote:*``) on the user's Google AI Pro/Ultra login,
while the conversation appears in Omnigent as a standard ``acp:<slug>`` agent:

* the first ``session/prompt`` resolves the remote project (attaching the checkout's
  GitHub repository when GitHub OAuth is connected on Antigravity Remote Agents, and
  installing the loopback MCP broker via ``ProjectConfig.setupScript``), creates the
  remote conversation via ``agy --remote-agent --project=<id> --model=<m> -i <prompt>``
  on a short-lived pseudo-terminal (retried if the prompt box stays empty), discovers its
  ``cascadeId`` as the new ``GET remote:listConversations`` entry holding this launch's
  prompt tag, and closes the local CLI view;
* subsequent turns post directly to ``POST remote:sendUserCascadeMessage`` with per-turn
  ``configOverrides.model`` (enabling mid-session model/effort switching);
* before sending, a re-attached bridge inspects ``GET remote:getConversation`` to mirror
  any unseen progress from a turn that ran without a bridge, and avoids resending a prompt
  the cloud already received;
* live progress streams from ``POST remote:streamAgentStateUpdates`` and projects
  ``CortexTrajectoryStep`` updates into ACP ``session/update`` notifications, per-turn
  token usage, and ``session/request_permission`` (answered via
  ``POST remote:handleCascadeUserInteraction``);
* ``session/cancel`` posts ``POST remote:cancelCascade``; ``_omnigent/session_ended``
  deletes the remote conversation via ``POST remote:deleteConversation``;
* host-side Omnigent MCP servers (``session/new.mcpServers``) run locally on the bridge
  host (hiding ``sys_os_*``) with a disk-backed at-most-once ``answers/`` ledger, bridged
  into the Devbox over Google's ``POST remote:fetchSandboxPort`` HTTP tunnel — requiring
  zero inbound ports, zero tailnet, and zero Omnigent credentials inside the remote VM.

Standard library only. Run ``python3 agy_cloud_acp.py --self-check`` for offline checks
or ``python3 agy_cloud_acp.py --check`` to inspect account readiness.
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
import tempfile
import termios
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path

BRIDGE_VERSION = "0.2.0"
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
ANSWERS_DIR = STATE_FILE.parent / "answers"
AGY_SETTINGS_FILE = Path.home() / ".gemini" / "antigravity-cli" / "settings.json"

PROTOCOL_VERSION = 1
API_CALL_TIMEOUT_S = 30
STREAM_IDLE_S = 90
RECONNECT_MAX_S = 30
CREATE_TIMEOUT_S = 90
CREATE_ACTIVE_WINDOW_S = 15  # recent PTY output window treated as active remote progress
CREATE_ACTIVE_EXTEND_S = 30  # deadline extension granted while PTY output stays active
CREATE_MAX_TIMEOUT_S = 300  # hard upper cap across active-PTY extensions
# agy's TUI sometimes opens with an empty prompt box and never submits ``-i``.
LAUNCH_ATTEMPTS = 3
PROMPT_IDLE_S = 15  # silence on an empty prompt box before the launch is retried
EMPTY_PROMPT_RE = re.compile(r"─{8,} ?> ?─{8,}")
ACTIVE_REMOTE_STATUS_RE = re.compile(
    r"esc\s+to\s+cancel(?:\s+remote)?|[\u2801-\u28ff]",
    re.IGNORECASE,
)
MAX_CONVERSATION_PAGES = 10
GIT_REMOTE_TIMEOUT_S = 10
PTY_TAIL_BYTES = 16384
PTY_EXCERPT_CHARS = 400
ENV_LIMIT_RE = re.compile(r"Reached\s*the\s*limit\s*of\s*(\d+)\s*running\s*environments")
# ``\\u0027`` is the apostrophe as a JSON error body may escape it.
DAILY_LIMIT_RE = re.compile(
    r"(?:today(?:'|’|\\u0027)s|daily)\s*allowance\s*of\s*remote\s*agent\s*environment\s*time"
)
STALL_TIMEOUT_S = float(os.environ.get("AGY_CLOUD_STALL_TIMEOUT_S", "1800"))
APPROVAL_TIMEOUT_S = 1800
IDLE_EXIT_S = float(os.environ.get("AGY_CLOUD_IDLE_EXIT_S", "60"))
IDLE_EXIT_STATUS = 75
KEEPALIVE_S = 60
LIFETIME_POLL_S = 1.0
CHILD_GRACE_S = 1.0
LEAVE_BOUND_S = 5.0
HIDDEN_TOOL_PREFIX = "sys_os_"
REFRESH_WINDOW_S = 300
REFRESH_EVERY_S = 60
ANSWERS_TTL_S = 86400
MCP_BROKER_PORT = int(os.environ.get("AGY_CLOUD_MCP_PORT", "18765"))
MCP_POLL_INTERVAL_S = float(os.environ.get("AGY_CLOUD_MCP_POLL_S", "0.35"))
PERMISSION_PRESET = os.environ.get("AGY_CLOUD_PERMISSION_PRESET", "AGENT_PERMISSION_PRESET_TURBO")
GITHUB_CONNECT_URI = "https://antigravity.google.com/remote/customizations/plugins/github"

SESSION_ENDED_METHOD = "_omnigent/session_ended"
MARKER = "cloud session: antigravity-remote://"
MARKER_RE = re.compile(re.escape(MARKER) + r"([^\s]+)")
LAUNCH_TAG_RE = re.compile(r"\s*\[omnigent-launch:[0-9a-f]{32}\]")
REPLAY_HEAD = "Conversation so far:\nuser: "
REPLAY_TAIL = (
    "Respond to the latest user message, using the conversation above as context.\n\nuser: "
)
GITHUB_REMOTE_RE = re.compile(
    r"(?:git@github\.com:|https?://(?:[^@/]+@)?github\.com/)([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?)(?:\.git)?/?$"
)

ANSI_SGR_RE = re.compile(r"\x1b\[[0-9;:]*m")
ANSI_ESCAPE_RE = re.compile(
    r"\x1b(?:\[[0-?]*[ -/]*[@-~]|\][^\x07\x1b]*(?:\x07|\x1b\\)?|[ -/]*[0-~])"
)
URL_QUERY_RE = re.compile(r"(https?://[^\s?#]+)[?#]\S+")
SECRET_RE = re.compile(
    r"(?i:(bearer\s+|(?:token|secret|password|api_?key)[\"']?\s*[=:]\s*[\"']?))[^\s&'\",}]+"
    r"|ya29\.[\w.-]+|1//[\w-]+|AIza[\w-]{30,}|gh[pousr]_\w{20,}|github_pat_\w{20,}"
    r"|eyJ[\w-]+\.[\w-]+\.[\w-]+"
)

# Models are resolved dynamically from GET /v1alpha/remote:listAvailableModels.
FALLBACK_MODELS: list[dict[str, str]] = []

# Loopback broker + CLI installed into the Google Devbox via ProjectConfig.setupScript.
# Listens strictly on 127.0.0.1 so only the Devbox shell and Google's fetchSandboxPort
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
import json, sys, urllib.error, urllib.request, uuid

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
        payload = {{
            "id": str(uuid.uuid4()),
            "server": server,
            "tool": tool,
            "arguments": parsed,
        }}
        res = _req("/call", payload)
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
pgrep -f "[/]tmp/omni-mcp-broker.py" >/dev/null 2>&1 \\
  || nohup python3 /tmp/omni-mcp-broker.py >/tmp/omni-mcp-broker.log 2>&1 &
"""

_write_lock = threading.Lock()
_last_sent = 0.0
_last_refresh = -float(REFRESH_EVERY_S)
_models_cache: tuple[float, list[dict[str, str]]] = (0.0, [])
_spawn_lock = threading.Lock()
_shutting_down = threading.Event()
_sigterm_received = threading.Event()
_active_create_pgids: set[int] = set()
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


def ask_client(method: str, params: dict, timeout: float) -> dict:
    """Send Omnigent a JSON-RPC request and wait for its result; ``{}`` on timeout/error."""
    request_id = f"agy-bridge-{uuid.uuid4().hex}"
    _replies[request_id] = queue.Queue(maxsize=1)
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    try:
        return _replies[request_id].get(timeout=timeout).get("result") or {}
    except queue.Empty:
        return {}
    finally:
        _replies.pop(request_id, None)


def keepalive(acp_id: str, turn_done: threading.Event) -> None:
    while not turn_done.is_set():
        idle = time.monotonic() - _last_sent
        if idle >= KEEPALIVE_S:
            thought(acp_id, "")
        else:
            turn_done.wait(KEEPALIVE_S - idle)


def unreachable(error: Exception) -> bool:
    """Whether *error* indicates network loss rather than an API refusal."""
    return isinstance(error, (OSError, http.client.HTTPException)) and not isinstance(
        error, urllib.error.HTTPError
    )


# ── Auth & REST client ─────────────────────────────────────


def _parse_expiry(raw: str | None) -> float | None:
    if not raw:
        return None
    try:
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


class CapacityError(RuntimeError):
    """The account is out of remote environments; retrying right away cannot help."""


def capacity_error(limit: str) -> CapacityError:
    return CapacityError(
        f"Antigravity capacity reached (429): the account already has {limit} running "
        "environments. Delete or archive an idle cloud session, or wait for one to stop, "
        "then send the message again."
    )


def daily_quota_error() -> CapacityError:
    return CapacityError(
        "Antigravity daily quota exhausted (429): the account has used today's allowance of "
        "remote agent environment time. Stopping or deleting sessions will not help; wait for "
        "the allowance to reset, or use another agent."
    )


def capacity_refusals(text: str) -> Iterator[tuple[str, CapacityError]]:
    """Yield ``(matched words, error)`` for each capacity refusal in *text*."""
    for match in ENV_LIMIT_RE.finditer(text):
        yield match.group(0), capacity_error(match.group(1))
    for match in DAILY_LIMIT_RE.finditer(text):
        yield match.group(0), daily_quota_error()


def _raise_if_at_capacity(pty_tail: bytes, prompt: str) -> None:
    """Raise when agy's terminal shows a capacity refusal.

    agy echoes the prompt, so a refusal the prompt itself quotes does not count.
    """
    quoted = "".join(prompt.split())
    for words, error in capacity_refusals(_pty_excerpt(pty_tail, PTY_TAIL_BYTES)):
        if "".join(words.split()) not in quoted:
            raise error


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
            body = exc.read().decode("utf-8", "replace")
            if exc.code == 429 and (refusal := next(capacity_refusals(body), None)):
                raise refusal[1] from exc
            raise RuntimeError(f"{method_path} failed ({exc.code}): {body[:300]}") from exc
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


# ── GitHub repo discovery & project setup ──────────────────


def parse_github_repo(remote_url: str) -> str | None:
    """Extract ``owner/repo`` from a GitHub HTTPS or SSH remote URL."""
    match = GITHUB_REMOTE_RE.search(remote_url.strip())
    return match.group(1) if match else None


def _branch_on_origin(cwd: str, branch: str) -> bool:
    """Whether ``origin`` has *branch*; the local tracking ref answers when it is unreachable."""
    try:
        remote = subprocess.run(
            ["git", "-C", cwd, "ls-remote", "--exit-code", "origin", f"refs/heads/{branch}"],
            capture_output=True,
            stdin=subprocess.DEVNULL,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            timeout=GIT_REMOTE_TIMEOUT_S,
            check=False,
        )
    except subprocess.TimeoutExpired:
        pass
    else:
        if remote.returncode in (0, 2):  # 2: reached origin, no such ref
            return remote.returncode == 0
    tracking = subprocess.run(
        ["git", "-C", cwd, "rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}"],
        capture_output=True,
        check=False,
    )
    return tracking.returncode == 0


def detect_checkout_github(cwd: str) -> tuple[str | None, str | None]:
    """Return ``(owner/repo, branch)`` for *cwd* (or ``AGY_CLOUD_REPO`` override).

    *branch* is ``None`` unless ``origin`` has it, so the Devbox is never told to clone a
    local-only branch.
    """
    override = os.environ.get("AGY_CLOUD_REPO", "").strip()
    branch: str | None = None
    if Path(cwd).is_dir():
        br = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
        )
        if br.returncode == 0 and br.stdout.strip() and br.stdout.strip() != "HEAD":
            branch = br.stdout.strip()
            if not _branch_on_origin(cwd, branch):
                branch = None
        if not override:
            rem = subprocess.run(
                ["git", "-C", cwd, "remote", "get-url", "origin"],
                capture_output=True,
                text=True,
                check=False,
            )
            if rem.returncode == 0:
                override = parse_github_repo(rem.stdout) or ""
    return (override or None), branch


def resolve_github_resource(
    repo_slug: str, branch: str | None = None
) -> tuple[dict | None, str | None]:
    """Look up *repo_slug* in Antigravity's connected GitHub resources.

    Returns ``(resource_dict, note)``. When GitHub OAuth is not connected yet,
    returns ``(None, guidance_note)`` instead of failing the session.
    """
    try:
        resp = call_api("remote:listAvailableResources?type=github", timeout=15)
    except RuntimeError as exc:
        if "FAILED_PRECONDITION" in str(exc) or "(400)" in str(exc):
            return None, (
                f"GitHub OAuth is not connected on Antigravity Remote Agents yet; "
                f"connect once at {GITHUB_CONNECT_URI} to auto-clone {repo_slug}."
            )
        return None, f"Could not query Antigravity GitHub resources: {exc}"
    wanted = repo_slug.lower()
    for res in resp.get("resources") or []:
        if not isinstance(res, dict):
            continue
        names = {
            str(res.get("displayName") or "").lower(),
            str(res.get("resourceId") or "").lower(),
            str(parse_github_repo(str(res.get("url") or "")) or "").lower(),
        }
        if wanted in names:
            attached = dict(res)
            attached.setdefault("type", "github/repo")
            if branch:
                attached["defaultBranch"] = branch
            return attached, None
    return (
        None,
        f"Repository {repo_slug} was not found in Antigravity's connected GitHub resources.",
    )


def build_setup_script() -> str:
    """Return the Devbox boot script, appending ``AGY_CLOUD_SETUP_SCRIPT`` when configured."""
    script = DEVBOX_SETUP_SCRIPT
    extra_path = os.environ.get("AGY_CLOUD_SETUP_SCRIPT", "").strip()
    if extra_path and Path(extra_path).is_file():
        extra = Path(extra_path).read_text(encoding="utf-8")
        script = f"{script}\n# --- extra setup ({Path(extra_path).name}) ---\n{extra}\n"
    return script


def ensure_project(
    project_title: str,
    setup_script: str,
    *,
    github_resource: dict | None = None,
) -> str:
    """Return a remote project id with *setup_script* (and optional *github_resource*)."""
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
            if github_resource is not None:
                existing_ids = {
                    r.get("resourceId")
                    for r in (proj.get("resources") or [])
                    if isinstance(r, dict)
                }
                if github_resource.get("resourceId") not in existing_ids:
                    call_api(
                        "remote:updateProjectResources",
                        {
                            "projectId": pid,
                            "title": project_title,
                            "addResources": [github_resource],
                        },
                    )
            return pid
    project_body: dict = {"title": project_title, "setupScript": setup_script}
    if github_resource is not None:
        project_body["resources"] = [github_resource]
    created = call_api("remote:createProject", {"project": project_body})
    return str(created["project"]["projectId"])


# ── Remote session lifecycle ───────────────────────────────


def _trust_workspace(workspace: str) -> None:
    """Add *workspace* to agy's ``trustedWorkspaces``, keeping every other setting.

    A settings file that can't be read as a JSON object is left untouched.
    """
    path = AGY_SETTINGS_FILE.resolve()  # write through a symlinked (dotfiles) settings file
    try:
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        # Held only for this read-modify-write, so concurrent launches keep each other's entry.
        with (STATE_FILE.parent / "trust.lock").open("w") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            _add_trusted_workspace(path, workspace)
    except (OSError, ValueError) as exc:
        log(f"not trusting the launch directory: {exc}")


def _add_trusted_workspace(path: Path, workspace: str) -> None:
    data = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
    trusted = data.get("trustedWorkspaces", []) if isinstance(data, dict) else None
    if not isinstance(trusted, list):
        log(f"not trusting the launch directory: unexpected content in {path}")
        return
    if workspace in trusted:
        return
    data["trustedWorkspaces"] = [*trusted, workspace]
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = path.stat().st_mode & 0o777 if path.exists() else 0o600
    fd, tmp = tempfile.mkstemp(prefix=f"{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def _prepare_launch_dir() -> str:
    """Return the empty, pre-trusted directory ``agy --remote-agent`` is launched in.

    The conversation runs in the remote container, so the local checkout is not needed,
    and launching there blocks on agy's folder-trust prompt until it has been trusted.
    """
    launch_dir = STATE_FILE.parent / "launch-cwd"
    launch_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    workspace = str(launch_dir.resolve())
    _trust_workspace(workspace)
    return workspace


def _pty_text(raw: bytes) -> str:
    """Return agy's terminal output as one line of printable text."""
    text = raw.decode("utf-8", "replace")
    text = ANSI_ESCAPE_RE.sub(" ", ANSI_SGR_RE.sub("", text))
    return " ".join("".join(c if c.isprintable() else " " for c in text).split())


def _pty_excerpt(raw: bytes, limit: int = PTY_EXCERPT_CHARS) -> str:
    """Return the end of agy's terminal output, safe to put in an error message."""
    text = _pty_text(raw)
    text = URL_QUERY_RE.sub(r"\1?***", text)
    text = SECRET_RE.sub(lambda m: f"{m.group(1) or ''}***", text)
    return text[-limit:]


def _at_empty_prompt(raw: bytes, launch_tag: str) -> bool:
    """True when the screen ends on an empty prompt box and never showed this prompt.

    A submitted prompt is echoed above the box, tag included, so it is never retried,
    and an active remote status/spinner screen is never treated as an idle empty prompt.
    """
    text = _pty_text(raw)
    if launch_tag[1:-1].partition(":")[2] in text.replace(" ", ""):
        return False
    tail = text[-PTY_EXCERPT_CHARS * 2 :]
    if ACTIVE_REMOTE_STATUS_RE.search(tail) is not None:
        return False
    return EMPTY_PROMPT_RE.search(tail) is not None


def create_remote_conversation(
    prompt: str,
    *,
    project_id: str,
    model: str | None = None,
) -> str:
    """Start a remote conversation via ``agy --remote-agent -i`` and return its ``cascadeId``.

    ``remote:listConversations`` is account-wide, so "new since the launch" can be
    another launch's conversation (another host, state dir or client, which the host
    lock does not cover). Only the conversation holding this launch's tag is ours.
    """
    launch_tag = f"[omnigent-launch:{uuid.uuid4().hex}]"
    before = {
        str(tid)
        for c in (call_api("remote:listConversations").get("conversations") or [])
        if isinstance(c, dict) and (tid := c.get("trajectoryId"))
    }
    cmd = [AGY_CLI, "--remote-agent", f"--project={project_id}"]
    if cli_model := resolve_cli_model(model):
        cmd.extend(["--model", cli_model])
    # Put the launch tag on a leading header line so it stays visible even for long prompts.
    cmd.extend(["-i", f"{launch_tag}\n\n{prompt}"])
    launch_dir = _prepare_launch_dir()
    discovered_tids: list[str] = []

    def _inspect_candidate(tid: str) -> tuple[bool, str | None]:
        page_token: str | None = None
        seen_tokens: set[str] = set()
        for _ in range(MAX_CONVERSATION_PAGES):
            try:
                conv = (
                    get_conversation(tid)
                    if page_token is None
                    else get_conversation(tid, page_token=page_token)
                )
            except (RuntimeError, OSError, ValueError, http.client.HTTPException) as exc:
                detail = " ".join(str(exc).split())
                if len(detail) > 160:
                    detail = detail[:157] + "..."
                summary = f"{type(exc).__name__}: {detail}" if detail else type(exc).__name__
                return False, summary
            if launch_tag in json.dumps(conv):
                return True, None
            next_token = conv.get("nextPageToken") if isinstance(conv, dict) else None
            if not isinstance(next_token, str) or not next_token or next_token in seen_tokens:
                return False, None
            seen_tokens.add(next_token)
            page_token = next_token
        return False, None

    def _find_new_tids(*, find_all: bool = False, log_misses: bool = True) -> list[str]:
        convs = call_api("remote:listConversations").get("conversations") or []
        candidates = [
            str(tid)
            for conv in convs
            if isinstance(conv, dict)
            and (tid := conv.get("trajectoryId"))
            and str(tid) not in before
        ]
        matched: list[str] = []
        no_tag = 0
        errors: list[str] = []
        for tid in candidates:
            has_tag, err = _inspect_candidate(tid)
            if has_tag:
                matched.append(tid)
                if tid not in discovered_tids:
                    discovered_tids.append(tid)
                if not find_all:
                    return matched
            elif err is not None:
                errors.append(f"{tid} ({err})")
            else:
                no_tag += 1
        if matched:
            return matched
        if log_misses:
            if not candidates:
                log("_find_new_tid: 0 new candidate trajectoryId(s)")
            elif errors:
                log(
                    f"_find_new_tid: {len(candidates)} new candidate trajectoryId(s), "
                    f"0 matched (no_tag={no_tag}, errors={len(errors)}: {'; '.join(errors)})"
                )
            else:
                log(
                    f"_find_new_tid: {len(candidates)} new candidate trajectoryId(s), "
                    f"0 matched (no_tag={no_tag}, errors=0)"
                )
        return []

    def _find_new_tid() -> str | None:
        matched = _find_new_tids(find_all=False, log_misses=True)
        return matched[0] if matched else None

    def _cleanup_orphaned_conversations() -> None:
        # Cancel and delete any tagged conversation left behind by a failed launch
        # so it does not consume an account environment slot.
        orphans = list(discovered_tids)
        try:
            for tid in _find_new_tids(find_all=True, log_misses=False):
                if tid not in orphans:
                    orphans.append(tid)
        except (RuntimeError, OSError, ValueError, http.client.HTTPException) as exc:
            log(f"orphan cleanup: listConversations failed ({type(exc).__name__}: {exc})")
        for tid in orphans:
            log(f"orphan cleanup: cancelling and deleting orphaned remote conversation {tid}")
            try:
                cancel_cascade(tid)
            except (RuntimeError, OSError, ValueError, http.client.HTTPException) as exc:
                log(f"orphan cleanup: cancel_cascade({tid}) failed ({type(exc).__name__}: {exc})")
            try:
                delete_conversation(tid)
            except (RuntimeError, OSError, ValueError, http.client.HTTPException) as exc:
                log(
                    f"orphan cleanup: delete_conversation({tid}) failed "
                    f"({type(exc).__name__}: {exc})"
                )

    # One deadline and one tag for all attempts: a conversation that an earlier
    # attempt did create, only late, is still found and adopted.
    started_at = time.monotonic()
    deadline = started_at + CREATE_TIMEOUT_S
    max_deadline = started_at + max(CREATE_TIMEOUT_S, CREATE_MAX_TIMEOUT_S)
    try:
        for attempt in range(1, LAUNCH_ATTEMPTS + 1):
            if tid := _run_launch(
                cmd,
                launch_dir,
                launch_tag,
                _find_new_tid,
                deadline,
                retry_if_idle=attempt < LAUNCH_ATTEMPTS,
                max_deadline=max_deadline,
                started_at=started_at,
            ):
                return tid
            # The stalled process is dead now; look once more before launching another.
            if tid := _find_new_tid():
                return tid
            log(f"agy left its prompt box empty (launch {attempt}/{LAUNCH_ATTEMPTS}); retrying")
        raise AssertionError("the last launch returns or raises")
    except BaseException:
        _cleanup_orphaned_conversations()
        raise


def _run_launch(
    cmd: list[str],
    launch_dir: str,
    launch_tag: str,
    find_new_tid: Callable[[], str | None],
    deadline: float,
    *,
    retry_if_idle: bool,
    max_deadline: float | None = None,
    started_at: float | None = None,
) -> str | None:
    """Run one ``agy`` launch on a PTY until its conversation shows up, then kill it.

    Returns ``None`` when *retry_if_idle* and agy sits silent on an empty prompt box.
    Extends *deadline* up to *max_deadline* while the PTY keeps showing active output.
    """
    master, slave = pty.openpty()
    fcntl.ioctl(slave, termios.TIOCSWINSZ, struct.pack("HHHH", 40, 160, 0, 0))
    with _spawn_lock:
        if _shutting_down.is_set():
            os.close(slave)
            os.close(master)
            raise RuntimeError("bridge is shutting down before creating a conversation")
        proc = subprocess.Popen(
            cmd,
            cwd=launch_dir,
            stdin=slave,
            stdout=slave,
            stderr=slave,
            start_new_session=True,
            env={**os.environ, "TERM": "xterm-256color"},
        )
        _active_create_pgids.add(proc.pid)
    os.close(slave)
    pty_tail = bytearray()

    start = time.monotonic() if started_at is None else started_at
    hard_deadline = deadline if max_deadline is None else max(deadline, max_deadline)
    active_window = min(CREATE_ACTIVE_WINDOW_S, CREATE_TIMEOUT_S / 2)
    extend_step = min(CREATE_ACTIVE_EXTEND_S, max(CREATE_TIMEOUT_S, 1.0))
    extended = False
    last_extension_output = 0.0

    try:
        next_poll = 0.0
        last_output = time.monotonic()
        last_chunk_at: float | None = None
        while True:
            now = time.monotonic()
            if now >= deadline:
                if (
                    deadline < hard_deadline
                    and last_chunk_at is not None
                    and last_chunk_at > last_extension_output
                    and now - last_chunk_at <= active_window
                    and not _at_empty_prompt(bytes(pty_tail), launch_tag)
                ):
                    new_deadline = min(hard_deadline, now + extend_step)
                    if new_deadline > deadline:
                        added = new_deadline - deadline
                        deadline = new_deadline
                        extended = True
                        last_extension_output = last_chunk_at
                        log(
                            f"PTY active during launch (last output "
                            f"{now - last_chunk_at:.1f}s ago); "
                            f"extending create deadline by {added:.1f}s "
                            f"(elapsed {now - start:.1f}s/{hard_deadline - start:.1f}s)"
                        )
                        continue
                break
            if select.select([master], [], [], 0.25)[0]:
                with contextlib.suppress(OSError):
                    chunk = os.read(master, 16384)
                    if chunk:
                        last_output = time.monotonic()
                        last_chunk_at = last_output
                        pty_tail.extend(chunk)
                        if len(pty_tail) > PTY_TAIL_BYTES:
                            del pty_tail[:-PTY_TAIL_BYTES]
            now = time.monotonic()
            if now >= next_poll:
                next_poll = now + 1.0
                if tid := find_new_tid():
                    return tid
                _raise_if_at_capacity(bytes(pty_tail), cmd[-1])
            if proc.poll() is not None:
                if tid := find_new_tid():
                    return tid
                _raise_if_at_capacity(bytes(pty_tail), cmd[-1])
                detail = _pty_excerpt(bytes(pty_tail))
                suffix = f": {detail}" if detail else ""
                raise RuntimeError(
                    f"`agy --remote-agent` exited with code {proc.returncode} "
                    f"before creating a conversation{suffix}"
                )
            if (
                retry_if_idle
                and now - last_output >= PROMPT_IDLE_S
                and _at_empty_prompt(bytes(pty_tail), launch_tag)
            ):
                return None
        if tid := find_new_tid():
            return tid
        detail = _pty_excerpt(bytes(pty_tail))
        suffix = f": {detail}" if detail else ""
        waited = (
            max(CREATE_TIMEOUT_S, round(time.monotonic() - start))
            if extended
            else CREATE_TIMEOUT_S
        )
        raise RuntimeError(f"timed out after {waited}s waiting for remote conversation{suffix}")
    finally:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            with contextlib.suppress(ProcessLookupError, OSError):
                os.killpg(proc.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=2)
        with _spawn_lock:
            _active_create_pgids.discard(proc.pid)
        os.close(master)


def send_turn(cascade_id: str, text: str, model: str | None = None) -> dict:
    body: dict = {
        "cascadeId": cascade_id,
        "messageText": text,
        "clientMessageId": str(uuid.uuid4()),
    }
    overrides: dict = {"permissionPreset": PERMISSION_PRESET}
    if proto_model := resolve_proto_model(model):
        overrides["model"] = proto_model
    body["configOverrides"] = overrides
    return call_api("remote:sendUserCascadeMessage", body)


def get_conversation(cascade_id: str, *, page_token: str | None = None) -> dict:
    encoded = urllib.parse.quote(cascade_id, safe="")
    path = f"remote:getConversation?conversationId={encoded}"
    if page_token:
        path += f"&pageToken={urllib.parse.quote(page_token, safe='')}"
    return call_api(path)


def cancel_cascade(cascade_id: str) -> None:
    call_api(
        "remote:cancelCascade",
        {"cascadeId": cascade_id, "reason": "cancelled by client", "killBackgroundTasks": True},
    )


def delete_conversation(cascade_id: str) -> None:
    call_api("remote:deleteConversation", {"conversationId": cascade_id})


def answer_user_interaction(
    cascade_id: str,
    *,
    trajectory_id: str,
    step_index: int,
    allow: bool,
    kind: str = "permission",
) -> dict:
    """Answer a ``CORTEX_STEP_STATUS_WAITING`` interaction via ``handleCascadeUserInteraction``."""
    interaction: dict = {
        "trajectoryId": trajectory_id,
        "stepIndex": step_index,
    }
    if kind == "run_command":
        interaction["runCommand"] = {"confirm": allow}
    else:
        interaction["permission"] = {"allow": allow}
    return call_api(
        "remote:handleCascadeUserInteraction",
        {"conversationId": cascade_id, "interaction": interaction},
    )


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
    force_refresh = False
    decoder = json.JSONDecoder()
    while True:
        try:
            req = urllib.request.Request(
                f"{API_BASE}/remote:streamAgentStateUpdates",
                data=json.dumps({"conversationId": cascade_id}).encode("utf-8"),
                method="POST",
                headers=_headers(force_refresh=force_refresh),
            )
            force_refresh = False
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
            if isinstance(exc, urllib.error.HTTPError) and exc.code == 401:
                force_refresh = True
            yield exc
        time.sleep(wait)
        wait = min(wait * 2, RECONNECT_MAX_S)


# ── Host-side MCP server, answers ledger & tunnel ──────────


def _answer_file(request_id: str) -> Path:
    safe = hashlib.sha256(request_id.encode("utf-8")).hexdigest()[:32]
    return ANSWERS_DIR / f"{safe}.json"


def _prune_old_answers() -> None:
    if not ANSWERS_DIR.is_dir():
        return
    cutoff = time.time() - ANSWERS_TTL_S
    with contextlib.suppress(OSError):
        for entry in ANSWERS_DIR.iterdir():
            if entry.stat().st_mtime < cutoff:
                entry.unlink(missing_ok=True)


def _write_private_atomic(path: Path, text: str) -> None:
    """Atomically write *text* to *path* with owner-only ``0o600`` permissions."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    fd = os.open(tmp, os.O_CREAT | os.O_TRUNC | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(tmp, 0o600)
        tmp.replace(path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise


def execute_once(request_id: str, fn: Callable[[], dict]) -> dict:
    """Run *fn* at most once per *request_id*, persisting the reply on disk across restarts."""
    if not request_id:
        return fn()
    ANSWERS_DIR.mkdir(parents=True, exist_ok=True)
    record = _answer_file(request_id)
    # Create the in-flight sentinel exclusively so concurrent or crashed bridges never double-run.
    try:
        fd = os.open(record, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    except FileExistsError:
        try:
            saved = json.loads(record.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            saved = None
        if isinstance(saved, dict) and saved.get("done"):
            return saved.get("result") or {}
        return {
            "isError": True,
            "error": (
                f"host MCP call {request_id} was interrupted before completing; "
                "it may have already taken effect"
            ),
        }
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"done": False}))
    result = fn()
    _write_private_atomic(record, json.dumps({"done": True, "result": result}))
    _prune_old_answers()
    return result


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
                "clientInfo": {"name": "agy-cloud-acp", "version": BRIDGE_VERSION},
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
            if isinstance(t, dict) and not str(t.get("name", "")).startswith(HIDDEN_TOOL_PREFIX)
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
                if not raw.strip():
                    continue
                parsed = json.loads(raw.decode("utf-8"))
                if parsed.get("id") == req_id:
                    return parsed

    def call_tool(self, tool_name: str, arguments: dict) -> dict:
        if tool_name.startswith(HIDDEN_TOOL_PREFIX):
            return {"isError": True, "error": f"tool {tool_name!r} is hidden in cloud sessions"}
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
        self._synced_tools = False  # Re-sync /tools each turn in case the Devbox restarted.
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
        server = str(item.get("server") or "")
        tool = str(item.get("tool") or "")
        arguments = item.get("arguments") or {}

        def _run() -> dict:
            if tool.startswith(HIDDEN_TOOL_PREFIX):
                return {"isError": True, "error": f"tool {tool!r} is hidden in cloud sessions"}
            target: McpStdioProxy | None = None
            if server:
                candidate = self.proxies.get(server)
                if candidate is not None and any(t.get("name") == tool for t in candidate.tools):
                    target = candidate
            else:
                for proxy in self.proxies.values():
                    if any(t.get("name") == tool for t in proxy.tools):
                        target = proxy
                        break
            if target is None:
                return {"isError": True, "error": f"unknown MCP tool: {tool}"}
            try:
                return target.call_tool(tool, arguments if isinstance(arguments, dict) else {})
            except Exception as exc:  # noqa: BLE001
                return {"isError": True, "error": str(exc)}

        return execute_once(req_id, _run)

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
                        reply_body = json.dumps(reply).encode("utf-8")
                        reply_path = f"/reply/{urllib.parse.quote(req_id, safe='')}"
                        for attempt in range(3):
                            try:
                                fetch_sandbox_port(
                                    self.cascade_id,
                                    port=MCP_BROKER_PORT,
                                    method="POST",
                                    path=reply_path,
                                    body=reply_body,
                                    background_poll=False,
                                    timeout=15.0,
                                )
                                break
                            except Exception as reply_exc:
                                if attempt == 2 or self._stop.is_set():
                                    raise
                                log(f"mcp reply retry {attempt + 1} ({req_id}): {reply_exc}")
                                self._stop.wait(0.5)
            except Exception as exc:  # noqa: BLE001 — broker may still be starting
                log(f"mcp tunnel poll note ({self.cascade_id[:24]}): {exc}")
            self._stop.wait(MCP_POLL_INTERVAL_S)


# ── Step → ACP event mapping, permissions & usage ──────────


def _step_tool_name(step: dict) -> str:
    meta = step.get("metadata") or {}
    tc = meta.get("toolCall") if isinstance(meta, dict) else None
    if isinstance(tc, dict) and tc.get("name"):
        return str(tc["name"])
    stype = str(step.get("type") or "")
    return stype.removeprefix("CORTEX_STEP_TYPE_").lower() or "tool"


_TOOL_DISPLAY_ARG_KEYS = frozenset({"toolAction", "toolSummary"})


def _strip_display_args(args: dict) -> dict:
    return {k: v for k, v in args.items() if k not in _TOOL_DISPLAY_ARG_KEYS}


def _step_tool_summary(step: dict) -> tuple[dict, str]:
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
                raw_in = _strip_display_args(parsed)
    words = stype.removeprefix("CORTEX_STEP_TYPE_").split("_")
    body_key = "".join(w.lower() if i == 0 else w.capitalize() for i, w in enumerate(words))
    body = step.get(body_key)
    if isinstance(body, dict):
        if not raw_in:
            if isinstance(body.get("args"), dict):
                raw_in = _strip_display_args(body["args"])
            else:
                raw_in = {k: v for k, v in body.items() if isinstance(v, (str, int, float, bool))}
        summary = body.get("content") or body.get("output") or body.get("result") or ""
        return raw_in, str(summary)[:4000]
    return raw_in, ""


def _user_input_text(step: dict) -> str:
    ui = step.get("userInput") or {}
    if not isinstance(ui, dict):
        return ""
    if isinstance(ui.get("userResponse"), str) and ui["userResponse"]:
        return ui["userResponse"]
    items = ui.get("items") or []
    return "".join(
        str(it.get("text") or "") for it in items if isinstance(it, dict) and it.get("text")
    )


def _waiting_permission(step: dict, fallback_traj_id: str, step_idx: int) -> dict | None:
    """Extract a pending permission request from a WAITING step, or ``None``."""
    if step.get("status") != "CORTEX_STEP_STATUS_WAITING":
        return None
    req = step.get("requestedInteraction")
    if not isinstance(req, dict):
        return None
    meta = step.get("metadata") or {}
    info = meta.get("sourceTrajectoryStepInfo") if isinstance(meta, dict) else None
    traj_id = str((info or {}).get("trajectoryId") or fallback_traj_id)
    idx = int(
        (info or {}).get("stepIndex") if (info or {}).get("stepIndex") is not None else step_idx
    )
    if isinstance(req.get("permission"), dict):
        return {
            "kind": "permission",
            "trajectoryId": traj_id,
            "stepIndex": idx,
            "tool": _step_tool_name(step),
            "rawInput": _step_tool_summary(step)[0] or req["permission"],
        }
    if isinstance(req.get("runCommand"), dict):
        return {
            "kind": "run_command",
            "trajectoryId": traj_id,
            "stepIndex": idx,
            "tool": "run_command",
            "rawInput": _step_tool_summary(step)[0] or req["runCommand"],
        }
    return None


class StepProjector:
    """Projects streaming ``AgentStateUpdate`` step dicts into incremental ACP updates."""

    def __init__(self, start_step_index: int = 0) -> None:
        self.start_step_index = start_step_index
        self.thinking_len: dict[int, int] = {}
        self.text_len: dict[int, int] = {}
        self.started_tools: set[int] = set()
        self.finished_tools: set[int] = set()
        self.answered_waiting: set[tuple[str, int]] = set()
        self.steps: dict[int, dict] = {}

    def apply(self, update_obj: dict) -> tuple[list[dict], list[dict]]:
        """Apply one ``AgentStateUpdate`` dict; return ``(acp_updates, waiting_permissions)``."""
        mtu = update_obj.get("mainTrajectoryUpdate") or {}
        su = mtu.get("stepsUpdate") or {}
        indices = su.get("indices") or []
        steps = su.get("steps") or []
        fallback_traj = str(
            update_obj.get("trajectoryId") or update_obj.get("conversationId") or ""
        )
        acp_updates: list[dict] = []
        waiting_perms: list[dict] = []

        for raw_idx, step in zip(indices, steps, strict=False):
            if not isinstance(step, dict):
                continue
            idx = int(raw_idx)
            self.steps[idx] = step
            if idx < self.start_step_index:
                continue
            stype = str(step.get("type") or "")
            status = str(step.get("status") or "")

            if perm := _waiting_permission(step, fallback_traj, idx):
                key = (perm["trajectoryId"], perm["stepIndex"])
                if key not in self.answered_waiting:
                    self.answered_waiting.add(key)
                    waiting_perms.append(perm)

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
                            "status": (
                                "failed" if status == "CORTEX_STEP_STATUS_ERROR" else "completed"
                            ),
                            "content": [
                                {
                                    "type": "content",
                                    "content": {"type": "text", "text": out_text},
                                }
                            ],
                        }
                    )
        return acp_updates, waiting_perms

    def highest_step_index(self) -> int:
        return max(self.steps) + 1 if self.steps else self.start_step_index

    def turn_usage(self) -> dict | None:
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


# ── Replay, catch-up & durable state ───────────────────────


def recall() -> dict[str, str]:
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def remember(key: str, value: str | None) -> None:
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    lock_file = STATE_FILE.with_suffix(".lock")
    with lock_file.open("w") as lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        data = recall()
        if value is None:
            data.pop(key, None)
        else:
            data[key] = value
        _write_private_atomic(STATE_FILE, json.dumps(data, indent=2))


def first_prompt_key(cwd: str, prompt: str) -> str:
    """Resume key for a replay that carries no conversation marker.

    Two sessions can share a workspace and a first message, so the key includes the
    parent: Omnigent's harness process, one per session, which outlives bridge respawns.
    """
    # ponytail: after a harness restart this starts a new conversation from the replay.
    scope = f"{os.getppid()}\0{cwd}\0{prompt.strip()}"
    digest = hashlib.sha256(scope.encode()).hexdigest()[:24]
    return f"first:{digest}"


def replayed_first_prompt(replay: str) -> str | None:
    """Return the first user message from a markerless Omnigent replay, or ``None``."""
    head, found, history = replay.partition(REPLAY_HEAD)
    history = history.rsplit(REPLAY_TAIL, 1)[0]
    if not found or re.search(r"\n(?:assistant|system|developer|tool): ", history):
        return None
    return (head + history.split("\nuser: ", 1)[0]).strip()


def split_replay(text: str, cwd: str) -> tuple[str | None, str]:
    """Adopt an existing remote session from Omnigent's replayed transcript or marker."""
    ids = MARKER_RE.findall(text)
    if ids:
        cloud_id = ids[-1]
        if REPLAY_TAIL in text:
            latest = text.rsplit(REPLAY_TAIL, 1)[1]
        else:
            latest = MARKER_RE.sub("", text, count=1).lstrip("\n ")
        latest = "\n".join(line for line in latest.splitlines() if MARKER not in line).strip()
        return cloud_id, latest or text
    if REPLAY_TAIL in text:
        first_user = replayed_first_prompt(text)
        if first_user and (saved := recall().get(first_prompt_key(cwd, first_user))):
            return saved, text.rsplit(REPLAY_TAIL, 1)[1]
    return None, text


def inspect_backlog(cascade_id: str, prompt: str) -> tuple[int, bool, bool]:
    """Inspect remote conversation before sending.

    Returns ``(start_index, has_unseen, same_as_last_prompt)`` where:
    - ``start_index`` is the first step index not yet mirrored to Omnigent (or the
      total step count when nothing unseen remains, so a fresh turn starts after all
      existing steps);
    - ``has_unseen`` is True when a turn ran (or is still running) past ``seen:<id>``;
    - ``same_as_last_prompt`` is True when an unseen ``USER_INPUT`` at/after ``seen``
      already matches *prompt* (a retry after a failed turn or crash — do not resend).
    """
    conv = get_conversation(cascade_id)
    upd = conv.get("update") or {}
    su = (upd.get("mainTrajectoryUpdate") or {}).get("stepsUpdate") or {}
    steps = su.get("steps") or []
    raw_indices = su.get("indices")
    indices = (
        [int(i) for i in raw_indices]
        if isinstance(raw_indices, list) and len(raw_indices) == len(steps)
        else list(range(len(steps)))
    )
    total_steps = (max(indices) + 1) if indices else 0
    seen = int(recall().get(f"seen:{cascade_id}") or "0")
    status = upd.get("status")
    running = not (
        status in ("CASCADE_RUN_STATUS_CANCELLED", "CASCADE_RUN_STATUS_ERROR")
        or (bool(upd.get("fullyIdle")) and status == "CASCADE_RUN_STATUS_IDLE")
    )

    last_user_idx = -1
    last_user_text = ""
    has_unseen_steps = False
    for idx, step in zip(indices, steps, strict=False):
        if not isinstance(step, dict):
            continue
        stype = str(step.get("type") or "")
        if stype == "CORTEX_STEP_TYPE_USER_INPUT":
            last_user_idx = idx
            last_user_text = LAUNCH_TAG_RE.sub("", _user_input_text(step)).strip()
        if idx >= seen and stype not in ("", "CORTEX_STEP_TYPE_CHECKPOINT"):
            has_unseen_steps = True

    wanted = prompt.strip()
    prompt_matches = bool(
        last_user_text
        and wanted
        and (
            last_user_text == wanted
            or (
                last_user_text.startswith("[omnigent-tools]")
                and last_user_text.endswith("\n\n" + wanted)
            )
        )
    )
    same = bool(prompt_matches and last_user_idx >= seen)
    has_unseen = running or has_unseen_steps or same
    start_idx = seen if has_unseen else max(seen, total_steps)
    return max(0, start_idx), has_unseen, same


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
        self.caught_up = False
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


def _handle_waiting_permission(acp_id: str, cascade_id: str, perm: dict) -> None:
    params = {
        "sessionId": acp_id,
        "toolCall": {
            "toolCallId": f"agy-perm-{perm['stepIndex']}",
            "title": perm["tool"],
            "rawInput": perm["rawInput"],
            # Policies match this name; Omnigent denies a call that has none
            # (omnigent/inner/acp_executor.py).
            "_meta": {"omnigent/toolName": perm["tool"]},
        },
        "options": [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    outcome = ask_client("session/request_permission", params, APPROVAL_TIMEOUT_S).get("outcome")
    allowed = (outcome or {}).get("optionId") == "allow"
    try:
        answer_user_interaction(
            cascade_id,
            trajectory_id=perm["trajectoryId"],
            step_index=perm["stepIndex"],
            allow=allowed,
            kind=perm["kind"],
        )
    except Exception as exc:  # noqa: BLE001
        log(f"handleCascadeUserInteraction failed: {exc}")


def _mirror_until_idle(
    acp_id: str, s: Session, start_step_index: int
) -> tuple[str, dict | None, int]:
    assert s.cloud_id is not None
    projector = StepProjector(start_step_index=start_step_index)
    stall_elapsed = 0.0
    last_tick = time.monotonic()
    offline = False
    saw_progress = False
    saw_running = False

    for frame in stream_agent_updates(s.cloud_id):
        now = time.monotonic()
        dt = min(now - last_tick, 2.0)  # Cap step so host sleep does not count as stall.
        last_tick = now

        if s.cancelled.is_set():
            with contextlib.suppress(Exception):
                cancel_cascade(s.cloud_id)
            return "cancelled", projector.turn_usage(), projector.highest_step_index()

        if isinstance(frame, Exception):
            if unreachable(frame):
                if not offline:
                    offline = True
                    thought(
                        acp_id,
                        "[cloud] no network: the cloud session keeps running, reconnecting\n",
                    )
                continue
            stall_elapsed += dt
            if stall_elapsed > STALL_TIMEOUT_S:
                raise RuntimeError(f"stream failed: {frame}") from frame
            continue

        if offline:
            offline = False
            thought(acp_id, "[cloud] reconnected\n")

        upd = frame.get("update")
        if not isinstance(upd, dict):
            continue

        acp_updates, waiting_perms = projector.apply(upd)
        for acp_upd in acp_updates:
            update(acp_id, acp_upd)
            stall_elapsed = 0.0
            saw_progress = True
        for perm in waiting_perms:
            threading.Thread(
                target=_handle_waiting_permission,
                args=(acp_id, s.cloud_id, perm),
                daemon=True,
            ).start()
            stall_elapsed = 0.0

        status = upd.get("status")
        if status == "CASCADE_RUN_STATUS_RUNNING":
            saw_running = True
        fully_idle = bool(upd.get("fullyIdle"))
        has_new_step = any(i >= start_step_index for i in projector.steps)
        has_agent_step = any(
            i >= start_step_index
            and str(step.get("type") or "")
            not in ("", "CORTEX_STEP_TYPE_USER_INPUT", "CORTEX_STEP_TYPE_CHECKPOINT")
            for i, step in projector.steps.items()
        )
        if fully_idle and status == "CASCADE_RUN_STATUS_IDLE" and (has_agent_step or saw_progress):
            return "end_turn", projector.turn_usage(), projector.highest_step_index()
        if status in ("CASCADE_RUN_STATUS_ERROR", "CASCADE_RUN_STATUS_CANCELLED") and (
            has_new_step or saw_progress or saw_running
        ):
            stop = "cancelled" if status == "CASCADE_RUN_STATUS_CANCELLED" else "end_turn"
            return stop, projector.turn_usage(), projector.highest_step_index()

        stall_elapsed += dt
        if stall_elapsed > STALL_TIMEOUT_S:
            raise RuntimeError(f"remote turn timed out after {STALL_TIMEOUT_S:g}s")

    return "end_turn", projector.turn_usage(), projector.highest_step_index()


def run_turn(acp_id: str, text: str) -> tuple[str, dict | None, int]:
    s = session_for(acp_id)
    s.cancelled.clear()
    s.running = True
    turn_done = threading.Event()
    beat = threading.Thread(target=keepalive, args=(acp_id, turn_done), daemon=True)
    beat.start()
    try:
        if s.cloud_id is None:
            s.cloud_id, text = split_replay(text, s.cwd)
            if s.cloud_id is not None:
                remember(acp_id, s.cloud_id)

        baseline_steps = 0
        if s.cloud_id is None:
            repo_slug, branch = detect_checkout_github(s.cwd)
            gh_resource: dict | None = None
            gh_note: str | None = None
            if repo_slug:
                gh_resource, gh_note = resolve_github_resource(repo_slug, branch)
            default_title = f"Omnigent Cloud ({repo_slug})" if repo_slug else "Omnigent Cloud"
            proj_name = os.environ.get("AGY_CLOUD_PROJECT_TITLE", default_title)
            s.project_id = ensure_project(
                proj_name, build_setup_script(), github_resource=gh_resource
            )
            if gh_note:
                thought(acp_id, f"[cloud] {gh_note}\n")
            elif repo_slug:
                thought(acp_id, f"[cloud] attached GitHub repo {repo_slug}\n")
            first_text = text
            if s.mcp:
                first_text = McpTunnel("", s.mcp).prompt_preamble() + text
            s.cloud_id = create_remote_conversation(
                first_text, project_id=s.project_id, model=s.model
            )
            remember(acp_id, s.cloud_id)
            remember(first_prompt_key(s.cwd, text), s.cloud_id)
            log(f"created remote conversation {s.cloud_id}")
        else:
            if not s.caught_up:
                start_idx, has_unseen, same = inspect_backlog(s.cloud_id, text)
                if has_unseen:
                    if not s.marked:
                        _announce(acp_id, s)
                    thought(
                        acp_id,
                        "[cloud] mirroring remote progress from before re-attach"
                        + ("\n" if same else ", then sending this message\n"),
                    )
                    if s.mcp:
                        if s.tunnel is None:
                            s.tunnel = McpTunnel(s.cloud_id, s.mcp)
                        s.tunnel.start()
                    stop, usage, highest = _mirror_until_idle(acp_id, s, start_idx)
                    s.caught_up = True
                    if same or stop == "cancelled":
                        return stop, usage, highest
                    baseline_steps = highest
                else:
                    baseline_steps = start_idx
                    s.caught_up = True
            else:
                conv = get_conversation(s.cloud_id)
                upd = conv.get("update") or {}
                steps = ((upd.get("mainTrajectoryUpdate") or {}).get("stepsUpdate") or {}).get(
                    "steps"
                ) or []
                baseline_steps = len(steps)
            send_turn(s.cloud_id, text, model=s.model)

        if not s.marked:
            _announce(acp_id, s)

        if s.mcp:
            if s.tunnel is None:
                s.tunnel = McpTunnel(s.cloud_id, s.mcp)
            s.tunnel.start()

        stop, usage, highest = _mirror_until_idle(acp_id, s, baseline_steps)
        s.caught_up = True
        return stop, usage, highest
    except Exception:
        s.caught_up = False
        raise
    finally:
        if s.tunnel is not None:
            s.tunnel.stop()
        turn_done.set()
        beat.join(timeout=2.0)
        s.running = False
        touch()


def _announce(acp_id: str, s: Session) -> None:
    if s.cloud_id:
        remember(acp_id, s.cloud_id)
    thought(acp_id, f"[cloud] {MARKER}{s.cloud_id}\n")
    update(
        acp_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"{MARKER}{s.cloud_id}\n\n"},
        },
    )
    s.marked = True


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
        create_pgids = list(_active_create_pgids)
    for pgid in create_pgids:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(pgid, signal.SIGTERM)
    for proc in procs:
        proc.terminate()
    deadline = time.monotonic() + CHILD_GRACE_S
    for proc in procs:
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(max(0.0, deadline - time.monotonic()))
        if proc.poll() is None:
            proc.kill()
    for pgid in create_pgids:
        with contextlib.suppress(ProcessLookupError, OSError):
            os.killpg(pgid, signal.SIGKILL)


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
        stop, usage, highest = run_turn(acp_id, prompt_text(params.get("prompt") or []))
        session = SESSIONS.get(acp_id)
        if session and session.cloud_id and highest > 0:
            with contextlib.suppress(OSError):
                remember(f"seen:{session.cloud_id}", str(highest))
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
    """Delete the remote conversations of an ended session; raise when one may be left running.

    ``cloudSessionId`` is the server's own record of it, for a bridge that recorded none.
    """
    acp_id = params.get("sessionId")
    targets = [session_for(str(acp_id))] if acp_id else list(SESSIONS.values())
    pending = {s.cloud_id: s for s in targets if s.cloud_id and not s.deleted}
    if named := params.get("cloudSessionId"):
        pending.setdefault(str(named), None)
    deleted: list[str] = []
    failures: list[str] = []
    for cloud_id, session in pending.items():
        try:
            delete_conversation(cloud_id)
        except Exception as exc:  # noqa: BLE001
            if "failed (404)" not in str(exc):  # already gone is what was asked for
                log(f"deleteConversation({cloud_id}) failed: {exc}")
                failures.append(f"deleteConversation({cloud_id}) failed: {exc}")
                continue
        if session is not None:
            session.deleted = True
        deleted.append(cloud_id)
    if failures:
        raise RuntimeError("; ".join(failures))
    return {"deleted": deleted}


def new_session_result(acp_id: str) -> dict:
    models = [{"modelId": m["modelId"], "name": m["displayName"]} for m in list_models()]
    return {
        "sessionId": acp_id,
        "models": {"availableModels": models},
    }


def _leave() -> None:
    """Clean up local children within a bounded time; cloud turns keep running unless cancelled."""
    if LEAVE_BOUND_S > 0:
        timer = threading.Timer(LEAVE_BOUND_S, os._exit, args=(0,))
        timer.daemon = True
        timer.start()
    end_children()
    log("stopping")


def _read_requests() -> None:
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
                        "agentInfo": {"name": "agy-cloud-acp", "version": BRIDGE_VERSION},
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
                os._exit(IDLE_EXIT_STATUS)
            threading.Thread(target=handle_prompt, args=(msg,), daemon=True).start()
        elif method == "session/cancel":
            s = session_for(str(params.get("sessionId") or ""))
            s.cancelled.set()
            if s.cloud_id:
                with contextlib.suppress(Exception):
                    cancel_cascade(s.cloud_id)
        elif method == SESSION_ENDED_METHOD:
            try:
                res = handle_session_ended(params)
            except Exception as exc:  # noqa: BLE001
                error = {"code": -32000, "message": str(exc)}
                send({"jsonrpc": "2.0", "id": msg_id, "error": error})
            else:
                send({"jsonrpc": "2.0", "id": msg_id, "result": res})
        elif msg_id is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "error": {"code": -32601, "message": f"unsupported method: {method}"},
                }
            )


def serve() -> None:
    _sigterm_received.clear()
    parent_pid = os.getppid()
    threading.Thread(target=watch_lifetime, args=(parent_pid,), daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: _sigterm_received.set())

    reader = threading.Thread(target=_read_requests, name="stdin", daemon=True)
    reader.start()
    # Keep the main thread in Python code so SIGTERM sets the event without acquiring locks.
    while reader.is_alive() and not _sigterm_received.is_set():
        reader.join(0.2)
    _leave()
    if _sigterm_received.is_set():
        sys.exit(0)


# ── Readiness check & offline self-check ───────────────────


def readiness_check() -> None:
    """Verify Antigravity Remote Agents OAuth, plan, models, and GitHub connection."""
    profile = call_api("remote:getUserProfile")
    plan = (profile.get("plan") or {}).get("displayName") or "unknown"
    models = list_models(refresh=True)
    print(f"plan:   {plan}")
    print(f"models: {len(models)} available")
    try:
        gh = call_api("remote:listAvailableResources?type=github")
        count = len(gh.get("resources") or [])
        print(f"github: connected ({count} repositories accessible)")
    except RuntimeError:
        print(f"github: NOT connected — authorize once at {GITHUB_CONNECT_URI}")


def self_check() -> None:
    global STATE_FILE, ANSWERS_DIR
    orig_state, orig_answers = STATE_FILE, ANSWERS_DIR
    with tempfile.TemporaryDirectory() as td:
        STATE_FILE = Path(td) / "sessions.json"
        ANSWERS_DIR = Path(td) / "answers"
        try:
            # 1. Step projection: thinking, text, tool call, waiting permission, and usage
            proj = StepProjector(start_step_index=1)
            u1 = {
                "trajectoryId": "traj-1",
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "indices": [0, 1, 2],
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_USER_INPUT",
                                "status": "CORTEX_STEP_STATUS_DONE",
                            },
                            {
                                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                "status": "CORTEX_STEP_STATUS_RUNNING",
                                "plannerResponse": {"thinking": "Checking ", "response": "Hello"},
                            },
                            {
                                "type": "CORTEX_STEP_TYPE_RUN_COMMAND",
                                "status": "CORTEX_STEP_STATUS_WAITING",
                                "runCommand": {
                                    "commandLine": "echo hi",
                                    "cwd": "/home/antigravity",
                                },
                                "requestedInteraction": {"permission": {"action": "run"}},
                            },
                        ],
                    }
                },
            }
            out1, perms1 = proj.apply(u1)
            assert [u["sessionUpdate"] for u in out1] == [
                "agent_thought_chunk",
                "agent_message_chunk",
                "tool_call",
            ], out1
            assert len(perms1) == 1 and perms1[0]["tool"] == "run_command", perms1

            u2 = {
                "trajectoryId": "traj-1",
                "mainTrajectoryUpdate": {
                    "stepsUpdate": {
                        "indices": [1, 2],
                        "steps": [
                            {
                                "type": "CORTEX_STEP_TYPE_PLANNER_RESPONSE",
                                "status": "CORTEX_STEP_STATUS_DONE",
                                "plannerResponse": {
                                    "thinking": "Checking env",
                                    "response": "Hello world",
                                },
                                "metadata": {
                                    "modelUsage": {"inputTokens": "1200", "outputTokens": "45"}
                                },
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
                },
            }
            out2, perms2 = proj.apply(u2)
            assert not perms2
            assert [u["sessionUpdate"] for u in out2] == [
                "agent_thought_chunk",
                "agent_message_chunk",
                "tool_call_update",
            ], out2
            assert out2[0]["content"]["text"] == "env"
            assert out2[1]["content"]["text"] == " world"
            assert proj.turn_usage() == {
                "inputTokens": 1200,
                "outputTokens": 45,
                "totalTokens": 1245,
            }

            # 2. GitHub remote URL parsing
            assert parse_github_repo("git@github.com:example/repo.git") == "example/repo"
            assert parse_github_repo("https://github.com/example/repo.git") == "example/repo"
            assert parse_github_repo("https://gitlab.example.com/a/b.git") is None

            # 3. Replay splitting
            cid = "v1/default/jetski_remote_agents_3p_devbox/11111111-2222-3333-4444-555555555555"
            replayed = f"{REPLAY_HEAD}hi\nassistant: {MARKER}{cid}\n\nok\n{REPLAY_TAIL}follow up"
            found_id, latest = split_replay(replayed, "/tmp")
            assert found_id == cid and latest == "follow up", (found_id, latest)

            # 4. Disk-backed at-most-once MCP dispatch across separate tunnel instances
            calls: list[tuple[str, dict]] = []

            class FakeProxy:
                def __init__(self) -> None:
                    self.name = "omnigent"
                    self.tools = [
                        {
                            "name": "sys_session_list",
                            "description": "List sessions",
                            "inputSchema": {},
                        }
                    ]

                def call_tool(self, tool_name: str, arguments: dict) -> dict:
                    calls.append((tool_name, arguments))
                    return {"content": [{"type": "text", "text": "ok"}]}

            t1 = McpTunnel(cid, {"omnigent": FakeProxy()})  # type: ignore[dict-item]
            t2 = McpTunnel(cid, {"omnigent": FakeProxy()})  # type: ignore[dict-item]
            r1 = t1._dispatch(
                {"id": "req-persist-1", "tool": "sys_session_list", "arguments": {"limit": 5}}
            )
            r2 = t2._dispatch(
                {"id": "req-persist-1", "tool": "sys_session_list", "arguments": {"limit": 5}}
            )
            assert r1 == r2 and len(calls) == 1, (r1, r2, calls)

            # 5. Model resolution against cached catalog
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
        finally:
            STATE_FILE, ANSWERS_DIR = orig_state, orig_answers


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="agy_cloud_acp.py")
    parser.add_argument("--self-check", action="store_true", help="Run offline checks and exit")
    parser.add_argument(
        "--check",
        action="store_true",
        help="Verify Antigravity Remote Agents login, plan, models, and GitHub connection",
    )
    parser.add_argument(
        "--delete", nargs="+", metavar="CASCADE_ID", help="Delete remote conversation(s)"
    )
    parser.add_argument("--list-models", action="store_true", help="List available remote models")
    args = parser.parse_args(argv)
    if args.self_check:
        self_check()
        return
    if args.check:
        readiness_check()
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
