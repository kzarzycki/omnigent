"""Read-only directory listing and bounded file search served over the host tunnel.

Stdlib-only (plus :mod:`omnigent.host.text_file`) so both the server (for
pre-checks of path traversal, credential paths, and parameter bounds) and the
host daemon (for execution) can import it.
"""

from __future__ import annotations

import fnmatch
import os
import re
import stat
import time
from typing import Any

from omnigent.host.text_file import (
    HostTextFileError,
    complete_utf8_prefix_length,
    is_credential_path,
)

DEFAULT_LIST_DIR_MAX_ENTRIES = 200
MAX_LIST_DIR_ENTRIES = 1000
MAX_LIST_DIR_SCAN_ENTRIES = 50_000

DEFAULT_SEARCH_MAX_MATCHES = 50
MAX_SEARCH_MAX_MATCHES = 500
DEFAULT_SEARCH_MAX_BYTES = 2 * 1024 * 1024
MAX_SEARCH_MAX_BYTES = 10 * 1024 * 1024
MAX_SEARCH_FILE_BYTES = 512 * 1024
MAX_SEARCH_FILES_VISITED = 10_000
MAX_SEARCH_SNIPPET_CHARS = 300
DEFAULT_SEARCH_TIMEOUT_S = 10.0
# Strictly below the 20s host tunnel wait so timeouts return a structured response.
MAX_SEARCH_TIMEOUT_S = 15.0

_SSH_DIRECTORY = ".ssh"
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")


def _is_utf8_encodable(value: str) -> bool:
    """Whether *value* can be encoded as strict UTF-8 (no surrogate escapes)."""
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        return False
    return True


def is_host_absolute_or_tilde(path: str) -> bool:
    """Whether *path* is absolute (POSIX, Windows drive, UNC) or tilde-prefixed."""
    return path.startswith(("/", "~", "\\\\")) or bool(_WINDOWS_DRIVE_RE.match(path))


def has_path_traversal(path: str) -> bool:
    """Whether *path* contains any ``..`` path traversal segment."""
    return ".." in path.replace("\\", "/").split("/")


def is_forbidden_host_path(path: str) -> bool:
    """Whether *path* names a credential file or a ``.ssh`` directory (or anything inside it)."""
    if is_credential_path(path):
        return True
    parts = [part.casefold() for part in path.replace("\\", "/").split("/") if part]
    return _SSH_DIRECTORY in parts


def validate_host_dir_path(path: object) -> str:
    """Validate a host directory path for listing or searching.

    :param path: Caller-supplied directory path.
    :returns: The validated path string.
    :raises HostTextFileError: 400 for missing/non-string/NUL/relative/traversal
        paths, 403 for credential or ``.ssh`` paths.
    """
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        raise HostTextFileError(
            400, "invalid_arguments", "path must be a non-empty string without NUL"
        )
    if not is_host_absolute_or_tilde(path):
        raise HostTextFileError(
            400, "invalid_arguments", "path must be absolute or tilde-prefixed"
        )
    if has_path_traversal(path):
        raise HostTextFileError(400, "invalid_path", "path traversal ('..') is not allowed")
    if is_forbidden_host_path(path):
        raise HostTextFileError(403, "forbidden_path", "credential paths cannot be accessed")
    return path


def _validate_positive_int(
    value: object,
    *,
    name: str,
    default: int,
    maximum: int,
) -> int:
    """Validate an optional positive integer parameter and clamp to *maximum*."""
    resolved = default if value is None else value
    if not isinstance(resolved, int) or isinstance(resolved, bool):
        raise HostTextFileError(400, "invalid_arguments", f"{name} must be an integer")
    if resolved < 1:
        raise HostTextFileError(400, "invalid_arguments", f"{name} must be 1 or more")
    return min(resolved, maximum)


def _validate_optional_str(value: object, *, name: str) -> str | None:
    """Validate an optional string without NUL bytes; empty string normalizes to ``None``."""
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value:
        raise HostTextFileError(400, "invalid_arguments", f"{name} must be a string without NUL")
    return value if value != "" else None


def _validate_bool(value: object, *, name: str) -> bool:
    """Validate a boolean parameter."""
    if not isinstance(value, bool):
        raise HostTextFileError(400, "invalid_arguments", f"{name} must be a boolean")
    return value


def validate_list_dir_params(
    *,
    glob: object = None,
    max_entries: object = None,
    include_hidden: object = False,
) -> tuple[str | None, int, bool]:
    """Validate parameters for :func:`list_host_dir`."""
    resolved_glob = _validate_optional_str(glob, name="glob")
    resolved_max = _validate_positive_int(
        max_entries,
        name="max_entries",
        default=DEFAULT_LIST_DIR_MAX_ENTRIES,
        maximum=MAX_LIST_DIR_ENTRIES,
    )
    resolved_hidden = _validate_bool(include_hidden, name="include_hidden")
    return resolved_glob, resolved_max, resolved_hidden


def validate_search_files_params(
    *,
    glob: object = None,
    pattern: object = None,
    regex: object = False,
    case_sensitive: object = True,
    include_hidden: object = False,
    max_matches: object = None,
    max_bytes: object = None,
    timeout_s: object = None,
) -> tuple[str | None, str | None, re.Pattern[str] | None, bool, bool, int, int, float]:
    """Validate parameters for :func:`search_host_files`."""
    resolved_glob = _validate_optional_str(glob, name="glob")
    resolved_pattern = _validate_optional_str(pattern, name="pattern")
    if resolved_glob is None and resolved_pattern is None:
        raise HostTextFileError(
            400, "invalid_arguments", "provide at least one of glob or pattern"
        )
    resolved_regex = _validate_bool(regex, name="regex")
    resolved_case = _validate_bool(case_sensitive, name="case_sensitive")
    resolved_hidden = _validate_bool(include_hidden, name="include_hidden")
    resolved_max_matches = _validate_positive_int(
        max_matches,
        name="max_matches",
        default=DEFAULT_SEARCH_MAX_MATCHES,
        maximum=MAX_SEARCH_MAX_MATCHES,
    )
    resolved_max_bytes = _validate_positive_int(
        max_bytes,
        name="max_bytes",
        default=DEFAULT_SEARCH_MAX_BYTES,
        maximum=MAX_SEARCH_MAX_BYTES,
    )
    if timeout_s is None:
        resolved_timeout = DEFAULT_SEARCH_TIMEOUT_S
    elif isinstance(timeout_s, bool) or not isinstance(timeout_s, (int, float)):
        raise HostTextFileError(400, "invalid_arguments", "timeout_s must be a number")
    elif timeout_s <= 0:
        raise HostTextFileError(400, "invalid_arguments", "timeout_s must be positive")
    else:
        resolved_timeout = min(float(timeout_s), MAX_SEARCH_TIMEOUT_S)

    compiled: re.Pattern[str] | None = None
    if resolved_pattern is not None and resolved_regex:
        flags = 0 if resolved_case else re.IGNORECASE
        try:
            compiled = re.compile(resolved_pattern, flags)
        except re.error as exc:
            raise HostTextFileError(
                400, "invalid_pattern", f"invalid regular expression: {exc}"
            ) from exc

    return (
        resolved_glob,
        resolved_pattern,
        compiled,
        resolved_case,
        resolved_hidden,
        resolved_max_matches,
        resolved_max_bytes,
        resolved_timeout,
    )


def validate_search_from_end(from_end: object = False) -> bool:
    """Validate the optional ``from_end`` boolean parameter for file search."""
    return _validate_bool(from_end, name="from_end")


def _utf8_tail_start(raw: bytes) -> int:
    """Return the first index in *raw* that is not a UTF-8 continuation byte."""
    idx = 0
    limit = min(len(raw), 3)
    while idx < limit and 0x80 <= raw[idx] <= 0xBF:
        idx += 1
    return idx


def _is_within_root(target_real: str, root_real: str) -> bool:
    """Whether *target_real* stays inside *root_real* after symlink resolution."""
    try:
        return os.path.commonpath([root_real, target_real]) == root_real
    except ValueError:
        return False


def _resolve_directory(path: str) -> tuple[str, str]:
    """Expand, resolve, and verify *path* is an accessible non-credential directory."""
    expanded = os.path.expanduser(path)
    absolute = os.path.abspath(expanded)
    resolved = os.path.realpath(absolute)
    if is_forbidden_host_path(absolute) or is_forbidden_host_path(resolved):
        raise HostTextFileError(403, "forbidden_path", "credential paths cannot be accessed")
    try:
        st = os.stat(resolved)
    except FileNotFoundError as exc:
        raise HostTextFileError(404, "not_found", "path does not exist") from exc
    except PermissionError as exc:
        raise HostTextFileError(403, "permission_denied", "permission denied") from exc
    except OSError as exc:
        raise HostTextFileError(
            400, "unreadable", f"cannot inspect path: {exc.strerror or exc}"
        ) from exc
    if not stat.S_ISDIR(st.st_mode):
        raise HostTextFileError(400, "not_a_directory", "path is not a directory")
    return absolute, resolved


def list_host_dir(
    path: str,
    *,
    glob: object = None,
    max_entries: object = None,
    include_hidden: object = False,
) -> dict[str, Any]:
    """List entries in a directory on this host with bounded output.

    Uses ``lstat`` (``follow_symlinks=False``) so symlinks are reported as
    ``type: "symlink"`` without dereferencing.

    :param path: Absolute or ``~``-prefixed directory path.
    :param glob: Optional filename glob pattern (``fnmatchcase``).
    :param max_entries: Maximum entries to return (default 200, max 1000).
    :param include_hidden: Whether to include dot-prefixed entries (default False).
    :returns: ``{"object": "dir_listing", "path": <abs>, "entries": [...], "truncated": bool}``.
    """
    validated_path = validate_host_dir_path(path)
    resolved_glob, resolved_max, resolved_hidden = validate_list_dir_params(
        glob=glob,
        max_entries=max_entries,
        include_hidden=include_hidden,
    )
    absolute, resolved = _resolve_directory(validated_path)

    entries: list[dict[str, Any]] = []
    scan_truncated = False
    scanned_count = 0
    try:
        with os.scandir(resolved) as it:
            for de in it:
                scanned_count += 1
                if scanned_count > MAX_LIST_DIR_SCAN_ENTRIES:
                    scan_truncated = True
                    break
                if not _is_utf8_encodable(de.name):
                    continue
                if not resolved_hidden and de.name.startswith("."):
                    continue
                if resolved_glob is not None and not fnmatch.fnmatchcase(de.name, resolved_glob):
                    continue
                try:
                    st = de.stat(follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    entry_type = "symlink"
                    size: int | None = None
                elif stat.S_ISDIR(st.st_mode):
                    entry_type = "dir"
                    size = None
                elif stat.S_ISREG(st.st_mode):
                    entry_type = "file"
                    size = st.st_size
                else:
                    entry_type = "other"
                    size = None
                entries.append(
                    {
                        "name": de.name,
                        "type": entry_type,
                        "size": size,
                        "mtime": int(st.st_mtime),
                    }
                )
    except OSError as exc:
        raise _dir_scan_error(exc) from exc

    entries.sort(key=lambda item: item["name"])
    truncated = scan_truncated or len(entries) > resolved_max
    return {
        "object": "dir_listing",
        "path": absolute,
        "entries": entries[:resolved_max],
        "truncated": truncated,
    }


def _dir_scan_error(exc: OSError) -> HostTextFileError:
    """Map an ``os.scandir`` failure on a requested root directory to a structured error."""
    if isinstance(exc, FileNotFoundError):
        return HostTextFileError(404, "not_found", "path does not exist")
    if isinstance(exc, NotADirectoryError):
        return HostTextFileError(400, "not_a_directory", "path is not a directory")
    if isinstance(exc, PermissionError):
        return HostTextFileError(403, "permission_denied", "permission denied")
    return HostTextFileError(400, "unreadable", f"cannot list directory: {exc.strerror or exc}")


def _matches_glob(glob_pattern: str, rel_posix: str, name: str) -> bool:
    """Match a filename or relative-path glob pattern."""
    if "/" in glob_pattern:
        return fnmatch.fnmatchcase(rel_posix, glob_pattern)
    return fnmatch.fnmatchcase(name, glob_pattern)


def search_host_files(
    path: str,
    *,
    glob: object = None,
    pattern: object = None,
    regex: object = False,
    case_sensitive: object = True,
    include_hidden: object = False,
    max_matches: object = None,
    max_bytes: object = None,
    timeout_s: object = None,
    from_end: object = False,
) -> dict[str, Any]:
    """Bounded read-only file and content search rooted at *path* on this host.

    Never descends into symlinked directories, rejects symlinks whose resolved
    target escapes the search root, and skips credential files and ``.ssh``
    directories.

    :param path: Absolute or ``~``-prefixed root directory path.
    :param glob: Optional filename or relative-path glob filter.
    :param pattern: Optional substring or regular expression to match in file lines.
    :param regex: Treat *pattern* as a regular expression (default False).
    :param case_sensitive: Case-sensitive content matching (default True).
    :param include_hidden: Include dot-prefixed files and directories (default False).
    :param max_matches: Cap on returned match items (default 50, max 500).
    :param max_bytes: Cap on total file bytes scanned (default 2 MiB, max 10 MiB).
    :param timeout_s: Wall-clock search budget in seconds (default 10s, max 15s).
    :param from_end: When True, scan each matched file backward from its end within
        the remaining byte budget, returning matches newest-first (default False).
    :returns: ``{"object": "search_results", "path": <abs>, "matches": [...],
        "truncated": bool, "truncated_reason": str | None}``.
    """
    validated_path = validate_host_dir_path(path)
    (
        resolved_glob,
        resolved_pattern,
        compiled_regex,
        resolved_case,
        resolved_hidden,
        resolved_max_matches,
        resolved_max_bytes,
        resolved_timeout,
    ) = validate_search_files_params(
        glob=glob,
        pattern=pattern,
        regex=regex,
        case_sensitive=case_sensitive,
        include_hidden=include_hidden,
        max_matches=max_matches,
        max_bytes=max_bytes,
        timeout_s=timeout_s,
    )
    resolved_from_end = validate_search_from_end(from_end)
    absolute, root_real = _resolve_directory(validated_path)

    needle = (
        resolved_pattern
        if (resolved_pattern is None or resolved_case)
        else resolved_pattern.casefold()
    )
    deadline = time.monotonic() + resolved_timeout
    matches: list[dict[str, Any]] = []
    truncated = False
    truncated_reason: str | None = None
    partial_file_truncated = False
    bytes_read = 0
    files_visited = 0

    # Iterative DFS using an explicit stack so directory order is deterministic.
    stack: list[tuple[str, str]] = [("", root_real)]
    while stack and not truncated:
        if time.monotonic() >= deadline:
            truncated = True
            truncated_reason = "timeout"
            break
        rel_dir, current_dir = stack.pop()
        is_root = rel_dir == ""
        dir_entries: list[os.DirEntry[str]] = []
        enum_truncated = False
        try:
            with os.scandir(current_dir) as it:
                for de in it:
                    if time.monotonic() >= deadline:
                        truncated = True
                        truncated_reason = "timeout"
                        break
                    if not _is_utf8_encodable(de.name):
                        continue
                    if de.name.casefold() == _SSH_DIRECTORY:
                        continue
                    if not resolved_hidden and de.name.startswith("."):
                        continue
                    if files_visited + len(dir_entries) >= MAX_SEARCH_FILES_VISITED:
                        enum_truncated = True
                        break
                    dir_entries.append(de)
        except OSError as exc:
            if is_root:
                raise _dir_scan_error(exc) from exc
            continue
        if truncated:
            break
        dir_entries.sort(key=lambda entry: entry.name)

        subdirs: list[tuple[str, str]] = []
        for de in dir_entries:
            if time.monotonic() >= deadline:
                truncated = True
                truncated_reason = "timeout"
                break
            try:
                lstat = de.stat(follow_symlinks=False)
            except OSError:
                continue

            rel_posix = f"{rel_dir}/{de.name}" if rel_dir else de.name
            abs_entry = os.path.join(absolute, rel_posix)

            if stat.S_ISLNK(lstat.st_mode):
                # Never follow symlinked directories; only allow file symlinks
                # whose resolved target stays within root_real and is not a credential.
                target_real = os.path.realpath(de.path)
                if not _is_within_root(target_real, root_real):
                    continue
                if is_forbidden_host_path(de.path) or is_forbidden_host_path(target_real):
                    continue
                try:
                    target_stat = os.stat(target_real)
                except OSError:
                    continue
                if not stat.S_ISREG(target_stat.st_mode):
                    continue
                file_path_to_read = target_real
                file_stat = target_stat
            elif stat.S_ISDIR(lstat.st_mode):
                subdirs.append((rel_posix, de.path))
                continue
            elif stat.S_ISREG(lstat.st_mode):
                if is_forbidden_host_path(de.path):
                    continue
                file_path_to_read = de.path
                file_stat = lstat
            else:
                continue

            files_visited += 1
            if files_visited > MAX_SEARCH_FILES_VISITED:
                truncated = True
                truncated_reason = "max_files"
                break

            if resolved_glob is not None and not _matches_glob(resolved_glob, rel_posix, de.name):
                continue

            if resolved_pattern is None:
                if len(matches) >= resolved_max_matches:
                    truncated = True
                    truncated_reason = "max_matches"
                    break
                matches.append(
                    {
                        "path": rel_posix,
                        "absolute_path": abs_entry,
                        "size": file_stat.st_size,
                        "mtime": int(file_stat.st_mtime),
                    }
                )
                continue

            remaining_bytes = resolved_max_bytes - bytes_read
            if remaining_bytes <= 0:
                truncated = True
                truncated_reason = "max_bytes"
                break

            read_limit = min(remaining_bytes, MAX_SEARCH_FILE_BYTES)
            seek_offset = 0
            try:
                with open(file_path_to_read, "rb") as handle:
                    if resolved_from_end:
                        file_size = file_stat.st_size
                        if file_size > read_limit:
                            seek_offset = file_size - read_limit
                            handle.seek(seek_offset)
                            raw = handle.read(read_limit)
                            file_truncated = True
                        else:
                            raw = handle.read(read_limit + 1)
                            file_truncated = len(raw) > read_limit
                            if file_truncated:
                                raw = raw[:read_limit]
                    else:
                        raw = handle.read(read_limit + 1)
                        file_truncated = len(raw) > read_limit
                        if file_truncated:
                            raw = raw[:read_limit]
            except OSError:
                continue
            bytes_read += len(raw)
            if b"\x00" in raw:
                if file_truncated and bytes_read >= resolved_max_bytes:
                    truncated = True
                    truncated_reason = "max_bytes"
                    break
                continue
            if resolved_from_end and seek_offset > 0:
                skip = _utf8_tail_start(raw)
                decode_bytes = raw[skip:]
                base_offset = seek_offset + skip
            else:
                decode_bytes = raw[: complete_utf8_prefix_length(raw)] if file_truncated else raw
                base_offset = 0
            try:
                text = decode_bytes.decode("utf-8")
            except UnicodeDecodeError:
                if file_truncated and bytes_read >= resolved_max_bytes:
                    truncated = True
                    truncated_reason = "max_bytes"
                    break
                continue

            if resolved_from_end:
                # Track per-line byte offsets so tail matches stay addressable even when
                # prefix bytes were skipped to stay within max_bytes.
                raw_lines = decode_bytes.splitlines(keepends=True)
                indexed_lines: list[tuple[int | None, int, str]] = []
                cursor = base_offset
                for idx, raw_line in enumerate(raw_lines, start=1):
                    line_text = raw_line.decode("utf-8").rstrip("\r\n")
                    indexed_lines.append((None if seek_offset > 0 else idx, cursor, line_text))
                    cursor += len(raw_line)
                line_iter: list[tuple[int | None, int | None, str]] = [
                    (line_no, byte_off, line_text)
                    for line_no, byte_off, line_text in reversed(indexed_lines)
                ]
            else:
                line_iter = [
                    (line_no, None, line)
                    for line_no, line in enumerate(text.splitlines(), start=1)
                ]

            for line_no, byte_offset, line in line_iter:
                if time.monotonic() >= deadline:
                    truncated = True
                    truncated_reason = "timeout"
                    break
                if compiled_regex is not None:
                    matched = compiled_regex.search(line) is not None
                elif needle is not None:
                    haystack = line if resolved_case else line.casefold()
                    matched = needle in haystack
                else:
                    matched = False
                if not matched:
                    continue
                if len(matches) >= resolved_max_matches:
                    truncated = True
                    truncated_reason = "max_matches"
                    break
                snippet = (
                    line[:MAX_SEARCH_SNIPPET_CHARS]
                    if len(line) > MAX_SEARCH_SNIPPET_CHARS
                    else line
                )
                match_entry: dict[str, Any] = {
                    "path": rel_posix,
                    "absolute_path": abs_entry,
                    "line": line_no,
                    "snippet": snippet,
                }
                if byte_offset is not None:
                    match_entry["byte_offset"] = byte_offset
                matches.append(match_entry)
            if truncated:
                break
            if file_truncated:
                if bytes_read >= resolved_max_bytes:
                    truncated = True
                    truncated_reason = "max_bytes"
                    break
                partial_file_truncated = True

        if not truncated and enum_truncated:
            truncated = True
            truncated_reason = "max_files"
            break

        if not truncated:
            for item in reversed(subdirs):
                stack.append(item)

    if not truncated and partial_file_truncated:
        truncated = True
        truncated_reason = "max_bytes"

    return {
        "object": "search_results",
        "path": absolute,
        "matches": matches,
        "truncated": truncated,
        "truncated_reason": truncated_reason,
    }


__all__ = [
    "DEFAULT_LIST_DIR_MAX_ENTRIES",
    "DEFAULT_SEARCH_MAX_BYTES",
    "DEFAULT_SEARCH_MAX_MATCHES",
    "DEFAULT_SEARCH_TIMEOUT_S",
    "MAX_LIST_DIR_ENTRIES",
    "MAX_SEARCH_FILE_BYTES",
    "MAX_SEARCH_MAX_BYTES",
    "MAX_SEARCH_MAX_MATCHES",
    "MAX_SEARCH_TIMEOUT_S",
    "has_path_traversal",
    "is_forbidden_host_path",
    "is_host_absolute_or_tilde",
    "list_host_dir",
    "search_host_files",
    "validate_host_dir_path",
    "validate_list_dir_params",
    "validate_search_files_params",
    "validate_search_from_end",
]
