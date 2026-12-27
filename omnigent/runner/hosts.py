"""Runner-local handlers for host discovery, workspace inspection, file reads, and host models."""

from __future__ import annotations

import json
import re
from typing import Any
from urllib.parse import quote

import httpx

from omnigent.host.dir_search import (
    validate_host_dir_path,
    validate_list_dir_params,
    validate_search_files_params,
)
from omnigent.host.text_file import (
    MAX_TEXT_FILE_BYTES,
    HostTextFileError,
    is_credential_path,
    slice_utf8_range,
    validate_text_file_range,
)
from omnigent.session_host import normalize_session_id

_VALID_HOST_STATUSES = frozenset({"online", "offline", "all"})
_WINDOWS_DRIVE_RE = re.compile(r"^[A-Za-z]:[/\\]")
_REQUEST_TIMEOUT_S = 30.0
_HOST_LIST_FIELDS = (
    "host_id",
    "name",
    "status",
    "sandbox_provider",
    "home_dir",
    "configured_harnesses",
    "capabilities",
    "placement",
    "max_load",
    "max_running_sessions",
    "version",
    "commit",
    "resources",
    "running_sessions_count",
    "orchestration_only",
    "orchestration_allowed_agents",
    "placement_policy",
)
# The host row without its per-harness map, for fleet sweeps that only need state.
_COMPACT_HOST_LIST_FIELDS = tuple(
    field for field in _HOST_LIST_FIELDS if field != "configured_harnesses"
)


def _extract_error_detail(response: httpx.Response) -> str:
    """Extract a readable error detail string from a server HTTP error response."""
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict):
        error = body.get("error")
        if isinstance(error, dict) and isinstance(error.get("message"), str) and error["message"]:
            return error["message"]
        detail = body.get("detail")
        if isinstance(detail, str) and detail:
            return detail
    return response.text[:500] or f"HTTP {response.status_code}"


def _encode_host_path(path: str) -> str:
    """Encode a host filesystem/file path for ``/v1/hosts/{id}/(filesystem|files)/{path}``."""
    if path == "/":
        return "/"
    return quote(path.lstrip("/"), safe="/:~")


def _is_host_absolute_or_tilde(path: str) -> bool:
    """Whether *path* is absolute (POSIX, Windows drive, UNC) or tilde-prefixed."""
    return path.startswith(("/", "~", "\\\\")) or bool(_WINDOWS_DRIVE_RE.match(path))


def _match_worktree_for_path(path: str, worktrees: list[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the worktree whose path is the longest path-boundary prefix of *path*."""
    norm_target = path.rstrip("/") or "/"
    best: dict[str, Any] | None = None
    best_len = -1
    for wt in worktrees:
        wt_path = wt.get("path")
        if not isinstance(wt_path, str):
            continue
        norm_wt = wt_path.rstrip("/") or "/"
        if norm_target == norm_wt or norm_target.startswith(norm_wt + "/"):
            if len(norm_wt) > best_len:
                best = wt
                best_len = len(norm_wt)
    return best


def _map_host_http_error(status_code: int, detail: str) -> str:
    """Map host-route HTTP status + detail to a stable structured error code."""
    lower = detail.lower()
    if status_code == 403:
        if "credential" in lower:
            return "forbidden_path"
        return "access_denied"
    if status_code == 404:
        if "host not found" in lower:
            return "host_not_found"
        return "not_found"
    if status_code == 409:
        if "host_upgrade_required" in lower:
            return "host_upgrade_required"
        return "host_offline"
    if status_code == 413:
        return "too_large"
    if status_code == 503:
        return "host_offline"
    if status_code == 400:
        return "invalid_request"
    return f"http_{status_code}"


async def execute_host_list(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch ``sys_host_list`` via ``GET /v1/hosts``."""
    if client is None:
        return json.dumps({"error": "sys_host_list requires server access"})
    status = args.get("status", "all")
    if not isinstance(status, str) or status not in _VALID_HOST_STATUSES:
        return json.dumps(
            {
                "error": "invalid_arguments",
                "detail": "status must be 'online', 'offline', or 'all'",
            }
        )
    online_only = args.get("online_only", False)
    compact = args.get("compact", False)
    if not isinstance(online_only, bool) or not isinstance(compact, bool):
        return json.dumps(
            {"error": "invalid_arguments", "detail": "online_only and compact must be booleans"}
        )
    if online_only:
        if status == "offline":
            return json.dumps(
                {
                    "error": "invalid_arguments",
                    "detail": "online_only cannot be combined with status 'offline'",
                }
            )
        status = "online"
    fields = _COMPACT_HOST_LIST_FIELDS if compact else _HOST_LIST_FIELDS
    try:
        response = await client.get("/v1/hosts", timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "server_unreachable", "detail": str(exc)})
    if response.is_error:
        detail = _extract_error_detail(response)
        return json.dumps(
            {
                "error": _map_host_http_error(response.status_code, detail),
                "status": response.status_code,
                "detail": detail,
            }
        )
    body = response.json()
    raw_hosts = body.get("hosts", []) if isinstance(body, dict) else []
    projected: list[dict[str, Any]] = []
    for host in raw_hosts:
        if not isinstance(host, dict):
            continue
        if status != "all" and host.get("status") != status:
            continue
        projected.append({field: host.get(field) for field in fields})
    return json.dumps({"hosts": projected})


async def execute_host_inspect_workspace(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch ``sys_host_inspect_workspace(host_id, path)``."""
    if client is None:
        return json.dumps({"error": "sys_host_inspect_workspace requires server access"})
    host_id = args.get("host_id")
    path = args.get("path")
    if not isinstance(host_id, str) or not host_id.strip():
        return json.dumps(
            {"error": "invalid_arguments", "detail": "host_id must be a non-empty string"}
        )
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return json.dumps(
            {"error": "invalid_arguments", "detail": "path must be a non-empty string without NUL"}
        )
    host_id = host_id.strip()
    if not _is_host_absolute_or_tilde(path):
        return json.dumps(
            {
                "host_id": host_id,
                "path": path,
                "error": "invalid_arguments",
                "detail": "path must be absolute or tilde-prefixed",
            }
        )

    encoded_host = quote(host_id, safe="")
    fs_url = f"/v1/hosts/{encoded_host}/filesystem/{_encode_host_path(path)}"
    try:
        fs_resp = await client.get(fs_url, params={"limit": 1}, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps(
            {"host_id": host_id, "path": path, "error": "server_unreachable", "detail": str(exc)}
        )

    if fs_resp.is_error:
        detail = _extract_error_detail(fs_resp)
        lower = detail.lower()
        if fs_resp.status_code == 404:
            if "host not found" in lower:
                return json.dumps(
                    {
                        "host_id": host_id,
                        "path": path,
                        "error": "host_not_found",
                        "detail": detail,
                    }
                )
            if "not a directory" in lower:
                return json.dumps(
                    {
                        "host_id": host_id,
                        "path": path,
                        "exists": True,
                        "is_dir": False,
                        "is_git_repo": False,
                        "main_checkout": None,
                        "git_branch": None,
                        "git_origin_url": None,
                        "worktrees": [],
                    }
                )
            if "permission denied" in lower:
                return json.dumps(
                    {
                        "host_id": host_id,
                        "path": path,
                        "error": "access_denied",
                        "detail": detail,
                    }
                )
            return json.dumps(
                {
                    "host_id": host_id,
                    "path": path,
                    "exists": False,
                    "is_dir": False,
                    "is_git_repo": False,
                    "main_checkout": None,
                    "git_branch": None,
                    "git_origin_url": None,
                    "worktrees": [],
                }
            )
        return json.dumps(
            {
                "host_id": host_id,
                "path": path,
                "error": _map_host_http_error(fs_resp.status_code, detail),
                "detail": detail,
            }
        )

    wt_url = f"/v1/hosts/{encoded_host}/worktrees"
    try:
        wt_resp = await client.get(wt_url, params={"path": path}, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps(
            {"host_id": host_id, "path": path, "error": "server_unreachable", "detail": str(exc)}
        )

    if wt_resp.status_code == 400:
        return json.dumps(
            {
                "host_id": host_id,
                "path": path,
                "exists": True,
                "is_dir": True,
                "is_git_repo": False,
                "main_checkout": None,
                "git_branch": None,
                "git_origin_url": None,
                "worktrees": [],
            }
        )
    if wt_resp.is_error:
        detail = _extract_error_detail(wt_resp)
        return json.dumps(
            {
                "host_id": host_id,
                "path": path,
                "error": _map_host_http_error(wt_resp.status_code, detail),
                "detail": detail,
            }
        )

    wt_body = wt_resp.json()
    raw_worktrees = wt_body.get("data") if isinstance(wt_body, dict) else None
    worktrees = (
        [entry for entry in raw_worktrees if isinstance(entry, dict)]
        if isinstance(raw_worktrees, list)
        else []
    )
    origin_url = wt_body.get("origin_url") if isinstance(wt_body, dict) else None
    main_wt = next((w for w in worktrees if w.get("is_main") is True), None)
    if main_wt is None and worktrees:
        main_wt = worktrees[0]
    matched = _match_worktree_for_path(path, worktrees) or main_wt
    return json.dumps(
        {
            "host_id": host_id,
            "path": path,
            "exists": True,
            "is_dir": True,
            "is_git_repo": True,
            "main_checkout": main_wt.get("path") if main_wt else None,
            "git_branch": matched.get("branch") if matched else None,
            "git_origin_url": origin_url if isinstance(origin_url, str) and origin_url else None,
            "worktrees": worktrees,
        }
    )


async def execute_host_read_file(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch ``sys_host_read_file`` in ``(host_id, path)`` or ``(session_id, path)`` mode."""
    if client is None:
        return json.dumps({"error": "sys_host_read_file requires server access"})
    raw_host_id = args.get("host_id")
    raw_session_id = args.get("session_id")
    has_host = raw_host_id is not None and raw_host_id != ""
    has_session = raw_session_id is not None and raw_session_id != ""
    if has_host == has_session:
        return json.dumps(
            {
                "error": "invalid_arguments",
                "detail": "provide exactly one of host_id or session_id",
            }
        )
    if has_host and (not isinstance(raw_host_id, str) or not raw_host_id.strip()):
        return json.dumps(
            {"error": "invalid_arguments", "detail": "host_id must be a non-empty string"}
        )
    if has_session and (not isinstance(raw_session_id, str) or not raw_session_id.strip()):
        return json.dumps(
            {"error": "invalid_arguments", "detail": "session_id must be a non-empty string"}
        )
    path = args.get("path")
    if not isinstance(path, str) or not path.strip() or "\x00" in path:
        return json.dumps(
            {"error": "invalid_arguments", "detail": "path must be a non-empty string without NUL"}
        )
    if is_credential_path(path):
        return json.dumps(
            {
                "error": "forbidden_path",
                "status": 403,
                "detail": "credential files cannot be read",
            }
        )
    offset = args.get("offset")
    limit = args.get("limit")
    ranged = offset is not None or limit is not None
    byte_range: tuple[int, int] | None = None
    if ranged:
        try:
            byte_range = validate_text_file_range(offset, limit)
        except HostTextFileError as exc:
            return json.dumps({"error": exc.code, "status": exc.status, "detail": exc.message})

    if has_host:
        assert isinstance(raw_host_id, str)
        return await _read_file_via_host(
            client,
            host_id=raw_host_id.strip(),
            path=path,
            byte_range=byte_range,
        )
    assert isinstance(raw_session_id, str)
    return await _read_file_via_session(
        client,
        session_id=raw_session_id.strip(),
        path=path,
        byte_range=byte_range,
    )


async def _read_file_via_host(
    client: httpx.AsyncClient,
    *,
    host_id: str,
    path: str,
    byte_range: tuple[int, int] | None,
) -> str:
    """Proxy ``GET /v1/hosts/{host_id}/files/{path}``."""
    if not _is_host_absolute_or_tilde(path):
        return json.dumps(
            {
                "error": "invalid_arguments",
                "status": 400,
                "detail": "path must be absolute or tilde-prefixed in host_id mode",
            }
        )
    url = f"/v1/hosts/{quote(host_id, safe='')}/files/{_encode_host_path(path)}"
    params: dict[str, int] = {}
    if byte_range is not None:
        params["offset"] = byte_range[0]
        params["limit"] = byte_range[1]
    try:
        response = await client.get(url, params=params, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "server_unreachable", "detail": str(exc)})
    if response.is_error:
        detail = _extract_error_detail(response)
        return json.dumps(
            {
                "error": _map_host_http_error(response.status_code, detail),
                "status": response.status_code,
                "detail": detail,
            }
        )
    return json.dumps(response.json())


async def _read_file_via_session(
    client: httpx.AsyncClient,
    *,
    session_id: str,
    path: str,
    byte_range: tuple[int, int] | None,
) -> str:
    """Read a file through the authorized session filesystem route."""
    try:
        canonical_session_id = normalize_session_id(session_id)
    except ValueError:
        return json.dumps(
            {"error": "invalid_arguments", "status": 400, "detail": "invalid session_id"}
        )
    if path.startswith("/"):
        rel = _encode_host_path(path)
        params: dict[str, str] = {"base": "host"}
    else:
        rel = quote(path, safe="/:~")
        params = {}
    url = (
        f"/v1/sessions/{quote(canonical_session_id, safe='')}"
        f"/resources/environments/default/filesystem/{rel}"
    )
    try:
        response = await client.get(url, params=params, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "server_unreachable", "detail": str(exc)})
    if response.is_error:
        detail = _extract_error_detail(response)
        code = (
            "access_denied"
            if response.status_code == 403
            else "not_found"
            if response.status_code == 404
            else "session_unavailable"
            if response.status_code in (409, 503)
            else "invalid_request"
            if response.status_code == 400
            else f"http_{response.status_code}"
        )
        return json.dumps({"error": code, "status": response.status_code, "detail": detail})

    payload = response.json()
    if not isinstance(payload, dict):
        return json.dumps(
            {"error": "invalid_response", "detail": "unexpected session file payload"}
        )
    if payload.get("object") == "list":
        return json.dumps(
            {"error": "is_a_directory", "status": 400, "detail": "path is a directory"}
        )
    reported_path = payload.get("path") if isinstance(payload.get("path"), str) else path
    if is_credential_path(reported_path):
        return json.dumps(
            {
                "error": "forbidden_path",
                "status": 403,
                "detail": "credential files cannot be read",
            }
        )
    if payload.get("encoding") != "utf-8":
        return json.dumps(
            {"error": "not_utf8", "status": 400, "detail": "file is not valid UTF-8"}
        )
    content = payload.get("content")
    if not isinstance(content, str):
        return json.dumps({"error": "invalid_response", "detail": "missing file content"})
    raw = content.encode("utf-8")
    truncated = bool(payload.get("truncated", False))
    if byte_range is None:
        if truncated or len(raw) > MAX_TEXT_FILE_BYTES:
            return json.dumps(
                {
                    "error": "too_large",
                    "status": 413,
                    "detail": (
                        f"file is larger than {MAX_TEXT_FILE_BYTES} bytes; "
                        "use offset/limit to read it in parts"
                    ),
                }
            )
        return json.dumps(
            {
                "object": "file",
                "path": reported_path,
                "size": len(raw),
                "content": content,
            }
        )
    resolved_offset, resolved_limit = byte_range
    try:
        chunk, next_offset = slice_utf8_range(raw, resolved_offset, resolved_limit)
    except HostTextFileError as exc:
        return json.dumps({"error": exc.code, "status": exc.status, "detail": exc.message})
    return json.dumps(
        {
            "object": "file",
            "path": reported_path,
            "size": len(raw),
            "offset": resolved_offset,
            "length": len(chunk),
            "next_offset": next_offset,
            "mtime_ns": payload.get("mtime_ns"),
            "content": chunk.decode("utf-8"),
        }
    )


async def execute_host_list_models(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch host-scoped ``sys_list_models(host_id, harness)``."""
    raw_host_id = args.get("host_id")
    raw_harness = args.get("harness")
    host_id = raw_host_id.strip() if isinstance(raw_host_id, str) else ""
    harness = raw_harness.strip() if isinstance(raw_harness, str) else ""
    if not host_id or not harness:
        return json.dumps(
            {
                "host_id": raw_host_id,
                "harness": raw_harness,
                "models": [],
                "routable_models": [],
                "error": "invalid_arguments: host_id and harness must both be non-empty strings",
            }
        )
    if client is None:
        return json.dumps(
            {
                "host_id": host_id,
                "harness": harness,
                "models": [],
                "routable_models": [],
                "error": "sys_list_models with host_id/harness requires server access",
            }
        )
    url = f"/v1/hosts/{quote(host_id, safe='')}/harnesses/{quote(harness, safe='')}/model-options"
    try:
        response = await client.get(url, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps(
            {
                "host_id": host_id,
                "harness": harness,
                "models": [],
                "routable_models": [],
                "error": f"server_unreachable: {exc}",
            }
        )
    if response.is_error:
        detail = _extract_error_detail(response)
        code = {
            404: "host_not_found",
            403: "access_denied",
            409: "host_offline",
            501: "unsupported_harness",
            502: "host_unavailable",
            504: "host_timeout",
        }.get(response.status_code, f"http_{response.status_code}")
        return json.dumps(
            {
                "host_id": host_id,
                "harness": harness,
                "models": [],
                "routable_models": [],
                "error": f"{code}: {detail}",
            }
        )
    body = response.json()
    return json.dumps(
        {
            "host_id": host_id,
            "harness": harness,
            "models": body.get("models", []) if isinstance(body, dict) else [],
            "routable_models": body.get("routable_models", []) if isinstance(body, dict) else [],
            "error": body.get("error") if isinstance(body, dict) else None,
        }
    )


async def execute_host_list_dir(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch ``sys_host_list_dir`` via ``GET /v1/hosts/{host_id}/list-dir``."""
    if client is None:
        return json.dumps({"error": "sys_host_list_dir requires server access"})
    raw_host_id = args.get("host_id")
    if not isinstance(raw_host_id, str) or not raw_host_id.strip():
        return json.dumps(
            {"error": "invalid_arguments", "detail": "host_id must be a non-empty string"}
        )
    host_id = raw_host_id.strip()
    try:
        path = validate_host_dir_path(args.get("path"))
        resolved_glob, resolved_max, resolved_hidden = validate_list_dir_params(
            glob=args.get("glob"),
            max_entries=args.get("max_entries"),
            include_hidden=args.get("include_hidden", False),
        )
    except HostTextFileError as exc:
        return json.dumps({"error": exc.code, "status": exc.status, "detail": exc.message})

    url = f"/v1/hosts/{quote(host_id, safe='')}/list-dir"
    params: dict[str, Any] = {
        "path": path,
        "max_entries": resolved_max,
        "include_hidden": str(resolved_hidden).lower(),
    }
    if resolved_glob is not None:
        params["glob"] = resolved_glob
    try:
        response = await client.get(url, params=params, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "server_unreachable", "detail": str(exc)})
    if response.is_error:
        detail = _extract_error_detail(response)
        return json.dumps(
            {
                "error": _map_host_http_error(response.status_code, detail),
                "status": response.status_code,
                "detail": detail,
            }
        )
    return json.dumps(response.json())


async def execute_host_search_files(
    args: dict[str, Any],
    client: httpx.AsyncClient | None,
) -> str:
    """Dispatch ``sys_host_search_files`` via ``GET /v1/hosts/{host_id}/search-files``."""
    if client is None:
        return json.dumps({"error": "sys_host_search_files requires server access"})
    raw_host_id = args.get("host_id")
    if not isinstance(raw_host_id, str) or not raw_host_id.strip():
        return json.dumps(
            {"error": "invalid_arguments", "detail": "host_id must be a non-empty string"}
        )
    host_id = raw_host_id.strip()
    try:
        path = validate_host_dir_path(args.get("path"))
        (
            resolved_glob,
            resolved_pattern,
            _compiled,
            resolved_case,
            resolved_hidden,
            resolved_max_matches,
            resolved_max_bytes,
            resolved_timeout,
        ) = validate_search_files_params(
            glob=args.get("glob"),
            pattern=args.get("pattern"),
            regex=args.get("regex", False),
            case_sensitive=args.get("case_sensitive", True),
            include_hidden=args.get("include_hidden", False),
            max_matches=args.get("max_matches"),
            max_bytes=args.get("max_bytes"),
            timeout_s=args.get("timeout_s"),
        )
    except HostTextFileError as exc:
        return json.dumps({"error": exc.code, "status": exc.status, "detail": exc.message})

    url = f"/v1/hosts/{quote(host_id, safe='')}/search-files"
    params: dict[str, Any] = {
        "path": path,
        "regex": str(bool(args.get("regex", False))).lower(),
        "case_sensitive": str(resolved_case).lower(),
        "include_hidden": str(resolved_hidden).lower(),
        "max_matches": resolved_max_matches,
        "max_bytes": resolved_max_bytes,
        "timeout_s": resolved_timeout,
    }
    if resolved_glob is not None:
        params["glob"] = resolved_glob
    if resolved_pattern is not None:
        params["pattern"] = resolved_pattern
    try:
        response = await client.get(url, params=params, timeout=_REQUEST_TIMEOUT_S)
    except httpx.HTTPError as exc:
        return json.dumps({"error": "server_unreachable", "detail": str(exc)})
    if response.is_error:
        detail = _extract_error_detail(response)
        return json.dumps(
            {
                "error": _map_host_http_error(response.status_code, detail),
                "status": response.status_code,
                "detail": detail,
            }
        )
    return json.dumps(response.json())
