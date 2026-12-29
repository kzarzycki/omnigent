"""A resume rebuilt page by page writes what converting the whole history at once gives."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.harnesses.claude_native import main as claude_native
from omnigent.native import bounded_json
from omnigent.stores.conversation_store import SIDE_CHAT_COPY_ID_PREFIX_LEN

_CLAUDE_ID = "02857840-6362-408f-b41f-309e396ed7c6"
_SESSION_ID = "conv_0123456789abcdef"


def _message(item_id: str, role: str, text: str) -> dict[str, Any]:
    kind = "input_text" if role == "user" else "output_text"
    return {
        "id": item_id,
        "type": "message",
        "role": role,
        "response_id": f"response-{item_id}",
        "content": [{"type": kind, "text": text}],
    }


def _call(item_id: str, call_id: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "function_call",
        "name": "Read",
        "arguments": "{}",
        "call_id": call_id,
        "response_id": "tools",
    }


def _output(item_id: str, call_id: str) -> dict[str, Any]:
    return {
        "id": item_id,
        "type": "function_call_output",
        "call_id": call_id,
        "output": f"output of {call_id} → ok",
        "response_id": "tools",
    }


def _history(*, compacted: bool, copied: bool) -> list[dict[str, Any]]:
    copied_id = _SESSION_ID[:SIDE_CHAT_COPY_ID_PREFIX_LEN] if copied else "item"
    items = [
        _message(f"{copied_id}-1", "user", "first"),
        # Parallel calls share one message id, across a page edge too.
        _call(f"{copied_id}-2", "call-1"),
        _call(f"{copied_id}-3", "call-2"),
        _output(f"{copied_id}-4", "call-1"),
        _output(f"{copied_id}-5", "call-2"),
        _message("own-6", "assistant", "same text"),
        # A row stored twice is dropped, also when the copies are on two pages.
        _message("own-7", "assistant", "same text") | {"response_id": "response-own-6"},
        _message("own-8", "user", "last question"),
        _message("own-9", "assistant", "last answer"),
    ]
    if compacted:
        items.insert(
            4,
            {
                "id": "compaction",
                "type": "compaction",
                "token_count": 12,
                "compacted_messages": [
                    _message("kept", "user", "summary of what came before"),
                    _message("kept-reply", "assistant", "understood"),
                ],
            },
        )
    return items


@pytest.mark.parametrize("page_size", [1, 2, 3, 4, 5, 100])
@pytest.mark.parametrize("compacted", [False, True])
@pytest.mark.parametrize("copied", [False, True])
@pytest.mark.parametrize("spill_bytes", [0, 1_000_000])
async def test_paged_resume_equals_converting_everything_at_once(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    page_size: int,
    compacted: bool,
    copied: bool,
    spill_bytes: int,
) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "claude"))
    monkeypatch.setattr(bounded_json, "_SPILL_BYTES", spill_bytes)
    items = _history(compacted=compacted, copied=copied)

    def respond(request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/items"):
            return httpx.Response(200, json={})
        after = request.url.params.get("after")
        start = 0 if after is None else [item["id"] for item in items].index(after) + 1
        page = items[start : start + page_size]
        body = {
            "data": page,
            "has_more": start + page_size < len(items),
            "last_id": page[-1]["id"],
        }
        return httpx.Response(200, json=body)

    options: dict[str, Any] = {
        "session_id": _SESSION_ID,
        "external_session_id": _CLAUDE_ID,
        "bridge_dir": tmp_path / "bridge",
        "reference_boundary": "Reference only." if copied else None,
    }
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(respond), base_url="https://example.com"
    ) as client:
        written = await claude_native._ensure_local_claude_resume_transcript(
            client, workspace=tmp_path, **options
        )
        seeded_origin = await claude_native._fetch_seeded_origin(client, _SESSION_ID, None)
    assert written is not None
    expected = claude_native._claude_transcript_records_from_session_items(
        items, cwd=tmp_path, seeded_origin=seeded_origin, **options
    )

    def without_clock(record: dict[str, Any]) -> dict[str, Any]:
        return {name: value for name, value in record.items() if name != "timestamp"}

    rebuilt = [json.loads(line) for line in written.read_text().splitlines()]
    assert [without_clock(record) for record in rebuilt] == [
        without_clock(record) for record in json.loads(json.dumps(list(expected)))
    ]
    texts = written.read_text()
    assert texts.count("same text") == texts.count("last answer")
    assert ("Reference only." in texts) is copied
    assert ("compact_boundary" in texts) is compacted
