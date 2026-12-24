"""The slim ``serve-mcp`` server: the relay file, its relay client and the directory checks."""

from __future__ import annotations

import io
import json
import os
import socket
import threading
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from omnigent.harnesses import native_mcp_server
from omnigent.runtime.harnesses.paths import HARNESS_TMP_PARENT_ENV_VAR, resolve_harness_tmp_parent


def test_tool_relay_file_is_parsed_once_per_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    parses: list[Path] = []
    real = native_mcp_server._read_json_file

    def read_json_file(path: Path) -> dict[str, object]:
        parses.append(path)
        return real(path)

    monkeypatch.setattr(native_mcp_server, "_read_json_file", read_json_file)
    relay = tmp_path / "tool_relay.json"
    relay.write_text(json.dumps({"tools": [{"name": "one"}]}))

    assert native_mcp_server._read_relay_tool_names(tmp_path) == {"one"}
    assert native_mcp_server._read_relay_tool_names(tmp_path) == {"one"}
    assert len(parses) == 1

    relay.write_text(json.dumps({"tools": [{"name": "one"}, {"name": "two"}]}))
    os.utime(relay, ns=(1, 1))
    assert native_mcp_server._read_relay_tool_names(tmp_path) == {"one", "two"}
    assert len(parses) == 2

    relay.unlink()
    assert native_mcp_server._read_relay_tool_names(tmp_path) == set()


@pytest.mark.parametrize("configured", [None, "relative/root"])
def test_socket_root_matches_the_runtime(
    monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    if configured is None:
        monkeypatch.delenv(HARNESS_TMP_PARENT_ENV_VAR, raising=False)
    else:
        monkeypatch.setenv(HARNESS_TMP_PARENT_ENV_VAR, configured)

    assert native_mcp_server.HARNESS_TMP_PARENT_ENV_VAR == HARNESS_TMP_PARENT_ENV_VAR
    assert native_mcp_server._harness_tmp_parent() == resolve_harness_tmp_parent()


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership checks")
def test_server_info_is_not_written_through_a_symlink(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir(mode=0o700)
    link = tmp_path / "link"
    link.symlink_to(real)

    with pytest.raises(RuntimeError, match="symlink"):
        native_mcp_server._write_server_info(link, {"token": "t"})
    assert not list(real.iterdir())


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership checks")
def test_a_shared_temp_root_is_not_a_bridge_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    monkeypatch.setenv("TMPDIR", str(shared))

    with pytest.raises(RuntimeError, match="shared root"):
        native_mcp_server._check_bridge_dir(shared)

    assert shared.stat().st_mode & 0o777 == 0o777


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership checks")
def test_the_system_temp_root_is_refused_even_for_root(monkeypatch: pytest.MonkeyPatch) -> None:
    # Stubbed so that a regression cannot change the real /tmp.
    changed: list[object] = []
    monkeypatch.setattr(os, "chmod", lambda path, mode: changed.append(path))
    monkeypatch.setattr(os, "getuid", lambda: 0)

    with pytest.raises(RuntimeError, match="shared root"):
        native_mcp_server._check_bridge_dir(Path("/tmp"))

    assert not changed


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX ownership checks")
def test_a_symlinked_ancestor_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "real" / "root" / "bridge").mkdir(parents=True, mode=0o700)
    (tmp_path / "link").symlink_to(tmp_path / "real")
    # An unprivileged user owning all of it: root's own links are the system's.
    real_lstat = os.lstat

    def lstat(path: str | Path) -> os.stat_result:
        info = real_lstat(path)
        if str(path).startswith(str(tmp_path)):
            return os.stat_result((*info[:4], 1000, *info[5:10]))
        return info

    monkeypatch.setattr(os, "lstat", lstat)
    monkeypatch.setattr(os, "getuid", lambda: 1000)

    with pytest.raises(RuntimeError, match="symlink"):
        native_mcp_server._check_bridge_dir(tmp_path / "link" / "root" / "bridge")


def _serve_once(reply: bytes) -> tuple[str, list[bytes]]:
    """Answer one connection with *reply*; return the server URL and what it received."""
    server = socket.create_server(("127.0.0.1", 0))
    received: list[bytes] = []

    def answer() -> None:
        connection, _ = server.accept()
        with server, connection:
            received.append(connection.recv(65536))
            connection.sendall(reply)

    threading.Thread(target=answer, daemon=True).start()
    return f"http://127.0.0.1:{server.getsockname()[1]}", received


def _call(tmp_path: Path, url: str) -> dict[str, Any]:
    (tmp_path / "tool_relay.json").write_text(json.dumps({"url": url, "token": "t"}))
    return native_mcp_server._call_relay_tool(tmp_path, "probe", {"n": 1})


def test_relay_client_posts_the_call_and_bypasses_a_proxy_on_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
    url, received = _serve_once(b'HTTP/1.0 200 OK\r\nContent-Length: 15\r\n\r\n{"content": []}')

    assert _call(tmp_path, url) == {"content": []}
    head, _, body = received[0].partition(b"\r\n\r\n")
    assert head.startswith(b"POST /tool HTTP/1.0\r\n")
    assert b"Authorization: Bearer t" in head
    assert json.loads(body) == {"name": "probe", "arguments": {"n": 1}}


@pytest.mark.parametrize(
    ("reply", "detail"),
    [
        (b"HTTP/1.0 401 Unauthorized\r\n\r\n", "HTTP Error 401: Unauthorized"),
        (b"", "closed without an HTTP response"),
        (b"HTTP/1.0 200 OK\r\nContent-Length: 9\r\n\r\n{}", "closed mid-response"),
    ],
    ids=["error-status", "no-response", "short-body"],
)
def test_relay_client_reports_a_failed_call(tmp_path: Path, reply: bytes, detail: str) -> None:
    url, _ = _serve_once(reply)

    result = _call(tmp_path, url)

    assert result["isError"]
    assert detail in result["content"][0]["text"]


def test_relay_behind_a_proxy_goes_through_urllib(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bind-host sandbox posture advertises a routable address an env proxy may own."""
    monkeypatch.setenv("http_proxy", "http://proxy.invalid:3128")
    posted: list[str] = []

    def urlopen(req: urllib.request.Request, timeout: float) -> io.BytesIO:
        posted.append(req.full_url)
        response = io.BytesIO(b'{"content": []}')
        response.status, response.headers = 200, {}  # type: ignore[attr-defined]
        return response

    monkeypatch.setattr(urllib.request, "urlopen", urlopen)

    assert _call(tmp_path, "http://203.0.113.9:28700") == {"content": []}
    assert posted == ["http://203.0.113.9:28700/tool"]
