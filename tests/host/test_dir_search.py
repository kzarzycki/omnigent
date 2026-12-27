"""Unit tests for host directory listing and bounded file search."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from omnigent.host.connect import HostProcess
from omnigent.host.dir_search import (
    list_host_dir,
    search_host_files,
)
from omnigent.host.frames import HostFsRequestFrame
from omnigent.host.text_file import HostTextFileError


def _make_sample_tree(root: Path) -> None:
    """Create a fixture tree with regular files, dirs, hidden entries, and symlinks."""
    (root / "alpha.txt").write_text("hello world\nsecond line\n", encoding="utf-8")
    (root / "beta.md").write_text("# Report\nneedle_here\n", encoding="utf-8")
    (root / ".hidden_note").write_text("secret_hidden_needle\n", encoding="utf-8")
    (root / ".env").write_text("API_KEY=do_not_leak_needle\n", encoding="utf-8")
    sub = root / "sub"
    sub.mkdir()
    (sub / "gamma.py").write_text("def func():\n    return 'NEEDLE_123'\n", encoding="utf-8")
    (sub / "binary.bin").write_bytes(b"\x00\x01\x02needle_in_binary")
    ssh_dir = root / ".ssh"
    ssh_dir.mkdir()
    (ssh_dir / "id_ed25519").write_text("PRIVATE KEY needle\n", encoding="utf-8")
    os.symlink(root / "alpha.txt", root / "link_inside")


# ── list_host_dir ────────────────────────────────────────


def test_list_host_dir_types_hidden_glob_and_truncation(tmp_path: Path) -> None:
    """list_host_dir reports file/dir/symlink types, filters hidden & globs, and caps entries."""
    _make_sample_tree(tmp_path)

    res = list_host_dir(str(tmp_path))
    assert res["object"] == "dir_listing"
    assert res["path"] == str(tmp_path)
    assert res["truncated"] is False
    by_name = {entry["name"]: entry for entry in res["entries"]}
    assert set(by_name) == {"alpha.txt", "beta.md", "link_inside", "sub"}
    assert by_name["alpha.txt"]["type"] == "file"
    assert by_name["alpha.txt"]["size"] == len("hello world\nsecond line\n")
    assert isinstance(by_name["alpha.txt"]["mtime"], int)
    assert by_name["sub"]["type"] == "dir"
    assert by_name["sub"]["size"] is None
    assert by_name["link_inside"]["type"] == "symlink"
    assert by_name["link_inside"]["size"] is None

    # include_hidden=True surfaces dotfiles/dotdirs.
    hidden_res = list_host_dir(str(tmp_path), include_hidden=True)
    hidden_names = {entry["name"] for entry in hidden_res["entries"]}
    assert ".hidden_note" in hidden_names
    assert ".ssh" in hidden_names

    # glob filters entry names.
    glob_res = list_host_dir(str(tmp_path), glob="*.md")
    assert [entry["name"] for entry in glob_res["entries"]] == ["beta.md"]
    assert glob_res["truncated"] is False

    # max_entries caps output and sets truncated=True only when more entries exist.
    capped = list_host_dir(str(tmp_path), max_entries=2)
    assert len(capped["entries"]) == 2
    assert capped["truncated"] is True
    assert [entry["name"] for entry in capped["entries"]] == ["alpha.txt", "beta.md"]

    exact = list_host_dir(str(tmp_path), max_entries=4)
    assert len(exact["entries"]) == 4
    assert exact["truncated"] is False


def test_list_host_dir_rejects_traversal_credentials_missing_and_non_dir(tmp_path: Path) -> None:
    """list_host_dir rejects traversal, .ssh/symlink credentials, missing, and non-dir paths."""
    _make_sample_tree(tmp_path)

    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir(f"{tmp_path}/../other")
    assert exc_info.value.status == 400
    assert exc_info.value.code == "invalid_path"

    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir("relative/path")
    assert exc_info.value.status == 400

    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir(str(tmp_path / ".ssh"))
    assert exc_info.value.status == 403
    assert exc_info.value.code == "forbidden_path"

    # Symlink pointing to .ssh is also rejected after realpath resolution.
    ssh_alias = tmp_path / "safe_name"
    os.symlink(tmp_path / ".ssh", ssh_alias)
    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir(str(ssh_alias))
    assert exc_info.value.status == 403
    assert exc_info.value.code == "forbidden_path"

    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir(str(tmp_path / "does_not_exist"))
    assert exc_info.value.status == 404
    assert exc_info.value.code == "not_found"

    with pytest.raises(HostTextFileError) as exc_info:
        list_host_dir(str(tmp_path / "alpha.txt"))
    assert exc_info.value.status == 400
    assert exc_info.value.code == "not_a_directory"


# ── search_host_files ────────────────────────────────────


def test_search_host_files_glob_substring_regex_and_case(tmp_path: Path) -> None:
    """search_host_files supports glob-only, substring, regex, and case-insensitive modes."""
    _make_sample_tree(tmp_path)

    # Glob-only search finds matching files recursively without reading content.
    glob_only = search_host_files(str(tmp_path), glob="*.py")
    assert glob_only["object"] == "search_results"
    assert glob_only["truncated"] is False
    assert [m["path"] for m in glob_only["matches"]] == ["sub/gamma.py"]
    assert "size" in glob_only["matches"][0] and "mtime" in glob_only["matches"][0]

    # Case-sensitive substring search skips binary, hidden, .env, and .ssh files.
    sub_res = search_host_files(str(tmp_path), pattern="needle")
    assert [(m["path"], m["line"]) for m in sub_res["matches"]] == [("beta.md", 2)]
    assert "needle_here" in sub_res["matches"][0]["snippet"]

    # Case-insensitive search also matches NEEDLE_123 in sub/gamma.py.
    ci_res = search_host_files(str(tmp_path), pattern="needle", case_sensitive=False)
    assert [(m["path"], m["line"]) for m in ci_res["matches"]] == [
        ("beta.md", 2),
        ("sub/gamma.py", 2),
    ]

    # Regex search matches structured patterns.
    re_res = search_host_files(str(tmp_path), pattern=r"NEEDLE_\d+", regex=True)
    assert [(m["path"], m["line"]) for m in re_res["matches"]] == [("sub/gamma.py", 2)]

    # include_hidden=True searches .hidden_note but STILL skips .env and .ssh.
    hidden_res = search_host_files(
        str(tmp_path), pattern="needle", case_sensitive=False, include_hidden=True
    )
    matched_paths = [m["path"] for m in hidden_res["matches"]]
    assert ".hidden_note" in matched_paths
    assert ".env" not in matched_paths
    assert not any(".ssh" in p for p in matched_paths)


def test_search_host_files_blocks_symlink_escape_and_symlink_dirs(tmp_path: Path) -> None:
    """search_host_files never follows symlinked dirs or symlinks escaping the search root."""
    root = tmp_path / "root"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    (root / "inside.txt").write_text("token_match inside\n", encoding="utf-8")
    (outside / "secret.txt").write_text("token_match outside\n", encoding="utf-8")

    # Symlink to outside file must be ignored.
    os.symlink(outside / "secret.txt", root / "escaped_file.txt")
    # Symlink to outside directory must never be traversed.
    os.symlink(outside, root / "escaped_dir")
    # Symlink to inside file is allowed.
    os.symlink(root / "inside.txt", root / "ok_link.txt")

    res = search_host_files(str(root), pattern="token_match")
    matched_paths = {m["path"] for m in res["matches"]}
    assert "inside.txt" in matched_paths
    assert "ok_link.txt" in matched_paths
    assert "escaped_file.txt" not in matched_paths
    assert not any("escaped_dir" in p for p in matched_paths)


def test_search_host_files_caps_matches_bytes_and_validation(tmp_path: Path) -> None:
    """search_host_files enforces max_matches, max_bytes, and argument validation."""
    (tmp_path / "a.txt").write_text("hit 1\nhit 2\nhit 3\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("hit 4\nhit 5\n", encoding="utf-8")

    capped = search_host_files(str(tmp_path), pattern="hit", max_matches=2)
    assert len(capped["matches"]) == 2
    assert capped["truncated"] is True
    assert capped["truncated_reason"] == "max_matches"

    byte_capped = search_host_files(str(tmp_path), pattern="hit", max_bytes=10)
    assert byte_capped["truncated"] is True
    assert byte_capped["truncated_reason"] == "max_bytes"

    with pytest.raises(HostTextFileError) as exc_info:
        search_host_files(str(tmp_path))
    assert exc_info.value.status == 400
    assert exc_info.value.code == "invalid_arguments"

    with pytest.raises(HostTextFileError) as exc_info:
        search_host_files(str(tmp_path), pattern="[unclosed", regex=True)
    assert exc_info.value.status == 400
    assert exc_info.value.code == "invalid_pattern"

    with pytest.raises(HostTextFileError) as exc_info:
        search_host_files(f"{tmp_path}/../escape", pattern="x")
    assert exc_info.value.status == 400
    assert exc_info.value.code == "invalid_path"


# ── Host daemon RPC dispatch (_handle_fs_request) ────────


def test_host_daemon_handles_list_dir_entries_and_search_files_rpc(tmp_path: Path) -> None:
    """HostProcess._handle_fs_request dispatches list_dir_entries and search_files frames."""
    _make_sample_tree(tmp_path)
    conn = HostProcess.__new__(HostProcess)

    list_frame = HostFsRequestFrame(
        request_id="req-list-1",
        op="list_dir_entries",
        workspace=str(tmp_path),
        session_id="",
        params={"glob": "*.txt", "max_entries": 10, "include_hidden": False},
    )
    list_result = conn._handle_fs_request(list_frame)
    assert list_result.status == "ok"
    assert list_result.payload is not None
    entries = list_result.payload["entries"]
    assert isinstance(entries, list)
    assert [e["name"] for e in entries] == ["alpha.txt"]

    search_frame = HostFsRequestFrame(
        request_id="req-search-1",
        op="search_files",
        workspace=str(tmp_path),
        session_id="",
        params={"pattern": "needle_here"},
    )
    search_result = conn._handle_fs_request(search_frame)
    assert search_result.status == "ok"
    assert search_result.payload is not None
    matches = search_result.payload["matches"]
    assert isinstance(matches, list)
    assert [(m["path"], m["line"]) for m in matches] == [("beta.md", 2)]

    # Forbidden .ssh path maps cleanly to a 403 error frame.
    err_frame = HostFsRequestFrame(
        request_id="req-err-1",
        op="list_dir_entries",
        workspace=str(tmp_path / ".ssh"),
        session_id="",
        params={},
    )
    err_result = conn._handle_fs_request(err_frame)
    assert err_result.status == "error"
    assert err_result.error_status == 403
    assert err_result.error_code == "forbidden_path"
