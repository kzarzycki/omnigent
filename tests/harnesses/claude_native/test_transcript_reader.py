"""Reading a growing transcript bit by bit gives what reading all of it gives."""

from __future__ import annotations

import json
import os
import random
import tracemalloc
from collections.abc import Callable
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest

from omnigent.harnesses.claude_native import bridge, forwarder
from omnigent.harnesses.claude_native.transcript_reader import (
    IncrementalTranscriptReader,
    read_edge_lines,
)
from omnigent.llms.context_window import ModelPricing, compute_llm_cost

_TOKEN_KEYS = (
    "input_tokens",
    "cache_read_input_tokens",
    "cache_creation_input_tokens",
    "output_tokens",
)
_PRICES = {
    "cheap": ModelPricing(input_per_token=1.0, output_per_token=2.0),
    "dear": ModelPricing(input_per_token=10.0, output_per_token=20.0),
}


# The forwarder reads a transcript with one sidechain mode, so its memo holds one per path.
_SPAWN_ID_MEMOS: dict[bool, dict[Path, Any]] = {False: {}, True: {}}


def _spawn_ids(path: Path, *, include_sidechains: bool) -> set[str]:
    """The spawn ids a poll of ``path`` finds, resuming after this mode's last poll."""
    forwarder._SPAWN_TOOL_USE_ID_CACHE = _SPAWN_ID_MEMOS[include_sidechains]
    return set(forwarder._spawn_tool_use_ids_cached(path, include_sidechains=include_sidechains))


@pytest.fixture(autouse=True)
def _fresh_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start with nothing carried over, and prices for two of the three models."""
    monkeypatch.setattr(
        bridge,
        "_TRANSCRIPT_USAGE_READER",
        IncrementalTranscriptReader(max_transcripts=8, max_carried=10_000),
    )
    monkeypatch.setattr(forwarder, "_SPAWN_TOOL_USE_ID_CACHE", {})
    for memo in _SPAWN_ID_MEMOS.values():
        memo.clear()
    monkeypatch.setattr(bridge, "_TRANSCRIPT_PRICING_CACHE", {})
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", _PRICES.get)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)


def _spawn(tool_use_id: str, *, text: str = "", sidechain: bool = False) -> dict[str, Any]:
    return {
        "isSidechain": sidechain,
        "text": text,
        "message": {
            "role": "assistant",
            "content": [{"type": "tool_use", "name": "Agent", "id": tool_use_id}],
        },
    }


def _usage(
    tokens: int,
    *,
    message_id: str | None = None,
    request_id: str | None = None,
    model: str | None = "cheap",
    sidechain: bool = False,
) -> dict[str, Any]:
    message: dict[str, Any] = {
        "role": "assistant",
        "usage": {"input_tokens": tokens, "output_tokens": 0},
    }
    if message_id is not None:
        message["id"] = message_id
    if model is not None:
        message["model"] = model
    entry: dict[str, Any] = {"message": message, "isSidechain": sidechain}
    if request_id is not None:
        entry["requestId"] = request_id
    return entry


def _jsonl(*records: dict[str, Any]) -> bytes:
    return b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in records)


def _full_read_usage(
    content: bytes, *, include_sidechains: bool
) -> tuple[float | None, dict[str, int]]:
    """Usage of all complete records at once, written independently of the production fold."""
    # Each response is a list of (index, model, tokens); a link by request id joins two lists.
    responses: dict[tuple[str, object], list[tuple[int, str | None, dict[str, int]]]] = {}
    message_of_request: dict[str, tuple[str, object]] = {}
    for index, line in enumerate(content.split(b"\n")[:-1]):
        try:
            entry = json.loads(line.decode())
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(message, dict):
            continue
        if "usage" not in message or (entry.get("isSidechain") and not include_sidechains):
            continue
        tokens = {key: message["usage"].get(key, 0) for key in _TOKEN_KEYS}
        message_id, request_id = message.get("id"), entry.get("requestId")
        earlier: list[tuple[int, str | None, dict[str, int]]] = []
        key: tuple[str, object] = ("record", index)
        if message_id:
            key = ("message", message_id)
            if request_id:
                earlier = responses.pop(("request", request_id), [])
                message_of_request[request_id] = key
        elif request_id:
            key = message_of_request.get(request_id, ("request", request_id))
        records = sorted([*earlier, *responses.get(key, [])], key=lambda record: record[0])
        responses[key] = [*records, (index, message.get("model"), tokens)]
    totals: dict[str, int] = {}
    costs = []
    for records in responses.values():
        for token_key, value in records[-1][2].items():
            totals[token_key] = totals.get(token_key, 0) + value
        priced = [record for record in records if record[1] in _PRICES]
        if priced:
            costs.append(compute_llm_cost(priced[-1][2], _PRICES[str(priced[-1][1])]))
    return (sum(costs) if costs else None), totals


def _full_read_spawn_ids(content: bytes, *, include_sidechains: bool) -> set[str]:
    ids = set()
    for line in content.split(b"\n")[:-1]:
        try:
            entry = json.loads(line.decode("utf-8", errors="replace"))
        except ValueError:
            continue
        message = entry.get("message") if isinstance(entry, dict) else None
        if not isinstance(message, dict):
            continue
        if entry.get("isSidechain") and not include_sidechains:
            continue
        blocks = message.get("content", [])
        ids |= {block["id"] for block in blocks if block.get("name") in {"Agent", "Task"}}
    return ids


def _assert_reads_like_a_full_read(path: Path) -> None:
    content = path.read_bytes()
    for include_sidechains in (False, True):
        cost, tokens = bridge.compute_transcript_cumulative_usage(
            path, include_sidechains=include_sidechains
        )
        expected_cost, expected_tokens = _full_read_usage(
            content, include_sidechains=include_sidechains
        )
        assert tokens == expected_tokens
        assert cost == (None if expected_cost is None else pytest.approx(expected_cost))
        assert _spawn_ids(path, include_sidechains=include_sidechains) == _full_read_spawn_ids(
            content, include_sidechains=include_sidechains
        )


def _random_transcript(rng: random.Random) -> bytes:
    """Records whose ids collide, link late, go missing and repeat, among broken lines."""
    lines = []
    for index in range(rng.randrange(1, 25)):
        kind = rng.random()
        if kind < 0.1:
            lines.append(rng.choice([b"not json\n", b"\n", b'{"message": "\xff"}\n', b"[]\n"]))
        elif kind < 0.3:
            lines.append(
                _jsonl(_spawn(f"toolu-{index}", text="é🚀\u2028", sidechain=rng.random() < 0.3))
            )
        else:
            lines.append(
                _jsonl(
                    _usage(
                        rng.randrange(1, 1000),
                        message_id=rng.choice([None, "msg-a", "msg-b", "msg-c"]),
                        request_id=rng.choice([None, "req-a", "req-b", "msg-a"]),
                        model=rng.choice(["cheap", "dear", "unpriced", None]),
                        sidechain=rng.random() < 0.2,
                    )
                )
            )
    return b"".join(lines)


@pytest.mark.parametrize("seed", range(60))
def test_any_split_of_appends_reads_like_a_full_read(tmp_path: Path, seed: int) -> None:
    """Appends cut anywhere, inside a record or a character, never change the result."""
    rng = random.Random(seed)
    content = _random_transcript(rng)
    cuts = sorted(rng.randrange(len(content) + 1) for _ in range(rng.randrange(1, 12)))
    path = tmp_path / "transcript.jsonl"
    path.touch()
    for start, end in zip([0, *cuts], [*cuts, len(content)], strict=True):
        with path.open("ab") as handle:
            handle.write(content[start:end])
        _assert_reads_like_a_full_read(path)


def test_every_byte_split_of_one_response_reads_like_a_full_read(tmp_path: Path) -> None:
    """A request-only fragment, its message and a multibyte spawn survive a cut at every byte."""
    content = _jsonl(
        _usage(5, request_id="req"),
        _usage(7, message_id="msg", request_id="req", model="dear"),
        _spawn("toolu", text="🚀é"),
        _usage(9, request_id="req", model="unpriced"),
    )
    for cut in range(len(content) + 1):
        path = tmp_path / f"cut-{cut}.jsonl"
        path.write_bytes(content[:cut])
        _assert_reads_like_a_full_read(path)
        with path.open("ab") as handle:
            handle.write(content[cut:])
        _assert_reads_like_a_full_read(path)


def _rewrite_in_place(path: Path, content: bytes) -> None:
    before = path.stat()
    path.write_bytes(content)
    assert path.stat().st_ino == before.st_ino
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000))


def _replace(path: Path, content: bytes) -> None:
    before = path.stat()
    replacement = path.with_suffix(".new")
    replacement.write_bytes(content)
    # The same size and time leave only the file's identity to tell them apart.
    os.utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
    os.replace(replacement, path)
    assert path.stat().st_ino != before.st_ino


_PADDING = "x" * 5000


def _padded(first: int, second: str, third: str) -> list[dict[str, Any]]:
    """Three records, the outer two further apart than the reader's end comparisons reach."""
    return [
        _usage(first, message_id="a"),
        _spawn(second, text=_PADDING),
        _spawn(third, text=_PADDING),
    ]


@pytest.mark.parametrize("change", [_rewrite_in_place, _replace])
@pytest.mark.parametrize(
    "rewritten",
    [
        pytest.param([_usage(1, message_id="c")], id="shorter"),
        pytest.param(_padded(1, "toolu-3", "toolu-2"), id="same-size-changed-middle"),
        pytest.param(_padded(3, "toolu-1", "toolu-2"), id="same-size-changed-usage"),
        pytest.param([*_padded(3, "toolu-1", "toolu-2"), _usage(4)], id="longer-changed-start"),
        pytest.param([*_padded(1, "toolu-1", "toolu-3"), _usage(4)], id="longer-changed-end"),
    ],
)
def test_a_rewritten_transcript_is_read_from_its_start(
    tmp_path: Path, change: Callable[[Path, bytes], None], rewritten: list[dict[str, Any]]
) -> None:
    """Nothing from before a rewrite is kept, through the forwarder's memos as well."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(*_padded(1, "toolu-1", "toolu-2")))
    memo: dict[Path, forwarder._TranscriptUsageCacheEntry] = {}

    def read_through_memos() -> tuple[dict[str, int], frozenset[str]]:
        entry = forwarder._transcript_usage_size_cached(path, include_sidechains=False, cache=memo)
        assert entry is not None
        return entry.tokens, forwarder._spawn_tool_use_ids_cached(path, include_sidechains=False)

    read_through_memos()
    _assert_reads_like_a_full_read(path)
    change(path, _jsonl(*rewritten))

    _assert_reads_like_a_full_read(path)
    assert read_through_memos() == (
        _full_read_usage(path.read_bytes(), include_sidechains=False)[1],
        _full_read_spawn_ids(path.read_bytes(), include_sidechains=False),
    )


def test_a_replacement_that_differs_only_in_its_middle_is_read_from_its_start(
    tmp_path: Path,
) -> None:
    """Another file at the same path is never taken for a longer version of the old one."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(*_padded(1, "toolu-1", "toolu-2")))
    _assert_reads_like_a_full_read(path)
    _replace(path, _jsonl(*_padded(1, "toolu-3", "toolu-2"), _usage(4)))
    _assert_reads_like_a_full_read(path)


def test_a_rewrite_that_drops_a_partial_line_is_read_from_its_start(tmp_path: Path) -> None:
    """A file shorter than before was rewritten, even when every record read still fits in it."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(*_padded(1, "toolu-1", "toolu-2")) + b'{"partial')
    _assert_reads_like_a_full_read(path)
    _rewrite_in_place(path, _jsonl(*_padded(1, "toolu-3", "toolu-2")))
    _assert_reads_like_a_full_read(path)


def test_the_usage_memo_keeps_sidechain_modes_apart(tmp_path: Path) -> None:
    """One unchanged transcript read both ways gives each way its own totals."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_usage(1), _usage(10, sidechain=True)))
    memo: dict[Path, forwarder._TranscriptUsageCacheEntry] = {}
    totals = [
        forwarder._transcript_usage_size_cached(path, include_sidechains=mode, cache=memo)
        for mode in (False, True, False)
    ]
    assert [entry.tokens["input_tokens"] for entry in totals if entry] == [1, 11, 1]


def test_a_failed_read_is_retried_from_the_start(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read that breaks halfway leaves no half-counted records behind."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_usage(1)))
    _assert_reads_like_a_full_read(path)
    with path.open("ab") as handle:
        handle.write(_jsonl(_usage(2), _usage(4)))
    real_add = bridge._TranscriptUsageFold.add
    lines_before_failure = [1]

    def failing_add(self: bridge._TranscriptUsageFold, line: bytes) -> None:
        real_add(self, line)
        lines_before_failure[0] -= 1
        if lines_before_failure[0] == 0:
            raise OSError("read failed")

    monkeypatch.setattr(bridge._TranscriptUsageFold, "add", failing_add)
    with pytest.raises(OSError, match="read failed"):
        bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    _assert_reads_like_a_full_read(path)

    path.unlink()
    assert bridge.compute_transcript_cumulative_usage(path, include_sidechains=False) == (None, {})
    assert forwarder._tool_use_ids_in_transcript(path, include_sidechains=False) is None


def test_a_response_is_priced_once_its_models_pricing_is_known(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pricing that arrives late, or changes, applies to what was read before it."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_usage(100, message_id="a"), _usage(3, message_id="a", model="new")))
    first = bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    assert first == (100.0, {**dict.fromkeys(_TOKEN_KEYS, 0), "input_tokens": 3})

    monkeypatch.setitem(_PRICES, "new", ModelPricing(input_per_token=5.0, output_per_token=0.0))
    assert bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)[0] == 15.0


def test_only_appended_bytes_are_folded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each record of a growing transcript is folded once, however often it is polled."""
    path = tmp_path / "transcript.jsonl"
    path.touch()
    folded: list[int] = []
    real_add = bridge._TranscriptUsageFold.add

    def counting_add(self: bridge._TranscriptUsageFold, line: bytes) -> None:
        folded.append(len(line))
        real_add(self, line)

    monkeypatch.setattr(bridge._TranscriptUsageFold, "add", counting_add)
    for index in range(50):
        with path.open("ab") as handle:
            handle.write(_jsonl(_usage(index, message_id=f"msg-{index}")))
        for _ in range(2):
            bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    assert sum(folded) == path.stat().st_size


def test_a_response_is_replaced_however_many_came_after_it(tmp_path: Path) -> None:
    """The last record of a response wins across any distance, by either of its ids."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(
        _jsonl(
            _usage(100, message_id="first", request_id="req"),
            _usage(200, request_id="req-only"),
            *(_usage(1, message_id=f"m{i}", request_id=f"r{i}") for i in range(20_000)),
        )
    )
    _assert_reads_like_a_full_read(path)
    with path.open("ab") as handle:
        handle.write(_jsonl(_usage(7, request_id="req"), _usage(9, request_id="req-only")))
    _assert_reads_like_a_full_read(path)
    _cost, tokens = bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    assert tokens["input_tokens"] == 20_000 + 7 + 9


def test_a_count_too_large_to_pack_does_not_stop_the_reading(tmp_path: Path) -> None:
    """One absurd record cannot make every later poll of its transcript fail."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_usage(2**70, message_id="a"), _usage(5, message_id="a")))
    _cost, tokens = bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    assert tokens["input_tokens"] == 5


def test_a_response_is_kept_in_a_few_hundred_bytes() -> None:
    """Every response stays known, so what each one costs decides what a long session holds."""
    fold = bridge._TranscriptUsageFold(include_sidechains=False)
    lines = [
        _jsonl(_usage(1000 + i, message_id=f"msg_{i:024}", request_id=f"req_{i:024}"))
        for i in range(10_000)
    ]
    tracemalloc.start()
    try:
        for line in lines:
            fold.add(line)
        held, _peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert fold.carried == len(lines)
    assert held / len(lines) < 512


def test_what_is_carried_stays_bounded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """More transcripts do not grow the folds past their limits; a dropped one is read again."""
    reader: IncrementalTranscriptReader[bridge._TranscriptUsageFold] = IncrementalTranscriptReader(
        max_transcripts=3, max_carried=45
    )
    monkeypatch.setattr(bridge, "_TRANSCRIPT_USAGE_READER", reader)
    paths = [tmp_path / f"transcript-{index}.jsonl" for index in range(6)]
    for path in paths:
        path.write_bytes(
            _jsonl(*(_usage(1, message_id=f"m{i}", request_id=f"r{i}") for i in range(20)))
        )
        _assert_reads_like_a_full_read(path)
        assert len(reader._progress) == 2, "45 responses hold two folds of 20"
    for path in paths[:3]:
        bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
        assert len(reader._progress) == 2, "one fold over the limit drops one fold"
    with paths[0].open("ab") as handle:
        handle.write(_jsonl(_usage(1, message_id="m19")))
    _assert_reads_like_a_full_read(paths[0])

    small: IncrementalTranscriptReader[bridge._TranscriptUsageFold] = IncrementalTranscriptReader(
        max_transcripts=3, max_carried=1000
    )
    monkeypatch.setattr(bridge, "_TRANSCRIPT_USAGE_READER", small)
    for path in paths:
        bridge.compute_transcript_cumulative_usage(path, include_sidechains=False)
    assert [key[0] for key in small._progress] == paths[3:]


def test_a_failed_open_is_not_remembered_as_no_usage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A transcript that vanishes between stat and open is read again on the next poll."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_usage(12)))
    memo: dict[Path, forwarder._TranscriptUsageCacheEntry] = {}

    def poll() -> dict[str, int]:
        entry = forwarder._transcript_usage_size_cached(path, include_sidechains=False, cache=memo)
        assert entry is not None
        return entry.tokens

    with monkeypatch.context() as broken:
        broken.setattr(Path, "open", Mock(side_effect=FileNotFoundError))
        assert poll() == {}
    assert poll()["input_tokens"] == 12


@pytest.mark.parametrize("max_bytes", [1, 150, 10_000])
def test_items_read_in_parts_match_one_read(tmp_path: Path, max_bytes: int) -> None:
    """Byte-capped reads chained by their cursors give the items and cursors of one read."""
    path = tmp_path / "transcript.jsonl"
    records = [
        {"type": "user", "uuid": f"u{i}", "message": {"role": "user", "content": f"ask {i}"}}
        for i in range(10)
    ]
    path.write_bytes(_jsonl(*records) + b"\xff\n" + b'{"partial')
    whole = bridge.read_transcript_items_from_offset(path, 0, start_line=0, agent_name="a")
    assert len(whole.items) == 10
    assert not whole.more_available

    items: list[bridge.ClaudeTranscriptItem] = []
    part = bridge.TranscriptReadResult(0, 0, None, [], more_available=True)
    while part.more_available:
        start = part.byte_offset
        part = bridge.read_transcript_items_from_offset(
            path,
            start,
            start_line=part.line_cursor,
            agent_name="a",
            current_response_id=part.current_response_id,
            max_bytes=max_bytes,
        )
        items += part.items
        largest_line = max(len(line) for line in path.read_bytes().splitlines(keepends=True))
        assert part.byte_offset - start < max_bytes + largest_line
    assert items == whole.items
    assert (part.line_cursor, part.byte_offset) == (whole.line_cursor, whole.byte_offset)

    # The four records before the cursor do not use up the limit of two.
    skipped = bridge.read_transcript_items_since_with_position(
        path, 4, agent_name="a", max_bytes=2 * len(_jsonl(records[0]))
    )
    assert (skipped.line_cursor, len(skipped.items), skipped.more_available) == (6, 2, True)


@pytest.mark.parametrize("line_count", [0, 1, 4, 5, 6, 7, 40])
@pytest.mark.parametrize("line_bytes", [1, 30_000])
@pytest.mark.parametrize("ending", [b"\n", b""])
def test_edge_lines_match_slicing_the_whole_file(
    tmp_path: Path, line_count: int, line_bytes: int, ending: bytes
) -> None:
    """The first and last lines come once each, across block edges and a missing newline."""
    lines = [str(index).encode() * line_bytes for index in range(line_count)]
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"\n".join(lines) + (ending if lines else b""))
    for head, tail in ((2, 3), (0, 3)):
        expected = lines if line_count <= head + tail else [*lines[:head], *lines[-tail:]]
        read = [line.rstrip(b"\n") for line in read_edge_lines(path, head=head, tail=tail)]
        assert read == expected


def test_a_spawn_beside_undecodable_text_is_still_found(tmp_path: Path) -> None:
    """Broken text in a record hides no spawn, as its parent could never be found again."""
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(_jsonl(_spawn("toolu", text="BROKEN")).replace(b"BROKEN", b"\xff"))
    assert _spawn_ids(path, include_sidechains=False) == {"toolu"}


@pytest.mark.parametrize(
    ("line", "forked", "commanded"),
    [
        (0, True, False),
        (199, True, False),
        (200, False, False),
        (399, False, False),
        (400, True, True),
        (599, True, True),
    ],
)
def test_fork_markers_are_found_near_the_ends_of_a_long_transcript(
    tmp_path: Path, line: int, forked: bool, commanded: bool
) -> None:
    """A fork shows in the first or last 200 lines, a command only in the last 200."""
    lines = [b'{"sessionId": "new"}\n'] * 600
    lines[1] = lines[-2] = b"\xff\n"
    lines[line] = _jsonl(
        {
            "sessionId": "new",
            "forkedFrom": {"sessionId": "old"},
            "subtype": "local_command",
            "timestamp": "1970-01-01T00:00:00Z",
            "content": "<command-name>/fork</command-name>",
        }
    )
    path = tmp_path / "transcript.jsonl"
    path.write_bytes(b"".join(lines))
    assert forked is bridge.transcript_has_forked_from_marker(
        path, claude_session_id="new", source_claude_session_id="old"
    )
    assert commanded is bridge.transcript_has_recent_local_command(
        path, claude_session_id="new", recorded_at=0.0, command_names=frozenset({"/fork"})
    )
