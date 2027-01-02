"""Unit tests for host directory listing and bounded file search."""

from __future__ import annotations

import contextlib
import os
from collections.abc import Iterator
from pathlib import Path

import pytest

from omnigent.host.connect import HostProcess
from omnigent.host.dir_search import (
    MAX_SEARCH_FILE_BYTES,
    MAX_SEARCH_TIMEOUT_S,
    list_host_dir,
    search_host_files,
    validate_search_files_params,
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

    # Relative-path glob matches nested path without matching root-level file of the same name.
    (tmp_path / "readme.md").write_text("root readme\n", encoding="utf-8")
    docs_dir = tmp_path / "docs"
    docs_dir.mkdir()
    (docs_dir / "readme.md").write_text("docs readme\n", encoding="utf-8")
    nested_glob = search_host_files(str(tmp_path), glob="docs/*.md")
    assert [m["path"] for m in nested_glob["matches"]] == ["docs/readme.md"]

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


def test_search_host_files_single_file_per_file_cap_and_mid_utf8_cut(tmp_path: Path) -> None:
    """Partial reads from max_bytes or per-file cap set truncated=True and trim mid-UTF-8 cuts."""
    # Single file exceeding max_bytes reports truncated=True even when it is the only file.
    single_dir = tmp_path / "single"
    single_dir.mkdir()
    (single_dir / "only.txt").write_text("hit line 1\nhit line 2\nhit line 3\n", encoding="utf-8")
    single_res = search_host_files(str(single_dir), pattern="hit", max_bytes=12)
    assert single_res["truncated"] is True
    assert single_res["truncated_reason"] == "max_bytes"
    assert [(m["path"], m["line"]) for m in single_res["matches"]] == [("only.txt", 1)]

    # Single file exceeding per-file byte limit (512 KiB) reports truncated=True.
    big_dir = tmp_path / "big"
    big_dir.mkdir()
    (big_dir / "large.txt").write_text(
        "first_hit\n" + ("x" * (MAX_SEARCH_FILE_BYTES + 128)) + "\ntail_hit\n",
        encoding="utf-8",
    )
    big_res = search_host_files(str(big_dir), pattern="first_hit")
    assert big_res["truncated"] is True
    assert big_res["truncated_reason"] == "max_bytes"
    assert [(m["path"], m["line"]) for m in big_res["matches"]] == [("large.txt", 1)]

    # Mid-UTF-8 cut trims the incomplete trailing sequence and preserves earlier lines.
    # b"hit\n\xc3\xa9\n" cut at byte 5 ends with b"\xc3" (first byte of 'é').
    utf8_dir = tmp_path / "utf8"
    utf8_dir.mkdir()
    (utf8_dir / "accent.txt").write_text("hit\né\n", encoding="utf-8")
    utf8_res = search_host_files(str(utf8_dir), pattern="hit", max_bytes=5)
    assert utf8_res["truncated"] is True
    assert utf8_res["truncated_reason"] == "max_bytes"
    assert [(m["path"], m["line"], m["snippet"]) for m in utf8_res["matches"]] == [
        ("accent.txt", 1, "hit")
    ]


def test_search_host_files_mid_file_timeout_and_timeout_cap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Mid-file deadline expiry stops with timeout, and timeout_s caps at 15s."""
    assert MAX_SEARCH_TIMEOUT_S == 15.0
    *_, clamped_timeout = validate_search_files_params(glob="*", timeout_s=60.0)
    assert clamped_timeout == 15.0

    (tmp_path / "many_lines.txt").write_text(
        "\n".join(f"hit {idx}" for idx in range(1, 21)) + "\n",
        encoding="utf-8",
    )

    # Simulated clock: start at 100.0 (deadline = 105.0), stay under deadline through
    # directory enumeration and the first 2 lines, then jump past the deadline mid-file.
    calls = 0

    def fake_monotonic() -> float:
        nonlocal calls
        calls += 1
        # Call 1: deadline = 100 + 5 = 105; Call 2: while stack; Call 3: scandir entry;
        # Call 4: dir_entries loop; Call 5-6: lines 1-2; Call 7+: expired.
        return 100.0 if calls <= 6 else 106.0

    monkeypatch.setattr("omnigent.host.dir_search.time.monotonic", fake_monotonic)
    res = search_host_files(str(tmp_path), pattern="hit", timeout_s=5.0)
    assert res["truncated"] is True
    assert res["truncated_reason"] == "timeout"
    assert len(res["matches"]) == 2
    assert [m["line"] for m in res["matches"]] == [1, 2]


def test_search_host_files_unreadable_root_vs_empty_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unreadable search root raises 403 permission_denied, distinct from an empty dir."""
    empty_dir = tmp_path / "empty"
    empty_dir.mkdir()
    empty_res = search_host_files(str(empty_dir), pattern="anything")
    assert empty_res["matches"] == []
    assert empty_res["truncated"] is False

    unreadable_dir = tmp_path / "unreadable"
    unreadable_dir.mkdir()
    if hasattr(os, "geteuid") and os.geteuid() != 0:
        unreadable_dir.chmod(0o000)
        try:
            with pytest.raises(HostTextFileError) as exc_info:
                search_host_files(str(unreadable_dir), pattern="anything")
        finally:
            unreadable_dir.chmod(0o700)
    else:
        real_scandir = os.scandir

        def deny_root(path: str | os.PathLike[str] = ".") -> object:
            if os.path.realpath(path) == os.path.realpath(str(unreadable_dir)):
                raise PermissionError(13, "Permission denied", str(unreadable_dir))
            return real_scandir(path)

        monkeypatch.setattr("omnigent.host.dir_search.os.scandir", deny_root)
        with pytest.raises(HostTextFileError) as exc_info:
            search_host_files(str(unreadable_dir), pattern="anything")
    assert exc_info.value.status == 403
    assert exc_info.value.code == "permission_denied"


def test_search_host_files_enumeration_cap_stops_scandir_early(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """MAX_SEARCH_FILES_VISITED stops scandir enumeration early instead of reading all entries."""
    for idx in range(5):
        (tmp_path / f"file_{idx}.txt").write_text(f"hit {idx}\n", encoding="utf-8")

    real_scandir = os.scandir
    yields = 0

    @contextlib.contextmanager
    def counting_scandir(
        path: str | os.PathLike[str] = ".",
    ) -> Iterator[Iterator[os.DirEntry[str]]]:
        nonlocal yields
        with real_scandir(path) as real_it:

            def _iter() -> Iterator[os.DirEntry[str]]:
                nonlocal yields
                for entry in real_it:
                    yields += 1
                    yield entry

            yield _iter()

    monkeypatch.setattr("omnigent.host.dir_search.MAX_SEARCH_FILES_VISITED", 2)
    monkeypatch.setattr("omnigent.host.dir_search.os.scandir", counting_scandir)

    res = search_host_files(str(tmp_path), glob="*.txt")
    assert yields <= 3
    assert res["truncated"] is True
    assert res["truncated_reason"] == "max_files"
    assert len(res["matches"]) == 2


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


def test_search_host_files_from_end_scans_tail_within_max_bytes(tmp_path: Path) -> None:
    """from_end=True finds recent matches near EOF on files larger than max_bytes."""
    log_file = tmp_path / "transcript.log"
    prefix = ("old filler line with early_marker\n") * 200
    tail = "recent line alpha TARGET_1\nrecent line beta TARGET_2\n"
    log_file.write_text(prefix + tail, encoding="utf-8")

    # Forward scan with tight max_bytes stops in the prefix and misses tail matches.
    forward = search_host_files(str(tmp_path), pattern="TARGET_", max_bytes=256)
    assert forward["matches"] == []
    assert forward["truncated"] is True
    assert forward["truncated_reason"] == "max_bytes"

    # Tail-first scan within the same 256-byte cap finds both tail matches newest-first.
    backward = search_host_files(str(tmp_path), pattern="TARGET_", max_bytes=256, from_end=True)
    assert [m["snippet"] for m in backward["matches"]] == [
        "recent line beta TARGET_2",
        "recent line alpha TARGET_1",
    ]
    assert all(m["line"] is None for m in backward["matches"])
    assert all(
        isinstance(m["byte_offset"], int) and m["byte_offset"] > 0 for m in backward["matches"]
    )
    assert backward["matches"][0]["byte_offset"] > backward["matches"][1]["byte_offset"]
    assert backward["truncated"] is True
    assert backward["truncated_reason"] == "max_bytes"


def test_search_host_files_from_end_preserves_line_numbers_when_within_budget(
    tmp_path: Path,
) -> None:
    """When a file fits in max_bytes, from_end=True returns newest-first with exact lines."""
    f = tmp_path / "small.log"
    f.write_text("line 1 hit\nline 2 skip\nline 3 hit\n", encoding="utf-8")
    res = search_host_files(str(tmp_path), pattern="hit", from_end=True)
    assert [(m["line"], m["snippet"]) for m in res["matches"]] == [
        (3, "line 3 hit"),
        (1, "line 1 hit"),
    ]
    assert res["truncated"] is False


def test_search_host_files_from_end_handles_mid_utf8_boundary_and_rpc(tmp_path: Path) -> None:
    """Seeking mid-UTF-8 decodes cleanly and works over host RPC."""
    f = tmp_path / "utf8.log"
    # 4-byte emoji repeated before the tail so seeking lands mid-codepoint for at least one offset.
    f.write_bytes(("🚀" * 100 + "\nTAIL_MATCH_OK\n").encode("utf-8"))

    res = search_host_files(str(tmp_path), pattern="TAIL_MATCH_OK", max_bytes=30, from_end=True)
    assert len(res["matches"]) == 1
    assert res["matches"][0]["snippet"] == "TAIL_MATCH_OK"

    conn = HostProcess.__new__(HostProcess)
    frame = HostFsRequestFrame(
        request_id="req-tail-1",
        op="search_files",
        workspace=str(tmp_path),
        session_id="",
        params={"pattern": "TAIL_MATCH_OK", "max_bytes": 30, "from_end": True},
    )
    rpc_res = conn._handle_fs_request(frame)
    assert rpc_res.status == "ok"
    assert rpc_res.payload is not None
    rpc_matches = rpc_res.payload["matches"]
    assert isinstance(rpc_matches, list)
    assert len(rpc_matches) == 1
    assert rpc_matches[0]["snippet"] == "TAIL_MATCH_OK"
