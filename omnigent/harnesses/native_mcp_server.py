"""The ``serve-mcp`` stdio server every native harness launches.

It advertises the tools in the runner's ``tool_relay.json`` and forwards each
call to that relay. Every session keeps one, and a CLI waits on it at start-up,
so it imports only a few small standard-library modules and import-light
Omnigent leaves: never a harness bridge, ``omnigent.spec``, ``httpx``,
``urllib.request`` or ``http.server``, whose HTTP stacks cost more memory than
the rest of the process. ``tests/harnesses/claude_native/test_serve_mcp_imports.py``
holds the import set to an allow list.

``claude_native.bridge serve-mcp`` dispatches here before loading itself, for MCP
configs that name the older module.
"""

from __future__ import annotations

import argparse
import contextlib
import ipaddress
import json
import os
import queue
import socket
import socketserver
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from contextvars import ContextVar
from http import HTTPStatus
from io import BufferedIOBase
from pathlib import Path
from threading import Thread as _McpRequestThread
from typing import TypeVar
from urllib.parse import urlsplit

from omnigent.util.json_types import JsonObject as _JsonObject


def _record_startup_phase(phase: str) -> bool:
    """Record a startup trace phase when the caller opted into mcp_startup_trace."""
    mod = sys.modules.get("omnigent.native.mcp_startup_trace")
    if mod is None:
        return False
    return bool(mod.trace.record(phase))


#: The module every harness's MCP config runs with ``serve-mcp``.
SERVE_MCP_MODULE = "omnigent.harnesses.native_mcp_server"

# Not ``omnigent._platform.IS_WINDOWS``: that module loads far more than this one flag.
_IS_WINDOWS = sys.platform == "win32"

_ServerT = TypeVar("_ServerT", bound=socketserver.TCPServer)

# Mirrors ``omnigent.runtime.harnesses.paths``: importing it runs that package's
# plugin registry, which dwarfs everything else here.
HARNESS_TMP_PARENT_ENV_VAR = "OMNIGENT_HARNESS_TMP_PARENT"

# (mtime_ns, size, inode) -> parsed ``tool_relay.json``, per path.
_TOOL_RELAY_CACHE: dict[str, tuple[tuple[int, int, int], _JsonObject]] = {}

BRIDGE_DIR_ENV_VAR = "HARNESS_CLAUDE_NATIVE_BRIDGE_DIR"

# Bind/advertise coordinates for the bridge's HTTP servers (the tool relay and
# the MCP control ingress). These default to loopback (127.0.0.1) so an
# ordinary host keeps them off every other interface. Sandbox backends with
# SSRF hardening (e.g. OpenShell) deny loopback destinations unconditionally,
# making a loopback-advertised relay unreachable from hook subprocesses there;
# such an integrator opts into an all-interfaces bind by setting
# BRIDGE_BIND_HOST_ENV_VAR to "0.0.0.0" (the servers then advertise the host's
# routable address so those hooks can reach them). Ports come from a small
# stable pool a sandbox network policy can allowlist by exact host+port —
# OS-assigned ephemeral ports cannot be.
BRIDGE_BIND_HOST_ENV_VAR = "OMNIGENT_BRIDGE_BIND_HOST"

BRIDGE_PORT_POOL_ENV_VAR = "OMNIGENT_BRIDGE_PORT_POOL"

# Kept below Linux's default ephemeral range (32768+) so OS-assigned ports
# never collide with the pool. Several servers coexist per host (the MCP
# ingress plus one tool relay per session), hence a pool rather than one port.
DEFAULT_BRIDGE_PORT_POOL: tuple[int, ...] = tuple(range(28700, 28716))

_CONFIG_FILE = "bridge.json"

_SERVER_FILE = "server.json"

# Control socket of one ``serve-mcp`` process under the harness socket root,
# named by owner pid so a socket left behind by a dead process can be reaped.
_MCP_SOCKET_PREFIX = "mcp-"

_MCP_SOCKET_SUFFIX = ".sock"

_TOOL_RELAY_FILE = "tool_relay.json"

_LOST_CONNECTION_MESSAGE = (
    "Omnigent tools aren't available: this session's connection files are missing. "
    "If this doesn't clear within a few seconds, restart the session."
)
_connection_warning_lock = threading.Lock()
_connection_warning_folders: dict[Path, None] = {}

_MCP_SERVER_NAME = "omnigent"

_MCP_PROTOCOL_VERSION = "2024-11-05"

# The control POST carries an empty JSON object; anything larger is not ours.
_TOOLS_CHANGED_BODY_MAX_BYTES = 4096

# Active dispatch budget; each call excludes its own bounded approval waits.
_TOOL_CALL_TIMEOUT_S = 300.0

# A new session's relay is advertised only after its MCP tools are listed, which the
# runner bounds by the bridge's TOOLS_CHANGED_READY_TIMEOUT_S; callers stop waiting then.
_RELAY_SESSION_SETTLE_TIMEOUT_S = 30.0
_RELAY_SESSION_SETTLE_POLL_S = 0.1

# Folder that holds every Claude-native bridge directory; their configs always name a session.
_CLAUDE_NATIVE_ROOT_NAME = "claude-native"

_MCP_CALL_CANCEL_EVENT: ContextVar[threading.Event | None] = ContextVar(
    "mcp_call_cancel_event", default=None
)

# Socket inactivity budget. Whitespace heartbeats keep approval waits alive;
# the relay separately enforces active execution time and cancels disconnected calls.
_TOOL_RELAY_POST_TIMEOUT_S = _TOOL_CALL_TIMEOUT_S + 30.0

# Bounds for the headers either side of this process reads.
_MAX_HEADER_LINES = 100
_MAX_HEADER_LINE_BYTES = 65536

# Backstop per-request threads above any expected client tool-call fan-out.
_MAX_CONCURRENT_MCP_REQUESTS = 64

_MCP_PROGRESS_INTERVAL_S: float = 15.0


def _read_tool_relay(bridge_dir: Path) -> _JsonObject:
    """Return ``tool_relay.json``, parsing it again only after it changes.

    :param bridge_dir: Bridge directory holding the relay advertisement.
    :returns: The parsed object, shared between callers, or ``{}`` when missing.
    """
    path = bridge_dir / _TOOL_RELAY_FILE
    try:
        info = path.stat()
    except FileNotFoundError:
        _TOOL_RELAY_CACHE.pop(str(path), None)
        return {}
    # Stat before reading: a replace in between leaves the older key behind, so
    # the next call reads again.
    key = (info.st_mtime_ns, info.st_size, info.st_ino)
    cached = _TOOL_RELAY_CACHE.get(str(path))
    if cached is not None and cached[0] == key:
        return cached[1]
    relay = _read_json_file(path)
    _TOOL_RELAY_CACHE[str(path)] = (key, relay)
    return relay


def _harness_tmp_parent() -> Path:
    """Return the absolute harness socket root, without resolving symlinks."""
    configured = os.environ.get(HARNESS_TMP_PARENT_ENV_VAR)
    if configured:
        root = Path(configured).expanduser()
    elif _IS_WINDOWS:
        root = Path(tempfile.gettempdir()) / "omnigent"
    else:
        root = Path(f"/tmp/omnigent-{os.getuid()}")
    return Path(os.path.abspath(root))


def _process_alive(pid: int) -> bool:
    """Whether *pid* names a process (POSIX only: the Unix control socket's owner)."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _check_bridge_dir(bridge_dir: Path) -> None:
    """Refuse a bridge directory another local user could have planted or can swap.

    The directory and its parent must be real directories owned by this user
    (made owner-only if needed). Every directory above, up to the user's home or a
    temp root, must be owned by this user or root. The home directory, a temp root
    or the filesystem root is never a bridge directory itself.

    :param bridge_dir: Bridge directory about to receive ``server.json``.
    :raises RuntimeError: When any of those checks fails.
    """
    getuid = getattr(os, "getuid", None)
    if getuid is None:
        return
    uid = getuid()
    target = Path(os.path.abspath(bridge_dir.expanduser()))
    trusted = {
        os.path.abspath(path)
        for path in (os.path.expanduser("~"), tempfile.gettempdir(), os.environ.get("TMPDIR"))
        if path
    }
    for depth, path in enumerate((target, *target.parents)):
        is_root = str(path) in trusted or path == path.parent
        # Refused, not tightened: as root, the chmod would lock everyone else out.
        if depth == 0 and (is_root or str(path) == "/tmp"):
            raise RuntimeError(f"refusing to use {path!s}: is a shared root")
        if depth and is_root:
            return
        if depth < 2:
            _ensure_private_dir(path, uid)
            continue
        info = os.lstat(path)
        if info.st_uid not in (uid, 0):
            raise RuntimeError(f"refusing to use {path!s}: owned by uid {info.st_uid}")
        # Only the system's own links (macOS ``/var``) may redirect the path.
        if stat.S_ISLNK(info.st_mode) and info.st_uid != 0:
            raise RuntimeError(f"refusing to use {path!s}: is a symlink")


def _write_server_info(bridge_dir: Path, payload: _JsonObject) -> None:
    """Atomically write ``server.json``, owner-only, into a checked bridge directory."""
    _check_bridge_dir(bridge_dir)
    # mkstemp creates the file 0600.
    handle, tmp = tempfile.mkstemp(dir=bridge_dir, prefix=f".{_SERVER_FILE}.", suffix=".tmp")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(json.dumps(payload, separators=(",", ":")))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, bridge_dir / _SERVER_FILE)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)


def _read_json_file(path: Path) -> _JsonObject:
    """
    Read a JSON object file.

    :param path: JSON file path.
    :returns: Parsed object, or ``{}`` when missing/malformed.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return payload if isinstance(payload, dict) else {}


def _ensure_private_dir(path: Path, my_uid: int | None) -> None:
    """
    Create ``path`` as a 0o700 directory, or validate an existing one.

    :param path: Directory that must be owner-only, e.g. one bridge ancestor
        or the harness socket root.
    :param my_uid: Current uid, or ``None`` where POSIX ownership does not
        apply (Windows), which skips the owner and mode checks.
    :raises RuntimeError: If ``path`` exists as a symlink, a non-directory,
        or a directory owned by another uid.
    """
    try:
        os.mkdir(path, mode=0o700)
        return
    except FileExistsError:
        pass
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode):
        raise RuntimeError(f"refusing to use {path!s}: is a symlink")
    if not stat.S_ISDIR(st.st_mode):
        raise RuntimeError(f"refusing to use {path!s}: not a directory")
    if my_uid is not None and st.st_uid != my_uid:
        raise RuntimeError(
            f"refusing to use {path!s}: owned by uid {st.st_uid}, not current user ({my_uid})"
        )
    if my_uid is not None and (st.st_mode & 0o077) != 0:
        os.chmod(path, 0o700)


def _routable_local_address() -> str | None:
    """Return this host's routable IPv4 source address, or ``None``.

    Uses the UDP-connect trick: no packet is sent; the kernel just reports
    the source address it would pick to reach a routable destination
    (TEST-NET-1 here, never actually contacted). Hosts without a routable
    interface (or without a default route) return ``None``.
    """
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(("192.0.2.1", 80))
            address = str(probe.getsockname()[0])
        parsed = ipaddress.ip_address(address)
    except (OSError, ValueError):
        return None
    if parsed.is_loopback or parsed.is_link_local or parsed.is_unspecified:
        return None
    return address


def _bridge_bind_hosts() -> tuple[str, str]:
    """Return ``(bind_host, advertised_host)`` for bridge HTTP servers.

    Defaults to loopback (``127.0.0.1``) so the servers stay off every other
    interface on an ordinary host. :data:`BRIDGE_BIND_HOST_ENV_VAR` opts into
    a different posture: ``0.0.0.0`` binds all interfaces and advertises the
    host's routable address (falling back to loopback when none exists) —
    the setting an SSRF-hardened sandbox integrator uses, since such a
    sandbox denies the loopback default unconditionally. Any other value
    pins that exact host for both bind and advertisement.
    """
    override = os.environ.get(BRIDGE_BIND_HOST_ENV_VAR, "").strip()
    if not override:
        return "127.0.0.1", "127.0.0.1"
    if override != "0.0.0.0":
        return override, override
    return "0.0.0.0", _routable_local_address() or "127.0.0.1"


def _bridge_port_pool() -> tuple[int, ...]:
    """Return candidate bridge server ports: env override or the stable pool.

    :data:`BRIDGE_PORT_POOL_ENV_VAR` accepts comma-separated ports and
    inclusive ``start-end`` ranges, e.g. ``"28700-28703,29000"``. Malformed
    values fall back to :data:`DEFAULT_BRIDGE_PORT_POOL`.
    """
    raw = os.environ.get(BRIDGE_PORT_POOL_ENV_VAR, "").strip()
    if not raw:
        return DEFAULT_BRIDGE_PORT_POOL
    ports: list[int] = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        start_text, _, end_text = entry.partition("-")
        try:
            start = int(start_text)
            end = int(end_text) if end_text else start
        except ValueError:
            return DEFAULT_BRIDGE_PORT_POOL
        if not 0 < start <= end <= 65535:
            return DEFAULT_BRIDGE_PORT_POOL
        ports.extend(range(start, end + 1))
    return tuple(ports) if ports else DEFAULT_BRIDGE_PORT_POOL


def _bind_bridge_server(
    factory: Callable[[tuple[str, int]], _ServerT],
) -> tuple[_ServerT, str]:
    """Bind a bridge HTTP server and return it with its advertised base URL.

    Tries each pool port in order (skipping ports already bound by other
    bridge servers or unrelated processes), then falls back to an
    OS-assigned port so local use never fails when the pool is exhausted —
    though a sandbox allowlisting only the pool cannot reach that fallback.

    :param factory: Builds a bound, listening IPv4 server for one address.
    """
    bind_host, advertised_host = _bridge_bind_hosts()
    httpd: _ServerT | None = None
    for port in _bridge_port_pool():
        try:
            httpd = factory((bind_host, port))
        except OSError:
            continue
        break
    if httpd is None:
        httpd = factory((bind_host, 0))
    port = httpd.socket.getsockname()[1]
    return httpd, f"http://{advertised_host}:{port}"


def _serve_mcp(bridge_dir: Path) -> None:
    """
    Run the MCP stdio server and the local control HTTP endpoint.

    :param bridge_dir: Bridge directory path.
    :returns: None when stdin closes.
    """
    os.environ[BRIDGE_DIR_ENV_VAR] = str(bridge_dir)
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    if not isinstance(config, dict):
        raise SystemExit(f"bridge config missing: {bridge_dir / _CONFIG_FILE}")
    token = config.get("token")
    if not isinstance(token, str) or not token:
        raise SystemExit("bridge config missing token")
    _record_startup_phase("configuration_read")

    notification_queue: queue.Queue[_JsonObject | None] = queue.Queue()
    stdout_lock = threading.Lock()
    httpd = _start_http_ingress(bridge_dir, token, notification_queue)
    writer = threading.Thread(
        target=_notification_writer,
        args=(notification_queue, stdout_lock),
        name="claude-native-mcp-writer",
        daemon=True,
    )
    writer.start()
    try:
        _stdio_jsonrpc_loop(stdout_lock, bridge_dir)
    finally:
        notification_queue.put(None)
        httpd.shutdown()
        httpd.server_close()


def _start_http_ingress(
    bridge_dir: Path,
    token: str,
    notification_queue: queue.Queue[_JsonObject | None],
) -> socketserver.BaseServer:
    """
    Start the bridge control HTTP server.

    Currently only serves ``POST /tools-changed``, which queues a
    standard MCP ``notifications/tools/list_changed`` for the stdio
    writer to emit. It listens on a Unix domain socket, so a session
    costs no loopback TCP port for it: remote-dev port forwarders mirror
    every TCP listener to the laptop and cap how many they will. The
    :data:`BRIDGE_BIND_HOST_ENV_VAR` sandbox posture keeps the TCP bind
    from the port pool, as does Windows, which has no Unix sockets.

    :param bridge_dir: Bridge directory path.
    :param token: Bearer token used for local requests.
    :param notification_queue: Queue consumed by the MCP stdout
        writer thread.
    :returns: Started server; ``shutdown`` and ``server_close`` end it.
    """
    handler_cls = _handler_factory(token, notification_queue)
    server_info: _JsonObject = {
        "token": token,
        "pid": os.getpid(),
        "updated_at": time.time(),
    }
    httpd: socketserver.BaseServer
    if _IS_WINDOWS or os.environ.get(BRIDGE_BIND_HOST_ENV_VAR, "").strip():
        httpd, advertised_url = _bind_bridge_server(
            lambda address: _TcpControlServer(address, handler_cls)
        )
        server_info["url"] = advertised_url
    else:
        httpd, socket_path = _start_unix_control_server(handler_cls)
        server_info["socket"] = str(socket_path)
    _write_server_info(bridge_dir, server_info)
    thread = threading.Thread(
        target=httpd.serve_forever,
        name="claude-native-mcp-http",
        daemon=True,
    )
    thread.start()
    return httpd


class _TcpControlServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """Threaded control server on TCP, for Windows and the bind-host override."""

    allow_reuse_address = True
    daemon_threads = True


def _start_unix_control_server(
    handler_cls: type[socketserver.BaseRequestHandler],
) -> tuple[socketserver.BaseServer, Path]:
    """
    Bind the control server to a Unix domain socket and return it with the path.

    The socket lives directly under the harness socket root — short by
    design, since ``sun_path`` caps at 104 bytes on macOS — as
    ``mcp-<pid>.sock``. The root is made absolute (the runner reads the path
    from its own working directory) and validated as an owner-only directory,
    since a pre-created root would let another local user swap the socket.
    Sockets left behind by ``serve-mcp`` processes that died without cleanup
    (a killed pane) are reaped first, by owner pid.

    :param handler_cls: Request handler class.
    :returns: The bound, listening server and its socket path (mode 0600).
    """
    root = _harness_tmp_parent()
    # A configured root may be nested (``OMNIGENT_HARNESS_TMP_PARENT=.tmp/oa``);
    # only the leaf must be owner-only.
    root.parent.mkdir(parents=True, exist_ok=True)
    _ensure_private_dir(root, os.getuid())
    for stale in root.glob(f"{_MCP_SOCKET_PREFIX}*{_MCP_SOCKET_SUFFIX}"):
        try:
            owner = int(stale.name[len(_MCP_SOCKET_PREFIX) : -len(_MCP_SOCKET_SUFFIX)])
        except ValueError:
            continue
        if owner == os.getpid() or not _process_alive(owner):
            with contextlib.suppress(OSError):
                stale.unlink()
    socket_path = root / f"{_MCP_SOCKET_PREFIX}{os.getpid()}{_MCP_SOCKET_SUFFIX}"

    class _UnixControlServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
        """Threaded HTTP server on a Unix socket; removes the socket file on close."""

        daemon_threads = True

        def server_close(self) -> None:
            super().server_close()
            with contextlib.suppress(OSError):
                socket_path.unlink()

    httpd = _UnixControlServer(str(socket_path), handler_cls)
    os.chmod(socket_path, 0o600)
    return httpd, socket_path


def _read_headers(stream: BufferedIOBase) -> dict[str, str]:
    """Read HTTP header lines up to the blank line, keyed by lower-case name."""
    headers: dict[str, str] = {}
    for _ in range(_MAX_HEADER_LINES):
        line = stream.readline(_MAX_HEADER_LINE_BYTES)
        if line in (b"\r\n", b"\n", b""):
            return headers
        name, _, value = line.decode("iso-8859-1").partition(":")
        headers[name.strip().lower()] = value.strip()
    raise ConnectionError("too many HTTP headers")


def _handler_factory(
    token: str,
    notification_queue: queue.Queue[_JsonObject | None],
) -> type[socketserver.BaseRequestHandler]:
    """
    Create a control request handler bound to the MCP notification queue.

    It speaks just enough HTTP/1.0 for the runner's one request per connection.

    :param token: Bearer token expected in ``Authorization``.
    :param notification_queue: Queue receiving MCP notification
        payloads.
    :returns: A concrete :class:`socketserver.StreamRequestHandler` subclass.
    """

    class _ControlHandler(socketserver.StreamRequestHandler):
        """HTTP handler for local control calls from the harness."""

        def handle(self) -> None:
            """
            Answer ``GET /health`` or ``POST /tools-changed``.

            :returns: None.
            """
            request_line = self.rfile.readline(_MAX_HEADER_LINE_BYTES).split()
            if len(request_line) < 2:
                return
            method, path = request_line[0], request_line[1]
            headers = _read_headers(self.rfile)
            if method == b"GET" and path == b"/health":
                self._reply(HTTPStatus.OK, {"status": "ok"})
                return
            if method != b"POST" or path != b"/tools-changed":
                self._reply(HTTPStatus.NOT_FOUND)
                return
            if headers.get("authorization") != f"Bearer {token}":
                self._reply(HTTPStatus.UNAUTHORIZED)
                return
            try:
                length = int(headers.get("content-length") or 0)
            except ValueError:
                self._reply(HTTPStatus.BAD_REQUEST)
                return
            if not 0 <= length <= _TOOLS_CHANGED_BODY_MAX_BYTES:
                self._reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE)
                return
            # Drain the body before answering: the client writes it after the
            # headers, and closing first turns that write into EPIPE on a Unix
            # socket (TCP only surfaced it as a reset after the response).
            self.rfile.read(length)
            notification_queue.put(
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/tools/list_changed",
                    "params": {},
                }
            )
            self._reply(HTTPStatus.OK, {"ok": True})

        def _reply(self, status: HTTPStatus, payload: _JsonObject | None = None) -> None:
            """
            Send one HTTP response.

            :param status: Response status.
            :param payload: JSON body, or ``None`` for an empty one.
            :returns: None.
            """
            raw = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
            head = (
                f"HTTP/1.0 {status.value} {status.phrase}\r\n"
                "Content-Type: application/json\r\n"
                f"Content-Length: {len(raw)}\r\n\r\n"
            )
            self.wfile.write(head.encode("ascii") + raw)

    return _ControlHandler


def _notification_writer(
    notification_queue: queue.Queue[_JsonObject | None],
    stdout_lock: threading.Lock,
) -> None:
    """
    Copy queued MCP notifications to MCP stdout.

    :param notification_queue: Queue populated by the control HTTP
        endpoint.
    :param stdout_lock: Lock protecting JSON-RPC writes to stdout.
    :returns: None after a ``None`` sentinel.
    """
    while True:
        payload = notification_queue.get()
        if payload is None:
            return
        _write_jsonrpc(payload, stdout_lock)


def _stdio_jsonrpc_loop(
    stdout_lock: threading.Lock,
    bridge_dir: Path,
) -> None:
    """
    Run the minimal MCP JSON-RPC stdio loop.

    :param stdout_lock: Lock protecting JSON-RPC writes to stdout.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: None when stdin reaches EOF.
    """
    use_content_length = False
    request_slots = threading.BoundedSemaphore(_MAX_CONCURRENT_MCP_REQUESTS)
    pending_calls: dict[str, threading.Event] = {}
    pending_lock = threading.Lock()

    def dispatch(
        request_id: object, method: str, params: object, framed: bool, cancelled: threading.Event
    ) -> None:
        token = _MCP_CALL_CANCEL_EVENT.set(cancelled)
        try:
            _handle_and_write_mcp_request(
                request_id, method, params, bridge_dir, stdout_lock, framed, request_slots
            )
        finally:
            _MCP_CALL_CANCEL_EVENT.reset(token)
            key = json.dumps(request_id)
            with pending_lock:
                if pending_calls.get(key) is cancelled:
                    pending_calls.pop(key)

    while True:
        raw_line = sys.stdin.buffer.readline()
        if raw_line == b"":
            with pending_lock:
                for cancelled in pending_calls.values():
                    cancelled.set()
            return
        if raw_line.lower().startswith(b"content-length:"):
            use_content_length = True
            try:
                length = int(raw_line.decode("ascii", errors="ignore").split(":", 1)[1].strip())
            except ValueError:
                continue
            while True:
                header = sys.stdin.buffer.readline()
                if header in {b"\r\n", b"\n", b""}:
                    break
            if length <= 0:
                continue
            raw_payload = sys.stdin.buffer.read(length)
            if len(raw_payload) != length:
                return
            line = raw_payload.decode("utf-8", errors="replace").strip()
        else:
            line = raw_line.decode("utf-8", errors="replace").strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(message, dict):
            continue
        request_id = message.get("id")
        method = message.get("method")
        if method == "notifications/cancelled":
            params = message.get("params")
            if isinstance(params, dict):
                with pending_lock:
                    cancelled = pending_calls.get(json.dumps(params.get("requestId")))
                    if cancelled is not None:
                        cancelled.set()
            continue
        if request_id is None or not isinstance(method, str):
            continue
        if method == "tools/list":
            _record_startup_phase("tools_list_received")
        if request_slots.acquire(blocking=False):
            cancelled = threading.Event()
            with pending_lock:
                pending_calls[json.dumps(request_id)] = cancelled
            request_thread = _McpRequestThread(
                target=dispatch,
                args=(
                    request_id,
                    method,
                    message.get("params"),
                    use_content_length,
                    cancelled,
                ),
                name="claude-native-mcp-request",
                daemon=True,
            )
            try:
                request_thread.start()
            except RuntimeError:
                with pending_lock:
                    pending_calls.pop(json.dumps(request_id), None)
                request_slots.release()
            else:
                continue
        _write_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": "server busy"},
            },
            stdout_lock,
            framed=use_content_length,
        )


def _extract_progress_token(params: object) -> str | int | None:
    """
    Extract a progress token from MCP request params, if present.

    :param params: Decoded MCP request params (usually a dict).
    :returns: Progress token (str or int) or None.
    """
    if not isinstance(params, dict):
        return None
    meta = params.get("_meta")
    if isinstance(meta, dict):
        token = meta.get("progressToken")
        if isinstance(token, (str, int)) and not isinstance(token, bool):
            return token
    token = params.get("progressToken")
    if isinstance(token, (str, int)) and not isinstance(token, bool):
        return token
    return None


def _is_relay_tool_call(params: object, bridge_dir: Path) -> bool:
    """
    Whether a ``tools/call`` targets a tool routed through the Omnigent relay.

    :param params: Decoded MCP request params (usually a dict).
    :param bridge_dir: Bridge directory used to resolve the active relay.
    :returns: ``True`` when the named tool is served by the relay.
    """
    if not isinstance(params, dict):
        return False
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return False
    try:
        return name in _read_relay_tool_names(bridge_dir)
    except Exception:  # noqa: BLE001 - relay lookup failure means "not relayed"
        return False


class _McpProgressHeartbeat:
    """Context manager emitting periodic MCP progress notifications to reset client timeouts."""

    def __init__(
        self,
        progress_token: str | int | None,
        stdout_lock: threading.Lock,
        *,
        framed: bool = False,
        interval_s: float = _MCP_PROGRESS_INTERVAL_S,
    ) -> None:
        self._progress_token = progress_token
        self._stdout_lock = stdout_lock
        self._framed = framed
        self._interval_s = interval_s
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._progress_token is None or self._interval_s <= 0:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="mcp-progress-heartbeat",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=2.0)
            # Only forget a thread that actually exited; a writer blocked on a
            # full stdout pipe stays tracked (it exits on its next stop check).
            if not thread.is_alive():
                self._thread = None

    def _run(self) -> None:
        # Emit an immediate first tick so the client learns the call is alive
        # right away, then keep ticking every interval. MCP requires
        # ``progress`` to increase on every notification; a constant value may
        # be ignored (or rejected) by conforming clients.
        tick = 0
        while not self._stop_event.is_set():
            tick += 1
            notification: _JsonObject = {
                "jsonrpc": "2.0",
                "method": "notifications/progress",
                "params": {
                    "progressToken": self._progress_token,
                    "progress": tick,
                },
            }
            try:
                _write_jsonrpc(notification, self._stdout_lock, framed=self._framed)
            except Exception:  # noqa: BLE001 - progress failure must not interrupt execution
                break
            if self._stop_event.wait(self._interval_s):
                break

    def __enter__(self) -> _McpProgressHeartbeat:
        self.start()
        return self

    def __exit__(
        self,
        exc_type: object,
        exc_val: object,
        exc_tb: object,
    ) -> None:
        self.stop()


def _handle_and_write_mcp_request(
    request_id: object,
    method: str,
    params: object,
    bridge_dir: Path,
    stdout_lock: threading.Lock,
    framed: bool,
    request_slots: threading.BoundedSemaphore,
) -> None:
    """
    Handle one request without blocking the stdio reader.

    :param request_id: JSON-RPC request identifier returned to the client.
    :param method: JSON-RPC method name.
    :param params: Method parameters from the request.
    :param bridge_dir: Bridge directory used to resolve the active relay.
    :param stdout_lock: Lock serializing responses and notifications.
    :param framed: Whether to emit a Content-Length framed response.
    :param request_slots: Concurrency slot released after the response.
    :returns: None after the response is written.
    """
    # Heartbeat relay calls only: execution and approval waits are bounded.
    progress_token = (
        _extract_progress_token(params)
        if method == "tools/call" and _is_relay_tool_call(params, bridge_dir)
        else None
    )
    heartbeat = _McpProgressHeartbeat(progress_token, stdout_lock, framed=framed)
    if method == "initialize":
        _record_startup_phase("initialize_received")
    try:
        with heartbeat:
            result = _handle_mcp_request(method, params, bridge_dir)
        if method == "tools/list":
            _record_startup_phase("tools_list_handler_returned")
        response: _JsonObject = {
            "jsonrpc": "2.0",
            "id": request_id,
            "result": result,
        }
    except Exception as exc:  # noqa: BLE001 - request failure must not stop the server.
        response = {
            "jsonrpc": "2.0",
            "id": request_id,
            "error": {"code": -32603, "message": f"internal error: {exc}"},
        }
    try:
        _write_jsonrpc(response, stdout_lock, framed=framed)
        if "result" in response:
            if method == "initialize":
                _record_startup_phase("initialize_answered")
            elif method == "tools/list":
                _record_startup_phase("tools_list_served")
    finally:
        request_slots.release()


def _handle_mcp_request(
    method: str,
    params: object,
    bridge_dir: Path,
) -> _JsonObject:
    """
    Handle one MCP request.

    :param method: JSON-RPC method name, e.g. ``"initialize"``.
    :param params: Request params object.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: MCP result object.
    """
    if method == "initialize":
        return {
            "protocolVersion": _MCP_PROTOCOL_VERSION,
            "capabilities": {
                "tools": {"listChanged": True},
            },
            "serverInfo": {
                "name": _MCP_SERVER_NAME,
                "version": "0.1.0",
            },
            "instructions": (
                "Omnigent tools are available as MCP tools when the "
                "active Omnigent turn advertises them."
            ),
        }
    if method == "tools/list":
        return {"tools": _relay_mcp_tool_schemas(bridge_dir)}
    if method == "tools/call":
        return _call_mcp_tool(params, bridge_dir)
    if method == "ping":
        return {}
    return {}


def _relay_mcp_tool_schemas(bridge_dir: Path) -> list[_JsonObject]:
    """
    Return the active relay tools in MCP list shape.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: MCP tool descriptors, one per named relay tool.
    """
    return [
        _mcp_tool_schema_from_spec(tool_spec)
        for tool_spec in _read_relay_tool_specs(bridge_dir)
        if isinstance(tool_spec.get("name"), str) and tool_spec.get("name")
    ]


def _mcp_tool_schema_from_spec(tool_spec: _JsonObject) -> _JsonObject:
    """
    Convert an Omnigent tool schema dict into MCP tool-list shape.

    :param tool_spec: Tool schema from an active harness turn, e.g.
        ``{"name": "sys_os_shell", "parameters": {...}}``.
    :returns: MCP tool descriptor.
    """
    name = tool_spec.get("name")
    description = tool_spec.get("description")
    parameters = tool_spec.get("parameters")
    schema: _JsonObject = {
        "name": name if isinstance(name, str) else "",
        "description": description if isinstance(description, str) else "",
        "inputSchema": parameters if isinstance(parameters, dict) else _empty_object_schema(),
    }
    annotations = tool_spec.get("annotations")
    if isinstance(annotations, dict):
        schema["annotations"] = annotations
    return schema


def _warn_lost_connection(
    bridge_dir: Path, missing_path: Path, session_id: str | None = None
) -> None:
    """Warn once per folder, retaining the most recent 256 folders in memory."""
    try:
        if (bridge_dir / _CONFIG_FILE).is_file():
            return
    except OSError:
        return
    with _connection_warning_lock:
        if bridge_dir in _connection_warning_folders:
            return
        if len(_connection_warning_folders) >= 256:
            del _connection_warning_folders[next(iter(_connection_warning_folders))]
        _connection_warning_folders[bridge_dir] = None
    # Imported lazily so the happy serve-mcp path stays within its import allow-list.
    import logging

    logging.getLogger(__name__).warning(
        "%s session=%s missing=%s",
        _LOST_CONNECTION_MESSAGE,
        session_id or bridge_dir.name,
        missing_path,
    )


def warn_if_connection_files_missing(bridge_dir: Path, session_id: str) -> None:
    """Diagnose lost bridge config without mistaking relay startup for file loss."""
    _warn_lost_connection(bridge_dir, bridge_dir / _CONFIG_FILE, session_id)


def _call_mcp_tool(
    params: object,
    bridge_dir: Path,
) -> _JsonObject:
    """
    Execute one MCP tool call through the active relay.

    :param params: MCP tool-call params, e.g.
        ``{"name": "list_comments", "arguments": {}}``.
    :param bridge_dir: Bridge directory path used to read the
        active tool relay.
    :returns: MCP tool-call result.
    """
    if not isinstance(params, dict):
        return _mcp_error("tool call params must be an object")
    name = params.get("name")
    arguments = params.get("arguments")
    if not isinstance(name, str) or name not in _read_relay_tool_names(bridge_dir):
        relay = _read_tool_relay(bridge_dir)
        if not isinstance(relay.get("token"), str) or not isinstance(relay.get("url"), str):
            return _mcp_error(_LOST_CONNECTION_MESSAGE)
        return _mcp_error(f"unknown tool: {name!r}")
    if not isinstance(arguments, dict):
        arguments = {}
    meta = params.get("_meta")
    thread_id = meta.get("threadId") if isinstance(meta, dict) else None
    return _call_relay_tool(
        bridge_dir,
        name,
        arguments,
        caller_thread_id=thread_id if isinstance(thread_id, str) and thread_id else None,
    )


def _read_relay_tool_names(bridge_dir: Path) -> set[str]:
    """
    Return active relay tool names.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: Set of tool names currently advertised by the
        per-turn relay, e.g. ``{"sys_terminal_launch"}``.
    """
    return {
        name
        for name in (tool_spec.get("name") for tool_spec in _read_relay_tool_specs(bridge_dir))
        if isinstance(name, str) and name
    }


def _read_relay_tool_specs(bridge_dir: Path) -> list[_JsonObject]:
    """
    Return active relay tool schemas.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :returns: Normalized tool schema dicts. Missing or malformed
        relay files return an empty list.
    """
    relay = _read_tool_relay(bridge_dir)
    if not relay:
        _warn_lost_connection(bridge_dir, bridge_dir / _TOOL_RELAY_FILE)
    raw_tools = relay.get("tools") if isinstance(relay, dict) else None
    if not isinstance(raw_tools, list):
        return []
    return [tool for tool in raw_tools if isinstance(tool, dict)]


class _RelayResponse:
    """The relay's reply to one POST, read off its socket."""

    def __init__(self, stream: BufferedIOBase) -> None:
        parts = stream.readline(_MAX_HEADER_LINE_BYTES).decode("iso-8859-1").split(None, 2)
        if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
            raise ConnectionError("Omnigent tool relay closed without an HTTP response")
        self.status = int(parts[1])
        self.reason = parts[2].strip() if len(parts) > 2 else ""
        self.headers = _read_headers(stream)
        self._stream = stream

    def readline(self) -> bytes:
        return self._stream.readline()

    def read(self) -> bytes:
        length = self.headers.get("content-length")
        if length is None:
            return self._stream.read()
        body = self._stream.read(int(length))
        if len(body) != int(length):
            raise ConnectionError("Omnigent tool relay closed mid-response")
        return body

    def __enter__(self) -> _RelayResponse:
        return self

    def __exit__(self, *_exc: object) -> None:
        self._stream.close()


def _proxy_may_apply(host: str) -> bool:
    """Whether an environment proxy may stand between this process and the relay."""
    if host == "localhost" or host.startswith("127."):
        return False
    return any(os.environ.get(name) for name in ("http_proxy", "HTTP_PROXY"))


def _open_relay(url: str, body: bytes, token: str) -> _RelayResponse:
    """POST one JSON body to the relay and return its reply once the headers arrive.

    A bare socket, since the relay is a plain-HTTP server this package runs. A
    relay an environment proxy may apply to (the bind-host sandbox posture) goes
    through ``urllib.request``, loaded only then.

    :raises OSError: When the relay can't be reached or answers with an error status.
    """
    headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
    target = urlsplit(url)
    host = target.hostname or ""
    if target.scheme != "http" or _proxy_may_apply(host):
        from urllib import request

        req = request.Request(url, data=body, method="POST", headers=headers)
        return request.urlopen(req, timeout=_TOOL_RELAY_POST_TIMEOUT_S)
    head = "".join(f"{name}: {value}\r\n" for name, value in headers.items())
    # Bytes, so resolving the host doesn't load the IDNA codec and ``unicodedata``.
    address = (host.encode("ascii"), target.port or 80)
    with socket.create_connection(address, timeout=_TOOL_RELAY_POST_TIMEOUT_S) as sock:  # pyrefly: ignore[bad-argument-type]
        sock.sendall(
            f"POST {target.path} HTTP/1.0\r\nHost: {target.netloc}\r\n{head}"
            f"Content-Length: {len(body)}\r\n\r\n".encode("iso-8859-1")
            + body
        )
        # The stream keeps the connection open after this block releases the socket.
        stream = sock.makefile("rb")
    try:
        response = _RelayResponse(stream)
        if response.status >= 400:
            raise OSError(f"HTTP Error {response.status}: {response.reason}")
    except BaseException:
        stream.close()
        raise
    return response


def _bridge_session_id(bridge_dir: Path) -> str | None:
    """Return the session ``bridge.json`` serves, or ``None`` when it names none."""
    config = _read_json_file(bridge_dir / _CONFIG_FILE)
    for key in ("active_session_id", "conversation_id"):
        value = config.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _await_relay_serving_bridge_session(
    bridge_dir: Path, cancelled: threading.Event | None
) -> _JsonObject | None:
    """
    Return the advertised relay once it serves the bridge's active session.

    After a terminal transfer such as ``/clear`` the relay file can still name the previous
    session, whose relay refuses the call. A relay that names a session is used only when the
    bridge names the same one, or, outside the Claude-native root, when the bridge names none,
    which is what the relay itself accepts. Both files are re-read until they agree, the settle
    timeout passes, or the call is cancelled.

    :param bridge_dir: Bridge directory path used to read ``tool_relay.json``
        and ``bridge.json``.
    :param cancelled: The call's cancel event, or ``None`` when it has none.
    :returns: The ``tool_relay.json`` contents, or ``None`` when the relay
        never caught up or the call was cancelled first.
    """
    deadline = time.monotonic() + _RELAY_SESSION_SETTLE_TIMEOUT_S
    while cancelled is None or not cancelled.is_set():
        relay = _read_tool_relay(bridge_dir)
        relay_session_id = relay.get("session_id")
        if not isinstance(relay_session_id, str) or not relay_session_id:
            return relay
        active_session_id = _bridge_session_id(bridge_dir)
        if active_session_id == relay_session_id:
            return relay
        if active_session_id is None and bridge_dir.parent.name != _CLAUDE_NATIVE_ROOT_NAME:
            return relay
        if time.monotonic() >= deadline:
            return None
        if cancelled is not None:
            cancelled.wait(_RELAY_SESSION_SETTLE_POLL_S)
        else:
            time.sleep(_RELAY_SESSION_SETTLE_POLL_S)
    return None


def _call_relay_tool(
    bridge_dir: Path,
    name: str,
    arguments: _JsonObject,
    *,
    caller_thread_id: str | None = None,
) -> _JsonObject:
    """
    Call the active harness turn's tool relay.

    :param bridge_dir: Bridge directory path used to read
        ``tool_relay.json``.
    :param name: Tool name, e.g. ``"sys_terminal_launch"``.
    :param arguments: Decoded tool arguments.
    :param caller_thread_id: Codex thread that made the call, e.g. a side
        chat's forked thread; ``None`` when the harness sent none.
    :returns: MCP tool-call result.
    """
    cancelled = _MCP_CALL_CANCEL_EVENT.get()
    relay = _await_relay_serving_bridge_session(bridge_dir, cancelled)
    if relay is None:
        if cancelled is not None and cancelled.is_set():
            return _mcp_error("Omnigent tool call cancelled before dispatch")
        return _mcp_error(
            "active Omnigent tool relay does not serve the current session yet; retry shortly"
        )
    token = relay.get("token")
    url = relay.get("url")
    if not isinstance(token, str) or not isinstance(url, str):
        return _mcp_error(_LOST_CONNECTION_MESSAGE)
    body: _JsonObject = {"name": name, "arguments": arguments}
    if caller_thread_id is not None:
        body["caller_thread_id"] = caller_thread_id
    payload = json.dumps(body).encode("utf-8")
    first_connection = False
    try:
        if cancelled is not None and cancelled.is_set():
            return _mcp_error("Omnigent tool call cancelled before dispatch")
        first_connection = _record_startup_phase("relay_connection_attempt")
        with _open_relay(f"{url}/tool", payload, token) as resp:
            if first_connection:
                _record_startup_phase(
                    "relay_connection_failed"
                    if resp.status >= 400
                    else "relay_connection_succeeded"
                )
                first_connection = False
            headers = {name.lower(): value for name, value in resp.headers.items()}
            if headers.get("x-omnigent-relay-heartbeat") == "1":
                raw = ""
                for line in iter(resp.readline, b""):
                    if cancelled is not None and cancelled.is_set():
                        raise InterruptedError("Tool call cancelled; completion is unknown")
                    if line.strip():
                        raw = line.decode("utf-8")
                        break
                else:
                    raise ConnectionError(
                        "Omnigent tool relay closed before delivering its result"
                    )
            else:
                raw = resp.read().decode("utf-8")
    # ``OSError`` covers refused connections, error statuses and the timeout /
    # reset errors raised mid-read, so each returns a clean
    # MCP error instead of letting the exception propagate up
    # through ``_call_mcp_tool`` → ``_stdio_jsonrpc_loop`` and kill the MCP
    # server.
    except OSError as exc:
        if first_connection:
            _record_startup_phase("relay_connection_failed")
        detail = str(exc).strip() or type(exc).__name__
        return _mcp_error(
            f"failed to call Omnigent tool relay: {detail}. Completion is unknown; "
            "check the affected state before retrying."
        )
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError:
        return _mcp_error(
            "Omnigent tool relay returned malformed JSON. Completion is unknown; "
            "check the affected state before retrying."
        )
    if not isinstance(decoded, dict):
        return _mcp_error(
            "Omnigent tool relay returned non-object JSON. Completion is unknown; "
            "check the affected state before retrying."
        )
    return decoded


def _mcp_error(message: str) -> _JsonObject:
    """
    Build an MCP error-content tool result.

    :param message: Human-readable error message.
    :returns: MCP tool-call result marked as an error.
    """
    return {"content": [{"type": "text", "text": json.dumps({"error": message})}], "isError": True}


def _empty_object_schema() -> _JsonObject:
    """
    Return a minimal JSON object schema.

    :returns: ``{"type": "object", "properties": {}}``.
    """
    return {"type": "object", "properties": {}}


def _write_jsonrpc(
    payload: _JsonObject,
    stdout_lock: threading.Lock,
    *,
    framed: bool = False,
) -> None:
    """
    Write one JSON-RPC message to stdout.

    :param payload: JSON-RPC object to serialize.
    :param stdout_lock: Lock protecting stdout.
    :param framed: When ``True``, write MCP ``Content-Length`` framed output.
    :returns: None.
    """
    raw = json.dumps(payload, separators=(",", ":"))
    with stdout_lock:
        if framed:
            encoded = raw.encode("utf-8")
            sys.stdout.buffer.write(f"Content-Length: {len(encoded)}\r\n\r\n".encode("ascii"))
            sys.stdout.buffer.write(encoded)
            sys.stdout.buffer.flush()
        else:
            print(raw, flush=True)


def main(argv: list[str] | None = None) -> None:
    """
    CLI entrypoint for bridge helper processes.

    :param argv: Optional argv override excluding program name.
        ``None`` reads :data:`sys.argv`.
    :returns: None.
    """
    args = _parse_args(sys.argv[1:] if argv is None else argv)
    if args.command == "serve-mcp":
        _serve_mcp(Path(args.bridge_dir))
        return
    raise SystemExit(f"unknown command: {args.command}")


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """
    Parse bridge helper CLI arguments.

    :param argv: CLI argv excluding program name, e.g.
        ``["serve-mcp", "--bridge-dir", "/tmp/x"]``.
    :returns: Parsed argparse namespace.
    """
    parser = argparse.ArgumentParser(prog="python -m omnigent.harnesses.native_mcp_server")
    sub = parser.add_subparsers(dest="command", required=True)
    serve = sub.add_parser("serve-mcp")
    serve.add_argument("--bridge-dir", required=True)
    return parser.parse_args(argv)


if __name__ == "__main__":
    main()
