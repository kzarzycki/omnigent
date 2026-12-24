"""The slim ``serve-mcp`` server: what it imports and how it reads the relay file."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from omnigent.harnesses import native_mcp_server
from omnigent.runtime.harnesses.paths import HARNESS_TMP_PARENT_ENV_VAR, resolve_harness_tmp_parent

_HEAVY = ("omnigent.spec", "httpx", "omnigent.harnesses.claude_native.bridge")


@pytest.mark.parametrize(
    "module",
    ["omnigent.harnesses.native_mcp_server", "omnigent.harnesses.claude_native.bridge"],
    ids=["direct", "dispatched-from-the-bridge"],
)
def test_serve_mcp_imports_no_heavy_module(tmp_path: Path, module: str) -> None:
    bridge_dir = tmp_path / "root" / "bridge"
    bridge_dir.mkdir(parents=True, mode=0o700)
    (bridge_dir / "bridge.json").write_text(json.dumps({"token": "t"}))
    (bridge_dir / "tool_relay.json").write_text(
        json.dumps({"url": "http://127.0.0.1:1", "token": "t", "tools": [{"name": "probe"}]})
    )
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "probe"}},
    ]
    process = subprocess.Popen(
        [
            sys.executable,
            "-X",
            "importtime",
            "-m",
            module,
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "TMPDIR": str(tmp_path)},
    )
    assert process.stdin is not None and process.stdout is not None
    process.stdin.write("".join(json.dumps(request) + "\n" for request in requests))
    process.stdin.flush()
    replies = [json.loads(process.stdout.readline()) for _ in requests]
    _, stderr = process.communicate(timeout=30)

    assert sorted(reply["id"] for reply in replies) == [1, 2, 3]
    imported = {
        line.rsplit("|", 1)[1].strip()
        for line in stderr.splitlines()
        if line.startswith("import time:")
    }
    assert "omnigent.util.json_types" in imported
    assert not [name for name in imported if name.startswith(_HEAVY)]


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
