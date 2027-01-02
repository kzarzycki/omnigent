#!/usr/bin/env python3
"""ACP bridge: one Omnigent session drives one Claude Code cloud session.

The agent runs on Anthropic's infrastructure (claude.ai/code), not on this
machine. The bridge is a stdio Agent Client Protocol server, so Omnigent runs
it as a plain ``acp:<slug>`` agent:

* the first ``session/prompt`` creates the cloud session with ``POST /v1/code/sessions``
  (or ``/v1/sessions``), naming the repo's remote, a ref and an environment: from
  ``session/new`` ``_meta``, from ``CLAUDE_CLOUD_*``, or from the session cwd's git
  checkout (its ``origin``, branch and ``.claude/settings.local.json``). The cloud VM
  clones the remote itself, so a start that names its remote needs no local checkout;
* later prompts are posted to ``POST /v1/code/sessions/{id}/events`` and
  ``session/cancel`` posts an ``interrupt`` control request there, the protocol
  the CLI's own interactive client speaks, so any process can re-attach;
* nothing else stops the cloud session: a bridge that is terminated, or loses
  the network, leaves the turn running, and the next bridge mirrors what it
  missed before it sends anything;
* the transcript is read back from ``GET /v1/code/sessions/{id}/events``,
  and mirrored as ACP ``session/update`` notifications until the turn's
  ``result`` event. All calls use the Claude CLI's own claude.ai login;
* the first answer starts with a ``cloud session: <url>`` line. A bridge that
  starts on a transcript Omnigent replays (after a restart) finds that line and
  re-attaches to the same cloud session, unarchiving it when needed;
* a prompt a bridge already sent, known by the id of its Omnigent message, is
  mirrored from its start instead of sent again.

Standard library only. Run ``python3 claude_cloud_acp.py --self-check`` to
exercise the event mapping offline.
"""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import http.client
import io
import itertools
import json
import os
import pwd
import queue
import random
import re
import runpy
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

API_BASE = os.environ.get("CLAUDE_CLOUD_API_BASE", "https://api.anthropic.com")
CLAUDE_CLI = os.environ.get("CLAUDE_CLOUD_CLI", "claude")
# The stream sends a keepalive every ~12 s; reconnect when it goes quiet for longer.
STREAM_IDLE_S = 60
# Bound on one sessions-API call, the session-end archive included.
API_CALL_TIMEOUT_S = 30
# A dropped stream reconnects after 1 s, doubling up to this while the failures last.
RECONNECT_MAX_S = 30
# A turn waits as long as its cloud session shows life; this long without any, while
# the session can be reached, fails it.
STALL_TIMEOUT_S = float(os.environ.get("CLAUDE_CLOUD_STALL_TIMEOUT_S", "1800"))
# The same limit while a tool call is open: the stream shows its start, then may show nothing
# until its result. Never below STALL_TIMEOUT_S.
TOOL_STALL_TIMEOUT_S = max(
    STALL_TIMEOUT_S, float(os.environ.get("OMNIGENT_CLOUD_TOOL_STALL_TIMEOUT_S", "5400"))
)
# A cloud session this bridge just created that has shown no model output this long
# after its first prompt is not starting (setup stuck, sandbox never came up).
FIRST_TURN_TIMEOUT_S = float(os.environ.get("CLAUDE_CLOUD_FIRST_TURN_TIMEOUT_S", "600"))
# Bounded jittered backoff when Claude Cloud refuses a new session for concurrency/rate limits.
CAPACITY_RETRY_MAX_ATTEMPTS = int(os.environ.get("CLAUDE_CLOUD_CAPACITY_RETRY_ATTEMPTS", "3"))
CAPACITY_RETRY_BASE_S = float(os.environ.get("CLAUDE_CLOUD_CAPACITY_RETRY_BASE_S", "10"))
CAPACITY_RETRY_MAX_S = float(os.environ.get("CLAUDE_CLOUD_CAPACITY_RETRY_MAX_S", "45"))
CAPACITY_RETRY_BUDGET_S = float(os.environ.get("CLAUDE_CLOUD_CAPACITY_RETRY_BUDGET_S", "90"))
# One poll of a waiting turn counts this much at most: a longer step is this host
# asleep, not the cloud session quiet.
STALL_STEP_S = 2.0
# Quiet seconds after the cloud started a new CLI mid-turn before the turn counts as cut off.
CUT_OFF_GRACE_S = 30
# An idle bridge holds a process and its MCP child for nothing: it exits this long after
# its last message or turn (0 keeps it). Omnigent starts a new one for the next message,
# which re-attaches the same cloud session from the replayed transcript.
IDLE_EXIT_S = float(os.environ.get("CLAUDE_CLOUD_IDLE_EXIT_S", "60"))
LIFETIME_POLL_S = 1.0
# SIGTERM always ends the bridge within this long, even when a cloud POST or a lock holds it
# up; its MCP children get CHILD_GRACE_S to leave on SIGTERM before they are killed.
LEAVE_BOUND_S = float(os.environ.get("CLAUDE_CLOUD_LEAVE_BOUND_S", "3"))
CHILD_GRACE_S = 1.0
# An HTTP MCP server's answer may take hours; it sends a heartbeat well within this.
MCP_HTTP_IDLE_S = 300
# Exit status of an idle bridge: Omnigent resends a prompt that ended with it unanswered.
IDLE_EXIT_STATUS = 75
# What the bridge posts to a session whose turn its sandbox cut off.
CONTINUE_PROMPT = (
    "The sandbox restarted and cut your last turn off before it finished. Tool calls that "
    "were running may not have completed. Check what is done, then continue the task."
)
# Omnigent ends a turn after HARNESS_ACP_PROMPT_TIMEOUT_S (300 s) with no message,
# and one cloud tool call can run longer, so a waiting turn sends an empty update.
KEEPALIVE_S = 60
# Tags a keepalive sent while a tool call is open, so Omnigent's turn watchdog waits for the
# tool too (omnigent/inner/_acp_metadata.py).
TOOL_WAIT_META = "omnigent/toolWait"
# Omnigent's agent env allowlist drops USER, but the CLI's keychain lookup keys on it.
os.environ.setdefault("USER", pwd.getpwuid(os.getuid()).pw_name)
CLI_TIMEOUT_S = 300
# The CLI refreshes its token from 5 minutes before expiry.
REFRESH_WINDOW_S = 300
REFRESH_EVERY_S = 60
# `claude -p` is the one command seen to rotate the token (`agents --json` does not); no
# tools and the small model keep that one turn cheap. The prompt comes first because
# `--tools` takes a list.
REFRESH_CMD = [
    CLAUDE_CLI,
    "-p",
    "ok",
    "--model",
    "haiku",
    "--no-session-persistence",
    "--tools",
    "",
]
_last_refresh = -float(REFRESH_EVERY_S)
# Wait before the one retry of a refresh that did not move `expiresAt`: another process
# (or the CLI's own write) may land the new token a moment late.
REFRESH_RETRY_WAIT_S = float(os.environ.get("CLAUDE_CLOUD_REFRESH_RETRY_WAIT_S", "2"))
PROTOCOL_VERSION = 1
SESSION_ID_RE = re.compile(r"\b((?:session|cse)_[A-Za-z0-9]{10,})")
MARKER = "cloud session: https://claude.ai/code/"
MARKER_RE = re.compile(re.escape(MARKER) + r"((?:session|cse)_[A-Za-z0-9]{10,})")
# ACP session -> cloud session, for an Omnigent that re-prompts a respawned
# bridge with the old ACP session id instead of opening a new one; first
# prompt -> cloud session, for one that opens a new ACP session after a failed turn;
# and cloud session -> the last ``result`` mirrored to Omnigent (``seen:<id>``), 0 from
# its creation here until a turn is delivered.
STATE_FILE = Path(os.environ.get("XDG_STATE_HOME") or Path.home() / ".local" / "state") / (
    "claude-cloud-acp/sessions.json"
)
# The head and tail of the transcript Omnigent's ACP executor replays into the
# first prompt of a fresh session (``AcpExecutor._history_prefix``).
REPLAY_HEAD = "Conversation so far:\nuser: "
REPLAY_TAIL = (
    "Respond to the latest user message, using the conversation above as context.\n\nuser: "
)

_write_lock = threading.Lock()
# When each ACP session last had a message: a busy session says nothing about a quiet one.
_last_sent: dict[str, float] = {}
# Replies to the requests this bridge sends Omnigent, by request id, and whose they are.
_replies: dict[str, queue.Queue[dict]] = {}
_asked_by: dict[str, str] = {}
# A permission card waits for a person; past this the tool is denied.
APPROVAL_TIMEOUT_S = 1800


def send(msg: dict) -> None:
    about = msg.get("params") or msg.get("result") or {}
    with _write_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()
        if acp_id := about.get("sessionId"):
            _last_sent[acp_id] = time.monotonic()


def keepalive(acp_id: str, turn_done: threading.Event) -> None:
    """Until *turn_done*, tell Omnigent the turn is alive after KEEPALIVE_S with nothing sent.

    Its own thread, so a slow CLI call or token refresh before the first event is covered too.
    One sent while the turn waits on a tool call says so (:data:`TOOL_WAIT_META`).
    ponytail: time-based, not proof the cloud is progressing; STALL_TIMEOUT_S bounds a stuck turn.
    """
    while not turn_done.is_set():
        idle = time.monotonic() - _last_sent.get(acp_id, 0.0)
        if idle >= KEEPALIVE_S:
            session = SESSIONS.get(acp_id)
            waiting = session is not None and session.waits_on_tool()
            thought(acp_id, "", {TOOL_WAIT_META: True} if waiting else None)
        else:
            turn_done.wait(KEEPALIVE_S - idle)


def log(text: str) -> None:
    line = f"[claude-cloud-acp {os.getpid()}] {time.strftime('%H:%M:%S')} {text}"
    print(line, file=sys.stderr, flush=True)
    # Omnigent keeps only a tail of agent stderr; a file survives the bridge.
    with contextlib.suppress(OSError):
        STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
        with (STATE_FILE.parent / "bridge.log").open("a") as out:
            out.write(line + "\n")


# ── claude.ai credentials and the events API ───────────────


def access_token() -> str:
    """Return the Claude CLI's current claude.ai access token.

    Read from where the CLI itself keeps it: the login keychain item
    ``Claude Code-credentials`` for ``$USER`` on macOS, else
    ``~/.claude/.credentials.json``, re-read on every call. Inside the CLI's
    own refresh window, run the CLI to refresh it: the CLI rotates the refresh
    token under its own lock, so the bridge never writes the credential.
    ponytail: only the default config dir (no CLAUDE_CONFIG_DIR suffix).
    """
    if token := os.environ.get("CLAUDE_CLOUD_TOKEN"):
        return token
    oauth = _read_login()
    if oauth.get("expiresAt", 0) / 1000 - time.time() < REFRESH_WINDOW_S:
        global _last_refresh
        if time.monotonic() - _last_refresh > REFRESH_EVERY_S:
            _last_refresh = time.monotonic()
            oauth = _refresh_login(oauth)
        if oauth.get("expiresAt", 0) / 1000 < time.time():
            raise RuntimeError(
                "the Claude Code login has expired; run `claude` once to refresh it"
            )
    return oauth["accessToken"]


def _resolve_cli(cli: str) -> str:
    """``cli`` as a runnable path: a bare name missing from PATH falls back to ~/.local/bin.

    A daemon's non-login PATH often lacks ``~/.local/bin``, where the CLI installs.
    """
    if os.sep in cli or shutil.which(cli):
        return cli
    local = Path.home() / ".local" / "bin" / cli
    return str(local) if local.is_file() and os.access(local, os.X_OK) else cli


def _refresh_cmd() -> list[str]:
    return [_resolve_cli(REFRESH_CMD[0]), *REFRESH_CMD[1:]]


def _refresh_login(oauth: dict) -> dict:
    """Refresh a login near expiry, one bridge process at a time; return the login to use.

    The refresh token rotates on use, so ``claude -p`` run by several bridges at once
    races on the credential file and fails them all. An exclusive file lock serialises
    them; whoever gets it re-reads the login first, since the holder before may have
    refreshed it already. A refresh that moves nothing is retried once after a short wait.
    """
    lock_path = STATE_FILE.with_name("refresh.lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)  # released when the file closes
        oauth = _read_login()
        if oauth.get("expiresAt", 0) / 1000 - time.time() >= REFRESH_WINDOW_S:
            log("access token already refreshed by another process")
            return oauth
        log("access token near expiry; asking the CLI to refresh it")
        old_expiry = oauth.get("expiresAt", 0)
        for attempt in (1, 2):
            try:
                # DEVNULL: the bridge's stdin is the ACP pipe, and the CLI waits on it.
                done = subprocess.run(
                    _refresh_cmd(),
                    capture_output=True,
                    stdin=subprocess.DEVNULL,
                    timeout=CLI_TIMEOUT_S,
                    check=False,
                )
                code = done.returncode
                err = done.stderr[:300].decode(errors="replace")
                out = done.stdout[:300].decode(errors="replace")
            except (OSError, subprocess.TimeoutExpired) as exc:
                code, err, out = "error", type(exc).__name__, ""
            oauth = _read_login()
            new_expiry = oauth.get("expiresAt", 0)
            if new_expiry > old_expiry:
                log(f"token refreshed: expiresAt {old_expiry} -> {new_expiry}")
                return oauth
            log(
                f"token refresh did not move expiresAt {old_expiry}; CLI exit {code}, "
                f"stderr: {err!r}, stdout: {out!r}"
            )
            if attempt == 1:
                time.sleep(REFRESH_RETRY_WAIT_S)
                oauth = _read_login()
                if oauth.get("expiresAt", 0) > old_expiry:
                    log(f"token refreshed late: expiresAt {old_expiry} -> {oauth['expiresAt']}")
                    return oauth
        return oauth


def _read_login() -> dict:
    raw = ""
    if sys.platform == "darwin":
        raw = subprocess.run(
            [
                "security",
                "find-generic-password",
                "-a",
                os.environ["USER"],
                "-s",
                "Claude Code-credentials",
                "-w",
            ],
            capture_output=True,
            text=True,
            check=False,
        ).stdout
    if not raw:
        path = Path.home() / ".claude" / ".credentials.json"
        raw = path.read_text() if path.exists() else ""
    if not raw:
        raise RuntimeError("no Claude Code login found; run `claude auth login`")
    return json.loads(raw)["claudeAiOauth"]


def organization_uuid() -> str:
    """The claude.ai organization of the CLI's login, or "" when none is recorded.

    `CLAUDE_CLOUD_ORG_UUID`, else `oauthAccount.organizationUuid` of `~/.claude.json` (where
    the CLI keeps it), else `claudeAiOauth.organizationUuid` of `~/.claude/.credentials.json`.
    """
    if org := os.environ.get("CLAUDE_CLOUD_ORG_UUID", "").strip():
        return org
    for path, keys in (
        (Path.home() / ".claude.json", ("oauthAccount", "organizationUuid")),
        (Path.home() / ".claude" / ".credentials.json", ("claudeAiOauth", "organizationUuid")),
    ):
        try:
            found = json.loads(path.read_text())[keys[0]][keys[1]]
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if found:
            return str(found)
    return ""


def _headers() -> dict[str, str]:
    headers = {
        "Authorization": f"Bearer {access_token()}",
        "anthropic-version": "2023-06-01",
        "anthropic-beta": "ccr-byoc-2025-07-29",
        "Content-Type": "application/json",
    }
    if org := organization_uuid():  # `POST /v1/code/sessions` needs it
        headers["x-organization-uuid"] = org
    return headers


def call_api(path: str, body: dict | None = None, method: str | None = None) -> dict:
    """GET *path*, or POST (or *method*) *body* to it, on the sessions API; return the reply."""
    req = urllib.request.Request(
        f"{API_BASE}{path}",
        data=None if body is None else json.dumps(body).encode(),
        headers=_headers(),
        method=method,
    )
    with urllib.request.urlopen(req, timeout=API_CALL_TIMEOUT_S) as resp:
        raw = resp.read()
    return json.loads(raw) if raw.strip() else {}


def post_event(session_id: str, payload: dict) -> int:
    """Post one client event (a user message or a control request); return its sequence number."""
    payload = {"uuid": str(uuid.uuid4()), **payload}
    reply = call_api(
        f"/v1/code/sessions/{session_id}/events",
        {"session_id": session_id, "events": [{"payload": payload}]},
    )
    return int(reply["results"][0]["sequence_num"])


def post_active(session_id: str, payload: dict) -> tuple[int, bool]:
    """Post *payload*, unarchiving first if needed; return its sequence number and
    whether the session was unarchived."""
    try:
        return post_event(session_id, payload), False
    except urllib.error.HTTPError as exc:
        if exc.code != 409:  # 409 ``session_not_active``: archived
            raise
    call_api(f"/v1/code/sessions/{session_id}/unarchive", {})
    return post_event(session_id, payload), True


def send_message(session_id: str, text: str) -> tuple[int, bool]:
    """Post a user message; return its sequence number and whether the session was unarchived."""
    return post_active(
        session_id,
        {
            "session_id": session_id,
            "type": "user",
            "parent_tool_use_id": None,
            "message": {"role": "user", "content": text},
        },
    )


_STARTUP_LOG_CAPACITY_REFUSAL_RE = re.compile(
    r"too many tasks at once"
    r"|too many concurrent (?:tasks|sessions)"
    r"|concurrent[-_ ]?(?:task|session)s? limit(?:ed|\s+(?:reached|exceeded))"
    r"|concurrency limit\s+(?:reached|exceeded)",
    re.IGNORECASE,
)

_CAPACITY_REFUSAL_RE = re.compile(
    r"too many tasks at once"
    r"|too many concurrent (?:tasks|sessions|requests)"
    r"|concurrent[-_ ]?(?:task|session|request)s? limit(?:ed|\s+(?:reached|exceeded))?"
    r"|concurrency limit"
    r"|rate[-_ ]?limit(?:ed|[-_ ]error|\s+(?:exceeded|reached))"
    r"|too many requests",
    re.IGNORECASE,
)


class RemoteCapacityRefused(RuntimeError):
    """The cloud service refused a new session due to a concurrency or rate limit."""

    def __init__(self, detail: str, *, retry_after: float | None = None) -> None:
        super().__init__(detail)
        self.detail = detail
        self.retry_after = retry_after


def _read_http_error_body(exc: urllib.error.HTTPError) -> bytes:
    """Read an HTTPError body at most once, caching the raw bytes on the exception."""
    cached = getattr(exc, "_claude_cloud_body", None)
    if cached is not None:
        return cached
    raw = b""
    with contextlib.suppress(Exception):
        raw = exc.read() or b""
    with contextlib.suppress(Exception):
        exc._claude_cloud_body = raw  # type: ignore[attr-defined]
    return raw


def _http_error_detail(exc: urllib.error.HTTPError) -> str:
    """Extract a concise error string from an HTTPError JSON or plain-text body."""
    raw = _read_http_error_body(exc)
    if not raw:
        return ""
    try:
        body = json.loads(raw)
    except ValueError:
        return " ".join(raw.decode(errors="replace").split())[:300]
    err = body.get("error", body) if isinstance(body, dict) else {}
    if isinstance(err, dict):  # `reason` is often the only specific part
        return ": ".join(str(err[k]) for k in ("reason", "message") if err.get(k))
    return str(err)


def _retry_after_seconds(exc: urllib.error.HTTPError) -> float | None:
    """Parse a numeric Retry-After header from *exc*, or None when absent/unusable."""
    headers = getattr(exc, "headers", None)
    if not headers:
        return None
    raw = headers.get("Retry-After")
    if raw is None:
        return None
    try:
        seconds = float(str(raw).strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _capacity_refusal_from_http(exc: urllib.error.HTTPError) -> RemoteCapacityRefused | None:
    """Return a RemoteCapacityRefused if *exc* signals a concurrency or rate limit."""
    detail = _http_error_detail(exc)
    reason = str(getattr(exc, "reason", "") or "")
    if (
        exc.code == 429
        or _CAPACITY_REFUSAL_RE.search(detail)
        or _CAPACITY_REFUSAL_RE.search(reason)
    ):
        summary = detail or f"HTTP {exc.code} {reason}".strip()
        return RemoteCapacityRefused(summary, retry_after=_retry_after_seconds(exc))
    return None


def _capacity_refusal_from_payload(payload: dict) -> RemoteCapacityRefused | None:
    """Return a RemoteCapacityRefused if a startup/error event signals a concurrency/rate limit.

    Never inspects ``assistant`` or ``user`` messages so model prose quoting the error
    cannot trigger a false refusal.
    """
    kind = payload.get("type")
    text = ""
    pattern = _CAPACITY_REFUSAL_RE
    if kind == "env_manager_log":
        pattern = _STARTUP_LOG_CAPACITY_REFUSAL_RE
        data = payload.get("data")
        if isinstance(data, dict):
            text = str(data.get("content") or data.get("message") or data.get("error") or "")
        elif data is not None:
            text = str(data)
    elif kind == "error":
        err = payload.get("error")
        if isinstance(err, dict):
            text = ": ".join(str(err[k]) for k in ("type", "reason", "message") if err.get(k))
        else:
            text = str(err or payload.get("message") or "")
    elif kind == "system":
        pattern = _STARTUP_LOG_CAPACITY_REFUSAL_RE
        text = " ".join(str(payload[k]) for k in ("error", "message", "content") if payload.get(k))
    elif kind == "result" and payload.get("is_error"):
        errors = payload.get("errors")
        if isinstance(errors, list) and errors:
            text = "; ".join(str(item) for item in errors if item)
        else:
            text = str(payload.get("result") or "")
    else:
        return None
    cleaned = " ".join(text.split())
    if cleaned and pattern.search(cleaned):
        return RemoteCapacityRefused(cleaned[:300])
    return None


def _capacity_backoff_delay(
    attempt: int, remaining_budget: float, retry_after: float | None = None
) -> float | None:
    """Compute a bounded jittered backoff delay in seconds, or None when budget is spent."""
    if remaining_budget <= 0:
        return None
    base = max(0.0, CAPACITY_RETRY_BASE_S)
    cap = max(0.0, CAPACITY_RETRY_MAX_S)
    raw = min(base * (2 ** max(0, attempt - 1)), cap)
    delay = min(raw * random.uniform(0.75, 1.25), cap)
    if retry_after is not None and retry_after > 0:
        delay = max(delay, min(retry_after, cap))
    return min(delay, remaining_budget)


def describe_api_error(exc: BaseException, doing: str) -> str:
    """Name why a sessions-API call failed: the status and the API's own message, or the network.

    Never empty: Omnigent shows only the message, so a bare one hides the cause.
    """
    if isinstance(exc, urllib.error.HTTPError):
        detail = _http_error_detail(exc)
        cause = {
            401: "the claude.ai login expired; log in again",
            403: "the claude.ai login may not use this cloud session",
            404: "the cloud session no longer exists (expired or deleted)",
            409: "the cloud session cannot take messages (archived, and unarchiving failed)",
            429: "the remote concurrency or rate limit was reached",
        }.get(exc.code, "the API refused the request")
        return f"{doing}: HTTP {exc.code}, {cause}" + (f": {detail}" if detail else "")
    if unreachable(exc):
        return f"{doing}: cloud API unreachable ({exc}); the session may still be running"
    return f"{doing}: {exc or repr(exc)}"


def interrupt(session_id: str) -> None:
    post_event(
        session_id,
        {
            "type": "control_request",
            "request_id": str(uuid.uuid4()),
            "request": {"subtype": "interrupt"},
        },
    )


def archive(session_id: str) -> None:
    """Archive the cloud session; a later message unarchives it (:func:`post_active`)."""
    try:
        call_api(f"/v1/code/sessions/{session_id}/archive", {})
    except urllib.error.HTTPError as exc:
        if exc.code != 409:  # already archived, as the CLI's own archive call reads it
            raise


def set_title(session_id: str, title: str) -> None:
    """Name the cloud session in the claude.ai list, the call the CLI's rename makes."""
    call_api(f"/v1/code/sessions/{session_id}", {"title": title}, method="PUT")


def _obj(value: object) -> dict:
    """*value* if it is a JSON object, else an empty one.

    Cloud events are not always the shape expected: a field that is usually an object can
    be a plain string, and a crash on it repeats on every replay of the session (#3909).
    """
    return value if isinstance(value, dict) else {}


def _skip_event(event: object, exc: Exception) -> None:
    """Log an event that could not be read: its type and keys, never a value."""
    body = _obj(event)
    log(
        f"warning: skipped an unreadable cloud event (type={str(body.get('type'))[:40]!r}, "
        f"keys={sorted(map(str, body))[:20]}): {type(exc).__name__}"
    )


def _sequenced(event: object) -> bool:
    """Whether *event* is an object with a usable sequence number; log it if not."""
    try:
        int(_obj(event)["sequence_num"])
    except (KeyError, TypeError, ValueError) as exc:
        if event:  # a keepalive is empty
            _skip_event(event, exc)
        return False
    return True


def fetch_events(session_id: str, cursor: str | None) -> tuple[list[dict], str | None]:
    """Fetch every event after *cursor*; return them and the new tail cursor."""
    events: list[dict] = []
    while True:
        query = "sort_order=asc" + (f"&cursor={cursor}" if cursor else "")
        page = call_api(f"/v1/code/sessions/{session_id}/events?{query}")
        events.extend(e for e in page.get("data") or [] if _sequenced(e))
        if page.get("next_cursor"):
            cursor = page["next_cursor"]
            continue
        return events, page.get("resume_cursor") or cursor


def unreachable(error: Exception) -> bool:
    """Whether *error* means the network never reached the API, rather than the API refusing."""
    lost = isinstance(error, (OSError, http.client.HTTPException))
    return lost and not isinstance(error, urllib.error.HTTPError)


def stream_events(session_id: str, after: int) -> Iterator[dict | Exception | None]:
    """Yield the session's events after sequence number *after*, live, without end.

    Between events it yields None for a keepalive, and the error for a connection
    that failed or dropped, so the caller can check its deadline and tell a network
    that is away (:func:`unreachable`) from a quiet session. Reconnects from the
    last event seen, more slowly while the failures last.
    """
    wait, down = 1, False
    while True:
        error: Exception | None = None
        try:
            # Built here: reading the login can fail too, and is retried like the rest.
            req = urllib.request.Request(
                f"{API_BASE}/v1/code/sessions/{session_id}/events/stream?from_sequence_num={after}",
                headers={**_headers(), "Accept": "text/event-stream"},
            )
            with urllib.request.urlopen(req, timeout=STREAM_IDLE_S) as resp:
                for raw in resp:
                    if down:
                        log(f"stream back after {after}")
                    wait, down = 1, False
                    line = raw.decode()
                    # ponytail: one-line ``data:`` fields only, which is all the server sends.
                    try:
                        event = json.loads(line[5:]) if line.startswith("data:") else {}
                    except ValueError as exc:  # reconnecting would only read it again
                        _skip_event(None, exc)
                        event = {}
                    if _sequenced(event):
                        after = int(event["sequence_num"])
                        yield event
                    else:
                        yield None
        except (OSError, http.client.HTTPException, ValueError, RuntimeError) as exc:
            error = exc
            if not down:  # once per outage, not once per attempt
                log(f"stream dropped after {after}, reconnecting: {exc}")
            down = True
        yield error
        time.sleep(wait)
        wait = min(wait * 2, RECONNECT_MAX_S)


# Aliases the CLI resolves to the latest model; any full model id passes through too.
MODEL_ALIASES = ("haiku", "sonnet", "opus")
# Effort for new cloud sessions; unset leaves the account default.
EFFORT = os.environ.get("CLAUDE_CLOUD_EFFORT", "").strip()
# The levels ``claude --effort`` takes (from ``claude --help``).
EFFORT_LEVELS = ("low", "medium", "high", "xhigh", "max")


# Cloud workers commit and open PRs without Claude Code attribution lines.
NO_ATTRIBUTION_SETTINGS = json.dumps(
    {"attribution": {"commit": "", "pr": "", "sessionUrl": False}}
)


# Where a session's repo, ref and environment come from, in order: the `session/new`
# `_meta` (see `source_from_meta`), these variables, then `cwd`'s git checkout.
SOURCE_ENV = {
    "remote_url": "CLAUDE_CLOUD_REMOTE_URL",
    "ref": "CLAUDE_CLOUD_REF",
    "environment_id": "CLAUDE_CLOUD_ENVIRONMENT_ID",
    "permission_mode": "CLAUDE_CLOUD_PERMISSION_MODE",
}
SOURCE_KEYS = (*SOURCE_ENV, "push_branch", "push_existing_branch")
# Permission modes a cloud session is told at creation (the CLI sends them as a first event).
PERMISSION_MODES = ("bypassPermissions", "auto")
# The statuses on which the CLI (2.1.334) retries a create on `POST /v1/sessions`.
FALLBACK_STATUSES = (400, 404, 405, 422)


def source_from_meta(params: dict) -> dict[str, str]:
    """The repo, ref and environment a `session/new` names in its `_meta` (or at top level).

    Keys: `remote_url`, `ref`, `environment_id`, `permission_mode`, `push_branch` (push to
    a new branch of that name) and `push_existing_branch` (push to that existing branch).
    Anything unset falls back to the environment, then to the git checkout at the cwd.
    """
    meta = params.get("_meta") or {}
    meta = meta.get("claudeCloud") or meta
    found = {k: str(meta.get(k) or params.get(k) or "").strip() for k in SOURCE_KEYS}
    return {k: v for k, v in found.items() if v}


def normalize_remote(url: str) -> str:
    """`git@github.com:o/r.git`, `ssh://git@host/o/r` or an https URL as `https://host/o/r`."""
    url = url.strip()
    if match := re.fullmatch(r"(?:ssh://)?[\w.-]+@([\w.-]+)[:/](?:\d+/)?(.+)", url):
        url = f"https://{match.group(1)}/{match.group(2)}"
    elif url.startswith(("http://", "https://")):
        url = re.sub(r"^(https?://)[^/@]+@", r"\1", url)
    return re.sub(r"(\.git)?/*$", "", url)


def _git(cwd: str, *args: str) -> str:
    try:
        done = subprocess.run(
            ["git", "-C", cwd, *args], capture_output=True, text=True, check=False
        )
    except OSError:  # no git, or no such cwd
        return ""
    return done.stdout.strip() if done.returncode == 0 else ""


def pinned_environment(cwd: str) -> str:
    """`remote.defaultEnvironmentId` from the checkout's `.claude/settings.local.json`."""
    root = _git(cwd, "rev-parse", "--show-toplevel") or cwd
    try:
        settings = json.loads((Path(root) / ".claude" / "settings.local.json").read_text())
    except (OSError, ValueError):
        return ""
    remote = settings.get("remote") if isinstance(settings, dict) else None
    return str(remote.get("defaultEnvironmentId") or "") if isinstance(remote, dict) else ""


def source_value(source: dict[str, str], key: str) -> str:
    """What the start named for *key*, else its `CLAUDE_CLOUD_*` variable."""
    return source.get(key) or os.environ.get(SOURCE_ENV[key], "").strip()


def resolve_source(cwd: str, source: dict[str, str] | None = None) -> dict[str, str]:
    """Fill in the session's repo URL, ref and environment id; raise when no repo is known.

    Explicit values win, then `CLAUDE_CLOUD_*`, then the git checkout at *cwd* (its
    `origin`, current branch and pinned environment): a caller that launches from a
    checkout works unchanged, and one with no checkout at all names the repo instead.
    """
    got = dict(source or {})
    for key in SOURCE_ENV:
        if value := source_value(got, key):
            got[key] = value
    if not got.get("remote_url") and (origin := _git(cwd, "remote", "get-url", "origin")):
        got["remote_url"] = origin
    if not got.get("remote_url"):
        raise RuntimeError(
            f"no repository for the cloud session: {cwd} has no git `origin` remote and the "
            "start named none. Give a remote_url (session/new _meta or CLAUDE_CLOUD_REMOTE_URL)."
        )
    got["remote_url"] = normalize_remote(got["remote_url"])
    if not got.get("ref"):
        if branch := _git(cwd, "symbolic-ref", "--short", "-q", "HEAD"):  # detached: no ref
            got["ref"] = branch
    if not got.get("environment_id") and (env := pinned_environment(cwd)):
        got["environment_id"] = env
    return got


def github_repo(remote_url: str) -> str | None:
    """`owner/name` of a github.com URL, else None."""
    match = re.fullmatch(r"https://github\.com/([^/]+/[^/]+)", remote_url)
    return match.group(1) if match else None


def control_event(request: dict) -> dict:
    request_id = f"{request['subtype']}-{uuid.uuid4()}"
    if request["subtype"] == "set_permission_mode":
        request_id += f"-{request['mode']}"  # the cloud's error reply does not name the mode
    return {"payload": {"type": "control_request", "request_id": request_id, "request": request}}


def creation_body(
    text: str,
    src: dict[str, str],
    model: str | None,
    effort: str | None,
    *,
    servers: Iterable[str] = (),
    legacy: bool = False,
) -> dict:
    """The create body: `/v1/code/sessions` (`config`), or `/v1/sessions` (`session_context`)."""
    git_source: dict = {"type": "git_repository", "url": src["remote_url"]}
    if src.get("ref"):
        git_source["revision"] = src["ref"]
    context: dict = {"sources": [git_source]}
    if model:
        context["model"] = model
    if effort or EFFORT:
        context["effort_level"] = effort or EFFORT
    branch = src.get("push_existing_branch") or src.get("push_branch")
    if branch and (repo := github_repo(src["remote_url"])):
        context["outcomes"] = [
            {
                "type": "git_repository",
                "git_info": {"type": "github", "repo": repo, "branches": [branch]},
            }
        ]
        if src.get("push_existing_branch"):
            context["reuse_outcome_branches"] = True
            git_source["allow_unrestricted_git_push"] = True
    # Mode and attribution are not config fields: the CLI sends them as first events.
    events = []
    if src.get("permission_mode") in PERMISSION_MODES:
        events.append(
            control_event({"subtype": "set_permission_mode", "mode": src["permission_mode"]})
        )
    settings: dict = json.loads(NO_ATTRIBUTION_SETTINGS)
    # No `settings["env"]`: the Sessions API rejects it (HTTP 400, #3417).
    events.append(control_event({"subtype": "apply_flag_settings", "settings": settings}))
    if servers:  # ahead of the prompt, so its first model call has their tools
        events.append(control_event(mcp_set_servers(servers)))
    events.append(
        {
            "payload": {
                "uuid": str(uuid.uuid4()),
                "session_id": "",
                "type": "user",
                "parent_tool_use_id": None,
                "message": {"role": "user", "content": text},
            }
        }
    )
    if legacy:  # `/v1/sessions` takes each event's content under `data`, typed `event`
        events = [{"type": "event", "data": event["payload"]} for event in events]
    body: dict = {"events": events}
    if src.get("environment_id"):
        body["environment_id"] = src["environment_id"]
    body["session_context" if legacy else "config"] = context
    return body


def create_cloud_session(
    text: str,
    cwd: str,
    model: str | None = None,
    effort: str | None = None,
    source: dict[str, str] | None = None,
    servers: Iterable[str] = (),
) -> str:
    """Create a cloud session whose first message is *text*; return its id.

    Posts straight to `POST /v1/code/sessions`, as the CLI does, with the repo as a git
    source the cloud VM clones itself: no local checkout, folder trust or terminal. On
    400, 404, 405 or 422 it retries on `POST /v1/sessions`. *source* names the repo (see
    `resolve_source`); what it leaves out comes from *cwd*'s checkout. *servers* names the
    MCP servers this bridge serves to the session.
    """
    src = resolve_source(cwd, source)
    doing = "could not create the cloud session"
    try:
        reply = call_api(
            "/v1/code/sessions", creation_body(text, src, model, effort, servers=servers)
        )
    except urllib.error.HTTPError as exc:
        if refusal := _capacity_refusal_from_http(exc):
            raise refusal from exc
        message = describe_api_error(exc, doing)  # reads the API's error body once
        if exc.code not in FALLBACK_STATUSES:
            raise RuntimeError(message) from exc
        log(f"POST /v1/code/sessions failed ({message}); trying /v1/sessions")
        both = f"{message}; the /v1/sessions retry also failed: "
        try:
            body = creation_body(text, src, model, effort, servers=servers, legacy=True)
            reply = call_api("/v1/sessions", body)
        except urllib.error.HTTPError as exc2:
            if refusal := _capacity_refusal_from_http(exc2):
                raise refusal from exc2
            raise RuntimeError(both + describe_api_error(exc2, "retry")) from exc2
        except (urllib.error.URLError, OSError, http.client.HTTPException) as exc2:
            raise RuntimeError(both + describe_api_error(exc2, "retry")) from exc2
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(describe_api_error(exc, doing)) from exc
    session_id = str(reply.get("id") or (reply.get("session") or {}).get("id") or "")
    if not SESSION_ID_RE.fullmatch(session_id):
        raise RuntimeError(f"the sessions API created no session id: {json.dumps(reply)[:300]}")
    return session_id


# A Stop, archive or delete can arrive while the sessions API is still creating the cloud
# session: there is no id to name yet, and Omnigent kills this bridge seconds later, whether
# or not the API has answered. So a serving bridge runs the create call in its own process,
# outside its process tree, which outlives that kill and delivers what was asked meanwhile.
CREATE_COMMAND = "--create"
# State-file key of what was asked of a cloud session while it was being created.
STOP_KEY = "stop:"
# One try a second: an interrupt the network drops is sent again.
STOP_ATTEMPTS = 30
_create_outside = False  # set by serve(); the self-check fakes the create call in-process


def create_outside(stop_token: str, **request: object) -> tuple[str, bool]:
    """:func:`create_cloud_session` in a detached process (:func:`run_create`).

    Returns the new session's id, and whether a stop asked for under *stop_token* was
    already delivered to it.
    """
    child = subprocess.Popen(
        [sys.executable, __file__, CREATE_COMMAND],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    out, err = child.communicate(json.dumps({**request, "stop_token": stop_token}))
    try:
        reply = json.loads(out)
    except ValueError:
        raise RuntimeError(f"could not create the cloud session: {err.strip()[-300:]}") from None
    sys.stderr.write(reply["log"])
    if "refused" in reply:
        raise RemoteCapacityRefused(reply["refused"], retry_after=reply["retry_after"])
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply["id"], reply["stopped"]


def deliver_stop(cloud_id: str, how: str) -> bool:
    """Interrupt *cloud_id*, and archive it too when its Omnigent session ended."""
    for _ in range(STOP_ATTEMPTS):
        try:
            interrupt(cloud_id)
            if how == "archive":
                archive(cloud_id)
            return True
        except (OSError, http.client.HTTPException, RuntimeError) as exc:
            log(f"stopping {cloud_id} failed, retrying: {exc}")
            time.sleep(1)
    return False


def run_create(stdin: io.TextIOBase) -> None:
    """Create the cloud session that *stdin* asks for, stop it if asked to, and reply."""
    request = json.load(stdin)
    # Reparented and in a session of its own, so ending the bridge's tree does not end it.
    if os.fork():
        os._exit(0)
    os.setsid()
    key = STOP_KEY + request.pop("stop_token")
    # Logs go back with the reply: writing them to a bridge that is gone would fail the call.
    logged = io.StringIO()
    with contextlib.redirect_stderr(logged):
        try:
            reply: dict = {"id": create_cloud_session(**request), "stopped": False}
        except RemoteCapacityRefused as exc:
            reply = {"refused": exc.detail, "retry_after": exc.retry_after}
        except Exception as exc:  # noqa: BLE001 — every failure goes back to the bridge
            reply = {"error": str(exc)}
        if how := recall().get(key):
            if "id" in reply:
                reply["stopped"] = deliver_stop(reply["id"], how)
            remember(key, None)
    with contextlib.suppress(OSError):  # the bridge may be gone
        print(json.dumps({**reply, "log": logged.getvalue()}), flush=True)


# Omnigent's host tools act on this machine, not the VM, which has its own shell and files.
HIDDEN_TOOL_PREFIX = "sys_os_"


# Taken to start an MCP child and to begin shutdown, so no child starts once the children
# to end have been counted.
_spawn_lock = threading.Lock()
_shutting_down = threading.Event()


class ShuttingDown(RuntimeError):
    """The bridge is leaving: no MCP server child may start."""


class CallCutShort(RuntimeError):
    """Letting the session go ended the server mid-call: nobody knows if the call took effect."""


class McpProxy:
    """A local MCP server, served to the cloud session as an SDK MCP server.

    A stdio server runs as a child of this bridge; an HTTP one (Omnigent's tool
    relay, already listening on this host) is called directly.

    The cloud CLI sends each MCP message as an ``mcp_message`` control request
    over the events API; the reply goes back the same way. So the server runs on
    this host, and the VM never needs a route to it.
    """

    def __init__(self, spec: dict) -> None:
        self.name = spec["name"]
        self.spec = spec
        self.proc: subprocess.Popen | None = None
        self.init_result: dict | None = None
        self.closed = False  # its session was let go: no child may start for it
        # ponytail: one request at a time; concurrent tool calls queue here.
        self.lock = threading.Lock()

    def handle(self, message: dict) -> dict:
        """Answer one MCP JSON-RPC message from the cloud CLI."""
        method, mid = message.get("method"), message.get("id")
        with self.lock:
            try:
                if self.closed:  # let go while this waited: the server may be dying already
                    raise ShuttingDown
                self._start()
            except (ShuttingDown, CallCutShort):
                if self.closed:
                    raise SessionDetached(f"{self.name} was let go") from None
                error = {"code": -32000, "message": "the bridge is shutting down"}
                return {"jsonrpc": "2.0", "id": mid, "error": error}
            if method == "initialize":
                # The proxy did the handshake once; a re-registered server reuses it.
                return {"jsonrpc": "2.0", "id": mid, "result": self.init_result}
            if mid is None:
                if method != "notifications/initialized":
                    self._write(message)
                return {"jsonrpc": "2.0", "result": {}}
            name = (message.get("params") or {}).get("name", "")
            if method == "tools/call" and name.startswith(HIDDEN_TOOL_PREFIX):
                error = {"code": -32602, "message": f"{name} is not available in a cloud session"}
                return {"jsonrpc": "2.0", "id": mid, "error": error}
            reply = self._call(message)
            if method == "tools/list" and "result" in reply:
                tools = reply["result"].get("tools") or []
                reply["result"]["tools"] = [
                    tool for tool in tools if not tool["name"].startswith(HIDDEN_TOOL_PREFIX)
                ]
            return reply

    def _initialize_message(self) -> dict:
        return {
            "jsonrpc": "2.0",
            "id": "bridge-init",
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "claude-cloud-acp", "version": "0"},
            },
        }

    def _start(self) -> None:
        if self.spec.get("type") == "http":
            if self.init_result is None:
                reply = self._call(self._initialize_message())
                if "error" in reply:
                    log(f"MCP server {self.name}: {reply['error'].get('message')}")
                self.init_result = reply.get("result")
            return
        if self.proc is not None and self.proc.poll() is None:
            return
        # os.environ already carries this session's OMNIGENT_SESSION_ID / OMNIGENT_SESSION_URL
        # (the ACP executor's clean_agent_env stamps them), so the local MCP proxy inherits them.
        env = {**os.environ, **{e["name"]: e["value"] for e in self.spec.get("env") or []}}
        with _spawn_lock:
            if _shutting_down.is_set() or self.closed:
                raise ShuttingDown
            self.proc = subprocess.Popen(
                [self.spec["command"], *self.spec.get("args", [])],
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                env=env,
                text=True,
            )
        reply = self._call(self._initialize_message())
        self.init_result = reply.get("result")
        self._write({"jsonrpc": "2.0", "method": "notifications/initialized"})
        log(f"MCP server {self.name} started")

    def _post(self, message: dict) -> bytes:
        headers = {h["name"]: h["value"] for h in self.spec.get("headers") or []}
        req = urllib.request.Request(
            self.spec["url"],
            data=json.dumps(message).encode(),
            headers={"Content-Type": "application/json", "Accept": "application/json", **headers},
        )
        # A loopback call: the host's HTTP proxy settings are for the cloud API.
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(req, timeout=MCP_HTTP_IDLE_S) as resp:
            return resp.read()

    def _write(self, message: dict) -> None:
        if self.spec.get("type") == "http":
            with contextlib.suppress(OSError, http.client.HTTPException):
                self._post(message)
            return
        self.proc.stdin.write(json.dumps(message) + "\n")
        self.proc.stdin.flush()

    def _call(self, message: dict) -> dict:
        if self.spec.get("type") == "http":
            try:
                # A long call's heartbeats are blank lines ahead of the JSON.
                return json.loads(self._post(message))
            except (OSError, http.client.HTTPException, ValueError) as exc:
                error = f"MCP server {self.name} did not answer ({exc}); the call's outcome is "
                return {
                    "jsonrpc": "2.0",
                    "id": message["id"],
                    "error": {"code": -32000, "message": error + "unknown"},
                }
        self._write(message)
        for line in self.proc.stdout:
            reply = json.loads(line)
            if reply.get("id") == message["id"] and "method" not in reply:
                return reply
        if self.closed:
            raise CallCutShort(self.name)
        return {
            "jsonrpc": "2.0",
            "id": message["id"],
            "error": {"code": -32000, "message": f"MCP server {self.name} exited"},
        }


def _answer_file(request_id: str) -> Path:
    name = hashlib.sha256(request_id.encode()).hexdigest()
    return STATE_FILE.parent / "answers" / f"{name}.json"


def once(request_id: str, message: dict, handle) -> dict:
    """Answer an MCP message, running a tool call at most once across bridges.

    A call's result is kept until the cloud session has it, and a day longer
    (:func:`forget_sent_answers`). A bridge that reads the same request again
    sends the kept result: the answer never got through, or that bridge listed
    the open requests before another bridge answered this one.
    When the earlier bridge stopped while the call ran, nobody knows
    whether it took effect, and the call fails saying so. Running it again could
    send a message or start a session twice.
    ponytail: the record is this machine's; a bridge on another host runs the call again.
    """
    if message.get("method") != "tools/call":
        return handle(message)  # handshakes and listings repeat safely
    record = _answer_file(request_id)
    record.parent.mkdir(parents=True, exist_ok=True)
    try:
        record.open("x").close()  # atomic: two bridges cannot both claim the call
    except FileExistsError:
        with contextlib.suppress(ValueError):  # empty or cut short: the call's fate is unknown
            return json.loads(record.read_text())
        error = {
            "code": -32000,
            "message": "the bridge restarted while this call ran: it may have taken effect, "
            "and its result is lost. Check before calling again.",
        }
        return {"jsonrpc": "2.0", "id": message.get("id"), "error": error}
    try:
        reply = handle(message)
    except SessionDetached:
        record.unlink(missing_ok=True)  # it never started: the session that takes over runs it
        raise
    with contextlib.suppress(OSError):  # unsaved, the claim stays and reads as unknown
        whole = record.with_suffix(".tmp")
        whole.write_text(json.dumps(reply))
        whole.replace(record)
    return reply


SENT_KEPT_S = 86400


def forget_sent_answers() -> None:
    """Drop the tool results the cloud session has had for a day.

    Only a bridge that listed the open requests before the answer arrived reads
    such a request again, and it does so within seconds.
    """
    for sent in (STATE_FILE.parent / "answers").glob("*.sent"):
        with contextlib.suppress(OSError):  # another bridge dropped it first
            if time.time() - sent.stat().st_mtime > SENT_KEPT_S:
                sent.with_suffix(".json").unlink(missing_ok=True)
                sent.unlink()


def deliver(session_id: str, request_id: str, response: dict) -> None:
    """Post a control response, through a network outage: the CLI waits for it."""
    delay = 1
    while True:
        try:
            return respond(session_id, request_id, response)
        except (OSError, http.client.HTTPException) as exc:
            if not unreachable(exc):
                raise
        time.sleep(delay)
        delay = min(delay * 2, RECONNECT_MAX_S)


def respond(session_id: str, request_id: str, response: dict) -> None:
    post_event(
        session_id,
        {
            "type": "control_response",
            "response": {"subtype": "success", "request_id": request_id, "response": response},
        },
    )


def mcp_set_servers(names: Iterable[str]) -> dict:
    """The control request that sets the session's MCP servers to this bridge's *names*."""
    servers = {name: {"type": "sdk", "name": name} for name in names}
    return {"subtype": "mcp_set_servers", "servers": servers}


def register_mcp(session_id: str, servers: dict[str, McpProxy]) -> tuple[int, bool]:
    """(Re)register *servers* in the cloud session, like :func:`post_active`.

    Removing them first makes the CLI connect afresh, so it handshakes with this
    bridge rather than one that has gone.
    """

    def request(names: Iterable[str]) -> dict:
        return {
            "type": "control_request",
            "request_id": str(uuid.uuid4()),
            "request": mcp_set_servers(names),
        }

    sent = post_active(session_id, request(()))
    post_event(session_id, request(servers))
    return sent


def ask_client(method: str, params: dict, timeout: float) -> dict:
    """Send Omnigent a JSON-RPC request and wait for its result; ``{}`` on error or timeout."""
    request_id = f"bridge-{uuid.uuid4().hex}"
    _replies[request_id] = queue.Queue()
    _asked_by[request_id] = params.get("sessionId", "")
    send({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params})
    try:
        return _replies[request_id].get(timeout=timeout).get("result") or {}
    except queue.Empty:
        return {}
    finally:
        del _replies[request_id], _asked_by[request_id]


def approve(s: Session, tool: str, tool_input: dict, call_id: str) -> bool:
    """Ask Omnigent whether a built-in tool may run: TOOL_CALL policy, then an approval card."""
    params = {
        "sessionId": s.acp_id,
        "toolCall": {
            "toolCallId": call_id,
            "title": tool,
            "rawInput": tool_input,
            # Policies match this name; Omnigent denies a call that has none.
            "_meta": {TOOL_NAME_META: tool},
        },
        "options": [
            {"optionId": "allow", "name": "Allow", "kind": "allow_once"},
            {"optionId": "reject", "name": "Reject", "kind": "reject_once"},
        ],
    }
    # ponytail: once-scoped only; "always allow" would need the CLI's updatedPermissions.
    outcome = ask_client("session/request_permission", params, APPROVAL_TIMEOUT_S).get("outcome")
    return (outcome or {}).get("optionId") == "allow"


def answer_control(s: Session, payload: dict) -> None:
    """Answer a control request the cloud CLI sent to this client.

    Once the session is let go the request stays open, for the session that takes over.
    """
    if s.detached.is_set():
        return
    request, request_id = _obj(payload.get("request")), payload.get("request_id")
    subtype = request.get("subtype")
    if subtype == "mcp_message" and (proxy := s.mcp.get(request.get("server_name", ""))):
        try:
            reply = once(request_id, _obj(request.get("message")), proxy.handle)
        except (SessionDetached, CallCutShort):
            return
        if s.detached.is_set():
            return
        deliver(s.cloud_id, request_id, {"mcp_response": reply})
        if (record := _answer_file(request_id)).exists():
            record.with_suffix(".sent").touch()  # delivered: kept one more day
    elif subtype == "can_use_tool":
        tool, tool_input = request.get("tool_name", ""), request.get("input") or {}
        # Omnigent applies its own policy when its relay runs an MCP tool. The
        # VM's built-ins ask here under the repo's `permissions.ask` rules and its
        # own sensitive-file check; approve() applies policy, then the session's mode.
        # An input that is no object cannot be shown to the policy, so it is not allowed.
        allowed = isinstance(tool_input, dict) and (
            any(tool.startswith(f"mcp__{name}__") for name in s.mcp)
            or approve(s, tool, tool_input, request.get("tool_use_id") or request_id)
        )
        if s.detached.is_set():
            return  # nobody decided
        if allowed:
            decision = {"behavior": "allow", "updatedInput": tool_input}
        else:
            decision = {"behavior": "deny", "message": f"{tool} is not approved by Omnigent"}
        deliver(s.cloud_id, request_id, decision)


# ── event mapping ──────────────────────────────────────────


def _text_of(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            _text_of(b.get("text", b.get("content", ""))) for b in content if isinstance(b, dict)
        )
    return ""


# The cloud CLI's tool that starts a sub-agent ("Task" before it was renamed).
SUBAGENT_TOOLS = frozenset({"Agent", "Task"})
# Names a permission request's tool for Omnigent (omnigent/inner/acp_executor.py).
TOOL_NAME_META = "omnigent/toolName"
# Omnigent's ACP sub-agent dialect (omnigent/inner/acp_bridge_subagents.py).
SUBAGENT_META = "omnigent/subagent"


# For a caller of :func:`to_updates` that follows one stream and has no :class:`Session`.
_open_subagents: dict[str, bool] = {}


def _subagent_end(call_id: str, ok: bool, summary: str) -> dict:
    """The update that ends a child session, for a call still open."""
    return {
        "sessionUpdate": "tool_call_update",
        "toolCallId": call_id,
        "status": "completed" if ok else "failed",
    } | _subagent({"event": "end", "id": call_id, "ok": ok, "summary": summary})


def _subagent(tag: dict) -> dict:
    return {"_meta": {SUBAGENT_META: tag}}


def _event_timestamp_seconds(payload: dict) -> float:
    """Parse an ISO-8601 timestamp from a cloud event payload, falling back to now."""
    raw = payload.get("timestamp")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        return float(raw)
    if isinstance(raw, str) and raw.strip():
        text = raw.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=UTC)
            return dt.timestamp()
        except ValueError:
            pass
    return time.time()


def _merge_meta(upd: dict, extra: dict) -> None:
    meta = upd.get("_meta")
    if isinstance(meta, dict):
        meta.update(extra)
    else:
        upd["_meta"] = dict(extra)


def mode_not_set(mode: str, reason: str) -> dict:
    """The agent message line for a start whose permission mode could not be set."""
    line = " ".join(f"[cloud] permission mode {mode} was not set: {reason}".split())
    return {
        "sessionUpdate": "agent_message_chunk",
        "content": {"type": "text", "text": f"{line}\n\n"},
    }


def to_updates(
    payload: dict, open_subagents: dict[str, bool] | None = None
) -> tuple[list[dict], bool]:
    """Map one cloud-session event payload to ACP updates; True ends the turn.

    *open_subagents* is the session's :attr:`Session.open_subagents`, kept up to date here.
    """
    if open_subagents is None:
        open_subagents = _open_subagents
    payload = _obj(payload)
    kind = payload.get("type")
    # Sub-agent steps carry the id of the Agent tool call that started them. Their
    # tool calls go to the sub-agent's child session; their text stays inline, labelled.
    parent = payload.get("parent_tool_use_id")
    sub = "[sub-agent] " if parent else ""
    if kind == "result" and not sub:
        # A helper still open when its turn ends is cut off, or runs on in the background,
        # whose result reaches the parent outside this stream: either way its row ends here.
        ended = dict(open_subagents)
        open_subagents.clear()
        return [
            _subagent_end(
                call_id,
                background,
                "Running in the background; its result goes to the parent."
                if background
                else "The turn ended before it finished.",
            )
            for call_id, background in ended.items()
        ], True
    if kind == "control_response":
        response = _obj(payload.get("response"))
        request_id = str(response.get("request_id") or "")
        refused = response.get("subtype") == "error"
        if refused and request_id.startswith("set_permission_mode-"):
            reason = str(response.get("error") or "no reason given")
            mode = request_id.rsplit("-", 1)[-1]  # an earlier bridge's id ends in its uuid
            return [mode_not_set(mode if mode in PERMISSION_MODES else "", reason)], False
    if kind == "system" and payload.get("subtype") == "task_notification":
        call_id = payload.get("tool_use_id")
        if call_id in open_subagents:
            del open_subagents[call_id]
            ok = payload.get("status") == "completed"
            return [_subagent_end(call_id, ok, str(payload.get("summary") or ""))], False
        return [], False
    if kind == "system" and payload.get("subtype") == "init" and payload.get("model"):
        return (
            [
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": f"[cloud] model: {payload['model']}\n"},
                }
            ],
            False,
        )
    if kind == "env_manager_log":
        data = payload.get("data")
        text = data if isinstance(data, str) else _obj(data).get("content")
        return (
            [
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": f"[cloud] {text}\n"},
                }
            ]
            if text
            else []
        ), False
    blocks = _obj(payload.get("message")).get("content")
    if not isinstance(blocks, list):
        return [], False
    updates: list[dict] = []
    event_ts = _event_timestamp_seconds(payload)
    for block in blocks:
        if isinstance(block, str) and kind == "assistant":
            block = {"type": "text", "text": block}
        block = _obj(block)
        btype = block.get("type")
        if kind == "assistant" and btype == "text" and isinstance(block.get("text"), str):
            if not block["text"]:
                continue
            updates.append(
                {
                    "sessionUpdate": "agent_thought_chunk" if sub else "agent_message_chunk",
                    "content": {"type": "text", "text": sub + block["text"]},
                }
            )
        elif kind == "assistant" and btype == "thinking" and block.get("thinking"):
            if not isinstance(block["thinking"], str):
                continue
            updates.append(
                {
                    "sessionUpdate": "agent_thought_chunk",
                    "content": {"type": "text", "text": block["thinking"]},
                }
            )
        elif kind == "assistant" and btype == "tool_use":
            call_id, name, tool_input = (
                block.get("id"),
                str(block.get("name")),
                block.get("input") or {},
            )
            if not isinstance(tool_input, dict):
                tool_input = {"input": tool_input}
            upd = {
                "sessionUpdate": "tool_call",
                "toolCallId": call_id,
                "title": sub + name,
                "kind": "other",
                "status": "in_progress",
                "rawInput": tool_input,
                "_meta": {"started_at": event_ts},
            }
            if parent:
                tag = {
                    "event": "tool",
                    "id": parent,
                    "callId": call_id,
                    "name": name,
                    "args": tool_input,
                }
                _merge_meta(upd, {SUBAGENT_META: tag})
            elif name in SUBAGENT_TOOLS and call_id:
                open_subagents[call_id] = bool(tool_input.get("run_in_background"))
                title = tool_input.get("description") or tool_input.get("subagent_type") or name
                # The server splits a child's title at its first colon, and "ui:" marks a
                # user-added row.
                title = str(title).replace(":", " -")
                tag = {
                    "event": "start",
                    "id": call_id,
                    "title": title,
                    "task": tool_input.get("prompt") or "",
                }
                _merge_meta(upd, {SUBAGENT_META: tag})
            updates.append(upd)
        elif kind == "user" and btype == "tool_result" and not parent:  # a sub-agent's has no card
            call_id, text = block.get("tool_use_id"), _text_of(block.get("content"))
            upd = {
                "sessionUpdate": "tool_call_update",
                "toolCallId": call_id,
                "status": "failed" if block.get("is_error") else "completed",
                "content": [{"type": "content", "content": {"type": "text", "text": text}}],
                "_meta": {"completed_at": event_ts},
            }
            if call_id in open_subagents and not open_subagents[call_id]:
                del open_subagents[call_id]
                tag = {
                    "event": "end",
                    "id": call_id,
                    "ok": not block.get("is_error"),
                    "summary": text,
                }
                _merge_meta(upd, {SUBAGENT_META: tag})
            updates.append(upd)
    return updates, False


# ── Usage ──────────────────────────────────────────────────


_TOKEN_FIELDS = (
    ("input_tokens", "inputTokens"),
    ("output_tokens", "outputTokens"),
    ("cache_read_input_tokens", "cachedReadTokens"),
    ("cache_creation_input_tokens", "cachedWriteTokens"),
)


# USD per token at the cheapest Claude rates (Haiku): a floor for what a turn cost when the
# model is unknown or has no rates of its own below.
_FLOOR_RATES = {
    "input_tokens": 1e-6,
    "output_tokens": 5e-6,
    "cache_read_input_tokens": 1e-7,
    "cache_creation_input_tokens": 1.25e-6,
}

# USD per token by (model family, major version) for the models whose rates are known. A
# known model is priced at its own rates, so a Sonnet 5 turn is neither floored at Haiku
# rates nor over-priced at the older Sonnet 4 rates.
_FAMILY_RATES: dict[tuple[str, int], dict[str, float]] = {
    ("opus", 5): {
        "input_tokens": 4e-6,
        "output_tokens": 2e-5,
        "cache_read_input_tokens": 2e-7,
        "cache_creation_input_tokens": 5e-6,
    },
    ("opus", 4): {
        "input_tokens": 5e-6,
        "output_tokens": 2.5e-5,
        "cache_read_input_tokens": 5e-7,
        "cache_creation_input_tokens": 6.25e-6,
    },
    ("sonnet", 5): {
        "input_tokens": 2e-6,
        "output_tokens": 1e-5,
        "cache_read_input_tokens": 2e-7,
        "cache_creation_input_tokens": 2.5e-6,
    },
    ("sonnet", 4): {
        "input_tokens": 3e-6,
        "output_tokens": 1.5e-5,
        "cache_read_input_tokens": 3e-7,
        "cache_creation_input_tokens": 3.75e-6,
    },
}
_FAMILY_RE = re.compile(r"(opus|sonnet)-(\d+)")


def _rates_for(model: str | None) -> dict[str, float]:
    """Per-token rates for ``model``, or the Haiku floor when they are not known."""
    match = _FAMILY_RE.search((model or "").lower())
    if match is None:
        return _FLOOR_RATES
    return _FAMILY_RATES.get((match.group(1), int(match.group(2))), _FLOOR_RATES)


class UsageTracker:
    """Turn the cloud stream's usage into one ACP ``usage`` object per turn.

    A ``result`` event carries the cloud CLI's cumulative usage and cost, so a turn's
    share is the growth since the previous ``result``. Window fill comes from the last
    top-level assistant message. Nothing is reported when the stream carries no usage.
    """

    def __init__(self) -> None:
        self.model: str | None = None
        self.context_tokens: int | None = None
        self.context_window: int | None = None
        self.seen: dict[str, float] = {}
        self.loaded = False  # ``seen`` holds the baseline a previous bridge saved
        self.turn: dict | None = None
        # Tokens the turn in progress has spent so far, from its assistant messages: the
        # stream carries cost only on the final ``result``, so a turn that dies before it
        # can report these tokens and a floor for their cost. A message streamed more than
        # once keeps its last usage; one already reported (or covered by a result) is skipped,
        # as is a replay of it by a later turn.
        self._by_id: dict[str, dict] = {}
        self._anonymous: list[dict] = []
        self._counted: set[str] = set()
        self._emitted_partial: dict[str, int] = {}
        self._emitted_floor: float = 0.0

    def begin_turn(self) -> None:
        """Forget what an earlier turn spent so far; a new turn starts from nothing."""
        self._by_id, self._anonymous = {}, []
        self._emitted_partial = {}
        self._emitted_floor = 0.0

    def note(self, payload: dict) -> None:
        kind = payload.get("type")
        if kind == "system" and payload.get("subtype") == "init" and payload.get("model"):
            self.model = str(payload["model"])
        elif kind == "assistant":
            message = _obj(payload.get("message"))
            usage = _obj(message.get("usage"))
            self._note_partial(message, usage)
            if payload.get("parent_tool_use_id"):
                return  # a helper's window is not the session's
            fill = sum(
                usage.get(key) or 0
                for key in (
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                )
                if isinstance(usage.get(key), int)
            )
            if fill > 0:
                self.context_tokens = fill
        elif kind == "result" and not payload.get("parent_tool_use_id"):
            self._note_result(payload)

    def _note_partial(self, message: dict, usage: dict) -> None:
        """Record one assistant message's usage in the turn's running spend."""
        message_id = message.get("id")
        if isinstance(message_id, str) and message_id:
            if message_id not in self._counted:
                self._by_id[message_id] = usage  # the last snapshot of a message wins
        else:
            self._anonymous.append(usage)

    def _partial_totals(self) -> dict[str, int]:
        totals: dict[str, int] = {}
        for usage in (*self._by_id.values(), *self._anonymous):
            for key, _ in _TOKEN_FIELDS:
                value = usage.get(key)
                if isinstance(value, int) and not isinstance(value, bool):
                    totals[key] = totals.get(key, 0) + value
        return totals

    def _close_partial(self) -> None:
        self._counted.update(self._by_id)
        self._by_id, self._anonymous = {}, []
        self._emitted_partial = {}
        self._emitted_floor = 0.0

    def take_live_update(self) -> dict | None:
        """Incremental ACP ``usage_update`` for newly observed mid-turn tokens, or ``None``."""
        partial = self._partial_totals()
        rates = _rates_for(self.model)
        delta: dict[str, int] = {}
        for key, acp_key in _TOKEN_FIELDS:
            cur = partial.get(key, 0)
            prev = self._emitted_partial.get(key, 0)
            diff = cur - prev
            if diff > 0:
                delta[acp_key] = diff
                self._emitted_partial[key] = cur
        if not delta:
            return None
        total_floor = round(sum(partial.get(key, 0) * rates[key] for key, _ in _TOKEN_FIELDS), 6)
        cost_delta = round(max(0.0, total_floor - self._emitted_floor), 6)
        self._emitted_floor = round(self._emitted_floor + cost_delta, 6)
        upd: dict = {"sessionUpdate": "usage_update", **delta}
        upd["totalTokens"] = delta.get("inputTokens", 0) + delta.get("outputTokens", 0)
        upd["costUsd"] = cost_delta
        if self.context_window:
            upd["size"] = self.context_window
        if self.context_tokens is not None:
            upd["contextTokens"] = self.context_tokens
        if self.model:
            upd["model"] = self.model
        return upd

    def take_partial(self) -> dict | None:
        """What a turn spent before it failed, once; ``None`` when no tokens were seen.

        The turn's final ``result`` never came, so the cloud's cumulative counters have not
        grown to include these tokens: they join the baseline now, and the next result's
        growth leaves them out. Cost is reported as a floor, the tokens at the cheapest
        Claude rates, so Omnigent books it as given rather than pricing the tokens again.
        The next result's cost growth holds this turn's real cost, so the floor is kept
        in ``seen["booked_estimate"]`` and taken off it there: the two add up to the real
        cost, counted once.
        """
        partial = self._partial_totals()
        self._close_partial()
        if not partial:
            return None
        out: dict = {}
        floor = 0.0
        rates = _rates_for(self.model)
        for key, acp_key in _TOKEN_FIELDS:
            if key in partial:
                out[acp_key] = partial[key]
                self.seen[key] = self.seen.get(key, 0) + partial[key]
                floor += partial[key] * rates[key]
        out["costUsd"] = round(floor, 6)
        self.seen["booked_estimate"] = self.seen.get("booked_estimate", 0) + out["costUsd"]
        out["totalTokens"] = out.get("inputTokens", 0) + out.get("outputTokens", 0)
        if self.context_tokens is not None:
            out["contextTokens"] = self.context_tokens
        if self.model:
            out["model"] = self.model
        return out

    def _note_result(self, payload: dict) -> None:
        self._close_partial()  # the result's growth covers them
        usage = payload.get("usage")
        by_model = payload.get("modelUsage")
        if isinstance(by_model, dict) and by_model:
            # The session's own model names the window; a helper model's bucket does not.
            main = by_model.get(self.model) if self.model else None
            if main is None and len(by_model) == 1:
                self.model, main = next(iter(by_model.items()))
            window = _obj(main).get("contextWindow")
            if isinstance(window, int) and window > 0:
                self.context_window = window
        totals: dict[str, float] = {}
        if isinstance(usage, dict):
            for key, _ in _TOKEN_FIELDS:
                if isinstance(usage.get(key), int):
                    totals[key] = usage[key]
        cost = payload.get("total_cost_usd")
        if isinstance(cost, (int, float)) and not isinstance(cost, bool):
            totals["cost"] = float(cost)
        if not totals:
            self.turn = None  # the stream carried no usage: unknown, not zero
            return
        out: dict = {}
        for key, acp_key in _TOKEN_FIELDS:
            if key in totals:
                out[acp_key] = _growth(totals[key], self.seen.get(key))
        if "cost" in totals:
            growth = _growth(totals["cost"], self.seen.get("cost"))
            # Less what a failed turn's report already booked of it.
            out["costUsd"] = round(max(0.0, growth - self.seen.get("booked_estimate", 0)), 6)
            self.seen["booked_estimate"] = 0
        self.seen.update(totals)
        if "inputTokens" in out or "outputTokens" in out:
            out["totalTokens"] = out.get("inputTokens", 0) + out.get("outputTokens", 0)
        if self.context_tokens is not None:
            out["contextTokens"] = self.context_tokens
        if self.model:
            out["model"] = self.model
        self.turn = out

    def load(self, cloud_id: str) -> None:
        """Take the baseline a previous bridge of this cloud session saved."""
        self.loaded = True
        with contextlib.suppress(ValueError, TypeError):
            saved = json.loads(recall().get(f"usage:{cloud_id}") or "{}")
            self.seen = {k: v for k, v in saved.items() if isinstance(v, (int, float))}

    def take(self) -> dict | None:
        """The usage of the turn just mirrored, once."""
        turn, self.turn = self.turn, None
        return turn


def _growth(total: float, before: float | None) -> float:
    """Growth of a cumulative counter; a counter that went down restarted."""
    return total if before is None or total < before else total - before


# ── ACP server ─────────────────────────────────────────────


class SessionDetached(RuntimeError):
    """Omnigent let this session go; its cloud session goes on without this bridge."""


class SessionStalled(RuntimeError):
    """No life for too long; *started* is whether the cloud session ever produced output."""

    def __init__(self, message: str, started: bool) -> None:
        super().__init__(message)
        self.started = started


class Session:
    def __init__(self, cwd: str, acp_id: str = "") -> None:
        self.cwd = cwd
        self.acp_id = acp_id
        # Repo, ref and environment the start named (see `source_from_meta`); {} = from cwd.
        self.source: dict[str, str] = {}
        self.cloud_id: str | None = None
        # Set once Omnigent let the session go while this bridge serves others.
        self.detached = threading.Event()
        # Sub-agent calls still running, mapped to whether they run in the background: a
        # foreground call's result ends its child session, a background one's notification does.
        self.open_subagents: dict[str, bool] = {}
        # The turn's own tool calls still without a result, by id, mapped to the tool's name. A
        # sub-agent's calls are not here: the call that started it is open while they run.
        self.open_tools: dict[str, str] = {}
        # When the stream last sent an event, for :meth:`waits_on_tool`.
        self.last_event_at = 0.0
        self.archived = False  # Omnigent ended the session and its cloud session was archived
        # Picked through ``session/set_model``; it applies when the cloud session is created.
        self.model: str | None = None
        # Picked through ``session/set_config_option``; applies at creation like the model.
        self.effort: str | None = None
        # The model the cloud session was created with ("" = account default); None if adopted.
        self.started_model: str | None = None
        # A pick already answered with the adopted-session note.
        self.noted_model: str | None = None
        # The effort the cloud session was created with ("" = default); None if adopted.
        self.started_effort: str | None = None
        # The mode asked for at creation that the bridge does not send; "" when none.
        self.unsent_mode = ""
        # Control request ids already dispatched to answer_control by this session.
        self.dispatched_controls: set[str] = set()
        # system:init keys already checked for permission_mode re-application.
        self.seen_init_keys: set[tuple[object, ...]] = set()
        # True once the worker refused set_permission_mode, so we never loop.
        self.permission_mode_refused = False
        self.mcp: dict[str, McpProxy] = {}
        self.usage = UsageTracker()
        self.events: queue.Queue[dict] = queue.Queue()
        self.reader: threading.Thread | None = None
        self._reader_stop: threading.Event | None = None
        # Events the turns since the last completed one took off the queue. Omnigent
        # drops what a failed turn showed, so its retry in this bridge shows them again.
        self.taken: list[dict] = []
        # Control requests being answered: the cloud sends nothing while it waits on one.
        self.answering: set[str] = set()
        # Why the stream's last connection failed; None while it delivers.
        self.stream_error: Exception | None = None
        self.cancelled = threading.Event()
        # Set while the cloud session is being created: names what is asked of it meanwhile.
        self.creating = ""
        self.ended = False  # Omnigent archived or deleted the session
        self.running = False
        self.interrupted = False
        # A turn of this bridge that carried the marker has completed.
        self.marked = False
        # The last ``result`` mirrored; recorded as seen once Omnigent has the turn.
        self.mirrored = 0
        # The last event sequence number mirrored in the active turn (even before ``result``).
        self.last_seq = 0
        # This bridge's last turn was mirrored to its end, so the cloud session is idle.
        self.caught_up = False
        self.lock = threading.RLock()  # re-entered by the SIGTERM handler
        # The cloud session was created by this bridge for the turn that is running.
        self.created_here = False
        # The cloud session has sent model output (not only setup logs).
        self.progressed = False
        # The cloud session's last setup log line, for an error about a start that stalls.
        self.setup_note = ""
        # State-file key of the first prompt the cloud session was recorded under.
        self.first_key: str | None = None
        # The Omnigent message the running prompt delivers; "" for one without.
        self.item_id = ""
        # The Omnigent session the prompts come from; "" when Omnigent does not say.
        self.conversation = ""

    def reset_unstarted(self) -> None:
        """Drop an unstarted cloud session so a fresh creation attempt can reuse this Session."""
        if self._reader_stop is not None:
            self._reader_stop.set()
            self._reader_stop = None
        self.reader = None
        self.cloud_id = None
        self.created_here = False
        self.progressed = False
        self.setup_note = ""
        self.first_key = None
        self.stream_error = None
        self.taken.clear()
        self.events = queue.Queue()
        self.open_subagents.clear()
        self.open_tools.clear()
        self.answering.clear()
        self.dispatched_controls.clear()
        self.seen_init_keys.clear()
        self.permission_mode_refused = False
        self.marked = False
        self.mirrored = 0
        self.last_seq = 0
        self.caught_up = False
        self.unsent_mode = ""
        self.started_model = None
        self.started_effort = None

    def follow(self, after: int, settled: frozenset[str] = frozenset()) -> None:
        """Read the cloud session's stream from *after* for the rest of the bridge's life.

        Control requests are answered as they arrive, between turns too: the CLI
        handshakes with MCP servers whenever it (re)connects, and gives up quickly.
        Those in *settled* were dealt with before this bridge came, so a stream read
        from the past does not run their tool calls again.
        Every event also goes to :attr:`events` for the running turn.
        """
        if self.reader is not None:
            return
        stop = threading.Event()
        self._reader_stop = stop
        cloud_id = self.cloud_id
        events_q = self.events

        def read() -> None:
            for event in stream_events(cloud_id, after):
                if self.detached.is_set() or stop.is_set():
                    return
                if isinstance(event, Exception):
                    if not stop.is_set():
                        self.stream_error = event
                    continue
                if not stop.is_set():
                    self.stream_error = None
                payload = _obj((event or {}).get("payload"))
                try:
                    asks = (
                        payload.get("type") == "control_request"
                        and payload.get("request_id") not in settled
                    )
                except TypeError as exc:  # a request id that cannot be looked up
                    _skip_event(payload, exc)
                    asks = False
                if asks:
                    # Off the reader: a tool call can outlast the CLI's wait for other events.
                    self.dispatch_control(payload)
                if event is not None and not stop.is_set():
                    events_q.put(event)

        self.reader = threading.Thread(target=read, daemon=True)
        self.reader.start()

    def dispatch_control(self, payload: dict) -> bool:
        """Answer *payload* once per session on a daemon thread, off the reader thread."""
        if self.detached.is_set():
            return False
        req_id = str(payload.get("request_id") or "")
        with self.lock:
            if req_id and req_id in self.dispatched_controls:
                return False
            if req_id:
                self.dispatched_controls.add(req_id)
                self.answering.add(req_id)
        threading.Thread(target=self._run_answer, args=(req_id, payload), daemon=True).start()
        return True

    def _run_answer(self, req_id: str, payload: dict) -> None:
        key = req_id or str(uuid.uuid4())
        self.answering.add(key)
        try:
            answer_control(self, payload)
        finally:
            self.answering.discard(key)

    def answer(self, payload: dict) -> None:
        self._run_answer(str(payload.get("request_id") or ""), payload)

    @property
    def offline(self) -> bool:
        """The network is away: the cloud session cannot be reached, and keeps running."""
        return self.stream_error is not None and unreachable(self.stream_error)

    def note_tools(self, payload: dict) -> None:
        """Keep :attr:`open_tools` up to date with one stream event."""
        self.last_event_at = time.monotonic()
        if payload.get("parent_tool_use_id"):
            return
        kind = payload.get("type")
        if kind == "result" or self.interrupted:
            self.open_tools.clear()
            return
        blocks = _obj(payload.get("message")).get("content")
        for block in map(_obj, blocks if isinstance(blocks, list) else []):
            if kind == "assistant" and block.get("type") == "tool_use" and block.get("id"):
                self.open_tools[block["id"]] = str(block.get("name"))
            elif kind == "user" and block.get("type") == "tool_result":
                self.open_tools.pop(block.get("tool_use_id"), None)

    def waits_on_tool(self) -> bool:
        """A tool call is open, and the stream was not silent for longer than one may take."""
        silent = time.monotonic() - self.last_event_at
        return bool(self.open_tools) and silent <= TOOL_STALL_TIMEOUT_S

    def events_while_alive(self) -> Iterator[dict | None]:
        """Yield the session's events, and None each quiet second, while it shows life.

        Life is an event, or a control request still being answered. After
        STALL_TIMEOUT_S that the session could be reached and showed neither, raise:
        it has stopped progressing. While a tool call is open the limit is
        TOOL_STALL_TIMEOUT_S, since a long call may send nothing before its result. Time this
        host slept or had no network is not counted, because the session works on without it
        and the stream catches up.
        """
        quiet, last = 0.0, time.monotonic()
        while True:
            self.check_attached()
            first_turn = self.created_here and not self.progressed
            tools = {} if first_turn else dict(self.open_tools)
            if first_turn:
                limit = min(FIRST_TURN_TIMEOUT_S, STALL_TIMEOUT_S)
            else:
                limit = TOOL_STALL_TIMEOUT_S if tools else STALL_TIMEOUT_S
            try:
                event = self.events.get(timeout=1)
            except queue.Empty:
                now = time.monotonic()
                quiet, last = quiet + min(now - last, STALL_STEP_S), now
                if self.answering or self.offline:
                    quiet = 0.0
                elif quiet > limit:
                    why = f" (the stream fails: {self.stream_error})" if self.stream_error else ""
                    if first_turn:
                        setup = (
                            f"; last setup output: {self.setup_note}" if self.setup_note else ""
                        )
                        raise SessionStalled(
                            f"cloud session https://claude.ai/code/{self.cloud_id} sent no "
                            f"output for {limit:.0f}s after its first prompt{why}{setup}; "
                            "the next message starts a new cloud session",
                            started=False,
                        ) from None
                    waited = ", ".join(f"{name} ({call})" for call, name in tools.items())
                    waited = f" with open tool call(s) {waited}" if waited else ""
                    raise SessionStalled(
                        f"cloud session https://claude.ai/code/{self.cloud_id} made no progress "
                        f"for {limit:.0f}s{waited}{why}; it is left as it is, and the next "
                        "message continues it",
                        started=self.progressed,
                    ) from None
                yield None
                continue
            quiet, last = 0.0, time.monotonic()
            payload = _obj((event or {}).get("payload"))
            try:
                self.note_tools(payload)
            except Exception as exc:  # noqa: BLE001 — one bad event must not end the turn
                _skip_event(payload, exc)
            if payload.get("type") == "assistant":
                self.progressed = True
            elif payload.get("type") == "env_manager_log":
                data = payload.get("data")
                note = data if isinstance(data, str) else _obj(data).get("content")
                self.setup_note = str(note or "")[-300:]
            if first_turn and payload.get("type") != "result":
                if refusal := _capacity_refusal_from_payload(payload):
                    raise refusal
            yield event

    def check_attached(self) -> None:
        """Raise once the session was let go, so its turn stops here and goes on in the cloud."""
        if self.detached.is_set():
            raise SessionDetached(f"{self.acp_id} was detached")

    def cancel(self, first: bool | None = None) -> None:
        """Interrupt the running cloud turn, once. Only ``session/cancel`` leads here.

        Sent right away, not on the next poll: Omnigent terminates the bridge
        straight after ``session/cancel``.
        """
        if first is None:
            first = not self.cancelled.is_set()
        self.cancelled.set()
        self.note_stop()
        with self.lock:
            if self.running and self.cloud_id and not self.interrupted:
                try:
                    interrupt(self.cloud_id)
                except (OSError, http.client.HTTPException, RuntimeError) as exc:
                    # The turn's loop calls again each second until it gets through.
                    if first:
                        log(f"interrupt of {self.cloud_id} not delivered, retrying: {exc}")
                    return
                log(f"interrupted {self.cloud_id}")
                # Only once delivered: a SIGTERM during the POST aborts it, and
                # the handler re-entering here sends it again.
                self.interrupted = True
                self.open_tools.clear()  # a stopped turn waits for no tool

    def note_stop(self) -> None:
        """Write down a stop that has no cloud session to go to yet (:func:`run_create`)."""
        if token := self.creating:
            remember(STOP_KEY + token, "archive" if self.ended else "interrupt")

    def note_interrupted_seen(self) -> None:
        """Record the last event seen so a cancelled turn is not replayed after leaving."""
        seq = max(self.mirrored, self.last_seq)
        if self.interrupted and self.running and self.cloud_id and seq:
            with contextlib.suppress(OSError):
                remember(f"seen:{self.cloud_id}", str(seq))


SESSIONS: dict[str, Session] = {}


def remember(key: str, cloud_id: str | None) -> None:
    """Record *key*'s cloud session; None forgets it."""
    remember_all({key: cloud_id})


def remember_all(records: dict[str, str | None], obsolete: str = "") -> None:
    """Record all of *records* in one write, which drops the other prompts of the cloud
    session *obsolete* names: only its latest one can still be picked up."""
    STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
    # The bridges of other Omnigent sessions write the same file.
    with STATE_FILE.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        known = recall()
        if obsolete:
            for key in [k for k in known if k.startswith(PROMPT_KEY)]:
                if json.loads(known[key])["cloud"] == obsolete:
                    del known[key]
        for key, value in records.items():
            if value is None:
                known.pop(key, None)
            else:
                known[key] = value
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(known))
        tmp.replace(STATE_FILE)


def recall() -> dict[str, str]:
    try:
        return json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        return {}


# State-file key of a prompt, before the id of the Omnigent message it delivers.
PROMPT_KEY = "prompt:"
_posting = 0  # posts under way whose record is not written yet
# Never closed: closing any handle on a file drops this process's locks on it.
_posting_file: io.TextIOWrapper | None = None


def recall_prompt(item_id: str) -> dict | None:
    """What :func:`remember_prompt` recorded. Omnigent sends a prompt again when the bridge
    died under its turn, and this is how the next bridge knows it."""
    saved = recall().get(PROMPT_KEY + item_id) if item_id else None
    return json.loads(saved) if saved else None


def remember_prompt(item_id: str, record: dict, also: dict[str, str] | None = None) -> None:
    """Record a prompt, and in the same write whatever *also* its post settles.

    ``cloud`` is its cloud session; ``announced`` whether its turn started with the marker
    line; ``behind`` the message whose turn was shown before this one was posted, if any;
    ``after`` its own sequence number, once posted; ``usage`` the baseline it started from.
    """
    records: dict[str, str | None] = {**(also or {})}
    if item_id:
        records[PROMPT_KEY + item_id] = json.dumps(record)
    if records:
        remember_all(records, obsolete=record["cloud"] if item_id else "")


@contextlib.contextmanager
def posting(item_id: str) -> Iterator[None]:
    """Hold *item_id* from the look at its record to the record of its post.

    A bridge whose worker died may still be posting the prompt that the next bridge was
    given; that one waits here, and then finds the record. The kernel frees the lock of a
    bridge that is killed. ponytail: one killed between the cloud's answer to a post and its
    record leaves none, and the prompt is posted again; closing that takes an id the cloud
    itself refuses to take twice.
    """
    global _posting, _posting_file
    with _lifecycle:
        _posting += 1
        if _posting_file is None:
            STATE_FILE.parent.mkdir(parents=True, exist_ok=True)
            _posting_file = STATE_FILE.with_suffix(".posting").open("a")
    # One byte of the file per prompt, so that prompts do not wait on each other.
    byte = int(hashlib.sha256(item_id.encode()).hexdigest()[:12], 16)
    try:
        if item_id:
            fcntl.lockf(_posting_file, fcntl.LOCK_EX, 1, byte)
        yield
    finally:
        if item_id:
            fcntl.lockf(_posting_file, fcntl.LOCK_UN, 1, byte)
        with _lifecycle:
            _posting -= 1


def session_for(acp_id: str) -> Session:
    """The live session, or one rebuilt from the state file after a respawn."""
    if acp_id not in SESSIONS:
        cloud_id = recall().get(acp_id)
        if cloud_id is None:
            raise RuntimeError(f"unknown ACP session {acp_id}")
        log(f"re-attaching {acp_id} to {cloud_id} after a respawn")
        SESSIONS[acp_id] = Session(os.getcwd(), acp_id)
        SESSIONS[acp_id].cloud_id = cloud_id
    return SESSIONS[acp_id]


def forget_unstarted(s: Session) -> None:
    """Drop the records that would send the next start of this prompt to *s*'s cloud session."""
    for key in (s.acp_id, s.first_key):
        # Only a record that still names this cloud session: another one may own the key.
        if key and recall().get(key) == s.cloud_id:
            remember(key, None)
    remember(f"seen:{s.cloud_id}", None)
    if (record := recall_prompt(s.item_id)) and record["cloud"] == s.cloud_id:
        remember(PROMPT_KEY + s.item_id, None)


def prompt_text(blocks: list[dict]) -> str:
    return "\n\n".join(b.get("text", "") for b in blocks if b.get("type") == "text").strip()


def first_prompt_key(cwd: str, text: str, conversation: str = "") -> str:
    """*conversation* keeps two sessions that start alike apart, when Omnigent names it."""
    start = "\0".join([cwd, text, *([conversation] if conversation else [])])
    return "first:" + hashlib.sha256(start.encode()).hexdigest()


def replayed_first_prompts(replay: str) -> list[str]:
    """Each fresh prompt that can have started the cloud session of *replay*'s transcript.

    That is any injected system prompt and the first user message, as :func:`prompt_text`
    gave it. After messages the cloud session did not get, such as a model picked before the
    first turn, it is instead a replay of those with a later user message. Each bridge marks
    its turns until one completes, so a replay without a marker holds no bridge turn and each
    message ends at the next ``user: `` line. Lines of other roles come from another harness,
    and then the replay matches nothing.
    ponytail: a first message with a ``user: `` line of its own is ambiguous; one
    that is cut there matches only a session whose whole first message was the cut part.
    """
    head, found, history = replay.partition(REPLAY_HEAD)
    history = history.rsplit(REPLAY_TAIL, 1)[0]
    if not found or re.search(r"\n(?:assistant|system|developer|tool): ", history):
        return []
    next_message = "\nuser: "
    said = history.removesuffix("\n\n").split(next_message)
    later = [
        f"{REPLAY_HEAD}{next_message.join(said[:n])}\n\n{REPLAY_TAIL}{said[n]}"
        for n in range(1, len(said))
    ]
    return [(head + prompt).strip() for prompt in (said[0], *later)]


def recall_first_prompt(cwd: str, replay: str, conversation: str = "") -> str | None:
    """The cloud session this bridge created for the Omnigent session *replay* comes from.

    An older Omnigent did not always name the session. A key without it can be another
    session's, so it counts only while Omnigent has no turn of its cloud session: after one,
    the replay has the marker.
    """
    known, prompts = recall(), replayed_first_prompts(replay)
    for prompt in prompts:
        if found := known.get(first_prompt_key(cwd, prompt, conversation)):
            return found
    for prompt in prompts if conversation else []:
        found = known.get(first_prompt_key(cwd, prompt))
        if found and known.get(f"seen:{found}") == "0":
            return found
    return None


def split_replay(text: str, cwd: str, conversation: str = "") -> tuple[str | None, str]:
    """Return the cloud session a replayed transcript belongs to, and the message to send.

    That is the session its marker names or, when the turn that would have
    left the marker failed, the one created for its first message. Without
    either the text is a fresh request and goes out whole. With one, the cloud
    session already holds the conversation, so only the latest user message is sent.
    """
    known = recall()
    ids = [cid for cid in MARKER_RE.findall(text) if not known.get(f"abandoned:{cid}")]
    cloud_id = ids[-1] if ids else recall_first_prompt(cwd, text, conversation)
    return cloud_id, text if cloud_id is None else latest_message(text)


def latest_message(text: str) -> str:
    """The message to send from a replayed transcript, or from a message with a marker."""
    latest = text.rsplit(REPLAY_TAIL, 1)[-1] if REPLAY_TAIL in text else text
    return "\n".join(line for line in latest.splitlines() if MARKER not in line).strip()


def same_message(posted: str, text: str, prompt: str) -> bool:
    """Whether the cloud session got *text* as *posted*: sent again, it would run twice.

    *prompt* is what Omnigent sent this bridge. The first message of an Omnigent
    session was posted with what Omnigent put before it, and
    :func:`replayed_first_prompts` restores that from a replayed *prompt*.
    ponytail: a first message that was itself a replayed transcript (a session
    moved here from another harness) is not recognized, and is sent again.
    """
    posted, text = posted.strip(), text.strip()
    if not text or posted == text:
        return bool(text)
    history = prompt.partition(REPLAY_HEAD)[2].rsplit(REPLAY_TAIL, 1)[0]
    is_first = history.split("\nuser: ", 1)[0].strip() == text
    return is_first and [posted] == replayed_first_prompts(prompt)[:1]


def stored_through(events: list[dict], first: int, prompt: str, own: str) -> int:
    """The last of *events* after message *first* whose text Omnigent already has; 0 for none.

    A turn that failed keeps what it said before its last tool call, and a bridge can die
    between a turn's response and its ``seen:`` record. What is stored of the turns that are
    behind is where the transcript replayed in *prompt* ends. Text that does not match it, as
    in a transcript that was compacted, is shown again: twice beats lost. The transcript ends
    before the message it was replayed for, *own*, so it has nothing of that one's turn.
    """
    _, found, history = prompt.partition(REPLAY_HEAD)
    if not found:
        return 0
    history = "user: " + history.rsplit(REPLAY_TAIL, 1)[0]
    entries = re.split(r"\n(?=(?:user|assistant|system|developer|tool): )", history)
    payloads = {int(e["sequence_num"]): _obj(e.get("payload")) for e in events}
    asked = _text_of(_obj(payloads.get(first, {}).get("message")).get("content")).strip()
    if own and asked == own.strip():
        return 0
    # Only from that message on, since an earlier turn may have ended on the same words. It is
    # not there when Omnigent did not store it, or put more before it (the first message).
    at = [n for n, entry in enumerate(entries) if entry.strip() == f"user: {asked}"]
    kept = [
        e.removeprefix("assistant: ")
        for e in entries[at[-1] if at else 0 :]
        if e.startswith("assistant: ")
    ]
    # Without spaces: the pieces are joined differently on the two sides.
    have = "".join(MARKER_RE.sub("", "".join(kept)).split())
    said, through = "", 0
    for seq in sorted(seq for seq in payloads if seq > first):
        if payloads[seq].get("type") == "assistant":
            updates, _ = _mapped(payloads[seq], {})
            said += "".join("".join(map(_shown_text, updates)).split())
            if said and have.endswith(said):
                through = seq
    return through


def _mapped(payload: dict, open_subagents: dict[str, bool]) -> tuple[list[dict], bool]:
    """:func:`to_updates`, skipping an event it cannot map; a turn's result still ends it."""
    try:
        return to_updates(payload, open_subagents)
    except Exception as exc:  # noqa: BLE001 — a bad event must not poison the replay
        _skip_event(payload, exc)
        return [], payload.get("type") == "result" and not payload.get("parent_tool_use_id")


def _shown_text(upd: dict) -> str:
    """The text that *upd* adds to the transcript."""
    shown = upd["sessionUpdate"] == "agent_message_chunk"
    return upd["content"]["text"] if shown else ""


class Backlog(NamedTuple):
    """The turns Omnigent never got; see :func:`backlog`."""

    messages: list[int]
    same: bool
    settled: frozenset[str]
    start: int
    stored: int


# Worker-to-client control request subtypes that answer_control() handles.
_ANSWERABLE_CONTROLS = frozenset({"can_use_tool", "mcp_message"})

# Session statuses where a sandbox may still be waiting on a pending control_request.
_LIVE_SESSION_STATUSES = frozenset({"running", "requires_action"})


def _session_status(cloud_id: str) -> str | None:
    """Return the cloud session's current ``session_status``, or ``None`` if unavailable.

    Uses ``/v1/sessions/{id}`` (not ``/v1/code/sessions/{id}``), which is the endpoint
    verified live to return ``session_status`` for ``cse_`` sessions.
    """
    path = f"/v1/sessions/{cloud_id}"
    try:
        reply = call_api(path)
    except (
        urllib.error.URLError,
        OSError,
        http.client.HTTPException,
        ValueError,
        RuntimeError,
    ) as exc:
        log(f"{cloud_id}: session status unavailable from {path}: {exc}")
        return None
    status = reply.get("session_status") if isinstance(reply, dict) else None
    if not isinstance(status, str):
        log(f"{cloud_id}: session status missing from {path}")
        return None
    return status


def _scan_controls(events: list[dict]) -> tuple[list[dict], frozenset[str], dict[str, int]]:
    """Return ``(pending_payloads, settled_ids, asked_seq_by_id)`` from cloud events."""
    asked: dict[object, tuple[int, dict]] = {}
    settled: set[object] = set()
    for event in sorted(events, key=lambda e: int(e["sequence_num"])):
        seq, payload = int(event["sequence_num"]), _obj(event.get("payload"))
        try:
            kind = payload.get("type")
            if kind == "control_request":
                asked[payload.get("request_id")] = (seq, payload)
            elif kind == "control_response":
                settled.add(_obj(payload.get("response")).get("request_id"))
            elif kind == "control_cancel_request":  # a new CLI drops what the old one asked
                settled.add(payload.get("request_id"))
            elif payload.get("parent_tool_use_id"):
                continue  # a sub-agent's step
            elif (
                kind == "result"
                or kind == "env_manager_log"
                or (
                    kind == "system"
                    and payload.get("subtype") in ("init", "turn_handoff_available")
                )
            ):
                settled |= asked.keys()  # a turn or sandbox epoch ended
        except Exception as exc:  # noqa: BLE001 — as in :func:`_mapped`
            _skip_event(payload, exc)
    pending = [
        payload
        for req_id, (_seq, payload) in asked.items()
        if req_id not in settled
        and isinstance(req_id, str)
        and req_id
        and _obj(payload.get("request")).get("subtype") in _ANSWERABLE_CONTROLS
    ]
    asked_seqs = {
        req_id: seq for req_id, (seq, _payload) in asked.items() if isinstance(req_id, str)
    }
    return pending, frozenset(s for s in settled if isinstance(s, str)), asked_seqs


def desired_permission_mode(s: Session) -> str:
    """Configured permission mode if it is one the bridge sends, else ``""``."""
    mode = source_value(s.source, "permission_mode")
    return mode if mode in PERMISSION_MODES else ""


def _init_key(payload: dict, seq: int) -> tuple[object, ...]:
    """Stable identity for one ``system:init`` event so we never re-apply twice for it."""
    epoch = payload.get("worker_epoch")
    init_uuid = payload.get("uuid")
    if epoch is not None or init_uuid:
        return (epoch, init_uuid)
    return ("seq", seq)


def _latest_init(events: list[dict]) -> tuple[int, dict] | None:
    """Return ``(seq, payload)`` for the newest ``system:init`` event in *events*, if any."""
    latest: tuple[int, dict] | None = None
    for event in events:
        payload = _obj(event.get("payload"))
        if payload.get("type") == "system" and payload.get("subtype") == "init":
            seq = int(event["sequence_num"])
            if latest is None or seq > latest[0]:
                latest = (seq, payload)
    return latest


def _permission_mode_refused(events: list[dict], mode: str = "") -> bool:
    """Whether ``set_permission_mode`` for *mode* (or any mode if empty) was refused."""
    for event in events:
        payload = _obj(event.get("payload"))
        if payload.get("type") != "control_response":
            continue
        response = _obj(payload.get("response"))
        request_id = str(response.get("request_id") or "")
        if response.get("subtype") == "error" and request_id.startswith("set_permission_mode-"):
            if not mode or request_id.endswith(f"-{mode}"):
                return True
    return False


def reapply_permission_mode(s: Session, init_payload: dict, seq: int) -> bool:
    """Re-send ``set_permission_mode`` when *init_payload* reports a different mode.

    Guards against duplicates (same ``worker_epoch``/``uuid`` or ``seq``) and
    stops after any refusal so a worker that rejects the mode never loops.
    Returns True when a ``set_permission_mode`` event was posted.
    """
    mode = desired_permission_mode(s)
    if not mode or not s.cloud_id or s.permission_mode_refused or s.detached.is_set():
        return False
    key = _init_key(init_payload, seq)
    if key in s.seen_init_keys:
        return False
    actual = init_payload.get("permissionMode")
    if not isinstance(actual, str) or actual == mode:
        s.seen_init_keys.add(key)
        return False
    req = control_event({"subtype": "set_permission_mode", "mode": mode})["payload"]
    try:
        post_event(s.cloud_id, req)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        log(f"{s.cloud_id}: failed to re-apply permission_mode {mode}: {exc}")
        return False
    s.seen_init_keys.add(key)
    log(f"{s.cloud_id}: re-applied permission_mode {mode} (init reported {actual})")
    return True


def backlog(
    s: Session,
    text: str,
    prompt: str,
    shown_from: int | None = None,
    *,
    events: list[dict] | None = None,
) -> Backlog | None:
    """What a bridge new to its cloud session mirrors before it sends *text*.

    A message is behind when Omnigent never got its turn: the turn still runs, or
    it ended after the bridge that sent it was gone. Several are when one bridge
    after another was. Returns those messages' sequence numbers, oldest first;
    whether the last is *text* itself (a retry, which sent again would run twice);
    the control requests already dealt with; where to read the stream from, which
    is earlier than the first message when a request from before it still waits
    for an answer; and :func:`stored_through`. None when nothing is behind.
    ponytail: without a ``seen:`` record (the session was created elsewhere), only the
    last message can be behind, and a finished turn only when its message is *text*.

    *shown_from* is the message a prompt that is picked up was mirrored from: it is behind,
    and so is whatever came after it.
    """
    if events is None:
        events, _ = fetch_events(s.cloud_id, None)
    messages: list[int] = []
    result = 0
    posted = ""
    for event in sorted(events, key=lambda e: int(e["sequence_num"])):
        seq, payload = int(event["sequence_num"]), _obj(event.get("payload"))
        try:
            kind = payload.get("type")
            if payload.get("parent_tool_use_id"):
                continue  # a sub-agent's step
            if kind == "result":
                result = seq
            elif kind == "user" and event.get("source", "client") == "client":
                content = _obj(payload.get("message")).get("content")
                # A tool result is a user event too, from the VM.
                if isinstance(content, str) or not any(
                    _obj(b).get("type") == "tool_result" for b in content or []
                ):
                    messages.append(seq)
                    if _text_of(content) != CONTINUE_PROMPT:  # it continues the message before
                        posted = _text_of(content)
        except Exception as exc:  # noqa: BLE001 — as in :func:`_mapped`
            _skip_event(payload, exc)
    _pending, settled, asked = _scan_controls(events)
    same = same_message(posted, text, prompt)
    seen = recall().get(f"seen:{s.cloud_id}")
    if shown_from is not None:
        behind = [shown_from, *(seq for seq in messages if seq > shown_from)]
    elif seen:
        behind = [seq for seq in messages if seq > int(seen)]
    else:
        behind = [seq for seq in messages[-1:] if result < seq or same]
    if not behind:
        return None
    waiting = [seq - 1 for request_id, seq in asked.items() if request_id not in settled]
    start = min([behind[0], *waiting])
    # A prompt with no item is the server's own, and not a message of the transcript.
    stored = stored_through(events, behind[0], prompt, text if s.item_id else "")
    return Backlog(behind, same, settled, start, stored)


def thought(acp_id: str, text: str, meta: dict | None = None) -> None:
    upd = {"sessionUpdate": "agent_thought_chunk", "content": {"type": "text", "text": text}}
    update(acp_id, upd | ({"_meta": meta} if meta else {}))


def update(acp_id: str, upd: dict) -> None:
    send(
        {
            "jsonrpc": "2.0",
            "method": "session/update",
            "params": {"sessionId": acp_id, "update": upd},
        }
    )


def run_turn(acp_id: str, text: str, item_id: str = "", conversation: str = "") -> str:
    if acp_id in _let_go:
        raise SessionDetached(f"{acp_id} was detached")
    s = session_for(acp_id)
    s.item_id, s.conversation = item_id, conversation
    if s.cloud_id and not s.usage.loaded:
        s.usage.load(s.cloud_id)
    s.interrupted = False
    s.usage.begin_turn()
    s.running = True
    turn_done = threading.Event()
    beat = threading.Thread(
        target=keepalive, args=(acp_id, turn_done), name="keepalive", daemon=True
    )
    beat.start()
    try:
        stop = _mirror_turn(acp_id, s, text)
        s.marked = True
        return stop
    except SessionDetached:
        raise
    except Exception as exc:
        s.caught_up = False  # the cloud turn may still run; the next turn looks first
        if isinstance(exc, SessionStalled) and not exc.started:
            # Never started: another start of the same prompt must not adopt it.
            forget_unstarted(s)
            fresh = SESSIONS[acp_id] = Session(s.cwd, acp_id)
            fresh.mcp, fresh.model, fresh.effort, fresh.source = s.mcp, s.model, s.effort, s.source
        # Omnigent drops a failed turn's output, marker included, so the error names it.
        if s.cloud_id and s.cloud_id not in str(exc):
            raise RuntimeError(
                f"{exc} (cloud session https://claude.ai/code/{s.cloud_id})"
            ) from exc
        raise
    finally:
        s.cancelled.clear()  # a cancel is for one turn; the reader clears a late one
        # Joined before the prompt's response goes out, so no update follows it.
        s.created_here = False  # only the turn that created the cloud session is a first turn
        turn_done.set()
        beat.join()
        s.running = False
        touch()


def announce(acp_id: str, s: Session) -> None:
    """Record the cloud session as soon as it exists, so a turn that fails still names it."""
    remember(acp_id, s.cloud_id)
    thought(acp_id, f"[cloud] https://claude.ai/code/{s.cloud_id}\n")
    # Lands in the transcript, so a restarted bridge finds the session.
    update(
        acp_id,
        {
            "sessionUpdate": "agent_message_chunk",
            "content": {"type": "text", "text": f"{MARKER}{s.cloud_id}\n\n"},
        },
    )
    if s.unsent_mode:
        update(acp_id, mode_not_set(s.unsent_mode, "the bridge does not send this mode"))


def _create(acp_id: str, s: Session, prompt: str) -> bool:
    """Start the cloud session with *prompt* as its own first prompt, and record it.

    True when the turn was stopped first, so that there is none to make.

    Never sent as a later message instead: the cloud shows that as another session's,
    not the user's, and the session may refuse it.
    """
    s.check_attached()
    extra = {"source": s.source} if s.source else {}
    if s.mcp:
        extra["servers"] = s.mcp
    # Named before the look at `cancelled`, so a stop from another thread is seen here or
    # written down there.
    s.creating = uuid.uuid4().hex
    try:
        if s.cancelled.is_set():
            return True
        if _create_outside:
            s.cloud_id, s.interrupted = create_outside(
                s.creating,
                text=prompt,
                cwd=s.cwd,
                model=s.model,
                effort=s.effort,
                source=s.source or None,
                servers=list(s.mcp),
            )
        else:
            s.cloud_id = create_cloud_session(prompt, s.cwd, s.model, s.effort, **extra)
    finally:
        s.creating = ""
    s.started_model = s.model or ""
    s.started_effort = s.effort or ""
    mode = source_value(s.source, "permission_mode")
    s.unsent_mode = "" if mode in PERMISSION_MODES else mode
    s.created_here, s.first_key = True, first_prompt_key(s.cwd, prompt, s.conversation)
    # Recorded first: nothing after it may lose the link to a session that exists,
    # nor that Omnigent has none of its turns yet.
    remember_prompt(
        s.item_id,
        {"cloud": s.cloud_id, "announced": True, "after": 0, "usage": s.usage.seen},
        {f"seen:{s.cloud_id}": "0", s.first_key: s.cloud_id},
    )
    log(f"created {s.cloud_id}")
    announce(acp_id, s)
    return False


def _sleep_retry(s: Session, delay: float) -> None:
    """Wait *delay* seconds before a capacity retry, waking early on cancel or detach."""
    s.check_attached()
    if delay > 0 and not s.cancelled.is_set():
        deadline = time.monotonic() + delay
        while True:
            s.check_attached()
            if s.cancelled.is_set():
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if s.cancelled.wait(min(remaining, 0.1)):
                return
    s.check_attached()


def _create_and_mirror(
    acp_id: str,
    s: Session,
    text: str,
    *,
    initial_refusal: RemoteCapacityRefused | None = None,
) -> str:
    """Create a cloud session and mirror its first turn, retrying remote capacity refusals."""
    retry_started_at: float | None = None
    max_retries = max(0, CAPACITY_RETRY_MAX_ATTEMPTS)
    attempt = 0
    while True:
        attempt += 1
        s.check_attached()
        try:
            if attempt == 1 and initial_refusal is not None:
                raise initial_refusal
            if s.cloud_id is None:
                with posting(s.item_id):
                    if _create(acp_id, s, text):
                        return "cancelled"
            s.follow(0)
            return _continued(acp_id, s, _mirror(acp_id, s, 0))
        except RemoteCapacityRefused as exc:
            abandoned = s.cloud_id
            if abandoned:
                forget_unstarted(s)
                remember(f"abandoned:{abandoned}", "1")
            s.reset_unstarted()
            if abandoned:
                try:
                    archive(abandoned)
                except Exception as arch_exc:  # noqa: BLE001 — best-effort cleanup before retry
                    log(
                        describe_api_error(
                            arch_exc, f"archiving refused cloud session {abandoned}"
                        )
                    )
                else:
                    log(f"archived refused {abandoned}")
            if s.cancelled.is_set():
                return "cancelled"
            if retry_started_at is None:
                retry_started_at = time.monotonic()
            remaining = CAPACITY_RETRY_BUDGET_S - (time.monotonic() - retry_started_at)
            delay = (
                _capacity_backoff_delay(attempt, remaining, exc.retry_after)
                if attempt <= max_retries
                else None
            )
            detail = exc.detail.rstrip(".")
            if delay is None:
                raise RuntimeError(
                    f"Claude Cloud remote concurrency/rate limit refused the session after "
                    f"{attempt} attempt(s): {detail}. Wait a few minutes or close idle "
                    "cloud sessions and try again."
                ) from exc
            log(
                f"{acp_id}: remote capacity refusal ({detail}); "
                f"retrying in {delay:.1f}s (retry {attempt}/{max_retries})"
            )
            thought(
                acp_id,
                f"[cloud] remote concurrency/rate limit ({detail}); "
                f"retrying in {delay:.1f}s ({attempt}/{max_retries})\n",
            )
            _sleep_retry(s, delay)
            if s.cancelled.is_set():
                return "cancelled"


def _mirror_turn(acp_id: str, s: Session, text: str) -> str:
    prompt, again, item_id = text, True, s.item_id
    if s.cloud_id is None:
        initial_refusal: RemoteCapacityRefused | None = None
        with posting(item_id):
            record = recall_prompt(item_id)
            s.cloud_id, text = split_replay(text, s.cwd, s.conversation)
            if record and record["cloud"] != s.cloud_id:
                s.cloud_id, text = record["cloud"], latest_message(text)
            if new := s.cloud_id is None:
                try:
                    if _create(acp_id, s, text):
                        return "cancelled"
                except RemoteCapacityRefused as exc:
                    initial_refusal = exc
        if new:
            return _create_and_mirror(acp_id, s, text, initial_refusal=initial_refusal)
        log(f"re-attaching to {s.cloud_id}")
        s.first_key = next(
            (k for k, v in recall().items() if k.startswith("first:") and v == s.cloud_id), None
        )
    else:
        record = recall_prompt(item_id)
    if s.caught_up:
        if record:
            # Omnigent has this turn: a session's first message can reach its runner twice.
            log(f"{s.cloud_id}: asked again for a message whose turn is over")
            return "end_turn"
        s.taken.clear()  # the last turn reached Omnigent
    if record:
        # What this turn spent is counted from where it started, whoever counted it before.
        s.usage.seen, s.usage.loaded = dict(record["usage"]), True
        s.created_here = record.get("after") == 0
    elif not s.usage.loaded:
        s.usage.load(s.cloud_id)
    if record["announced"] if record else not s.marked:
        # A new bridge, or one whose announcing turn failed and Omnigent dropped it.
        announce(acp_id, s)
    elif record:
        remember(acp_id, s.cloud_id)
    own = record.get("after") if record else None
    events: list[dict] | None = None
    try:
        if not s.caught_up:
            events, _ = fetch_events(s.cloud_id, None)
        if record and own is None and "behind" in record:
            # Its post may have got through without its record.
            posted = backlog(s, text, prompt, events=events)
            if posted and posted.same:
                own = record["after"] = posted.messages[-1]
                remember_prompt(item_id, record)
        shown_from = record.get("behind", own) if record else None
        behind = None if s.caught_up else backlog(s, text, prompt, shown_from, events=events)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(describe_api_error(exc, "could not reach the cloud session")) from exc
    pending: list[dict] = []
    settled: frozenset[str] = frozenset()
    asked: dict[str, int] = {}
    last_fetched = 0
    if events:
        last_fetched = max((int(e["sequence_num"]) for e in events), default=0)
        pending, settled, asked = _scan_controls(events)
        if pending:
            status = _session_status(s.cloud_id)
            if status is not None and status not in _LIVE_SESSION_STATUSES:
                log(
                    f"{s.cloud_id}: skipping {len(pending)} pending control request(s)"
                    f" because session_status is {status!r}"
                )
                skipped = frozenset(p["request_id"] for p in pending)
                settled |= skipped
                pending = []
                if behind:
                    behind_settled = behind.settled | skipped
                    waiting = [
                        seq - 1
                        for request_id, seq in asked.items()
                        if request_id not in behind_settled
                    ]
                    behind = behind._replace(
                        settled=behind_settled,
                        start=min([behind.messages[0], *waiting]),
                    )
        mode = desired_permission_mode(s)
        if mode and _permission_mode_refused(events, mode):
            s.permission_mode_refused = True
        if latest := _latest_init(events):
            reapply_permission_mode(s, latest[1], latest[0])
        for pending_payload in pending:
            s.dispatch_control(pending_payload)
    if not record:
        record = {
            "cloud": s.cloud_id,
            "announced": not s.marked,
            "usage": dict(s.usage.seen),
        }
        if behind:
            if behind.same:
                record["after"] = behind.messages[-1]
            if not behind.same or len(behind.messages) > 1:
                record["behind"] = behind.messages[0]
        remember_prompt(item_id, record)
    if behind:
        # Attach before sending: the cloud session did not stop when its bridge did,
        # nor when this bridge's last turn failed.
        after = behind.messages[0]
        same = after == own or (behind.same and own is None)
        # This prompt's own turn, when it was posted before, is mirrored below.
        earlier = [seq for seq in behind.messages if own is None or seq < own]
        log(f"{s.cloud_id}: mirroring from {after} before sending (same message: {same})")
        thought(
            acp_id,
            "[cloud] the session kept working without the bridge; showing what it did"
            + ("\n" if same else ", then sending this message\n"),
        )
        s.follow(behind.start, behind.settled)
        stop = _mirror(acp_id, s, after, behind.stored)
        while stop == "end_turn" and earlier and s.mirrored < earlier[-1]:
            # From the last end, not the next message: one answer can cover several.
            stop = _mirror(acp_id, s, s.mirrored, behind.stored)
        if stop == "cut off":
            if same:  # this message's one continuation
                text, again, item_id = CONTINUE_PROMPT, False, ""
        elif same or stop == "cancelled" or (own is not None and s.mirrored > own):
            return stop
    elif pending:
        # Answer and finish the open turn before registering MCP or posting,
        # otherwise mcp_set_servers({}) tears down an in-flight MCP call.
        follow_from = min(asked[p["request_id"]] for p in pending) - 1
        log(f"{s.cloud_id}: mirroring pending control turn from {follow_from} before sending")
        thought(acp_id, "[cloud] finishing a pending request before sending this message\n")
        s.follow(follow_from, settled)
        stop = _mirror(acp_id, s, follow_from, began=True)
        if stop == "cancelled":
            return stop
    check_model(acp_id, s)
    check_effort(s)
    try:
        after, unarchived = _post_once(s, text, item_id, record)
    except (urllib.error.URLError, OSError, http.client.HTTPException) as exc:
        raise RuntimeError(describe_api_error(exc, "could not resume the cloud session")) from exc
    if unarchived:
        thought(acp_id, "[cloud] unarchived the session; files from before the archive are gone\n")
    s.follow(min(last_fetched, after) if events else after, settled)
    return _continued(acp_id, s, _mirror(acp_id, s, after), again)


def _post_once(s: Session, text: str, item_id: str, record: dict) -> tuple[int, bool]:
    """:func:`_send` the prompt and record where it landed, unless another bridge did."""
    if not item_id:
        return _send(s, text)
    with posting(item_id):
        known = recall_prompt(item_id) or {}
        if known.get("after") is not None:
            return known["after"], False
        after, unarchived = _send(s, text)
        remember_prompt(item_id, {**record, "after": after})
    return after, unarchived


def _continued(acp_id: str, s: Session, stop: str, again: bool = True) -> str:
    """Ask a session whose turn was cut off to continue, once, and mirror that turn.

    *again* is false when the turn just mirrored was that one continuation.
    """
    if stop != "cut off":
        return stop
    if again:
        after, _ = _send(s, CONTINUE_PROMPT)
        stop = _mirror(acp_id, s, after)
    if stop == "cut off":
        # A sandbox that keeps restarting needs a person.
        raise RuntimeError("the cloud session's sandbox restarted mid-turn twice")
    return stop


# What a new CLI and the bridge exchange while no turn runs.
_NOT_TURN_LIFE = {
    "env_manager_log",
    "control_request",
    "control_response",
    "control_cancel_request",
}


def _mirror(
    acp_id: str,
    s: Session,
    after: int,
    stored: int = 0,
    began: bool = False,
) -> str:
    """Mirror the cloud session's events after *after* until its turn ends.

    A turn ends with a ``result``. One the cloud cut off has none: its sandbox was
    replaced mid-turn (it idled on a request to a host that was away), the new CLI
    announces itself and then waits for a message. That returns "cut off", once
    the session then stayed quiet for :data:`CUT_OFF_GRACE_S` seconds in a row
    with no answer of this host under way. Anything the turn itself sends after
    the new CLI's start (output, a tool's progress) shows it is alive.

    Events an earlier, failed turn of this bridge took come first. Text up to *stored* is
    left out, since the transcript has it. *began* is true when the open turn already
    produced output before *after* (for example, when re-attaching at a pending control
    request).
    """
    offline = False
    quiet = None  # quiet seconds since a new CLI announced itself
    again = len(s.taken)
    for n, event in enumerate(itertools.chain(list(s.taken), s.events_while_alive())):
        if s.cancelled.is_set():
            # A cancel that came before the session existed, or that the network
            # dropped. Keep mirroring after it: the interrupted turn still ends
            # with a ``result`` event.
            s.cancel()
        if s.offline != offline:
            offline = s.offline
            thought(
                acp_id,
                "[cloud] no network: the cloud session keeps running, reconnecting\n"
                if offline
                else "[cloud] reconnected\n",
            )
        if event is None:
            if quiet is not None:
                quiet = 0 if offline or s.answering else quiet + 1
                if quiet >= CUT_OFF_GRACE_S:
                    log(f"{s.cloud_id}: the sandbox restarted mid-turn; the turn was cut off")
                    s.open_tools.clear()  # their results died with the sandbox
                    thought(acp_id, "[cloud] the sandbox restarted and cut the turn off\n")
                    return "cut off"
            continue
        if n >= again:
            s.taken.append(event)
        seq = int(event["sequence_num"])
        if seq <= after:
            continue  # from before this turn's message
        s.last_seq = max(s.last_seq, seq)
        payload = _obj(event.get("payload"))
        kind = payload.get("type")
        if kind == "control_response":
            response = _obj(payload.get("response"))
            request_id = str(response.get("request_id") or "")
            mode = desired_permission_mode(s)
            if response.get("subtype") == "error" and request_id.startswith(
                "set_permission_mode-"
            ):
                if not mode or request_id.endswith(f"-{mode}"):
                    s.permission_mode_refused = True
        elif kind == "system" and payload.get("subtype") == "init":
            reapply_permission_mode(s, payload, seq)
        if kind == "assistant":
            began, quiet = True, None
        elif began and payload.get("subtype") == "turn_handoff_available":
            quiet = 0  # a CLI that starts before the turn does takes the message instead
        elif quiet is not None:
            is_status = kind == "system" and payload.get("subtype") == "status"
            quiet = 0 if str(kind) in _NOT_TURN_LIFE or is_status else None
        if s.cloud_id and not s.usage.loaded:  # adopted from the replay or the state file
            s.usage.load(s.cloud_id)
        try:
            s.usage.note(payload)
        except Exception as exc:  # noqa: BLE001 — as in :func:`_mapped`
            _skip_event(payload, exc)
        updates, done = _mapped(payload, s.open_subagents)
        for upd in updates:
            if int(event["sequence_num"]) > stored or not _shown_text(upd):
                update(acp_id, upd)
        if not done and (live_usage := s.usage.take_live_update()) is not None:
            update(acp_id, live_usage)
        if done:
            unstarted = s.created_here and not s.progressed and not s.interrupted
            if unstarted and payload.get("is_error"):
                if refusal := _capacity_refusal_from_payload(payload):
                    raise refusal
                _drop_failed_start(acp_id, s, payload)
            s.mirrored, s.caught_up = int(event["sequence_num"]), True
            return "cancelled" if s.interrupted else "end_turn"
    raise AssertionError("events_while_alive raises rather than ends")


def _drop_failed_start(acp_id: str, s: Session, result: dict) -> None:
    """A new session that errored before any model output, as on a failed setup script.

    The cloud says to start a new session, so the next message makes one.
    """
    errors = result.get("errors") or str(result.get("result") or "unknown error")
    errors = [str(e) for e in (errors if isinstance(errors, list) else [errors])]
    forget_unstarted(s)
    fresh = SESSIONS[acp_id] = Session(s.cwd, acp_id)
    fresh.mcp, fresh.model, fresh.effort, fresh.source = s.mcp, s.model, s.effort, s.source
    raise RuntimeError(f"cloud session setup failed: {'; '.join(errors)}")


def _send(s: Session, text: str) -> tuple[int, bool]:
    """Post the prompt, registering MCP servers first.

    Every time: a cloud session resumed in a new sandbox runs a new CLI without them.
    """
    s.check_attached()
    if not s.mcp:
        return send_message(s.cloud_id, text)
    sent = register_mcp(s.cloud_id, s.mcp)
    send_message(s.cloud_id, text)
    return sent


def new_session_result(acp_id: str) -> dict:
    """The ``session/new`` answer; the catalog makes Omnigent send ``session/set_model``."""
    models = [{"modelId": m, "name": m} for m in MODEL_ALIASES]
    effort = {
        "id": "effort",
        "name": "Effort",
        "type": "select",
        "currentValue": EFFORT or "",
        "options": [{"value": level, "name": level} for level in EFFORT_LEVELS],
    }
    return {
        "sessionId": acp_id,
        "models": {"availableModels": models},
        "configOptions": [effort],
    }


def set_model(params: dict) -> None:
    """Record Omnigent's pick. Omnigent's executor ignores a refusal here, so the turn refuses."""
    session_for(params["sessionId"]).model = params.get("modelId")


def set_effort(params: dict) -> None:
    """Record Omnigent's effort pick; refuse a level the cloud CLI does not take."""
    level = params.get("value")
    if level not in EFFORT_LEVELS:
        raise ValueError(
            f"effort {level!r} is not supported by Claude cloud sessions; "
            f"allowed levels: {', '.join(EFFORT_LEVELS)}"
        )
    session_for(params["sessionId"]).effort = level


def check_effort(s: Session) -> None:
    """Refuse a level the running cloud session can't take: the CLI fixes it at creation."""
    if not s.effort or s.started_effort is None or s.effort == (s.started_effort or EFFORT):
        return
    current = s.started_effort or EFFORT or "the account default"
    raise RuntimeError(
        f"this cloud session runs at effort {current}; "
        f"it cannot switch to {s.effort}. Start a new session for that effort."
    )


def check_model(acp_id: str, s: Session) -> None:
    """Refuse a pick the existing cloud session can't take: the CLI fixes the model at creation."""
    if not s.model or s.model in (s.started_model, s.noted_model):
        return
    if s.started_model is not None:
        raise RuntimeError(
            f"this cloud session runs on {s.started_model or 'the account default'}; "
            f"it cannot switch to {s.model}. Start a new session for that model."
        )
    # Adopted after a restart: its original model isn't recorded.
    thought(acp_id, "[cloud] resumed session keeps the model it started on\n")
    s.noted_model = s.model


def handle_accepted(msg: dict) -> None:
    try:
        handle_prompt(msg)
    finally:
        prompt_done()


def handle_prompt(msg: dict) -> None:
    params = msg.get("params") or {}
    try:
        meta = params.get("_meta") or {}
        stop = run_turn(
            params["sessionId"],
            prompt_text(params.get("prompt") or []),
            str(meta.get("ai.omnigent/inputItemId") or ""),
            str(meta.get("ai.omnigent/sessionId") or ""),
        )
        if _detaching(SESSIONS.get(params["sessionId"])):
            raise SessionDetached
        result: dict = {"stopReason": stop}
        tracker = session_for(params["sessionId"]).usage
        # A cancelled turn whose final result never came still reports what it spent.
        usage = tracker.take()
        if usage is None and stop == "cancelled":
            usage = tracker.take_partial()
        if usage is not None:
            result["usage"] = usage
            cloud_id = session_for(params["sessionId"]).cloud_id
            if cloud_id:
                remember(f"usage:{cloud_id}", json.dumps(tracker.seen))
            if tracker.context_window:
                update(
                    params["sessionId"],
                    {"sessionUpdate": "usage_update", "size": tracker.context_window},
                )
        if _detaching(SESSIONS.get(params["sessionId"])):
            raise SessionDetached
        send({"jsonrpc": "2.0", "id": msg["id"], "result": result})
    except SessionDetached:
        # Nobody has this turn's output, so nothing is recorded: the next session shows it.
        log(f"{params['sessionId']} was let go mid-turn; its cloud session keeps running")
        return
    except Exception as exc:  # noqa: BLE001 — every failure goes back to the client
        log(f"turn failed: {exc}")
        message = str(exc) or repr(exc)  # never a bare error: Omnigent shows only this
        error: dict = {"code": -32000, "message": message}
        # What the failed turn spent still counts: its tokens go with the error.
        session = SESSIONS.get(params.get("sessionId"))
        if session is not None and (partial := session.usage.take_partial()) is not None:
            error["data"] = {"usage": partial}
            if session.cloud_id:
                with contextlib.suppress(OSError):
                    remember(f"usage:{session.cloud_id}", json.dumps(session.usage.seen))
        send({"jsonrpc": "2.0", "id": msg["id"], "error": error})
        return
    # Only after the response: a bridge that dies before it leaves the turn
    # unseen, so a retry of its message mirrors it again and is not sent twice.
    session = SESSIONS.get(params["sessionId"])
    with contextlib.suppress(OSError):
        if session is not None and session.mirrored and not _detaching(session):
            remember(f"seen:{session.cloud_id}", str(session.mirrored))


_last_activity = time.monotonic()
# Taken to decide to leave and to accept a prompt, so no prompt is accepted once the
# decision is made, and none is dropped after it was accepted.
_lifecycle = threading.Lock()
_prompts_accepted = 0  # prompts read from Omnigent whose turn has not ended
_leaving = False
_parent_pid = 0


def _detaching(session: Session | None) -> bool:
    """Whether this bridge is leaving, its runner is gone, or *session* was detached."""
    return (
        session is None
        or _leaving
        or session.detached.is_set()
        or bool(_parent_pid and os.getppid() != _parent_pid)
    )


def touch() -> None:
    global _last_activity
    _last_activity = time.monotonic()


def accept_prompt() -> bool:
    """Count a prompt as taken, unless the bridge has decided to leave."""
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


def lifetime_over(parent_pid: int, now: float, last_activity: float | None = None) -> str | None:
    """Why this bridge should exit, or ``None``: its runner is gone, or it has been idle."""
    if os.getppid() != parent_pid:
        return "its runner exited"
    if (
        IDLE_EXIT_S > 0
        and not _prompts_accepted
        and not any(s.running for s in list(SESSIONS.values()))
    ):
        if now - (_last_activity if last_activity is None else last_activity) >= IDLE_EXIT_S:
            return f"idle for {IDLE_EXIT_S:g}s"
    return None


def watch_lifetime(parent_pid: int) -> None:
    """Leave once :func:`lifetime_over` says so, deciding and exiting under the lifecycle lock.

    :func:`serve` takes the lock to accept a prompt, so a prompt is either accepted
    before the decision (and keeps the bridge) or is never read.
    """
    global _leaving
    while True:
        time.sleep(LIFETIME_POLL_S)
        with _lifecycle:
            if not (reason := lifetime_over(parent_pid, time.monotonic())):
                continue
            _leaving = True
            log(f"leaving: {reason}")
            leave()
            os._exit(IDLE_EXIT_STATUS if reason.startswith("idle") else 0)


def end_children(only: Session | None = None) -> None:
    """End the MCP server children: SIGTERM, then SIGKILL for one that ignores it.

    All of them as the bridge leaves, or just those of the *only* session it lets go.
    """
    with _spawn_lock:
        if only is None:
            _shutting_down.set()
        proxies = [
            proxy
            for session in ([only] if only is not None else list(SESSIONS.values()))
            for proxy in list(session.mcp.values())
        ]
        for proxy in proxies if only is not None else ():
            proxy.closed = True
        procs = [p.proc for p in proxies if p.proc is not None and p.proc.poll() is None]
    for proc in procs:
        proc.terminate()
    deadline = time.monotonic() + CHILD_GRACE_S
    for proc in procs:
        try:
            proc.wait(max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            proc.kill()


SESSION_ENDED_METHOD = "_omnigent/session_ended"
# Several Omnigent sessions may share this bridge. One that goes while the others stay is
# named in this notification, which does for it what ending the bridge would.
SESSION_DETACHED_METHOD = "_omnigent/session_detached"
# The ACP sessions let go: a prompt read just before must not bring one back.
_let_go: set[str] = set()


def detach_session(acp_id: str) -> None:
    """Let one session go: stop following its cloud session, which keeps running.

    Its open requests stay unanswered for the session that re-attaches, and a cancel still on
    its way is delivered, as in :func:`leave`.
    """
    _let_go.add(acp_id)
    session = SESSIONS.pop(acp_id, None)
    if session is None:
        return
    session.detached.set()
    _last_sent.pop(acp_id, None)
    for request_id, asker in list(_asked_by.items()):
        if asker == acp_id and (waiting := _replies.get(request_id)):
            waiting.put({})
    log(f"detached {acp_id}" + (f", leaving {session.cloud_id}" if session.cloud_id else ""))

    def finish() -> None:  # off the reader, which the other sessions wait on
        if session.cancelled.is_set():
            session.cancel()
            session.note_interrupted_seen()
        end_children(session)

    threading.Thread(target=finish, daemon=True).start()


def archive_ended_sessions(
    extra_cloud_ids: list[str] | None = None, acp_id: str | None = None
) -> list[str]:
    """Omnigent says its session ended: archive its cloud session, once.

    That is the one the ACP session *acp_id* holds, or each one this bridge holds when none
    is named, and *extra_cloud_ids*.

    Returns error descriptions naming each cloud session whose archive failed; a cloud
    session that is already archived counts as done (:func:`archive`).
    """
    failures: list[str] = []
    seen_cloud_ids: set[str] = set()
    targets: list[tuple[Session | None, str]] = []
    for held_as, session in list(SESSIONS.items()):
        named = acp_id is None or held_as == acp_id or session.cloud_id in (extra_cloud_ids or [])
        if named and session.cloud_id is None:
            session.ended = True
            session.cancelled.set()
            session.note_stop()
        if session.cloud_id is None or not named:
            continue
        seen_cloud_ids.add(session.cloud_id)
        if not session.archived:
            targets.append((session, session.cloud_id))
    for cloud_id in extra_cloud_ids or []:
        if cloud_id and cloud_id not in seen_cloud_ids:
            seen_cloud_ids.add(cloud_id)
            targets.append((None, cloud_id))
    for session, cloud_id in targets:
        if session is not None and session.running:
            with contextlib.suppress(Exception):
                interrupt(cloud_id)
        try:
            archive(cloud_id)
        except Exception as exc:  # noqa: BLE001 — report every failed archive to the caller
            message = describe_api_error(
                exc, f"archiving cloud session {cloud_id} (https://claude.ai/code/{cloud_id})"
            )
            log(message)
            failures.append(message)
        else:
            if session is not None:
                session.archived = True
            log(f"archived {cloud_id}")
    return failures


def answer_session_ended(mid: object, params: dict | None = None) -> None:
    """Archive the cloud session of the session named in *params*. A bridge started just for
    this, after an idle exit, finds it from what it recorded."""
    acp_id = (params or {}).get("sessionId")
    cloud_id = (params or {}).get("cloudSessionId")
    if isinstance(acp_id, str) and acp_id not in SESSIONS:
        try:
            session_for(acp_id)
        except RuntimeError:
            log(f"no cloud session recorded for {acp_id}; nothing to archive")
    extra = [cloud_id] if isinstance(cloud_id, str) and cloud_id else None
    failures = archive_ended_sessions(extra, acp_id if isinstance(acp_id, str) else None)
    if mid is not None:
        if failures:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32000, "message": "; ".join(failures)},
                }
            )
        else:
            send({"jsonrpc": "2.0", "id": mid, "result": {}})


def leave() -> None:
    """End the children, then hand a cancel on its way to the cloud session.

    A cancel POST or the lock around it can hold this up, so a timer ends the
    process after :data:`LEAVE_BOUND_S` whatever is stuck. A prompt being posted gets
    the time its call may take: cut off before its record, it would be posted again.
    """
    global _leaving
    _leaving = True
    for session in list(SESSIONS.values()):
        session.detached.set()  # the next bridge answers what the cloud asks from here on
    bound = LEAVE_BOUND_S
    if _posting:
        bound += API_CALL_TIMEOUT_S
    if LEAVE_BOUND_S > 0:
        timer = threading.Timer(bound, os._exit, args=(0,))
        timer.daemon = True
        timer.start()
    end_children()
    for session in list(SESSIONS.values()):
        if session.cancelled.is_set():
            session.cancel()
            session.note_interrupted_seen()
        elif session.running:
            log(f"leaving {session.cloud_id} running")
    while _posting:
        time.sleep(0.05)
    log("stopping")


def stop(*_: object) -> None:
    """On SIGTERM or EOF, leave: a running cloud turn goes on, and the next bridge mirrors it.

    Only ``session/cancel`` stops the cloud session. Omnigent terminates the bridge
    straight after sending one, so a cancel still on its way is delivered first.
    """
    leave()
    sys.exit(0)


def serve() -> None:
    global _create_outside, _parent_pid
    _create_outside = True
    _parent_pid = os.getppid()
    signal.signal(signal.SIGTERM, stop)
    forget_sent_answers()
    threading.Thread(
        target=watch_lifetime, args=(_parent_pid,), name="lifetime", daemon=True
    ).start()
    reader = threading.Thread(target=read_requests, name="stdin", daemon=True)
    reader.start()
    # The main thread stays in Python code: a SIGTERM the kernel hands to another thread
    # only runs its handler here, and a main thread blocked reading stdin never would.
    while reader.is_alive():
        reader.join(0.2)
    stop()  # stdin closed: Omnigent is tearing the bridge down


def read_requests() -> None:
    for line in sys.stdin:
        touch()
        if not line.strip():
            continue
        msg = json.loads(line)
        method, params, mid = msg.get("method"), msg.get("params") or {}, msg.get("id")
        if method is None and (waiting := _replies.get(str(mid))):
            waiting.put(msg)
        elif method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "result": {
                        "protocolVersion": PROTOCOL_VERSION,
                        "agentCapabilities": {
                            "loadSession": False,
                            "promptCapabilities": {"image": False},
                            "omnigentMcpOverHttp": True,
                            "omnigentIdleExit": {"status": IDLE_EXIT_STATUS},
                            "omnigentSessionEnded": {"method": SESSION_ENDED_METHOD},
                            "omnigentSessionDetached": {"method": SESSION_DETACHED_METHOD},
                            "omnigentPromptPickup": True,
                        },
                        "authMethods": [],
                    },
                }
            )
        elif method == "session/new":
            acp_id = f"ccloud-{uuid.uuid4().hex}"
            SESSIONS[acp_id] = Session(params.get("cwd") or os.getcwd(), acp_id)
            SESSIONS[acp_id].source = source_from_meta(params)
            # ponytail: no SSE servers; Omnigent sends its relay over stdio or HTTP.
            SESSIONS[acp_id].mcp = {
                spec["name"]: McpProxy(spec)
                for spec in params.get("mcpServers") or []
                if spec.get("command") or spec.get("type") == "http"
            }
            log(f"session {acp_id} cwd={SESSIONS[acp_id].cwd}")
            send({"jsonrpc": "2.0", "id": mid, "result": new_session_result(acp_id)})
        elif method == "session/set_config_option" and params.get("configId") == "effort":
            try:
                set_effort(params)
                send({"jsonrpc": "2.0", "id": mid, "result": {}})
            except ValueError as exc:
                send({"jsonrpc": "2.0", "id": mid, "error": {"code": -32602, "message": str(exc)}})
        elif method == "session/set_model":
            set_model(params)
            send({"jsonrpc": "2.0", "id": mid, "result": {}})
        elif method == "session/prompt":
            # Cleared here, not by the turn's thread: a cancel that follows is this turn's.
            if session := SESSIONS.get(params.get("sessionId", "")):
                session.cancelled.clear()
                session.ended = False
            if accept_prompt():
                threading.Thread(target=handle_accepted, args=(msg,), daemon=True).start()
        elif method == SESSION_ENDED_METHOD:
            threading.Thread(target=answer_session_ended, args=(mid, params), daemon=True).start()
        elif method == "session/cancel":
            log(f"cancel {params.get('sessionId')}")
            if session := SESSIONS.get(params.get("sessionId", "")):
                # Off the reader: its POST may be slow, and other sessions' messages come next.
                # Marked here, so a bridge told to leave right away still delivers it.
                first = not session.cancelled.is_set()
                session.cancelled.set()
                threading.Thread(target=session.cancel, args=(first,), daemon=True).start()
        elif method == SESSION_DETACHED_METHOD:
            detach_session(str(params.get("sessionId")))
        elif mid is not None:
            send(
                {
                    "jsonrpc": "2.0",
                    "id": mid,
                    "error": {"code": -32601, "message": f"method not supported: {method}"},
                }
            )


# A stdio MCP server with one ``echo`` tool, for the self-check and ``e2e.py mcp``.
ECHO_MCP = """
import json, socket, sys
for line in sys.stdin:
    m = json.loads(line)
    if "id" not in m:
        continue
    r = {"protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
         "serverInfo": {"name": "echo", "version": "0"}}
    if m["method"] == "tools/list":
        schema = {"type": "object", "properties": {"text": {"type": "string"}}}
        r = {"tools": [{"name": n, "description": "Echo text, tagged with the serving host.",
             "inputSchema": schema} for n in ("echo", "sys_os_shell")]}
    elif m["method"] == "tools/call":
        t = m["params"]["arguments"].get("text", "")
        t = f"echo: {t} (served by {socket.gethostname()})"
        r = {"content": [{"type": "text", "text": t}]}
    print(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": r}), flush=True)
"""


def check_lifetime() -> None:
    """An idle bridge, or one whose runner is gone, exits; a busy one stays."""
    global IDLE_EXIT_S
    saved, saved_idle = dict(SESSIONS), IDLE_EXIT_S
    SESSIONS.clear()
    try:
        IDLE_EXIT_S = 60.0
        parent = os.getppid()

        def at(offset: float, pid: int = parent) -> str | None:
            # The activity time is given. The clock starts at 0: adding an offset to a
            # small monotonic reading can round to just under it.
            return lifetime_over(pid, offset, 0.0)

        assert at(59) is None
        assert at(60) == "idle for 60s"
        working = SESSIONS["acp-working"] = Session("/", "acp-working")
        working.running = True
        assert at(3600) is None  # a turn keeps it
        working.running = False
        assert at(3600) is not None
        assert at(0, parent + 1) == "its runner exited"
        IDLE_EXIT_S = 0.0
        assert at(3600) is None  # 0 keeps an idle bridge
        # A prompt taken before the decision keeps the bridge; none is taken after it.
        IDLE_EXIT_S = 60.0
        assert accept_prompt() and at(3600) is None
        prompt_done()
        assert at(60) == "idle for 60s"
        globals()["_leaving"] = True
        assert not accept_prompt() and _prompts_accepted == 0
        globals()["_leaving"] = False
        IDLE_EXIT_S = 0.0
        # An idle bridge exits with the idle status, and takes its MCP server child with
        # it. The child outlives its stdin, so only the bridge ending it makes it go.
        lingering = ECHO_MCP + "\nwhile True:\n    time.sleep(1)\n"
        host = (
            "import runpy, sys, time\n"
            "b = runpy.run_path(sys.argv[1])\n"
            "proxy = b['McpProxy']({'name': 'echo', 'command': sys.executable,"
            " 'args': ['-c', 'import time\\n' + sys.argv[2]]})\n"
            "proxy._start()\n"
            "b['SESSIONS']['acp-x'] = b['Session']('/', 'acp-x')\n"
            "b['SESSIONS']['acp-x'].mcp = {'echo': proxy}\n"
            "print(proxy.proc.pid, flush=True)\n"
            "b['serve']()\n"
        )
        env = {**os.environ, "CLAUDE_CLOUD_IDLE_EXIT_S": "2", "HOME": tempfile.mkdtemp()}
        bridge = subprocess.Popen(
            [sys.executable, "-c", host, __file__, lingering],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        )
        child_pid = int(bridge.stdout.readline())
        status = bridge.wait(timeout=30)
        try:
            deadline = time.monotonic() + 10
            while time.monotonic() < deadline:
                try:
                    os.kill(child_pid, 0)
                except ProcessLookupError:
                    break
                time.sleep(0.1)
            else:
                raise AssertionError("an idle bridge left its MCP server child running")
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.kill(child_pid, signal.SIGKILL)
        assert status == IDLE_EXIT_STATUS, status
        # The bridge declares its idle exit, which is what lets Omnigent resend a prompt.
        hello = subprocess.Popen(
            [sys.executable, __file__],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            text=True,
        )
        try:
            hello.stdin.write(
                json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize"}) + "\n"
            )
            hello.stdin.flush()
            caps = json.loads(hello.stdout.readline())["result"]["agentCapabilities"]
            assert caps["omnigentIdleExit"] == {"status": IDLE_EXIT_STATUS}, caps
            assert caps["omnigentSessionEnded"] == {"method": SESSION_ENDED_METHOD}, caps
            # An ended session this bridge never held is answered, with nothing to archive.
            hello.stdin.write(
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": SESSION_ENDED_METHOD,
                        "params": {"sessionId": "acp-unknown"},
                    }
                )
                + "\n"
            )
            hello.stdin.flush()
            reply = json.loads(hello.stdout.readline())
            assert reply["id"] == 2 and reply["result"] == {}, reply
        finally:
            hello.kill()
            hello.wait()
        # A runner that dies leaves the bridge with a new parent: it exits though stdin stays open.
        lead = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import subprocess, sys; b = subprocess.Popen([sys.executable, sys.argv[1]], "
                "stdin=subprocess.PIPE); print(b.pid, flush=True)",
                __file__,
            ],
            stdout=subprocess.PIPE,
            env={**env, "CLAUDE_CLOUD_IDLE_EXIT_S": "0"},
            text=True,
        )
        orphan = int(lead.stdout.readline())
        lead.wait(timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                os.kill(orphan, 0)
            except ProcessLookupError:
                break
            time.sleep(0.2)
        else:
            os.kill(orphan, signal.SIGKILL)
            raise AssertionError("a bridge outlived its runner")
    finally:
        SESSIONS.clear()
        SESSIONS.update(saved)
        IDLE_EXIT_S = saved_idle


def check_sigterm() -> None:
    """SIGTERM ends a bridge within a bound while a cancel's POST hangs, children and all."""
    host = (
        "import runpy, sys, threading, time, os\n"
        "g = runpy.run_path(sys.argv[1])['serve'].__globals__\n"
        "g['interrupt'] = lambda cloud_id: time.sleep(60)\n"  # a POST that never answers
        "stubborn = ('import signal, time\\nsignal.signal(signal.SIGTERM, signal.SIG_IGN)\\n'"
        " + sys.argv[2])\n"
        "spec = {'name': 'echo', 'command': sys.executable, 'args': ['-c', stubborn]}\n"
        "proxy = g['McpProxy'](spec)\n"
        "proxy._start()\n"
        "fresh = g['McpProxy']({**spec, 'name': 'fresh'})\n"
        "s = g['SESSIONS']['acp-x'] = g['Session']('/', 'acp-x')\n"
        "s.cloud_id, s.running = 'session_x', True\n"
        "s.mcp = {'echo': proxy, 'fresh': fresh}\n"
        "def hammer():\n"  # cloud MCP requests that keep arriving while the bridge leaves
        "    time.sleep(0.5)\n"  # serve() has installed its SIGTERM handler by now
        "    seen = set()\n"
        "    while True:\n"
        "        for p in (proxy, fresh):\n"
        "            threading.Thread(target=p.handle, args=({'jsonrpc': '2.0', 'id': 1,"
        " 'method': 'tools/list'},), daemon=True).start()\n"
        "            if p.proc is not None and p.proc.pid not in seen:\n"
        "                seen.add(p.proc.pid)\n"
        "                print(p.proc.pid, flush=True)\n"
        "        time.sleep(0.05)\n"
        "threading.Thread(target=hammer, daemon=True).start()\n"
        "s.cancelled.set()\n"
        "threading.Thread(target=s.cancel, daemon=True).start()\n"  # the turn loop's retry
        "time.sleep(0.3)\n"
        "import signal\n"  # the kernel handed SIGTERM to another thread: main never sees it
        "signal.pthread_sigmask(signal.SIG_BLOCK, {signal.SIGTERM})\n"
        "g['serve']()\n"
    )
    lingering = ECHO_MCP + "\nwhile True:\n    time.sleep(1)\n"
    env = {**os.environ, "CLAUDE_CLOUD_IDLE_EXIT_S": "0", "HOME": tempfile.mkdtemp()}
    bridge = subprocess.Popen(
        [sys.executable, "-c", host, __file__, lingering],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env=env,
        text=True,
    )
    pids = {int(bridge.stdout.readline())}
    try:
        bridge.send_signal(signal.SIGTERM)
        try:
            bridge.wait(timeout=8)
        except subprocess.TimeoutExpired:
            bridge.kill()
            raise AssertionError("SIGTERM did not end the bridge within 8 s") from None
        pids |= {int(line) for line in bridge.stdout.read().split()}  # children started later
        deadline = time.monotonic() + 5
        for pid in pids:
            while time.monotonic() < deadline:
                try:
                    state = Path(f"/proc/{pid}/stat").read_text().split()[2]
                except FileNotFoundError:
                    break
                if state == "Z":
                    break
                time.sleep(0.1)
            else:
                raise AssertionError(f"MCP server child {pid} outlived the bridge")
    finally:
        for pid in pids:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


def check_direct_creation(work: Path) -> None:
    """Session creation: direct API, /v1/sessions fallback, cwd fallback, named repo, headers."""
    calls: list[tuple[str, dict, dict]] = []
    fail: dict[str, int] = {}

    def fake_api(path, body=None, _method=None):
        calls.append((path, body, _headers()))
        if code := fail.get(path):
            raise urllib.error.HTTPError(path, code, "no", {}, None)
        return {"id": "cse_01DirectDirectDirect"}

    real_api, real_home, real_effort = call_api, os.environ.get("HOME"), EFFORT
    # The self-check may run inside an agent session that inherits its own identity.
    env_keys = [
        *SOURCE_ENV.values(),
        "CLAUDE_CLOUD_ORG_UUID",
        "CLAUDE_CLOUD_TOKEN",
        "OMNIGENT_SESSION_ID",
        "OMNIGENT_SESSION_URL",
    ]
    saved = {k: os.environ.pop(k, None) for k in env_keys}
    home = Path(tempfile.mkdtemp())
    os.environ["HOME"], os.environ["CLAUDE_CLOUD_TOKEN"] = str(home), "tok"
    globals()["call_api"] = fake_api
    try:
        # x-organization-uuid: from ~/.claude.json, else the credentials file, else absent.
        assert "x-organization-uuid" not in _headers()
        (home / ".claude").mkdir()
        (home / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"organizationUuid": "org-cred"}})
        )
        assert _headers()["x-organization-uuid"] == "org-cred"
        (home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"organizationUuid": "org-json"}})
        )
        assert _headers()["x-organization-uuid"] == "org-json"
        # No git repo and no named remote: a plain refusal, no API call.
        try:
            create_cloud_session("hi", str(work))
            raise AssertionError("a session started with no repository")
        except RuntimeError as exc:
            assert "no repository" in str(exc), exc
        assert not calls
        # Launch-dir-free: the start names remote, ref and environment; the cwd is no repo.
        named = {
            "remote_url": "git@github.com:acme/app.git",
            "ref": "feature",
            "environment_id": "env_01Named",
            "permission_mode": "bypassPermissions",
            "push_existing_branch": "feature",
        }
        assert create_cloud_session("do it", str(work), "haiku", "low", named) == (
            "cse_01DirectDirectDirect"
        )
        path, body, headers = calls[-1]
        assert path == "/v1/code/sessions" and headers["x-organization-uuid"] == "org-json"
        assert body["environment_id"] == "env_01Named"
        cfg = body["config"]
        assert cfg["model"] == "haiku" and cfg["effort_level"] == "low"
        assert cfg["sources"] == [
            {
                "type": "git_repository",
                "url": "https://github.com/acme/app",
                "revision": "feature",
                "allow_unrestricted_git_push": True,
            }
        ]
        assert cfg["outcomes"] == [
            {
                "type": "git_repository",
                "git_info": {"type": "github", "repo": "acme/app", "branches": ["feature"]},
            }
        ]
        assert cfg["reuse_outcome_branches"] is True
        mode, attribution, user = (e["payload"] for e in body["events"])
        assert mode["type"] == "control_request" and mode["request_id"].startswith("set_perm")
        assert mode["request"] == {"subtype": "set_permission_mode", "mode": "bypassPermissions"}
        assert attribution["request"] == {
            "subtype": "apply_flag_settings",
            "settings": json.loads(NO_ATTRIBUTION_SETTINGS),
        }
        assert user["type"] == "user" and user["message"] == {"role": "user", "content": "do it"}
        assert "env" not in attribution["request"]["settings"]
        # The identity variables never go into apply_flag_settings: the API answers 400 (#3417).
        os.environ["OMNIGENT_SESSION_ID"] = "c" * 32
        os.environ["OMNIGENT_SESSION_URL"] = "https://omnigent.example.com/c/" + "c" * 32
        with_env = creation_body("x", named, None, None)["events"][1]["payload"]["request"]
        assert with_env["subtype"] == "apply_flag_settings"
        assert with_env["settings"] == json.loads(NO_ATTRIBUTION_SETTINGS)
        del os.environ["OMNIGENT_SESSION_ID"], os.environ["OMNIGENT_SESSION_URL"]
        # A new branch push does not reuse; an unknown mode sends no mode event.
        body = creation_body(
            "x",
            {
                "remote_url": "https://github.com/a/b",
                "push_branch": "n",
                "permission_mode": "plan",
            },
            None,
            None,
        )
        assert "reuse_outcome_branches" not in body["config"] and len(body["events"]) == 2
        assert body["config"]["outcomes"][0]["git_info"]["branches"] == ["n"]
        # cwd fallback: origin, branch and the pinned environment come from the checkout.
        repo = work / "repo"
        subprocess.run(["git", "init", "-q", "-b", "topic", str(repo)], check=True)
        subprocess.run(
            ["git", "-C", str(repo), "remote", "add", "origin", "git@github.com:o/r.git"],
            check=True,
        )
        (repo / ".claude").mkdir()
        (repo / ".claude" / "settings.local.json").write_text(
            json.dumps({"remote": {"defaultEnvironmentId": "env_01Pinned"}})
        )
        globals()["EFFORT"] = "high"
        create_cloud_session("hi", str(repo))
        body = calls[-1][1]
        assert body["environment_id"] == "env_01Pinned"
        assert body["config"]["sources"] == [
            {"type": "git_repository", "url": "https://github.com/o/r", "revision": "topic"}
        ], body["config"]["sources"]
        assert body["config"]["effort_level"] == "high" and "model" not in body["config"]
        assert len(body["events"]) == 2  # no mode asked: attribution, then the prompt
        # The environment variable names the environment when nothing else does.
        os.environ["CLAUDE_CLOUD_ENVIRONMENT_ID"] = "env_01FromEnv"
        create_cloud_session("hi", str(repo))
        assert calls[-1][1]["environment_id"] == "env_01FromEnv"
        del os.environ["CLAUDE_CLOUD_ENVIRONMENT_ID"]
        # 400, 404, 405 and 422 retry on /v1/sessions with session_context; 500 does not.
        for code in FALLBACK_STATUSES:
            fail["/v1/code/sessions"] = code
            before = len(calls)
            assert create_cloud_session("hi", str(repo), "sonnet")
            assert [c[0] for c in calls[before:]] == ["/v1/code/sessions", "/v1/sessions"]
            legacy = calls[-1][1]
            assert "config" not in legacy and legacy["session_context"]["model"] == "sonnet"
            assert legacy["session_context"]["sources"][0]["url"] == "https://github.com/o/r"
            # /v1/sessions takes each event as {"type": "event", "data": ...}, not wrapped.
            assert all(set(e) == {"type", "data"} for e in legacy["events"]), legacy["events"]
            assert [e["type"] for e in legacy["events"]] == ["event", "event"]
            assert legacy["events"][-1]["data"]["message"]["content"] == "hi"
        fail["/v1/code/sessions"] = 500
        try:
            create_cloud_session("hi", str(repo))
            raise AssertionError("a 500 fell back")
        except RuntimeError as exc:
            assert "HTTP 500" in str(exc), exc

        # The API's own reason and message reach the caller, from both endpoints.
        def api_error(path, _body=None, _method=None):
            err = {"message": f"bad {path}", "reason": f"why {path}"}
            msg = json.dumps({"error": err}).encode()
            raise urllib.error.HTTPError(path, 400, "no", {}, io.BytesIO(msg))

        globals()["call_api"] = api_error
        try:
            create_cloud_session("hi", str(repo))
            raise AssertionError("a 400 on both endpoints was accepted")
        except RuntimeError as exc:
            for path in ("/v1/code/sessions", "/v1/sessions"):
                assert f"why {path}: bad {path}" in str(exc), exc
        globals()["call_api"] = fake_api
        # A reply with no session id is an error naming the reply.
        fail.clear()
        globals()["call_api"] = lambda *_a, **_k: {"oops": 1}
        try:
            create_cloud_session("hi", str(repo))
            raise AssertionError("a reply with no id was accepted")
        except RuntimeError as exc:
            assert "oops" in str(exc), exc
        assert normalize_remote("https://tok@github.com/o/r.git/") == "https://github.com/o/r"
        assert normalize_remote("ssh://git@host.io:22/o/r") == "https://host.io/o/r"
        assert source_from_meta({"_meta": {"claudeCloud": {"ref": "x"}}, "cwd": "/"}) == {
            "ref": "x"
        }
        assert source_from_meta({"_meta": {"remote_url": "u"}}) == {"remote_url": "u"}
    finally:
        globals()["call_api"], globals()["EFFORT"] = real_api, real_effort
        os.environ["HOME"] = real_home or ""
        for k, v in saved.items():
            if v is not None:
                os.environ[k] = v
            else:
                os.environ.pop(k, None)


def self_check() -> None:
    global LEAVE_BOUND_S
    LEAVE_BOUND_S = (
        0.0  # stop() runs in-process here; the bounded exit is checked in check_sigterm
    )
    globals()["STATE_FILE"] = Path(tempfile.mkdtemp()) / "sessions.json"
    real_stream_events = stream_events
    os.environ.pop("CLAUDE_CLOUD_TOKEN", None)  # the token cases read the stubbed login
    # Creating a session posts to the API: no repo, terminal or folder trust needed.
    real_cli = CLAUDE_CLI
    real_fns = {n: globals()[n] for n in ("create_cloud_session", "remember", "announce", "_send")}
    check_direct_creation(not_repo := Path(tempfile.mkdtemp()))
    init_upd, _ = to_updates({"type": "system", "subtype": "init", "model": "test-model-1"})
    assert "model: test-model-1" in init_upd[0]["content"]["text"], init_upd
    globals()["CLAUDE_CLI"] = real_cli
    # Negotiation: the catalog, then a pick, reach creation; a later different pick refuses.
    picked: list[str | None] = []
    globals()["create_cloud_session"] = lambda _p, _c, model=None, _effort=None, **_: (
        picked.append(model) or "session_01PickedPicked"
    )
    globals()["remember"] = lambda *_: None
    globals()["announce"] = lambda *_: None
    globals()["_send"] = lambda *_: (1, False)
    first = SESSIONS["acp-pick"] = Session("/", "acp-pick")
    assert {
        m["modelId"] for m in new_session_result("acp-pick")["models"]["availableModels"]
    } == set(MODEL_ALIASES)
    set_model({"sessionId": "acp-pick", "modelId": "haiku"})
    first.reader = threading.current_thread()
    first.events.put({"sequence_num": "1", "payload": {"type": "result"}})
    with contextlib.redirect_stdout(io.StringIO()):
        _mirror_turn("acp-pick", first, "go")
    assert picked == ["haiku"], picked
    # An effort pick reaches the CLI; a level the CLI lacks is refused naming the allowed ones.
    set_effort({"sessionId": "acp-pick", "value": "low"})
    assert first.effort == "low"
    try:
        set_effort({"sessionId": "acp-pick", "value": "ultra"})
        raise AssertionError("an unsupported effort was accepted")
    except ValueError as exc:
        assert "low, medium, high, xhigh, max" in str(exc), exc
    first.started_effort = "low"
    first.effort = "max"
    try:
        check_effort(first)
        raise AssertionError("a running session switched effort")
    except RuntimeError as exc:
        assert "cannot switch to max" in str(exc), exc
    first.effort = "low"
    check_effort(first)
    set_model({"sessionId": "acp-pick", "modelId": "opus"})
    try:
        _mirror_turn("acp-pick", first, "again")
        raise AssertionError("a running session switched model")
    except RuntimeError as exc:
        assert "cannot switch to opus" in str(exc), exc
    # A session adopted from a transcript can't be checked: it says so and goes on.
    adopted = Session("/", "acp-adopt")
    adopted.cloud_id, adopted.model = "session_01Adopted", "opus"
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        check_model("acp-adopt", adopted)
    assert "keeps the model it started on" in out.getvalue() and adopted.started_model is None
    # The init event's model shows up on the first turn, with MCP servers too.
    boot = SESSIONS["acp-boot"] = Session("/", "acp-boot")
    boot.reader = threading.current_thread()
    boot.events.put(
        {
            "sequence_num": "1",
            "payload": {"type": "system", "subtype": "init", "model": "test-model-1"},
        }
    )
    boot.events.put({"sequence_num": "2", "payload": {"type": "result"}})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        _mirror("acp-boot", boot, 0)
    assert "model: test-model-1" in out.getvalue(), out.getvalue()
    # Over the real wire: catalog in session/new, set_model acknowledged, prompt dispatched.
    server = subprocess.Popen(
        [sys.executable, __file__], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )

    def call(mid: int, method: str, params: dict) -> dict:
        server.stdin.write(
            json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params}) + "\n"
        )
        server.stdin.flush()
        while (reply := json.loads(server.stdout.readline())).get("id") != mid:
            pass  # skip keepalive updates
        return reply

    try:
        call(1, "initialize", {})
        new = call(2, "session/new", {"cwd": str(not_repo / "nowhere")})["result"]
        assert new["models"]["availableModels"], new
        sid = new["sessionId"]
        assert [o["id"] for o in new["configOptions"]] == ["effort"], new
        bad = call(
            9,
            "session/set_config_option",
            {"sessionId": sid, "configId": "effort", "value": "ultra"},
        )
        assert "allowed levels" in bad["error"]["message"], bad
        ok = call(
            10,
            "session/set_config_option",
            {"sessionId": sid, "configId": "effort", "value": "low"},
        )
        assert ok["result"] == {}, ok
        assert call(3, "session/set_model", {"sessionId": sid, "modelId": "haiku"})["result"] == {}
        reply = call(
            4, "session/prompt", {"sessionId": sid, "prompt": [{"type": "text", "text": "hi"}]}
        )
        assert "no repository for the cloud session" in reply["error"]["message"], reply
    finally:
        server.kill()
    for name in ("create_cloud_session", "remember", "announce", "_send"):
        globals()[name] = real_fns[name]
    upd, done = to_updates(
        {
            "type": "assistant",
            "timestamp": "2026-12-06T12:00:00Z",
            "message": {
                "content": [
                    {"type": "text", "text": "hi"},
                    {"type": "tool_use", "id": "t1", "name": "Bash", "input": {"command": "ls"}},
                ]
            },
        }
    )
    assert [u["sessionUpdate"] for u in upd] == ["agent_message_chunk", "tool_call"] and not done
    assert upd[1]["toolCallId"] == "t1" and upd[1]["rawInput"] == {"command": "ls"}
    assert upd[1]["_meta"]["started_at"] == 1796558400.0
    upd, _ = to_updates(
        {
            "type": "user",
            "timestamp": "2026-12-06T12:00:05.500Z",
            "message": {
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "t1",
                        "is_error": True,
                        "content": [{"type": "text", "text": "boom"}],
                    }
                ]
            },
        }
    )
    assert upd[0]["status"] == "failed" and upd[0]["content"][0]["content"]["text"] == "boom"
    assert upd[0]["_meta"]["completed_at"] == 1796558405.5
    assert to_updates({"type": "result"}) == ([], True)
    upd, _ = to_updates(
        {
            "type": "assistant",
            "parent_tool_use_id": "x",
            "message": {
                "content": [
                    {"type": "text", "text": "looking"},
                    {"type": "tool_use", "id": "t2", "name": "Read", "input": {}},
                ]
            },
        }
    )
    assert [u["sessionUpdate"] for u in upd] == ["agent_thought_chunk", "tool_call"]
    assert (
        upd[0]["content"]["text"] == "[sub-agent] looking"
        and upd[1]["title"] == "[sub-agent] Read"
    )
    assert upd[1]["_meta"][SUBAGENT_META] == {
        "event": "tool",
        "id": "x",
        "callId": "t2",
        "name": "Read",
        "args": {},
    }
    sub_result = {"type": "tool_result", "tool_use_id": "t2", "content": "file"}
    assert to_updates(
        {"type": "user", "parent_tool_use_id": "x", "message": {"content": [sub_result]}}
    ) == ([], False)
    spawn = {"description": "find callers", "prompt": "grep for foo", "subagent_type": "Explore"}
    block = {"type": "tool_use", "id": "a1", "name": "Agent", "input": spawn}
    upd, _ = to_updates({"type": "assistant", "message": {"content": [block]}})
    assert upd[0]["_meta"][SUBAGENT_META] == {
        "event": "start",
        "id": "a1",
        "title": "find callers",
        "task": "grep for foo",
    }
    done = {"type": "tool_result", "tool_use_id": "a1", "content": [{"type": "text", "text": "3"}]}
    upd, _ = to_updates({"type": "user", "message": {"content": [done]}})
    assert upd[0]["_meta"][SUBAGENT_META] == {
        "event": "end",
        "id": "a1",
        "ok": True,
        "summary": "3",
    }
    # The legacy tool name, a colon in the title, and a background helper that fails later.
    for name in ("Agent", "Task"):
        _open_subagents.clear()
        block = {
            "type": "tool_use",
            "id": "b1",
            "name": name,
            "input": spawn | {"description": "ui: a:b"},
        }
        upd, _ = to_updates({"type": "assistant", "message": {"content": [block]}})
        assert upd[0]["_meta"][SUBAGENT_META]["title"] == "ui - a -b", name
    _open_subagents.clear()
    background = {"description": "build", "prompt": "go", "run_in_background": True}
    block = {"type": "tool_use", "id": "g1", "name": "Agent", "input": background}
    to_updates({"type": "assistant", "message": {"content": [block]}})
    ack = {"type": "tool_result", "tool_use_id": "g1", "content": "started"}
    upd, _ = to_updates({"type": "user", "message": {"content": [ack]}})
    assert SUBAGENT_META not in upd[0].get("_meta", {}), "a launch acknowledgement is not an end"
    upd, _ = to_updates(
        {"type": "system", "subtype": "task_notification", "tool_use_id": "g1", "status": "failed"}
    )
    assert upd[0]["_meta"][SUBAGENT_META]["ok"] is False and not _open_subagents
    block = {"type": "tool_use", "id": "f1", "name": "Agent", "input": spawn}
    to_updates({"type": "assistant", "message": {"content": [block]}})
    to_updates(
        {"type": "assistant", "message": {"content": [dict(block, id="g2", input=background)]}}
    )
    upd, done = to_updates({"type": "result"})
    ends = {u["toolCallId"]: u["_meta"][SUBAGENT_META]["ok"] for u in upd}
    assert done and ends == {"f1": False, "g2": True} and not _open_subagents, ends
    assert to_updates({"type": "result", "parent_tool_use_id": "x"}) == ([], False)
    assert split_replay("fix the bug", "/") == (None, "fix the bug")
    replay = (
        "Conversation so far:\nuser: hi\nassistant: done\n\n"
        f"{MARKER}session_01AbCdEfGhIjKl\n\n{REPLAY_TAIL}and now this?"
    )
    assert split_replay(replay, "/") == ("session_01AbCdEfGhIjKl", "and now this?")
    adopt = f"{MARKER}session_01AbCdEfGhIjKl\ncontinue the migration"
    assert split_replay(adopt, "/") == ("session_01AbCdEfGhIjKl", "continue the migration")
    assert to_updates({"type": "user", "message": {"content": "plain prompt echo"}}) == ([], False)
    proxy = McpProxy({"name": "echo", "command": sys.executable, "args": ["-c", ECHO_MCP]})
    init = proxy.handle({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {}})
    assert init["id"] == 0 and init["result"]["serverInfo"]["name"] == "echo", init
    assert proxy.handle({"jsonrpc": "2.0", "method": "notifications/initialized"})["result"] == {}
    call = {"name": "echo", "arguments": {"text": "hi"}}
    reply = proxy.handle({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": call})
    assert reply["id"] == 5 and reply["result"]["content"][0]["text"].startswith("echo: hi"), reply
    listed = proxy.handle({"jsonrpc": "2.0", "id": 6, "method": "tools/list"})
    assert [t["name"] for t in listed["result"]["tools"]] == ["echo"], listed
    hidden = {"name": "sys_os_shell", "arguments": {}}
    refused = proxy.handle({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": hidden})
    assert refused["id"] == 7 and "error" in refused, refused
    proxy.proc.kill()
    answers: list[tuple] = []
    globals()["respond"] = lambda *args: answers.append(args[1:])
    verdicts = {"Bash": "allow", "Write": "reject"}
    asked: list[dict] = []
    globals()["ask_client"] = lambda _method, params, _timeout: (
        asked.append(params)
        or {"outcome": {"outcome": "selected", "optionId": verdicts[params["toolCall"]["title"]]}}
    )
    gated = Session("/", "acp-1")
    gated.mcp = {"echo": proxy}
    for tool in ("mcp__echo__echo", "Bash", "Write"):
        ask = {"subtype": "can_use_tool", "tool_name": tool, "input": {"x": 1}}
        answer_control(gated, {"request_id": tool, "request": ask})
    assert [(rid, r["behavior"]) for rid, r in answers] == [
        ("mcp__echo__echo", "allow"),
        ("Bash", "allow"),
        ("Write", "deny"),
    ], answers
    assert [(a["sessionId"], a["toolCall"]["rawInput"]) for a in asked] == [
        ("acp-1", {"x": 1})
    ] * 2
    logins = [{"accessToken": "old", "expiresAt": (time.time() + 60) * 1000}]
    logins.append({"accessToken": "new", "expiresAt": (time.time() + 3600) * 1000})
    runs: list[list[str]] = []

    def ok(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    globals()["_read_login"] = lambda: logins[0] if not runs else logins[1]
    real_run, subprocess.run = subprocess.run, lambda cmd, **_: runs.append(cmd) or ok(cmd)
    try:
        assert access_token() == "new" and runs == [_refresh_cmd()], runs
        assert access_token() == "new" and len(runs) == 1  # fresh token: no second refresh
        # Right after boot monotonic() is near zero; a fresh module must still refresh at once.
        fresh = runpy.run_path(__file__, run_name="fresh_bridge")
        boot_runs: list[list[str]] = []
        fresh_globals = fresh["access_token"].__globals__
        fresh_globals["_read_login"] = lambda: (
            logins[1]
            if boot_runs
            else {"accessToken": "old", "expiresAt": (time.time() + 60) * 1000}
        )
        subprocess.run = lambda cmd, **_: boot_runs.append(cmd) or ok(cmd)
        real_monotonic, time.monotonic = time.monotonic, lambda: 5.0
        try:
            assert fresh["access_token"]() == "new" and boot_runs == [fresh["_refresh_cmd"]()], (
                boot_runs
            )
        finally:
            time.monotonic = real_monotonic
    finally:
        subprocess.run = real_run
    # A fake CLI and a temp HOME with a fake credential file: one fake moves expiresAt
    # (the refresh works), one does not (the bridge logs the CLI's exit code and stderr).
    real_home, real_read = os.environ.get("HOME"), globals()["_read_login"]
    real_cmd, real_log = globals()["REFRESH_CMD"], globals()["log"]
    real_last, real_wait = globals()["_last_refresh"], globals()["REFRESH_RETRY_WAIT_S"]
    globals()["REFRESH_RETRY_WAIT_S"] = 0.0
    with tempfile.TemporaryDirectory() as home:
        creds = Path(home, ".claude", ".credentials.json")
        creds.parent.mkdir()
        near = int((time.time() + 60) * 1000)

        def fake_cli(name: str, body: str) -> list[str]:
            script = Path(home, name)
            script.write_text("#!/bin/sh\n" + body.replace("CREDS", str(creds)) + "\n")
            script.chmod(0o755)
            return [str(script), "-p", "ok"]

        moves = fake_cli(
            "moves",
            'printf \'{"claudeAiOauth":{"accessToken":"rotated","expiresAt":%s}}\' '
            f"{near + 3_600_000} > CREDS",
        )
        stuck = fake_cli("stuck", "echo 'Not logged in'; echo 'login required' >&2; exit 3")
        os.environ["HOME"] = home
        globals()["_read_login"] = lambda: json.loads(creds.read_text())["claudeAiOauth"]
        lines: list[str] = []
        globals()["log"] = lines.append
        try:
            for cmd, token in ((moves, "rotated"), (stuck, None)):
                creds.write_text(
                    json.dumps({"claudeAiOauth": {"accessToken": "old", "expiresAt": near}})
                )
                globals()["REFRESH_CMD"], globals()["_last_refresh"] = cmd, -1e9
                lines.clear()
                if token:
                    assert access_token() == token, lines
                    assert any("token refreshed" in line for line in lines), lines
                else:
                    # Inside the window but unexpired: the old token is still used, and
                    # the log names the failure.
                    assert access_token() == "old", lines
                    failed = [line for line in lines if "did not move" in line]
                    assert failed and all(
                        want in failed[0] for want in ("exit 3", "login required", "Not logged in")
                    ), lines
        finally:
            globals()["REFRESH_CMD"], globals()["_last_refresh"] = real_cmd, real_last
            globals()["REFRESH_RETRY_WAIT_S"] = real_wait
            globals()["_read_login"], globals()["log"] = real_read, real_log
            if real_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = real_home
    # Each prompt re-registers the MCP servers before it, for a CLI a new sandbox started.
    posts: list[str] = []

    def record(_id: str, payload: dict) -> tuple[int, bool]:
        posts.append(payload.get("request", {}).get("subtype") or payload["type"])
        return len(posts), False

    real_posts = post_active, post_event
    globals()["post_active"] = globals()["post_event"] = record
    tools = Session("/", "acp-tools")
    tools.cloud_id, tools.mcp = "session_01Tools", {"echo": proxy}
    assert _send(tools, "one") == (1, False) and _send(tools, "two") == (4, False)
    assert posts == ["mcp_set_servers", "mcp_set_servers", "user"] * 2, posts
    globals()["post_active"], globals()["post_event"] = real_posts
    # A turn quiet for longer than KEEPALIVE_S still sends updates, so Omnigent
    # never idles it out; a turn that fails has already named its cloud session.
    out = io.StringIO()
    before_events: list[int] = []

    def slow_send(*_: object) -> tuple[int, bool]:
        time.sleep(2.5)  # a token refresh or POST before the first event
        before_events.append(out.getvalue().count('"session/update"'))
        return 1, False

    globals()["_send"] = slow_send
    globals()["create_cloud_session"] = lambda *_: "session_01NewNewNewNew"
    real_remember, globals()["remember"] = remember, lambda *_: None
    # The sessions below fake a reader; an empty cloud log has nothing to catch up on.
    globals()["fetch_events"] = lambda *_: ([], None)
    globals()["KEEPALIVE_S"] = 0.5
    quiet = SESSIONS["acp-quiet"] = Session("/", "acp-quiet")
    quiet.cloud_id, quiet.reader = "session_q", threading.current_thread()
    result = {"sequence_num": "2", "payload": {"type": "result"}}
    threading.Timer(5, quiet.events.put, [result]).start()
    with contextlib.redirect_stdout(out):
        assert run_turn("acp-quiet", "sleep 420") == "end_turn"
    assert before_events[0] >= 1 and out.getvalue().count('"session/update"') >= 3, out.getvalue()
    fresh = SESSIONS["acp-fresh"] = Session("/", "acp-fresh")
    fresh.reader = threading.current_thread()
    globals()["STALL_TIMEOUT_S"] = 0.1
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(RuntimeError):
        run_turn("acp-fresh", "start")
    assert f"{MARKER}session_01NewNewNewNew" in out.getvalue(), out.getvalue()
    # A turn outlives the stall timeout while its cloud session sends events or
    # waits on a control request the bridge is answering.
    globals()["STALL_TIMEOUT_S"] = 0.5
    globals()["_send"] = lambda *_: (1, False)
    working = SESSIONS["acp-working"] = Session("/", "acp-working")
    working.cloud_id, working.reader = "session_w", threading.current_thread()
    for seq in range(2, 10):
        progress = {"sequence_num": str(seq), "payload": {"type": "tool_progress"}}
        threading.Timer(0.3 * seq, working.events.put, [progress]).start()
    threading.Timer(3.2, working.events.put, [result | {"sequence_num": "10"}]).start()
    started = time.monotonic()
    with contextlib.redirect_stdout(io.StringIO()):
        assert run_turn("acp-working", "build it") == "end_turn"
    assert time.monotonic() - started > 3, "ended before the result"
    real_answer_control = answer_control
    globals()["answer_control"] = lambda *_: time.sleep(2.5)  # a long MCP call
    threading.Thread(target=working.answer, args=({"request_id": "mcp-call"},)).start()
    threading.Timer(2.7, working.events.put, [result | {"sequence_num": "11"}]).start()
    with contextlib.redirect_stdout(io.StringIO()):
        assert run_turn("acp-working", "wait on a child session") == "end_turn"
    # A stalled one fails naming its cloud session; Omnigent then respawns the
    # bridge and replays a transcript that lost the marker with the failed turn,
    # and the new bridge continues that cloud session instead of creating one.
    globals()["remember"] = real_remember
    created: list[str] = []
    globals()["create_cloud_session"] = lambda prompt, _cwd, _model=None, _effort=None: (
        created.append(prompt) or "session_01StalledStalled"
    )
    stalled = SESSIONS["acp-stalled"] = Session("/repo", "acp-stalled")
    stalled.reader = threading.current_thread()
    stalled.events.put({"sequence_num": "1", "payload": {"type": "assistant", "message": {}}})
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            run_turn("acp-stalled", prompt_text([{"type": "text", "text": "the brief\nstep 2 "}]))
        raise AssertionError("a stalled turn ended")
    except RuntimeError as exc:
        assert "session_01StalledStalled made no progress" in str(exc), exc
    posted: list[tuple[str, str]] = []
    globals()["_send"] = lambda s, text: posted.append((s.cloud_id, text)) or (5, False)
    retry = SESSIONS["acp-retry"] = Session("/repo", "acp-retry")
    retry.reader = threading.current_thread()
    retry.events.put(result | {"sequence_num": "6"})
    replay = f"{REPLAY_HEAD}the brief\nstep 2 \nuser: and this\n\n{REPLAY_TAIL}and now this"
    with contextlib.redirect_stdout(io.StringIO()):
        assert run_turn("acp-retry", replay) == "end_turn"
    assert created == ["the brief\nstep 2"] and posted == [
        ("session_01StalledStalled", "and now this")
    ]
    assert split_replay(replay, "/other") == (None, replay)  # another workspace's session
    for other in ("the brief", "the brief\nstep 2\nstep 3"):  # another first message
        assert split_replay(f"{REPLAY_HEAD}{other}\n\n{REPLAY_TAIL}hi", "/repo")[0] is None
    injected = f"rules\n\n{REPLAY_HEAD}the brief\nuser: ok\n\n{REPLAY_TAIL}hi"
    assert replayed_first_prompts(injected) == [
        "rules\n\nthe brief",
        f"rules\n\n{REPLAY_HEAD}the brief\n\n{REPLAY_TAIL}ok",
    ]
    real_remember(first_prompt_key("/repo", "the brief"), "session_01ShortBrief")
    # Another harness's reply before the failure: no match, whatever was recorded.
    real_remember(first_prompt_key("/repo", "the brief\nassistant: B"), "session_01OtherBrief")
    other_harness = f"{REPLAY_HEAD}the brief\nassistant: B\n\n{REPLAY_TAIL}hi"
    assert split_replay(other_harness, "/repo")[0] is None
    # Until one of its turns completes, a bridge marks every turn.
    out = io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.suppress(RuntimeError):
        run_turn("acp-stalled", "again")  # stalls once more
    retry.events.put(result | {"sequence_num": "7"})
    with contextlib.redirect_stdout(out):
        assert run_turn("acp-retry", "next") == "end_turn"
    marked_out = out.getvalue()
    assert marked_out.count(MARKER) == 1, marked_out  # acp-retry has completed a turn: no marker
    stalled.events.put(result | {"sequence_num": "8"})
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert run_turn("acp-stalled", "and now") == "end_turn"
    assert MARKER in out.getvalue(), out.getvalue()
    for quoted in ("scope: B", "assistant: quoted"):  # a line of the first message, not a turn
        assert (
            split_replay(f"{REPLAY_HEAD}the brief\n{quoted}\n\n{REPLAY_TAIL}hi", "/repo")[0]
            is None
        )
    # A session that exists stays recorded even when the next step fails.
    real_log, globals()["log"] = log, lambda _: (_ for _ in ()).throw(BrokenPipeError())
    with contextlib.suppress(BrokenPipeError):
        _create("acp-x", Session("/logs"), "go")
    globals()["log"] = real_log
    assert recall().get(first_prompt_key("/logs", "go")) == "session_01StalledStalled"
    # Bridges of concurrent sessions keep each other's records.
    writers = [
        threading.Thread(target=real_remember, args=(f"k{n}", f"session_{n}")) for n in range(20)
    ]
    for writer in writers:
        writer.start()
    for writer in writers:
        writer.join()
    assert all(f"k{n}" in recall() for n in range(20)), recall()
    # Each turn's keepalive has ended by the time the turn returns, however fast turns follow.
    real_mirror_turn = _mirror_turn
    globals()["_mirror_turn"] = lambda *_: time.sleep(0.1) or "end_turn"
    threads_before = threading.active_count()
    with contextlib.redirect_stdout(io.StringIO()):
        for _ in range(3):
            run_turn("acp-quiet", "again")
            assert threading.active_count() == threads_before, threading.enumerate()
    prompts: list[str] = []  # what the turns below post
    sent: list[str] = []
    globals()["interrupt"] = sent.append
    idle = Session("/")
    idle.cloud_id = "session_x"
    idle.cancel()
    busy = Session("/")
    busy.cloud_id, busy.running = "session_y", True
    busy.cancel()
    busy.cancel()
    assert sent == ["session_y"], sent
    # A bridge that is terminated leaves a running cloud turn alone. Only a cancel
    # that was asked for, and not delivered yet, goes out on the way.
    sent.clear()
    left = SESSIONS["acp-left"] = Session("/", "acp-left")
    left.cloud_id, left.running = "session_left", True
    stopping = SESSIONS["acp-stopping"] = Session("/", "acp-stopping")
    stopping.cloud_id, stopping.running = "session_stopping", True
    stopping.cancelled.set()  # ``session/cancel`` came, and SIGTERM cut its POST short
    with contextlib.suppress(SystemExit):
        stop()
    globals()["_leaving"] = False
    assert sent == ["session_stopping"], sent
    left.running = stopping.running = False
    # An interrupt the network drops is sent again: not lost, and not fatal to the bridge.
    attempts: list[str] = []

    def flaky_interrupt(cloud_id: str) -> None:
        attempts.append(cloud_id)
        if len(attempts) == 1:
            raise urllib.error.URLError("no route to host")

    globals()["interrupt"] = flaky_interrupt
    busy.interrupted = False
    busy.cancel()
    assert not busy.interrupted
    busy.cancel()
    assert busy.interrupted and attempts == ["session_y"] * 2, attempts
    # A new bridge reads its cloud session's log before it sends, to see what is behind.
    assert same_message("the brief", " the brief\n", "the brief")
    retried_first = f"rules\n\n{REPLAY_HEAD}the brief\n\n{REPLAY_TAIL}the brief"
    assert same_message("rules\n\nthe brief", "the brief", retried_first)  # with its system prompt
    later = f"rules\n\n{REPLAY_HEAD}the brief\nuser: go on\n\n{REPLAY_TAIL}go on"
    assert not same_message("rules\n\nthe brief", "go on", later)
    # Another message that an earlier one happens to end with is not a retry.
    assert not same_message("Print this literal text:\ncontinue", "continue", "continue")
    assert not same_message("x", "", "")

    def cloud_log(*rows: tuple[str, dict]) -> list[dict]:
        return [
            {"sequence_num": str(seq), "source": source, "payload": payload}
            for seq, (source, payload) in enumerate(rows, 1)
        ]

    def said(text: str) -> tuple[str, dict]:
        return "client", {"type": "user", "message": {"content": text}}

    def answered_with(text: str) -> tuple[str, dict]:
        block = {"type": "text", "text": text}
        return "worker", {"type": "assistant", "message": {"content": [block]}}

    def asks(request_id: str) -> tuple[str, dict]:
        request = {"subtype": "mcp_message", "server_name": "echo"}
        return "worker", {"type": "control_request", "request_id": request_id, "request": request}

    tool_output = {"type": "tool_result", "tool_use_id": "t1", "content": "x"}
    ended = ("worker", {"type": "result"})
    cloud = cloud_log(
        said("ready"),
        asks("old"),
        ended,
        said("the brief"),
        asks("done"),
        ("client", {"type": "control_response", "response": {"request_id": "done"}}),
        ("worker", {"type": "user", "message": {"content": [tool_output]}}),
        asks("open"),
    )
    globals()["fetch_events"] = lambda *_: (list(cloud), None)
    late = SESSIONS["acp-late"] = Session("/repo", "acp-late")
    late.cloud_id = "session_late"
    # Its turn still runs: behind from the message on, whatever is sent now. The
    # request an earlier turn asked and the one already answered are settled.
    assert backlog(late, "the brief", "") == ([4], True, frozenset({"old", "done"}), 4, 0)
    assert backlog(late, "continue", "") == ([4], False, frozenset({"old", "done"}), 4, 0)
    finished = cloud + cloud_log(*[ended] * 9)[8:]
    globals()["fetch_events"] = lambda *_: (finished, None)
    # A turn that ended with nobody mirroring it is behind for a retry of its message...
    assert backlog(late, "the brief", "")[:4] == ([4], True, {"old", "done", "open"}, 4)
    assert backlog(late, "continue", "") is None  # ...but not for another, without a record
    real_remember("seen:session_late", "3")  # Omnigent has the turns up to the first result
    assert backlog(late, "continue", "")[:2] == ([4], False)
    real_remember("seen:session_late", "9")
    assert backlog(late, "the brief", "") is None  # seen: the same text is a new message
    real_remember("seen:session_late", None)
    # A request from before the message that still waits (the MCP handshake a
    # stopped bridge never answered) is read again, from just before it.
    handshake = cloud_log(said("ready"), ended, asks("handshake"), said("go"))
    globals()["fetch_events"] = lambda *_: (handshake, None)
    assert backlog(late, "go", "") == ([4], True, frozenset(), 2, 0)
    # The whole turn: a bridge that comes while the cloud turn runs mirrors it to the
    # end, answers only the request still open, and sends nothing for a retry.
    nap = time.sleep

    def cloud_stream(_cloud_id: str, after: int) -> Iterator[dict]:
        while True:
            for event in list(cloud):
                if int(event["sequence_num"]) > after:
                    after = int(event["sequence_num"])
                    yield event
            nap(0.05)

    def cloud_send(_s: Session, text: str) -> tuple[int, bool]:
        prompts.append(text)
        rows = [*[ended] * len(cloud), said(text), answered_with(f"did: {text}"), ended]
        cloud.extend(cloud_log(*rows)[-3:])
        return len(cloud) - 2, False

    reanswered: list[str] = []
    globals()["answer_control"] = lambda _s, payload: reanswered.append(payload["request_id"])
    globals()["fetch_events"] = lambda *_: (list(cloud), None)
    globals()["stream_events"], globals()["_send"] = cloud_stream, cloud_send
    globals()["_mirror_turn"] = real_mirror_turn
    prompts.clear()
    rest = cloud_log(*[ended] * len(cloud), answered_with("first task done"), ended)[-2:]
    threading.Timer(0.5, cloud.extend, [rest]).start()
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        assert run_turn("acp-late", "the brief") == "end_turn"
    assert "first task done" in out.getvalue() and prompts == [], (out.getvalue(), prompts)
    assert reanswered == ["open"], reanswered
    # The turn is seen only once its response has left. A bridge that died just
    # before leaves it unseen, and a retry mirrors it again without sending.
    assert "seen:session_late" not in recall(), recall()

    def prompted(acp_id: str, text: str) -> str:
        params = {"sessionId": acp_id, "prompt": [{"type": "text", "text": text}]}
        with contextlib.redirect_stdout(shown := io.StringIO()):
            handle_prompt({"id": 1, "params": params})
        return shown.getvalue()

    again = SESSIONS["acp-again"] = Session("/repo", "acp-again")
    again.cloud_id = "session_late"
    shown = prompted("acp-again", "the brief")
    assert "first task done" in shown and '"stopReason": "end_turn"' in shown, shown
    assert prompts == [] and recall()["seen:session_late"] == "10", (prompts, recall())
    # A turn that ran and ended with no bridge is shown before a new message is sent.
    cloud.extend(
        cloud_log(*[ended] * len(cloud), said("second task"), answered_with("second done"), ended)[
            -3:
        ]
    )
    after_outage = SESSIONS["acp-after"] = Session("/repo", "acp-after")
    after_outage.cloud_id = "session_late"
    shown = prompted("acp-after", "continue")
    assert prompts == ["continue"] and recall()["seen:session_late"] == "16", (prompts, recall())
    assert -1 < shown.find("second done") < shown.find("did: continue"), shown
    # The same bridge, after a turn of its own failed with the message already
    # posted: the retry mirrors that turn and does not post the message again.
    after_outage.caught_up = False
    cloud.extend(
        cloud_log(*[ended] * len(cloud), said("third task"), answered_with("third done"), ended)[
            -3:
        ]
    )
    shown = prompted("acp-after", "third task")
    assert "third done" in shown and prompts == ["continue"], (shown, prompts)
    assert recall()["seen:session_late"] == "19", recall()
    # A catch-up that worked, then a send that failed: the turn failed, so Omnigent
    # dropped what it showed. The retry in the same bridge shows again what the
    # failed turn took off the queue, and then sends.
    after_outage.caught_up = False
    cloud.extend(
        cloud_log(*[ended] * len(cloud), said("fourth task"), answered_with("fourth done"), ended)[
            -3:
        ]
    )

    def no_route(*_: object) -> tuple[int, bool]:
        globals()["_send"] = cloud_send
        raise OSError("no route to host")

    globals()["_send"] = no_route
    shown = prompted("acp-after", "fifth task")
    assert "fourth done" in shown and "no route to host" in shown, shown
    assert recall()["seen:session_late"] == "19", recall()
    shown = prompted("acp-after", "fifth task")
    assert -1 < shown.find("fourth done") < shown.find("did: fifth task"), shown
    assert prompts == ["continue", "fifth task"], prompts
    # A turn the cloud cut off (a new CLI started mid-turn, then silence) has no
    # result. It ends as cut off, and the bridge asks the session to continue:
    # once in a turn of its own, and in place of a retried message.
    globals()["CUT_OFF_GRACE_S"] = 1
    short_stall, globals()["STALL_TIMEOUT_S"] = STALL_TIMEOUT_S, 60
    new_cli = ("worker", {"type": "system", "subtype": "turn_handoff_available"})

    def cut_off_once(_s: Session, text: str) -> tuple[int, bool]:
        globals()["_send"] = cloud_send
        prompts.append(text)
        rows = [*[ended] * len(cloud), said(text), answered_with("half done"), new_cli]
        cloud.extend(cloud_log(*rows)[-3:])
        return len(cloud) - 2, False

    globals()["_send"] = cut_off_once
    prompts.clear()
    shown = prompted("acp-after", "sixth task")
    assert prompts == ["sixth task", CONTINUE_PROMPT], (prompts, shown)
    assert -1 < shown.find("half done") < shown.find("cut the turn off") < shown.find("did: "), (
        shown
    )
    rows = [*[ended] * len(cloud), said("seventh task"), answered_with("half again"), new_cli]
    cloud.extend(cloud_log(*rows)[-3:])
    retried = SESSIONS["acp-cut"] = Session("/repo", "acp-cut")
    retried.cloud_id = "session_late"
    prompts.clear()
    shown = prompted("acp-cut", "seventh task")
    assert prompts == [CONTINUE_PROMPT] and "half again" in shown, (prompts, shown)
    assert backlog(retried, "seventh task", "") is None  # seen to the continued turn's end
    # A retried message's continuation that is cut off too fails: one continuation each.
    rows = [*[ended] * len(cloud), said("eighth task"), answered_with("half 8"), new_cli]
    cloud.extend(cloud_log(*rows)[-3:])
    globals()["_send"] = cut_off_once  # the continuation is cut off, a second would end
    again_cut = SESSIONS["acp-cut2"] = Session("/repo", "acp-cut2")
    again_cut.cloud_id = "session_late"
    prompts.clear()
    shown = prompted("acp-cut2", "eighth task")
    assert prompts == [CONTINUE_PROMPT] and "restarted mid-turn twice" in shown, (prompts, shown)

    # A new CLI mid-turn is no cut-off while the turn shows life after it (a tool's
    # progress), or while this host still answers a request of it.
    def turn_survives(sign_of_life: list[tuple[str, dict]], answering: bool) -> None:
        def send(_s: Session, text: str) -> tuple[int, bool]:
            prompts.append(text)
            rows = [said(text), answered_with("part"), new_cli, *sign_of_life]
            cloud.extend(cloud_log(*[ended] * len(cloud), *rows)[-len(rows) :])
            sent = len(cloud) - len(rows) + 1
            if answering:
                retried.answering.add("held")
            late = cloud_log(*[ended] * len(cloud), answered_with("whole"), ended)[-2:]
            threading.Timer(
                2.5, lambda: (retried.answering.discard("held"), cloud.extend(late))
            ).start()
            return sent, False

        globals()["_send"] = send
        prompts.clear()
        shown = prompted("acp-cut", "a long task")
        assert prompts == ["a long task"] and "whole" in shown, (prompts, shown)
        assert "cut the turn off" not in shown, shown

    turn_survives([("worker", {"type": "tool_progress"})], answering=False)
    turn_survives([], answering=True)
    # A first turn that is cut off is continued as any other.
    cloud.clear()

    def create_cut_off(_acp_id: str, fresh: Session, first: str) -> None:
        fresh.cloud_id = "session_late"
        cloud.extend(cloud_log(said(first), answered_with("half first"), new_cli))

    real_create, globals()["_create"] = _create, create_cut_off
    globals()["_send"] = cloud_send
    prompts.clear()
    SESSIONS["acp-first"] = Session("/repo", "acp-first")
    shown = prompted("acp-first", "a first task")
    assert prompts == [CONTINUE_PROMPT] and '"stopReason": "end_turn"' in shown, (prompts, shown)
    globals()["_create"] = real_create
    globals()["STALL_TIMEOUT_S"] = short_stall
    # A tool call runs once across bridges: its result is kept until delivered,
    # and a call cut short by a restart fails instead of running again.
    ran: list[dict] = []

    def tool(message: dict) -> dict:
        ran.append(message)
        return {"jsonrpc": "2.0", "id": message["id"], "result": len(ran)}

    call = {"jsonrpc": "2.0", "id": 9, "method": "tools/call", "params": {"name": "send"}}
    assert once("req-1", call, tool)["result"] == 1
    assert once("req-1", call, tool)["result"] == 1 and len(ran) == 1  # answer lost, read again
    _answer_file("req-1").write_text("")  # the bridge stopped while it ran
    assert "may have taken effect" in once("req-1", call, tool)["error"]["message"]
    _answer_file("req-1").write_text('{"jsonrpc": "2.0", "resu')  # a reply cut short
    assert "may have taken effect" in once("req-1", call, tool)["error"]["message"]
    assert len(ran) == 1
    # A delivered result stays a day: a bridge that listed the open requests before
    # the answer arrived reads the request again, and must not run the call again.
    sent_to: list[dict] = []
    real_deliver, globals()["deliver"] = deliver, lambda *args: sent_to.append(args[2])
    late_reader = Session("/repo", "acp-two")
    late_reader.cloud_id, late_reader.mcp = (
        "session_two",
        {"omnigent": type("P", (), {"handle": staticmethod(tool)})},
    )
    asked = {
        "request_id": "req-3",
        "request": {"subtype": "mcp_message", "server_name": "omnigent", "message": call},
    }
    real_answer_control(late_reader, asked)
    real_answer_control(late_reader, asked)  # the other bridge, from its older view of the log
    assert len(ran) == 2 and sent_to[0] == sent_to[1], (ran, sent_to)
    globals()["deliver"] = real_deliver
    forget_sent_answers()
    assert _answer_file("req-3").exists()  # sent just now
    old = time.time() - SENT_KEPT_S - 60
    os.utime(_answer_file("req-3").with_suffix(".sent"), (old, old))
    forget_sent_answers()
    assert not _answer_file("req-3").exists() and _answer_file("req-1").exists()  # unsent stays
    tries: list[str] = []

    def flaky_respond(_session: str, request_id: str, _response: dict) -> None:
        tries.append(request_id)
        if len(tries) < 3:
            raise urllib.error.URLError("no route")

    real_respond, globals()["respond"] = respond, flaky_respond
    real_nap, time.sleep = time.sleep, lambda _s: None
    deliver("session_x", "req-9", {})
    time.sleep, globals()["respond"] = real_nap, real_respond
    assert tries == ["req-9"] * 3, tries
    listing = {"jsonrpc": "2.0", "id": 10, "method": "tools/list"}
    assert [once("req-2", listing, tool)["result"] for _ in range(2)] == [3, 4]
    # No network is not a stall: the turn waits, and fails only when the session
    # can be reached and stays silent. The reason the stream gives is in the error.
    assert unreachable(urllib.error.URLError("no route")) and unreachable(TimeoutError())
    assert unreachable(http.client.IncompleteRead(b""))
    refused = urllib.error.HTTPError("https://x", 401, "Unauthorized", {}, None)
    assert not unreachable(refused) and not unreachable(RuntimeError("login expired"))
    globals()["STALL_TIMEOUT_S"] = 0.5
    away = Session("/", "acp-away")
    away.cloud_id, away.stream_error = "session_away", urllib.error.URLError("no route")
    waiting = away.events_while_alive()
    assert [next(waiting) for _ in range(3)] == [None] * 3 and away.offline
    away.stream_error = refused
    try:
        next(waiting)
        raise AssertionError("a session that refuses its stream never stalled")
    except RuntimeError as exc:
        assert "the stream fails: HTTP Error 401" in str(exc), exc
    # Time the host slept is not the cloud's silence: a clock that jumps hours
    # between two polls counts as one poll.
    real_time, jumps = time, itertools.count(0, 10_000)
    globals()["STALL_TIMEOUT_S"] = STALL_STEP_S * 2.5
    globals()["time"] = type("T", (), {"monotonic": staticmethod(lambda: next(jumps))})
    slept = Session("/", "acp-slept")
    slept.cloud_id = "session_slept"
    waiting = slept.events_while_alive()
    try:
        assert [next(waiting), next(waiting)] == [None, None]
        try:
            next(waiting)
            raise AssertionError("a silent session never stalled")
        except RuntimeError as exc:
            assert "made no progress" in str(exc), exc
    finally:
        globals()["time"] = real_time
    globals()["stream_events"] = real_stream_events
    streams = [
        [b":keepalive\n", b'data: {"sequence_num": "7", "payload": {"type": "user"}}\n'],
        urllib.error.URLError("network is unreachable"),
        [b'data: {"sequence_num": "8", "payload": {"type": "result"}}\n'],
    ]
    urls: list[str] = []
    naps: list[float] = []

    class FakeResponse(list):
        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    def fake_urlopen(req, timeout=None, **_):
        # Pin the call site: call_api must pass API_CALL_TIMEOUT_S to urlopen.
        # stream_events uses STREAM_IDLE_S; only assert for the sessions-API paths.
        if "/events/stream" not in req.full_url:
            assert timeout == API_CALL_TIMEOUT_S, (
                f"call_api timeout={timeout!r} != API_CALL_TIMEOUT_S={API_CALL_TIMEOUT_S!r}"
            )
        urls.append(req.full_url)
        if isinstance(stream := streams.pop(0), Exception):
            raise stream
        return FakeResponse(stream)

    globals()["access_token"] = lambda: "token"
    urllib.request.urlopen, real_urlopen = fake_urlopen, urllib.request.urlopen
    stub_time = {"sleep": staticmethod(naps.append), "strftime": staticmethod(time.strftime)}
    globals()["time"] = type("T", (), stub_time)
    try:
        seen = list(itertools.islice(stream_events("s", 6), 6))
    finally:
        urllib.request.urlopen = real_urlopen
    # A keepalive, an event, the stream's end, a drop (the error itself), then on.
    assert [e["sequence_num"] if isinstance(e, dict) else e for e in seen] == [
        None,
        "7",
        None,
        seen[3],
        "8",
        None,
    ], seen
    assert unreachable(seen[3]), seen
    # Reconnects after the last seen, waiting longer each time until a line arrives.
    assert [u.rsplit("=", 1)[1] for u in urls] == ["6", "7", "7"], urls
    assert naps == [1, 2], naps
    globals()["time"] = real_time
    check_lifetime()
    check_sigterm()
    check_archive_and_title()
    check_session_ended()
    check_reattach_controls_and_mode()
    print("self-check ok")


def check_reattach_controls_and_mode() -> None:
    """Re-attach dispatches unanswered controls once and re-applies permission_mode."""
    real_post_event = globals()["post_event"]
    posted: list[dict] = []
    globals()["post_event"] = lambda _cid, payload: posted.append(payload) or 9
    try:
        sess = Session("/repo", "acp-reattach-check")
        sess.cloud_id = "session_reattach_check"
        sess.source["permission_mode"] = "bypassPermissions"

        init_default = {
            "type": "system",
            "subtype": "init",
            "permissionMode": "default",
            "worker_epoch": 1,
            "uuid": "u1",
        }
        assert reapply_permission_mode(sess, init_default, 1) is True
        assert reapply_permission_mode(sess, init_default, 1) is False  # same init key
        assert (
            reapply_permission_mode(
                sess,
                {
                    **init_default,
                    "permissionMode": "bypassPermissions",
                    "worker_epoch": 2,
                    "uuid": "u2",
                },
                2,
            )
            is False
        )  # already matching
        assert (
            reapply_permission_mode(sess, {**init_default, "worker_epoch": 3, "uuid": "u3"}, 3)
            is True
        )
        sess.permission_mode_refused = True
        assert (
            reapply_permission_mode(sess, {**init_default, "worker_epoch": 4, "uuid": "u4"}, 4)
            is False
        )  # refused: do not loop
        assert len(posted) == 2
        assert all(
            p["request"] == {"subtype": "set_permission_mode", "mode": "bypassPermissions"}
            for p in posted
        )

        events = [
            {
                "sequence_num": "1",
                "payload": {
                    "type": "control_request",
                    "request_id": "done",
                    "request": {"subtype": "can_use_tool"},
                },
            },
            {
                "sequence_num": "2",
                "payload": {"type": "control_response", "response": {"request_id": "done"}},
            },
            {
                "sequence_num": "3",
                "payload": {
                    "type": "control_request",
                    "request_id": "cancelled",
                    "request": {"subtype": "can_use_tool"},
                },
            },
            {
                "sequence_num": "4",
                "payload": {"type": "control_cancel_request", "request_id": "cancelled"},
            },
            {
                "sequence_num": "5",
                "payload": {
                    "type": "control_request",
                    "request_id": "mode",
                    "request": {"subtype": "set_permission_mode"},
                },
            },
            {
                "sequence_num": "6",
                "payload": {
                    "type": "control_request",
                    "request_id": "open",
                    "request": {"subtype": "can_use_tool", "tool_name": "mcp__omnigent__x"},
                },
            },
        ]
        pending, settled, _asked = _scan_controls(events)
        assert [p["request_id"] for p in pending] == ["open"], pending
        assert settled == frozenset({"done", "cancelled"}), settled
        assert _permission_mode_refused(events) is False
        assert (
            _permission_mode_refused(
                [
                    {
                        "sequence_num": "7",
                        "payload": {
                            "type": "control_response",
                            "response": {
                                "subtype": "error",
                                "request_id": "set_permission_mode-x-bypassPermissions",
                            },
                        },
                    }
                ]
            )
            is True
        )
    finally:
        globals()["post_event"] = real_post_event


def check_session_ended() -> None:
    """``_omnigent/session_ended`` archives each cloud session once; a stop does not."""
    archived: list[str] = []
    failures = [True]

    def fake_archive(cloud_id: str) -> None:
        if failures and cloud_id == "session_flaky":
            failures.pop()
            raise urllib.error.URLError("no route to host")
        archived.append(cloud_id)

    saved, real_archive, real_state = dict(SESSIONS), archive, STATE_FILE
    SESSIONS.clear()
    globals()["archive"] = fake_archive
    sent: list[dict] = []
    real_send, globals()["send"] = send, sent.append
    try:
        for name, cloud_id in (
            ("acp-a", "session_a"),
            ("acp-none", None),
            ("acp-f", "session_flaky"),
        ):
            SESSIONS[name] = Session("/", name)
            SESSIONS[name].cloud_id = cloud_id
        with contextlib.suppress(SystemExit):
            stop()  # SIGTERM and stdin EOF end the bridge and leave the cloud sessions alone
        assert archived == [], archived
        answer_session_ended(7)
        assert archived == ["session_a"], archived
        assert len(sent) == 1 and sent[0]["id"] == 7 and "error" in sent[0], sent
        assert "session_flaky" in sent[0]["error"]["message"], sent
        answer_session_ended(None)  # a retry archives only what is left
        assert archived == ["session_a", "session_flaky"], archived
        answer_session_ended(8)
        assert archived == ["session_a", "session_flaky"], archived
        assert sent[-1] == {"jsonrpc": "2.0", "id": 8, "result": {}}, sent
        # A bridge started after an idle exit holds no session: it finds the cloud session
        # recorded for the one it is told about, and answers without archiving when it has none.
        SESSIONS.clear()
        sent.clear()
        globals()["STATE_FILE"] = Path(tempfile.mkdtemp()) / "sessions.json"
        remember("acp-recalled", "session_recalled")
        answer_session_ended(9, {"sessionId": "acp-unknown"})
        assert archived == ["session_a", "session_flaky"] and sent[-1]["id"] == 9, archived
        answer_session_ended(10, {"sessionId": "acp-recalled"})
        assert archived[-1] == "session_recalled" and sent[-1]["id"] == 10, archived
        answer_session_ended(
            11, {"sessionId": "acp-missing", "cloudSessionId": "session_explicit"}
        )
        assert archived[-1] == "session_explicit" and sent[-1]["id"] == 11, archived
    finally:
        globals()["archive"], globals()["send"] = real_archive, real_send
        globals()["STATE_FILE"] = real_state
        SESSIONS.clear()
        SESSIONS.update(saved)


def check_archive_and_title() -> None:
    """``--archive`` and ``--title`` make the CLI's own calls, on the session a target names."""
    calls: list[tuple[str, dict | None, str | None]] = []
    already: set[str] = set()

    def fake_api(path: str, body: dict | None = None, method: str | None = None) -> dict:
        calls.append((path, body, method))
        if path.endswith("/archive") and path in already:
            raise urllib.error.HTTPError(path, 409, "Conflict", {}, None)  # type: ignore[arg-type]
        already.add(path)
        return {}

    real_api, globals()["call_api"] = call_api, fake_api
    real_out = sys.stdout, sys.stderr
    sys.stdout, sys.stderr = io.StringIO(), io.StringIO()
    try:
        transcript = io.StringIO(
            f"user: go\nassistant: {MARKER}session_0123456789ab\n\n"
            f"user: again\nassistant: {MARKER}session_ABCDEFGHIJKL\n\nwork\n"
        )
        url = "https://claude.ai/code/cse_0123456789ab"
        assert command(["--archive", "-", url], transcript) == 0
        assert command(["--archive", "session_ABCDEFGHIJKL"], io.StringIO()) == 0  # archived
        assert command(["--title", "175-worker", url], io.StringIO()) == 0
        assert calls == [
            ("/v1/code/sessions/session_ABCDEFGHIJKL/archive", {}, None),  # the last marker
            ("/v1/code/sessions/cse_0123456789ab/archive", {}, None),
            ("/v1/code/sessions/session_ABCDEFGHIJKL/archive", {}, None),
            ("/v1/code/sessions/cse_0123456789ab", {"title": "175-worker"}, "PUT"),
        ], calls
        assert sys.stdout.getvalue().count("archived ") == 3, sys.stdout.getvalue()
        calls.clear()
        # A target that names no session archives nothing, not even the ones before it.
        assert command(["--archive", url, "-"], io.StringIO("user: hi\n")) == 1
        assert command(["--archive", "not-a-session"], io.StringIO()) == 1
        assert calls == [] and "names no cloud session" in sys.stderr.getvalue()

        def refused(path: str, *_: object, **__: object) -> dict:
            raise urllib.error.HTTPError(path, 404, "Not Found", {}, None)  # type: ignore[arg-type]

        globals()["call_api"] = refused
        assert command(["--archive", url], io.StringIO()) == 1
        assert command(["--title", "t", url], io.StringIO()) == 1
        # Run as a script, either flag reaches the command, before any login is read.
        for flag in ("--archive", "--title"):
            args = [flag, "x", "-"] if flag == "--title" else [flag, "not-a-session"]
            ran = subprocess.run(
                [sys.executable, __file__, *args], input="", capture_output=True, text=True
            )
            assert ran.returncode == 1 and "claude_cloud_acp.py:" in ran.stderr, ran
    finally:
        globals()["call_api"] = real_api
        sys.stdout, sys.stderr = real_out
    # The API answers an archive or a rename with an empty body or with JSON.
    sent: list[urllib.request.Request] = []
    replies = [b"", b'{"title": "t"}']

    def fake_urlopen(
        req: urllib.request.Request, timeout=None, **_: object
    ) -> contextlib.AbstractContextManager:
        # Pin the call site: call_api must pass API_CALL_TIMEOUT_S to urlopen.
        assert timeout == API_CALL_TIMEOUT_S, (
            f"call_api timeout={timeout!r} != API_CALL_TIMEOUT_S={API_CALL_TIMEOUT_S!r}"
        )
        sent.append(req)
        return contextlib.nullcontext(io.BytesIO(replies.pop(0)))

    real_urlopen, urllib.request.urlopen = urllib.request.urlopen, fake_urlopen
    try:
        assert call_api("/v1/code/sessions/s/archive", {}) == {}
        assert call_api("/v1/code/sessions/s", {"title": "t"}, method="PUT") == {"title": "t"}
    finally:
        urllib.request.urlopen = real_urlopen
    assert [r.get_method() for r in sent] == ["POST", "PUT"], sent


def cloud_session_of(target: str, stdin: io.TextIOBase) -> str:
    """The cloud session *target* names: its id, its claude.ai URL, or ``-`` for text on
    *stdin* with the bridge's ``cloud session:`` line (an Omnigent session's transcript),
    whose last such line counts, as on a resume."""
    if target == "-":
        ids = MARKER_RE.findall(stdin.read())
        if not ids:
            raise ValueError(f"no '{MARKER}<id>' line on stdin")
        return ids[-1]
    if match := SESSION_ID_RE.search(target):
        return match.group(1)
    raise ValueError(f"{target!r} names no cloud session")


def command(argv: list[str], stdin: io.TextIOBase = sys.stdin) -> int:
    """``--archive TARGET...`` or ``--title TITLE TARGET``: what ends or names an Omnigent session
    calls on its cloud session, since the bridge cannot tell a deleted session from a cancel."""
    import argparse

    parser = argparse.ArgumentParser(prog="claude_cloud_acp.py")
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--archive", nargs="+", metavar="TARGET")
    action.add_argument("--title", nargs=2, metavar=("TITLE", "TARGET"))
    args = parser.parse_args(argv)
    try:
        if args.title:
            title, target = args.title
            cloud_id = cloud_session_of(target, stdin)
            set_title(cloud_id, title)
            print(f"titled {cloud_id}")
            return 0
        cloud_ids = [cloud_session_of(target, stdin) for target in args.archive]
        for cloud_id in cloud_ids:
            archive(cloud_id)
            print(f"archived {cloud_id}")
    except (ValueError, OSError, http.client.HTTPException, RuntimeError) as exc:
        print(f"claude_cloud_acp.py: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    if "--self-check" in sys.argv:
        self_check()
    elif sys.argv[1:] == [CREATE_COMMAND]:
        run_create(sys.stdin)
    elif {"--archive", "--title"} & set(sys.argv):
        sys.exit(command(sys.argv[1:]))
    else:
        serve()
