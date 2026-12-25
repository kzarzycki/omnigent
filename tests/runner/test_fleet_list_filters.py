"""Compact and filter flags on the fleet list tools (#3429).

``sys_session_list`` ``active_only`` / ``include_pending_elicitations``, ``sys_host_list``
``online_only`` / ``compact`` and ``sys_user_inbox_list`` ``status`` / ``limit``, each
against a fake server, and the unchanged shapes when the flags are omitted.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from omnigent.runner.tool_dispatch import execute_tool

pytestmark = pytest.mark.asyncio


async def _call(
    client: httpx.AsyncClient, tool_name: str, arguments: dict[str, object]
) -> dict[str, Any]:
    return json.loads(
        await execute_tool(
            tool_name=tool_name,
            arguments=json.dumps(arguments),
            server_client=client,
            conversation_id="conv_caller",
        )
    )


# ── sys_session_list ─────────────────────────────────────


def _row(index: int, status: str, pending: int) -> dict[str, object]:
    return {
        "id": f"conv_{index:02d}",
        "agent_id": "ag_1",
        "agent_name": "claude",
        "title": f"Session {index}",
        "status": status,
        "runner_id": None,
        "parent_session_id": None,
        "pending_elicitations_count": pending,
        "labels": {},
    }


# Newest first: running, idle with a question card open, plain idle, failed,
# running with an approval prompt held (reads awaiting_approval).
_ROWS = [
    _row(0, "running", 0),
    _row(1, "idle", 1),
    _row(2, "idle", 0),
    _row(3, "failed", 0),
    _row(4, "running", 1),
]
_LONG_PROMPT = "Ship it? " + "x" * 500
_SNAPSHOTS: dict[str, list[dict[str, object]]] = {
    "conv_01": [
        {
            "type": "response.elicitation_request",
            "elicitation_id": "question_aaa",
            "params": {"message": _LONG_PROMPT},
        },
        {
            # A child's card mirrored on this session.
            "type": "response.elicitation_request",
            "elicitation_id": "question_child",
            "params": {"message": "Child asks", "target_session_id": "conv_child"},
        },
    ],
    "conv_04": [
        {
            "type": "response.elicitation_request",
            "elicitation_id": "elicit_bbb",
            "params": {"message": "Approve running tests?"},
        }
    ],
}


def _session_server(
    requests: list[tuple[str, dict[str, str]]], *, batch_status: int = 200
) -> httpx.MockTransport:
    async def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        requests.append((path, dict(request.url.params)))
        if path == "/v1/sessions/conv_caller/child_sessions":
            return httpx.Response(200, json={"data": []})
        if path == "/v1/sessions/conv_caller":
            return httpx.Response(200, json={"id": "conv_caller", "parent_session_id": None})
        if path == "/v1/sessions":
            rows = list(_ROWS)
            after = request.url.params.get("after")
            if after is not None:
                rows = rows[next(i + 1 for i, r in enumerate(rows) if r["id"] == after) :]
            page = rows[: int(request.url.params["limit"])]
            return httpx.Response(
                200,
                json={
                    "data": page,
                    "has_more": len(rows) > len(page),
                    "last_id": page[-1]["id"] if page else None,
                },
            )
        if path == "/v1/sessions/pending-elicitations":
            if batch_status != 200:
                return httpx.Response(batch_status, json={})
            wanted = json.loads(request.content)["session_ids"]
            return httpx.Response(
                200, json={"pending_elicitations": {sid: _SNAPSHOTS[sid] for sid in wanted}}
            )
        session_id = path.removeprefix("/v1/sessions/")
        if session_id in _SNAPSHOTS:
            return httpx.Response(
                200, json={"id": session_id, "pending_elicitations": _SNAPSHOTS[session_id]}
            )
        raise AssertionError(f"unexpected path {path}")

    return httpx.MockTransport(handler)


async def test_session_list_without_flags_keeps_its_shape() -> None:
    requests: list[tuple[str, dict[str, str]]] = []
    async with httpx.AsyncClient(
        transport=_session_server(requests), base_url="http://server"
    ) as client:
        result = await _call(client, "sys_session_list", {})

    assert [row["session_id"] for row in result["sessions"]] == [f"conv_{i:02d}" for i in range(5)]
    for row in result["sessions"]:
        assert "pending_elicitation_count" not in row
        assert "pending_elicitations" not in row
    # No per-session snapshot is read without the flag.
    assert not [path for path, _ in requests if path.startswith("/v1/sessions/conv_0")]


async def test_session_list_active_only_keeps_running_and_waiting_sessions() -> None:
    requests: list[tuple[str, dict[str, str]]] = []
    async with httpx.AsyncClient(
        transport=_session_server(requests), base_url="http://server"
    ) as client:
        result = await _call(client, "sys_session_list", {"active_only": True})
        mismatched = await _call(
            client,
            "sys_session_list",
            {
                "cursor": (await _call(client, "sys_session_list", {"limit": 1}))["page"][
                    "next_cursor"
                ],
                "active_only": True,
            },
        )

    rows = {row["session_id"]: row for row in result["sessions"]}
    # Plain idle and failed sessions are left out; an idle one with an open card stays.
    assert list(rows) == ["conv_00", "conv_01", "conv_04"]
    assert rows["conv_01"]["status"] == "idle"
    assert rows["conv_04"]["status"] == "awaiting_approval"
    assert [rows[s]["pending_elicitation_count"] for s in rows] == [0, 1, 1]
    assert "pending_elicitations" not in rows["conv_01"]
    # The filter is applied over large source pages, so one call finds every match.
    listing = [params for path, params in requests if path == "/v1/sessions"]
    assert listing[0]["limit"] == "1000"
    assert mismatched == {"error": "sys_session_list: cursor uses different filter arguments"}


# 405: a server older than the batch route, whose snapshots are read instead.
@pytest.mark.parametrize("batch_status", [200, 405])
async def test_session_list_include_pending_elicitations_lists_open_cards(
    batch_status: int,
) -> None:
    requests: list[tuple[str, dict[str, str]]] = []
    async with httpx.AsyncClient(
        transport=_session_server(requests, batch_status=batch_status), base_url="http://server"
    ) as client:
        result = await _call(client, "sys_session_list", {"include_pending_elicitations": True})
        combined = await _call(
            client,
            "sys_session_list",
            {"include_pending_elicitations": True, "active_only": True},
        )

    rows = {row["session_id"]: row for row in result["sessions"]}
    assert list(rows) == [f"conv_{i:02d}" for i in range(5)]
    for quiet in ("conv_00", "conv_02", "conv_03"):
        assert rows[quiet]["pending_elicitation_count"] == 0
        assert rows[quiet]["pending_elicitations"] == []
    assert rows["conv_01"]["pending_elicitations"] == [
        {"elicitation_id": "question_aaa", "prompt": _LONG_PROMPT[:200]},
        {"elicitation_id": "question_child", "prompt": "Child asks", "session_id": "conv_child"},
    ]
    assert rows["conv_04"]["pending_elicitations"] == [
        {"elicitation_id": "elicit_bbb", "prompt": "Approve running tests?"}
    ]
    # One batch read per call; only an older server is read a snapshot at a time.
    snapshot_paths = {path for path, _ in requests if path.startswith("/v1/sessions/conv_0")}
    batch_reads = [path for path, _ in requests if path == "/v1/sessions/pending-elicitations"]
    assert len(batch_reads) == 2
    assert snapshot_paths == (
        set() if batch_status == 200 else {"/v1/sessions/conv_01", "/v1/sessions/conv_04"}
    )
    assert [row["session_id"] for row in combined["sessions"]] == ["conv_00", "conv_01", "conv_04"]
    assert combined["sessions"][1]["pending_elicitations"][0]["elicitation_id"] == "question_aaa"


# ── sys_host_list ────────────────────────────────────────


_HOSTS = [
    {
        "host_id": "h1",
        "name": "online-box",
        "status": "online",
        "configured_harnesses": {f"harness-{i}": True for i in range(50)},
        "capabilities": ["os:linux"],
        "running_sessions_count": 2,
    },
    {
        "host_id": "h2",
        "name": "offline-box",
        "status": "offline",
        "configured_harnesses": None,
        "capabilities": None,
        "running_sessions_count": 0,
    },
]


async def _host_list(arguments: dict[str, object]) -> dict[str, Any]:
    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/hosts"
        return httpx.Response(200, json={"hosts": _HOSTS})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler), base_url="http://server"
    ) as client:
        return await _call(client, "sys_host_list", arguments)


async def test_host_list_online_only_and_compact() -> None:
    default = await _host_list({})
    online = await _host_list({"online_only": True})
    compact = await _host_list({"compact": True})
    both = await _host_list({"online_only": True, "compact": True})

    assert [h["host_id"] for h in default["hosts"]] == ["h1", "h2"]
    assert len(default["hosts"][0]["configured_harnesses"]) == 50
    assert [h["host_id"] for h in online["hosts"]] == ["h1"]
    assert "configured_harnesses" in online["hosts"][0]
    assert [h["host_id"] for h in compact["hosts"]] == ["h1", "h2"]
    for host in compact["hosts"]:
        assert "configured_harnesses" not in host
        assert {"host_id", "status", "capabilities", "running_sessions_count"} <= set(host)
    assert [h["host_id"] for h in both["hosts"]] == ["h1"]
    assert "configured_harnesses" not in both["hosts"][0]


@pytest.mark.parametrize(
    "arguments",
    [
        {"online_only": True, "status": "offline"},
        {"online_only": "yes"},
        {"compact": 1},
    ],
)
async def test_host_list_refuses_bad_flags(arguments: dict[str, object]) -> None:
    assert (await _host_list(arguments))["error"] == "invalid_arguments"


# ── sys_user_inbox_list ──────────────────────────────────


def _inbox_server(
    items: list[dict[str, object]], requests: list[httpx.Request]
) -> httpx.MockTransport:
    """An Inbox fake that honors the server's status, limit and cursor parameters."""

    async def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/inbox/items"
        requests.append(request)
        statuses = request.url.params.get_list("status")
        matching = [item for item in items if not statuses or item["status"] in statuses]
        after = request.url.params.get("after")
        start = int(after) if after else 0
        limit = int(request.url.params["limit"])
        page = matching[start : start + limit]
        more = start + limit < len(matching)
        return httpx.Response(
            200, json={"data": page, "next_cursor": str(start + limit) if more else None}
        )

    return httpx.MockTransport(handler)


def _items(count: int) -> list[dict[str, object]]:
    return [
        {
            "id": f"inb_{i:03d}",
            "status": "unread" if i % 3 == 0 else "read",
            "title": f"Item {i}",
            "body_md": "body",
            "actions": [],
        }
        for i in range(count)
    ]


async def test_inbox_list_status_and_limit() -> None:
    items = _items(250)
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=_inbox_server(items, requests), base_url="http://server"
    ) as client:
        default = await _call(client, "sys_user_inbox_list", {})
        default_requests = len(requests)
        unread = await _call(client, "sys_user_inbox_list", {"status": "unread"})
        limited = await _call(client, "sys_user_inbox_list", {"status": ["unread"], "limit": 5})
        last = requests[-1]

    assert len(default["items"]) == 250
    assert default["truncated"] is False
    assert default_requests == 3
    assert "status" not in requests[0].url.params
    unread_ids = [item["id"] for item in items if item["status"] == "unread"]
    assert [item["id"] for item in unread["items"]] == unread_ids
    assert {item["status"] for item in unread["items"]} == {"unread"}
    assert [item["id"] for item in limited["items"]] == unread_ids[:5]
    assert limited["truncated"] is True
    # The limit is pushed to the server, so a small ask reads one small page.
    assert last.url.params["limit"] == "5"
    assert last.url.params.get_list("status") == ["unread"]


@pytest.mark.parametrize(
    "arguments",
    [{"status": "bogus"}, {"status": []}, {"limit": 0}, {"limit": 301}, {"limit": True}],
)
async def test_inbox_list_refuses_bad_filters(arguments: dict[str, object]) -> None:
    requests: list[httpx.Request] = []
    async with httpx.AsyncClient(
        transport=_inbox_server([], requests), base_url="http://server"
    ) as client:
        result = await _call(client, "sys_user_inbox_list", arguments)
    assert "error" in result
    assert requests == []
