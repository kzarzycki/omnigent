"""Records Claude Code re-appends to its transcript during a compaction are not new turns.

The shapes are those ``/compact shake`` writes on Claude Code 2.1.358: after the
``compact_boundary`` come copies of the surviving records (``copyOf``) and rebuilt
ones (``madeBy: other`` / ``rowSource: hook``), all stamped no later than the boundary.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from omnigent.harnesses.claude_native import forwarder
from omnigent.harnesses.claude_native.bridge import (
    ClaudeTranscriptItem,
    read_transcript_items_from_offset,
    read_transcript_items_since_with_position,
    record_hook_event,
)
from omnigent.harnesses.claude_native.rewind import find_branched_prompt

_AGENT = "claude-native-ui"
_BEFORE = "2026-01-01T10:00:00.000Z"
_REBUILT_AT = "2026-01-01T11:00:00.310Z"
_BOUNDARY_AT = "2026-01-01T11:00:00.312Z"
_AFTER = "2026-01-01T11:00:01.000Z"
_SHAKEN = "[shaken: 9000 characters of tool output moved to /x; Read it if you need it]"


def _user(uuid: str, parent: str | None, content: Any, *, at: str = _BEFORE, **extra: Any) -> dict:
    return {
        "type": "user",
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": at,
        "message": {"role": "user", "content": content},
        **extra,
    }


def _assistant(uuid: str, parent: str, block: dict, *, at: str = _BEFORE, **extra: Any) -> dict:
    return {
        "type": "assistant",
        "uuid": uuid,
        "parentUuid": parent,
        "timestamp": at,
        "message": {"role": "assistant", "id": f"msg_{uuid}", "content": [block]},
        "madeBy": "model",
        "requestId": f"req_{uuid}",
        **extra,
    }


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


_TOOL_USE = {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "seq 9"}}


def _result(content: str) -> list[dict]:
    return [{"type": "tool_result", "tool_use_id": "toolu_1", "content": content}]


def _original() -> list[dict]:
    return [
        _user("p1", None, "run it", rowSource="local"),
        _assistant("a1", "p1", _TOOL_USE),
        _user("r1", "a1", _result("1\n2\n3")),
        _assistant("a2", "r1", _text("done")),
        _user("p2", "a2", "a big block", rowSource="local"),
        _assistant("a3", "p2", _text("read it")),
        _user("p3", "a3", "say bye", rowSource="local"),
        _assistant("a4", "p3", _text("bye")),
    ]


def _copy(record: dict, uuid: str, parent: str) -> dict:
    return {**record, "uuid": uuid, "parentUuid": parent, "copyOf": record["uuid"]}


def _shake_rewrite() -> list[dict]:
    p1, _a1, _r1, a2, _p2, a3, p3, a4 = _original()
    return [
        {
            "type": "system",
            "subtype": "compact_boundary",
            "uuid": "b",
            "parentUuid": None,
            "timestamp": _BOUNDARY_AT,
        },
        _copy(p1, "c1", "b"),
        {
            "type": "assistant",
            "uuid": "n1",
            "parentUuid": "c1",
            "timestamp": _REBUILT_AT,
            "madeBy": "other",
            "message": {
                "role": "assistant",
                "id": "synthetic-1",
                "model": "<synthetic>",
                "content": [_TOOL_USE],
            },
        },
        _user("n2", "n1", _result(_SHAKEN), at=_REBUILT_AT, rowSource="hook"),
        _copy(a2, "c2", "n2"),
        _user("n3", "c2", f"a big block {_SHAKEN}", at=_REBUILT_AT, rowSource="hook"),
        _copy(a3, "c3", "n3"),
        _copy(p3, "c4", "c3"),
        _copy(a4, "c5", "c4"),
    ]


def _new_turn(parent: str = "c5") -> list[dict]:
    return [
        _user("p9", parent, "after", at=_AFTER, rowSource="local"),
        _assistant("a9", "p9", _text("after indeed"), at=_AFTER),
    ]


def _write(path: Path, records: list[dict]) -> Path:
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


def _read(path: Path, offset: int = 0, **kwargs: Any) -> list[ClaudeTranscriptItem]:
    return read_transcript_items_from_offset(
        path, offset, start_line=0, agent_name=_AGENT, **kwargs
    ).items


def _ids(items: list[ClaudeTranscriptItem]) -> list[str]:
    return [item.source_id.split(":")[0] for item in items]


def test_shake_rewrite_is_not_replayed(tmp_path: Path) -> None:
    path = _write(tmp_path / "t.jsonl", _original())
    offset = path.stat().st_size
    _write(path, [*_original(), *_shake_rewrite(), *_new_turn()])

    assert _ids(_read(path, offset)) == ["p9", "a9"]
    # A batch may end anywhere inside the rewritten block.
    split: list[ClaudeTranscriptItem] = []
    cursor = offset
    while cursor < path.stat().st_size:
        part = read_transcript_items_from_offset(
            path, cursor, start_line=0, agent_name=_AGENT, max_bytes=1
        )
        split.extend(part.items)
        cursor = part.byte_offset
    assert _ids(split) == ["p9", "a9"]


def test_shake_rewrite_import_has_no_duplicates(tmp_path: Path) -> None:
    before = _ids(_read(_write(tmp_path / "before.jsonl", _original())))
    path = _write(tmp_path / "t.jsonl", [*_original(), *_shake_rewrite(), *_new_turn()])

    assert _ids(_read(path)) == [*before, "p9", "a9"]
    legacy = read_transcript_items_since_with_position(path, 0, agent_name=_AGENT)
    assert _ids(legacy.items) == [*before, "p9", "a9"]


def test_new_hook_record_after_boundary_is_mirrored(tmp_path: Path) -> None:
    hook = _user("h1", "c5", "from a hook", at=_AFTER, rowSource="hook")
    synthetic = _assistant("s1", "h1", _text("No response requested."), at=_AFTER)
    synthetic["madeBy"] = "other"
    never_compacted = _write(tmp_path / "n.jsonl", [hook])
    path = _write(tmp_path / "t.jsonl", [*_original(), *_shake_rewrite(), hook, synthetic])

    assert _ids(_read(path))[-2:] == ["h1", "s1"]
    assert _ids(_read(never_compacted)) == ["h1"]


def test_rewind_to_copied_prompt_cuts_at_original(tmp_path: Path) -> None:
    records = [*_original(), *_shake_rewrite()]
    path = _write(tmp_path / "t.jsonl", records)
    cursor = path.stat().st_size
    # Claude continues from the record before the copy of "say bye".
    _write(path, [*records, *_new_turn(parent="c3")])

    branched = find_branched_prompt(
        path, cursor=cursor, end=path.stat().st_size, agent_name=_AGENT
    )

    assert branched is not None
    assert branched.point.parent_uuid == "a3"
    assert branched.point.abandoned is not None
    assert branched.point.abandoned.uuid == "p3"


def test_rewind_to_copy_behind_a_rebuilt_record(tmp_path: Path) -> None:
    # The copy of "say bye" follows the copy of a3, which follows the rebuilt "a big block".
    records = [*_original(), *_shake_rewrite()]
    records[-3] = {**records[-3], "uuid": "n4", "parentUuid": "n3", "madeBy": "other"}
    del records[-3]["copyOf"], records[-3]["requestId"]
    records[-3]["timestamp"] = _REBUILT_AT
    records[-2]["parentUuid"] = "n4"
    path = _write(tmp_path / "t.jsonl", records)
    cursor = path.stat().st_size
    _write(path, [*records, *_new_turn(parent="n4")])

    branched = find_branched_prompt(
        path, cursor=cursor, end=path.stat().st_size, agent_name=_AGENT
    )

    assert branched is not None
    assert branched.point.parent_uuid == "a3"


def test_prompt_after_shake_is_not_a_rewind(tmp_path: Path) -> None:
    records = [*_original(), *_shake_rewrite()]
    path = _write(tmp_path / "t.jsonl", records)
    cursor = path.stat().st_size
    _write(path, [*records, *_new_turn()])

    assert (
        find_branched_prompt(path, cursor=cursor, end=path.stat().st_size, agent_name=_AGENT)
        is None
    )


@pytest.fixture(autouse=True)
def _bridge_root(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)


def _bridge_with_transcript(tmp_path: Path, records: list[dict]) -> Path:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript = _write(tmp_path / "session.jsonl", records)
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "compact",
            "session_id": "session",
            "transcript_path": str(transcript),
        },
    )
    return bridge_dir


def _client() -> AsyncMock:
    response = MagicMock()
    response.json.return_value = {"data": [{"id": "item_1"}]}
    client = AsyncMock()
    client.get.return_value = response
    client.post.return_value = response
    return client


@pytest.mark.parametrize(
    "rewrite",
    [
        _shake_rewrite(),
        # ``/compact handoff``: the boundary and one rebuilt record.
        [
            _shake_rewrite()[0],
            _user("h", "b", "the handoff", at=_REBUILT_AT, rowSource="hook"),
        ],
    ],
    ids=["shake", "handoff"],
)
async def test_compaction_without_summary_finishes_cleanly(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, rewrite: list[dict]
) -> None:
    bridge_dir = _bridge_with_transcript(tmp_path, [*_original(), *rewrite])
    client = _client()

    with caplog.at_level(logging.WARNING):
        await forwarder._persist_native_compaction_item(
            client, session_id="conv_1", bridge_dir=bridge_dir
        )

    client.get.assert_not_called()
    client.post.assert_not_called()
    assert not caplog.records
    if len(rewrite) == 2:
        assert "h" not in _ids(_read(tmp_path / "session.jsonl"))


async def test_compaction_with_summary_still_stores_a_record(tmp_path: Path) -> None:
    summary = _user("s", "b", "summary", at=_AFTER, isCompactSummary=True)
    bridge_dir = _bridge_with_transcript(tmp_path, [*_original(), _shake_rewrite()[0], summary])
    client = _client()

    await forwarder._persist_native_compaction_item(
        client, session_id="conv_1", bridge_dir=bridge_dir, allow_snapshot_fallback=True
    )

    assert client.post.call_args.kwargs["json"]["type"] == "compaction"
