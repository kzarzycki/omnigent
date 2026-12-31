"""``sys_session_get_info`` rejects arguments it cannot honor (#3458).

The tool schema says ``additionalProperties: false``; a wrong key (such as
``conversation_id``, which ``sys_session_close`` takes) or an explicit empty
``session_id`` must come back as an error, never as the caller's own session.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.runner import tool_dispatch

_CALLER = "conv_caller"
_OTHER = "conv_other"


class _SnapshotClient:
    """Async client stub answering each session read with that session's id."""

    def __init__(self) -> None:
        self.get_urls: list[str] = []

    async def get(
        self,
        url: str,
        params: dict[str, str] | None = None,
        timeout: float | None = None,
        headers: dict[str, str] | None = None,
    ) -> Any:
        self.get_urls.append(url)
        if url.startswith("/v1/sessions/"):
            session_id = url.removeprefix("/v1/sessions/")
            return SimpleNamespace(status_code=200, json=lambda: {"id": session_id})
        return SimpleNamespace(status_code=404, json=dict)


async def _call(args: dict[str, Any]) -> tuple[dict[str, Any], _SnapshotClient]:
    client = _SnapshotClient()
    out = await tool_dispatch._session_get_info_via_rest(args, _CALLER, client)  # type: ignore[arg-type]
    return json.loads(out), client


@pytest.mark.asyncio
async def test_unexpected_conversation_id_is_an_error_naming_the_keys() -> None:
    result, client = await _call({"conversation_id": _OTHER})

    assert "error" in result
    assert "conversation_id" in result["error"]
    assert "session_id" in result["error"]
    assert client.get_urls == []


@pytest.mark.asyncio
async def test_unexpected_keys_are_rejected_alongside_a_valid_session_id() -> None:
    result, client = await _call({"session_id": _OTHER, "bogus": 1, "conversation_id": _OTHER})

    assert "bogus" in result["error"]
    assert "conversation_id" in result["error"]
    assert client.get_urls == []


@pytest.mark.parametrize("bad", ["", 123, False, []])
@pytest.mark.asyncio
async def test_explicit_empty_or_non_string_session_id_is_an_error(bad: object) -> None:
    result, client = await _call({"session_id": bad})

    assert "error" in result
    assert "session_id" in result["error"]
    assert client.get_urls == []


@pytest.mark.parametrize("args", [{}, {"session_id": None}])
@pytest.mark.asyncio
async def test_omitted_session_id_describes_the_caller(args: dict[str, Any]) -> None:
    result, client = await _call(args)

    assert "error" not in result
    assert client.get_urls[0] == f"/v1/sessions/{_CALLER}"
    assert result["session_id"] == _CALLER


@pytest.mark.asyncio
async def test_session_id_targets_the_other_session() -> None:
    result, client = await _call({"session_id": _OTHER, "include_usage": False})

    assert "error" not in result
    assert client.get_urls[0] == f"/v1/sessions/{_OTHER}"
    assert result["session_id"] == _OTHER
