"""Affected-only real Android emulator E2E: Live Voice, and the accounts sign-in handoff.

The runner script selects this file, so both tests live here. Both build the
real debug APK (using the warm Gradle cache), install it on an already running phone emulator and
read its WebView through Chrome DevTools.

Live Voice: serves the built Omnigent web SPA over a local HTTP server + `adb reverse` with only
`/v1/sessions/{id}/voice` backed by a real loopback WebRTC peer, attaches to the real Android
WebView (`adb forward` + Playwright `connect_over_cdp`), taps Talk, and verifies real Android
WebView `getUserMedia({ audio: true })` and WebRTC media streaming reach `live` -> `muted` ->
`live` -> ended without `NotReadableError: Could not start audio source`.

Sign-in handoff: starts a real accounts-mode server with passkey login on, taps **Sign In** in the
app, signs in on the login page the app opened in the browser, and verifies the one-time code comes
back through `omnigent://auth/callback` and leaves the WebView signed in.
"""

from __future__ import annotations

import contextlib
import json
import mimetypes
import os
import queue
import re
import shutil
import socket
import subprocess
import threading
import time
import xml.etree.ElementTree as ET
import xml.sax.saxutils as xml_escape
from collections.abc import Callable
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse
from urllib.request import urlopen

import pytest
from playwright.sync_api import Browser, Page, Playwright, expect, sync_playwright
from playwright.sync_api import Error as PlaywrightError

from tests.e2e_ui.auth._accounts_server import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    spawn_accounts_server,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
ANDROID_DIR = REPO_ROOT / "web" / "android"
DEBUG_APK = ANDROID_DIR / "app" / "build" / "outputs" / "apk" / "debug" / "app-debug.apk"
WEB_UI_DIR = REPO_ROOT / "omnigent" / "server" / "static" / "web-ui"
APP_PACKAGE = "ai.omnigent.android"
MAIN_ACTIVITY = f"{APP_PACKAGE}/.MainActivity"
NAVIGATE_EXTRA = "ai.omnigent.android.NAVIGATE_PATH"
SESSION_ID = "android-e2e-voice-session"
AGENT_ID = "android-e2e-agent"
HOST_ID = "android-e2e-host"


def _find_android_sdk() -> Path:
    for env_var in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        val = os.environ.get(env_var)
        if val and Path(val).is_dir():
            return Path(val)
    default = Path.home() / "Android" / "Sdk"
    if default.is_dir():
        return default
    raise RuntimeError(
        "Android SDK not found. Set ANDROID_HOME or install the SDK under ~/Android/Sdk "
        "on a host providing the android-emulator capability."
    )


def _find_adb(sdk: Path) -> str:
    candidate = sdk / "platform-tools" / "adb"
    if candidate.is_file():
        return str(candidate)
    found = shutil.which("adb")
    if found:
        return found
    raise RuntimeError("adb binary not found under ANDROID_HOME/platform-tools or PATH")


def _adb(
    adb_bin: str, serial: str | None, *args: str, check: bool = True
) -> subprocess.CompletedProcess[str]:
    cmd = [adb_bin]
    if serial:
        cmd.extend(["-s", serial])
    cmd.extend(args)
    return subprocess.run(cmd, check=check, capture_output=True, text=True)


def _pick_phone_emulator(adb_bin: str) -> str:
    override = os.environ.get("ANDROID_SERIAL")
    if override:
        booted = _adb(adb_bin, override, "shell", "getprop", "sys.boot_completed").stdout.strip()
        if booted != "1":
            raise RuntimeError(
                f"Requested emulator {override} is not booted (sys.boot_completed={booted!r})"
            )
        return override

    devices_out = _adb(adb_bin, None, "devices").stdout
    serials = [
        line.split()[0]
        for line in devices_out.splitlines()[1:]
        if len(line.split()) >= 2 and line.split()[1] == "device"
    ]
    for serial in serials:
        characteristics = _adb(
            adb_bin, serial, "shell", "getprop", "ro.build.characteristics", check=False
        ).stdout.strip()
        if "watch" in characteristics.lower():
            continue
        booted = _adb(
            adb_bin, serial, "shell", "getprop", "sys.boot_completed", check=False
        ).stdout.strip()
        if booted == "1":
            return serial
    raise RuntimeError(
        "No warm booted phone Android emulator found via `adb devices`. "
        "Run on a host with the android-emulator capability and a booted phone AVD."
    )


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _web_ui_is_stale() -> bool:
    index_html = WEB_UI_DIR / "index.html"
    if not index_html.is_file():
        return True
    built_mtime = index_html.stat().st_mtime
    web_src = REPO_ROOT / "web" / "src"
    if web_src.is_dir() and any(
        path.stat().st_mtime > built_mtime for path in web_src.rglob("*") if path.is_file()
    ):
        return True
    web_index = REPO_ROOT / "web" / "index.html"
    return web_index.is_file() and web_index.stat().st_mtime > built_mtime


def _ensure_web_ui_built() -> float:
    start = time.monotonic()
    if not _web_ui_is_stale():
        return 0.0
    subprocess.run(["pnpm", "--filter", "web", "build"], cwd=REPO_ROOT, check=True)
    if not (WEB_UI_DIR / "index.html").is_file():
        raise RuntimeError(f"Built web UI missing at {WEB_UI_DIR / 'index.html'}")
    return time.monotonic() - start


def _build_debug_apk(sdk: Path) -> float:
    if os.environ.get("ANDROID_E2E_SKIP_APK_BUILD") == "1" and DEBUG_APK.is_file():
        return 0.0
    start = time.monotonic()
    env = {**os.environ, "ANDROID_HOME": str(sdk), "ANDROID_SDK_ROOT": str(sdk)}
    subprocess.run(
        ["./gradlew", ":app:assembleDebug"],
        cwd=ANDROID_DIR,
        env=env,
        check=True,
    )
    if not DEBUG_APK.is_file():
        raise RuntimeError(f"Debug APK not produced at {DEBUG_APK}")
    return time.monotonic() - start


class _LoopbackVoiceAnswerer:
    """Real Chromium WebRTC answerer for POST /v1/sessions/{id}/voice on a dedicated thread."""

    def __init__(self) -> None:
        self._requests: queue.Queue[tuple[str, Any, queue.Queue[Any]]] = queue.Queue()
        self._ready = threading.Event()
        self._startup_error: BaseException | None = None
        self._thread = threading.Thread(target=self._run, name="android-e2e-webrtc", daemon=True)
        self._thread.start()
        self._ready.wait(timeout=30)
        if self._startup_error is not None:
            raise RuntimeError(f"Failed to start WebRTC loopback peer: {self._startup_error}")

    def _run(self) -> None:
        pw = None
        browser: Browser | None = None
        try:
            pw = sync_playwright().start()
            browser = pw.chromium.launch(
                headless=True,
                args=[
                    "--use-fake-device-for-media-stream",
                    "--use-fake-ui-for-media-stream",
                    "--disable-features=WebRtcHideLocalIpsWithMdns",
                ],
            )
            context = browser.new_context()
            page = context.new_page()
            page.route(
                "http://127.0.0.1/android-voice-peer",
                lambda route: route.fulfill(
                    status=200,
                    content_type="text/html",
                    body="<!doctype html><html><body>android voice peer</body></html>",
                ),
            )
            page.goto("http://127.0.0.1/android-voice-peer")
            page.evaluate(
                """() => {
                  window.__androidVoicePeer = {
                    peer: null,
                    stream: null,
                    receivedChannels: [],
                    receivedTracks: 0,
                    connectionStates: [],
                  };
                }"""
            )
            self._ready.set()
            while True:
                op, payload, reply = self._requests.get()
                if op == "stop":
                    reply.put(("ok", None))
                    break
                try:
                    if op == "answer":
                        sdp = page.evaluate(
                            """async (offerSdp) => {
                              const state = window.__androidVoicePeer;
                              if (state.peer) state.peer.close();
                              if (state.stream) state.stream.getTracks().forEach((t) => t.stop());
                              const stream = await navigator.mediaDevices.getUserMedia({
                                audio: true,
                              });
                              const peer = new RTCPeerConnection();
                              state.peer = peer;
                              state.stream = stream;
                              state.receivedChannels = [];
                              state.receivedTracks = 0;
                              state.connectionStates = [];
                              stream.getTracks().forEach((track) => peer.addTrack(track, stream));
                              peer.ondatachannel = (event) => {
                                state.receivedChannels.push(event.channel.label);
                              };
                              peer.ontrack = () => {
                                state.receivedTracks += 1;
                              };
                              peer.onconnectionstatechange = () => {
                                state.connectionStates.push(peer.connectionState);
                              };
                              await peer.setRemoteDescription({ type: "offer", sdp: offerSdp });
                              const answer = await peer.createAnswer();
                              await peer.setLocalDescription(answer);
                              if (peer.iceGatheringState !== "complete") {
                                await new Promise((resolve) => {
                                  const finish = () => {
                                    clearTimeout(timer);
                                    peer.removeEventListener("icegatheringstatechange", onChange);
                                    resolve();
                                  };
                                  const onChange = () => {
                                    if (peer.iceGatheringState === "complete") finish();
                                  };
                                  const timer = setTimeout(finish, 3000);
                                  peer.addEventListener("icegatheringstatechange", onChange);
                                  onChange();
                                });
                              }
                              return peer.localDescription.sdp;
                            }""",
                            payload,
                        )
                        reply.put(("ok", sdp))
                    elif op == "stats":
                        stats = page.evaluate(
                            """() => ({
                              receivedChannels: window.__androidVoicePeer.receivedChannels,
                              receivedTracks: window.__androidVoicePeer.receivedTracks,
                              connectionStates: window.__androidVoicePeer.connectionStates,
                            })"""
                        )
                        reply.put(("ok", stats))
                except BaseException as exc:
                    reply.put(("err", exc))
        except BaseException as exc:
            self._startup_error = exc
            self._ready.set()
        finally:
            if browser is not None:
                browser.close()
            if pw is not None:
                pw.stop()

    def _call(self, op: str, payload: Any = None) -> Any:
        reply: queue.Queue[Any] = queue.Queue()
        self._requests.put((op, payload, reply))
        status, value = reply.get(timeout=30)
        if status == "err":
            raise value
        return value

    def answer_offer(self, offer_sdp: str) -> str:
        return str(self._call("answer", offer_sdp))

    def stats(self) -> dict[str, Any]:
        return dict(self._call("stats"))

    def close(self) -> None:
        if self._thread.is_alive():
            self._call("stop")
            self._thread.join(timeout=10)


class _AndroidTestServer:
    """Serves the built SPA plus minimal Omnigent API + mocked /voice endpoint."""

    def __init__(self, answer_offer: Callable[[str], str]) -> None:
        self.answer_offer = answer_offer
        self.offers: list[dict[str, Any]] = []
        self.stops: list[str] = []
        self.offer_received = threading.Event()
        self.release_answer = threading.Event()
        self.sse_connected = threading.Event()
        self._shutdown = threading.Event()
        server_ref = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, format: str, *args: Any) -> None:
                return

            def _send_json(self, payload: Any, status: int = 200) -> None:
                body = json.dumps(payload).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                self.wfile.write(body)

            def _session_payload(self) -> dict[str, Any]:
                return {
                    "id": SESSION_ID,
                    "object": "conversation",
                    "title": "Android Voice E2E Session",
                    "agent_id": AGENT_ID,
                    "agent_name": AGENT_ID,
                    "host_id": HOST_ID,
                    "workspace": "/android-e2e-workspace",
                    "status": "idle",
                    "created_at": 1_704_067_200,
                    "updated_at": 1_704_067_200,
                    "labels": {},
                    "permission_level": None,
                    "harness": "claude-native-ui",
                    "llm_model": "default",
                    "model_options": [],
                }

            def _list(self, rows: list[dict[str, Any]]) -> dict[str, Any]:
                return {
                    "object": "list",
                    "data": rows,
                    "first_id": rows[0]["id"] if rows else None,
                    "last_id": rows[-1]["id"] if rows else None,
                    "has_more": False,
                }

            def do_GET(self) -> None:
                path = urlparse(self.path).path
                if path == "/.well-known/omnigent.json":
                    self._send_json({"version": 1.0})
                    return
                if path == "/v1/info":
                    self._send_json(
                        {
                            "blocked_efforts": [],
                            "accounts_enabled": False,
                            "single_user": True,
                            "login_url": None,
                            "needs_setup": False,
                            "databricks_features": False,
                            "managed_sandboxes_enabled": False,
                            "sandbox_provider": None,
                            "sandbox_providers": [],
                            "sandbox_provider_capabilities": {},
                            "enabled_connections": [],
                            "sharing_mode": "off",
                            "public_sharing_enabled": False,
                            "server_version": "android-e2e",
                            "smart_routing_enabled": False,
                            "smart_routing_sources": {"external": False, "oss": False},
                            "features": {},
                            "harness_install_enabled": False,
                            "installable_harnesses": [],
                            "dictation_available": False,
                            "voice_conversation_available": True,
                            "circuit_breaker_available": False,
                            "branding": {
                                "app_name": None,
                                "heading": None,
                                "logos": {"main": None, "loading": None, "favicon": None},
                                "powered_by": True,
                            },
                        }
                    )
                    return
                if path == "/v1/me":
                    self._send_json({"user_id": "local", "is_admin": True})
                    return
                if path == "/health":
                    self._send_json(
                        {"sessions": {SESSION_ID: {"runner_online": True, "host_online": True}}}
                    )
                    return
                if path == "/v1/agents":
                    self._send_json(
                        self._list(
                            [
                                {
                                    "id": AGENT_ID,
                                    "object": "agent",
                                    "name": AGENT_ID,
                                    "description": "Android E2E agent",
                                    "harness": "claude-native-ui",
                                    "mcp_servers": [],
                                    "policies": [],
                                    "terminals": [],
                                }
                            ]
                        )
                    )
                    return
                if path == "/v1/hosts":
                    self._send_json(
                        {
                            "hosts": [
                                {
                                    "host_id": HOST_ID,
                                    "name": "Local host",
                                    "owner": "local",
                                    "status": "online",
                                    "configured_harnesses": {"claude-native-ui": True},
                                }
                            ]
                        }
                    )
                    return
                if path == "/v1/harnesses":
                    self._send_json(
                        {
                            "data": [{"id": "claude-native-ui", "name": "claude-native-ui"}],
                            "setup_steps": {},
                        }
                    )
                    return
                if path == "/v1/sessions":
                    self._send_json(self._list([self._session_payload()]))
                    return
                if path == "/v1/sessions/projects":
                    self._send_json([])
                    return
                if path == f"/v1/sessions/{SESSION_ID}":
                    self._send_json(self._session_payload())
                    return
                if path == f"/v1/sessions/{SESSION_ID}/agent":
                    self._send_json(
                        {
                            "id": AGENT_ID,
                            "object": "agent",
                            "name": AGENT_ID,
                            "description": "Android E2E agent",
                            "harness": "claude-native-ui",
                            "mcp_servers": [],
                            "policies": [],
                            "terminals": [],
                        }
                    )
                    return
                if path in (
                    f"/v1/sessions/{SESSION_ID}/stream",
                    f"/v1/sessions/{SESSION_ID}/events",
                ):
                    self.send_response(200)
                    self.send_header("Content-Type", "text/event-stream")
                    self.send_header("Cache-Control", "no-cache")
                    self.send_header("Connection", "keep-alive")
                    self.end_headers()
                    server_ref.sse_connected.set()
                    try:
                        self.wfile.write(b": connected\n\n")
                        self.wfile.flush()
                        while not server_ref._shutdown.wait(1.0):
                            self.wfile.write(b": keepalive\n\n")
                            self.wfile.flush()
                    except (BrokenPipeError, ConnectionResetError, OSError):
                        pass
                    return
                if path == "/v1/projects/order":
                    self._send_json({"ordered_project_ids": None, "sort_mode": "alphabetical"})
                    return
                if path.startswith("/v1/"):
                    if path.endswith("/skills") or path == "/v1/skills":
                        self._send_json({"skills": []})
                    elif path.endswith("/mcp-servers"):
                        self._send_json({"mcp_servers": []})
                    elif path.endswith("/model-options"):
                        self._send_json({"models": [], "routable_models": []})
                    elif "/resources/environments/" in path or "/resources/github" in path:
                        self._send_json({"detail": "Not found"}, status=404)
                    else:
                        self._send_json(self._list([]))
                    return

                # Static SPA assets with index.html fallback for client-side routes like /c/<id>.
                rel = path.lstrip("/")
                candidate = (WEB_UI_DIR / rel).resolve() if rel else WEB_UI_DIR / "index.html"
                if (
                    not str(candidate).startswith(str(WEB_UI_DIR.resolve()))
                    or not candidate.is_file()
                ):
                    candidate = WEB_UI_DIR / "index.html"
                content = candidate.read_bytes()
                ctype = mimetypes.guess_type(str(candidate))[0] or "application/octet-stream"
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

            def do_POST(self) -> None:
                path = urlparse(self.path).path
                length = int(self.headers.get("Content-Length", "0"))
                raw = self.rfile.read(length) if length > 0 else b"{}"
                body = json.loads(raw.decode("utf-8") or "{}")
                if path == f"/v1/sessions/{SESSION_ID}/voice":
                    server_ref.offers.append(body)
                    server_ref.offer_received.set()
                    server_ref.release_answer.wait(timeout=15.0)
                    answer_sdp = server_ref.answer_offer(body["sdp"])
                    self._send_json({"voice_id": "android-e2e-call", "sdp": answer_sdp})
                    return
                self._send_json({})

            def do_PUT(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                if length > 0:
                    self.rfile.read(length)
                self._send_json({})

            def do_DELETE(self) -> None:
                path = urlparse(self.path).path
                if path == f"/v1/sessions/{SESSION_ID}/voice/android-e2e-call":
                    server_ref.stops.append("DELETE")
                self._send_json({})

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self._httpd.daemon_threads = True
        self.port = int(self._httpd.server_address[1])
        self._thread = threading.Thread(
            target=self._httpd.serve_forever, name="android-e2e-http", daemon=True
        )
        self._thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self) -> None:
        self._shutdown.set()
        self._httpd.shutdown()
        self._httpd.server_close()
        self._thread.join(timeout=5)


def _seed_server_prefs(adb_bin: str, serial: str, server_url: str) -> None:
    escaped = xml_escape.escape(server_url)
    xml = (
        "<?xml version='1.0' encoding='utf-8' standalone='yes' ?>\n"
        "<map>\n"
        f'    <string name="current_server_url">{escaped}</string>\n'
        f'    <string name="recent_server_urls">{escaped}</string>\n'
        "</map>\n"
    )
    _adb(adb_bin, serial, "shell", "run-as", APP_PACKAGE, "mkdir", "-p", "shared_prefs")
    proc = subprocess.run(
        [
            adb_bin,
            "-s",
            serial,
            "shell",
            "run-as",
            APP_PACKAGE,
            "tee",
            "shared_prefs/ai.omnigent.android.servers.xml",
        ],
        input=xml,
        text=True,
        capture_output=True,
        check=True,
    )
    assert proc.returncode == 0


def _wait_for_webview_devtools_socket(adb_bin: str, serial: str, timeout: float = 25.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pid = _adb(adb_bin, serial, "shell", "pidof", APP_PACKAGE, check=False).stdout.strip()
        if pid:
            first_pid = pid.split()[0]
            sockets = _adb(adb_bin, serial, "shell", "cat", "/proc/net/unix", check=False).stdout
            target = f"webview_devtools_remote_{first_pid}"
            if target in sockets:
                return target
        time.sleep(0.3)
    raise TimeoutError("Timed out waiting for Android WebView DevTools socket")


def _wait_for_cdp_target(cdp_port: int, url_prefix: str, timeout: float = 20.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urlopen(f"http://127.0.0.1:{cdp_port}/json/list", timeout=2.0) as resp:
                targets = json.loads(resp.read().decode("utf-8"))
            if any(
                isinstance(target, dict) and str(target.get("url", "")).startswith(url_prefix)
                for target in targets
            ):
                return
        except OSError:
            pass
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for WebView DevTools target at {url_prefix}")


def _connect_to_webview(pw: Playwright, cdp_port: int) -> Browser:
    """Attach without Playwright's download setup, a browser-wide command a WebView rejects."""
    return pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}", no_defaults=True)


def _wait_for_cdp_page(cdp_browser: Browser, url_prefix: str, timeout: float = 20.0) -> Page:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        pages = [page for ctx in cdp_browser.contexts for page in ctx.pages]
        for page in pages:
            if page.url.startswith(url_prefix):
                return page
        if pages:
            pages[0].wait_for_timeout(200)
        else:
            time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for Android WebView page at {url_prefix}")


def _tap_text(adb_bin: str, serial: str, text: str, timeout: float = 30.0) -> None:
    """Tap the native view showing *text* (any case: buttons may render it in capitals)."""
    deadline = time.monotonic() + timeout
    seen: list[str] = []
    while time.monotonic() < deadline:
        dump = _adb(
            adb_bin, serial, "exec-out", "uiautomator", "dump", "/dev/tty", check=False
        ).stdout
        xml = dump[dump.find("<?xml") : dump.rfind(">") + 1]
        nodes = list(ET.fromstring(xml).iter("node")) if xml else []
        seen = [node.get("text", "") for node in nodes if node.get("text")]
        for node in nodes:
            if node.get("text", "").lower() != text.lower():
                continue
            left, top, right, bottom = map(int, re.findall(r"\d+", node.get("bounds", "")))
            x, y = (left + right) // 2, (top + bottom) // 2
            _adb(adb_bin, serial, "shell", "input", "tap", str(x), str(y))
            return
        time.sleep(0.5)
    raise TimeoutError(f"No view showing {text!r}; the screen shows {seen}")


def _wait_for_chrome_devtools(adb_bin: str, serial: str, timeout: float = 30.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sockets = _adb(adb_bin, serial, "shell", "cat", "/proc/net/unix", check=False).stdout
        if "@chrome_devtools_remote" in sockets:
            return
        time.sleep(0.3)
    raise TimeoutError("Chrome never opened on the emulator (no DevTools socket)")


def _sign_in_in_the_browser(cdp_port: int, server_url: str) -> dict[str, list[str]]:
    """Sign in on the login page the app opened; returns that page's query."""
    login_url = f"{server_url}/login?mobile_handoff=1"
    _wait_for_cdp_target(cdp_port, login_url, timeout=30.0)
    with sync_playwright() as pw:
        chrome = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{cdp_port}")
        try:
            tab = _wait_for_cdp_page(chrome, login_url)
            query = parse_qs(urlparse(tab.url).query)
            tab.locator("#login-username").fill(ADMIN_USERNAME)
            password = tab.locator("#login-password")
            password.fill(ADMIN_PASSWORD)
            # Enter submits the form natively. Chrome's soft keyboard shifts the viewport, so a
            # pointer click on the button can be intercepted.
            password.press("Enter", no_wait_after=True)
            # Auth Tab closes on the app link by itself. A browser that blocks the link leaves this
            # button, which the user taps.
            open_app = tab.get_by_role("link", name="Open the app")
            with contextlib.suppress(PlaywrightError):
                open_app.click(timeout=5_000, no_wait_after=True)
            return query
        finally:
            chrome.close()


def _webview_identity(adb_bin: str, serial: str, server_url: str) -> tuple[str, dict[str, Any]]:
    """Wait for the app's page; returns who its WebView is signed in as, and the session cookie."""
    cdp_port = _free_port()
    socket_name = _wait_for_webview_devtools_socket(adb_bin, serial)
    _adb(adb_bin, serial, "forward", f"tcp:{cdp_port}", f"localabstract:{socket_name}")
    try:
        _wait_for_cdp_target(cdp_port, server_url, timeout=30.0)
        with sync_playwright() as pw:
            webview = _connect_to_webview(pw, cdp_port)
            try:
                page = _wait_for_cdp_page(webview, server_url)
                expect(page.locator(".app-shell")).to_be_visible(timeout=20_000)
                assert urlparse(page.url).path != "/login"
                user_id = page.evaluate(
                    """async () => {
                        const r = await fetch("/auth/me", { cache: "no-store" });
                        return r.ok ? (await r.json()).id : null;
                    }"""
                )
                # Asked of the page: a WebView rejects Playwright's browser-wide cookie read.
                cdp = page.context.new_cdp_session(page)
                cookies = cdp.send("Network.getCookies", {"urls": [server_url]})["cookies"]
                [cookie] = [c for c in cookies if c["name"] == "ap_session"]
                return user_id, cookie
            finally:
                webview.close()
    finally:
        _adb(adb_bin, serial, "forward", "--remove", f"tcp:{cdp_port}", check=False)


def test_android_accounts_sign_in_handoff_on_real_emulator(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The real APK signs its WebView in through a browser tab, a one-time code and PKCE.

    The tab signs in with a password: the code, its redirect and the exchange are the same for a
    passkey, whose ceremony ``tests/e2e_ui/auth/test_passkey_login_e2e.py`` runs in Chromium.
    """
    sdk = _find_android_sdk()
    adb_bin = _find_adb(sdk)
    serial = _pick_phone_emulator(adb_bin)
    _ensure_web_ui_built()
    _build_debug_apk(sdk)
    # Passkey login comes with the approval broker; the manifest then offers the handoff.
    monkeypatch.setenv("OMNIGENT_FEATURES", "approval_broker")

    # No turn runs, so no model is needed: the address answers nothing.
    servers = spawn_accounts_server("http://127.0.0.1:9", tmp_path, browser_host="localhost")
    server = next(servers)
    port = str(urlparse(server.public_url).port)
    chrome_port = _free_port()
    try:
        _adb(adb_bin, serial, "install", "-r", str(DEBUG_APK))
        notifications = "android.permission.POST_NOTIFICATIONS"
        _adb(adb_bin, serial, "shell", "pm", "grant", APP_PACKAGE, notifications, check=False)
        # Chrome's first-run screens would cover the login page.
        flags = "chrome --disable-fre --no-first-run --no-default-browser-check"
        command_line = f"echo '{flags}' > /data/local/tmp/chrome-command-line"
        _adb(adb_bin, serial, "shell", command_line)
        _adb(adb_bin, serial, "shell", "am", "set-debug-app", "--persistent", "com.android.chrome")
        _adb(adb_bin, serial, "shell", "am", "force-stop", "com.android.chrome")
        _adb(adb_bin, serial, "reverse", f"tcp:{port}", f"tcp:{port}")
        _adb(adb_bin, serial, "shell", "am", "force-stop", APP_PACKAGE)
        _seed_server_prefs(adb_bin, serial, server.public_url)
        _adb(adb_bin, serial, "shell", "am", "start", "-n", MAIN_ACTIVITY)

        # A launch asks before it opens the browser.
        _tap_text(adb_bin, serial, "Sign In")
        _wait_for_chrome_devtools(adb_bin, serial)
        chrome_socket = "localabstract:chrome_devtools_remote"
        _adb(adb_bin, serial, "forward", f"tcp:{chrome_port}", chrome_socket)
        query = _sign_in_in_the_browser(chrome_port, server.public_url)
        assert re.fullmatch(
            r"omnigent://auth/callback\?state=[A-Za-z0-9_-]{43}", query["redirect_uri"][0]
        )
        assert query["code_challenge_method"] == ["S256"]
        assert re.fullmatch(r"[A-Za-z0-9_-]{43}", query["code_challenge"][0])

        user_id, cookie = _webview_identity(adb_bin, serial, server.public_url)
        assert user_id == ADMIN_USERNAME
        assert cookie["httpOnly"] is True
        assert cookie["sameSite"] == "Lax"

        # The session outlives the app: a relaunch opens the app page with no sign-in.
        _adb(adb_bin, serial, "shell", "am", "force-stop", APP_PACKAGE)
        _adb(adb_bin, serial, "shell", "am", "start", "-n", MAIN_ACTIVITY)
        assert _webview_identity(adb_bin, serial, server.public_url)[0] == ADMIN_USERNAME
    finally:
        _adb(adb_bin, serial, "forward", "--remove", f"tcp:{chrome_port}", check=False)
        _adb(adb_bin, serial, "reverse", "--remove", f"tcp:{port}", check=False)
        _adb(adb_bin, serial, "shell", "am", "force-stop", APP_PACKAGE, check=False)
        # A Chrome tab left in front would hide the app from the next test.
        _adb(adb_bin, serial, "shell", "am", "force-stop", "com.android.chrome", check=False)
        _adb(adb_bin, serial, "shell", "am", "clear-debug-app", check=False)
        _adb(
            adb_bin,
            serial,
            "shell",
            "rm",
            "-f",
            "/data/local/tmp/chrome-command-line",
            check=False,
        )
        servers.close()


def test_android_webview_live_voice_on_real_emulator() -> None:
    """Real Android WebView starts Live Voice with native getUserMedia, zero NotReadableError."""
    total_start = time.monotonic()
    sdk = _find_android_sdk()
    adb_bin = _find_adb(sdk)

    attach_start = time.monotonic()
    serial = _pick_phone_emulator(adb_bin)
    emulator_attach_s = time.monotonic() - attach_start

    web_build_s = _ensure_web_ui_built()
    apk_build_s = _build_debug_apk(sdk)

    answerer = _LoopbackVoiceAnswerer()
    server = _AndroidTestServer(answerer.answer_offer)
    cdp_port = _free_port()
    try:
        install_start = time.monotonic()
        _adb(adb_bin, serial, "install", "-r", str(DEBUG_APK))
        _adb(
            adb_bin, serial, "shell", "pm", "grant", APP_PACKAGE, "android.permission.RECORD_AUDIO"
        )
        _adb(
            adb_bin,
            serial,
            "shell",
            "pm",
            "grant",
            APP_PACKAGE,
            "android.permission.POST_NOTIFICATIONS",
            check=False,
        )
        _adb(adb_bin, serial, "reverse", f"tcp:{server.port}", f"tcp:{server.port}")
        _adb(adb_bin, serial, "shell", "am", "force-stop", APP_PACKAGE)
        _seed_server_prefs(adb_bin, serial, server.url)
        _adb(
            adb_bin,
            serial,
            "shell",
            "am",
            "start",
            "-n",
            MAIN_ACTIVITY,
            "--es",
            NAVIGATE_EXTRA,
            f"/c/{SESSION_ID}",
        )
        devtools_socket = _wait_for_webview_devtools_socket(adb_bin, serial)
        _adb(adb_bin, serial, "forward", f"tcp:{cdp_port}", f"localabstract:{devtools_socket}")
        _wait_for_cdp_target(cdp_port, server.url)
        install_launch_s = time.monotonic() - install_start

        test_start = time.monotonic()
        with sync_playwright() as pw:
            cdp_browser = _connect_to_webview(pw, cdp_port)
            try:
                page = _wait_for_cdp_page(cdp_browser, server.url)
                if f"/c/{SESSION_ID}" not in page.url:
                    page.goto(f"{server.url}/c/{SESSION_ID}")

                expect(page.locator(".app-shell")).to_have_attribute(
                    "data-android-native", "true", timeout=20_000
                )
                assert page.evaluate("() => window.omnigentNative?.kind") == "android"

                talk = page.get_by_role("button", name="Talk", exact=True)
                expect(talk).to_be_visible(timeout=20_000)

                # Passive observer: delegates straight to Android WebView's real getUserMedia.
                page.evaluate(
                    """() => {
                      const original = navigator.mediaDevices.getUserMedia.bind(
                        navigator.mediaDevices
                      );
                      window.__androidGumLog = [];
                      navigator.mediaDevices.getUserMedia = async (constraints) => {
                        try {
                          const stream = await original(constraints);
                          window.__androidGumLog.push({
                            constraints,
                            ok: true,
                            tracks: stream.getAudioTracks().length,
                          });
                          return stream;
                        } catch (err) {
                          window.__androidGumLog.push({
                            constraints,
                            ok: false,
                            name: err?.name || "",
                            message: err?.message || String(err),
                          });
                          throw err;
                        }
                      };
                    }"""
                )

                talk.click()

                expect(page.get_by_text("connecting", exact=True)).to_be_visible(timeout=15_000)
                assert server.offer_received.wait(timeout=15.0), (
                    "Timed out waiting for voice offer"
                )
                server.release_answer.set()

                mute = page.get_by_role("button", name="Mute", exact=True)
                expect(mute).to_be_visible(timeout=15_000)
                expect(page.get_by_text("live", exact=True)).to_be_visible(timeout=15_000)
                end_talk = page.get_by_role("button", name="End talk", exact=True)
                expect(end_talk).to_be_visible()

                # Assert real Android WebView getUserMedia({ audio: true }) succeeded on the
                # first call with zero NotReadableError / Could not start audio source errors.
                gum_log = page.evaluate("() => window.__androidGumLog")
                assert len(gum_log) == 1, (
                    f"expected single native getUserMedia call, got {gum_log}"
                )
                assert gum_log[0]["ok"] is True, f"getUserMedia failed: {gum_log[0]}"
                assert gum_log[0]["constraints"] == {"audio": True}
                assert gum_log[0]["tracks"] >= 1

                assert len(server.offers) == 1
                assert server.offers[0]["sdp"].startswith("v=0")
                assert "m=audio" in server.offers[0]["sdp"]
                peer_stats = answerer.stats()
                assert "oai-events" in peer_stats["receivedChannels"]
                assert peer_stats["receivedTracks"] >= 1
                assert page.locator("audio[autoplay][playsinline]").evaluate(
                    "audio => audio.srcObject instanceof MediaStream"
                    " && audio.srcObject.getAudioTracks().length >= 1"
                )

                mute.click()
                unmute = page.get_by_role("button", name="Unmute", exact=True)
                expect(unmute).to_be_visible()
                expect(page.get_by_text("muted", exact=True)).to_be_visible()

                unmute.click()
                expect(mute).to_be_visible()
                expect(page.get_by_text("live", exact=True)).to_be_visible()

                end_talk.click()
                expect(page.get_by_text("ended", exact=True)).to_be_visible(timeout=10_000)
                expect(talk).to_be_visible(timeout=10_000)
                deadline = time.monotonic() + 5.0
                while not server.stops and time.monotonic() < deadline:
                    time.sleep(0.1)
                assert server.stops == ["DELETE"]
                assert page.locator("audio[autoplay][playsinline]").evaluate(
                    "audio => audio.srcObject === null"
                )
            finally:
                cdp_browser.close()
        test_run_s = time.monotonic() - test_start
    finally:
        _adb(adb_bin, serial, "forward", "--remove", f"tcp:{cdp_port}", check=False)
        _adb(adb_bin, serial, "reverse", "--remove", f"tcp:{server.port}", check=False)
        _adb(adb_bin, serial, "shell", "am", "force-stop", APP_PACKAGE, check=False)
        server.close()
        answerer.close()

    total_s = time.monotonic() - total_start
    timings = {
        "emulator_attach_s": round(emulator_attach_s, 2),
        "web_build_s": round(web_build_s, 2),
        "apk_build_s": round(apk_build_s, 2),
        "install_launch_s": round(install_launch_s, 2),
        "test_run_s": round(test_run_s, 2),
        "total_s": round(total_s, 2),
    }
    print(f"ANDROID_E2E_TIMINGS {json.dumps(timings, sort_keys=True)}")
