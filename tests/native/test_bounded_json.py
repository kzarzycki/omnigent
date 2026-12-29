"""Decoding and holding a JSON history piece by piece gives what decoding all of it does."""

from __future__ import annotations

import gc
import json
import tempfile
import weakref
from pathlib import Path

import pytest

from omnigent.native import bounded_json
from omnigent.native.bounded_json import JsonArrayReader, SpilledJsonList

_PATH = ("update", "steps")


def _decode(document: bytes, cuts: list[int], path: tuple[str, ...] = _PATH) -> object:
    """Decode *document* fed in pieces that end at *cuts*."""
    elements: SpilledJsonList[object] = SpilledJsonList()
    reader = JsonArrayReader(
        path,
        elements=elements,
        on_element=lambda _value, text, _siblings: elements.append_text(text),
    )
    for start, end in zip([0, *cuts], [*cuts, len(document)], strict=True):
        reader.feed(document[start:end])
    return reader.close()


@pytest.mark.parametrize(
    "document",
    [
        {
            "update": {
                "id": 12,
                "steps": [{"text": 'é🚀 "]}, \\ \u2028'}, 1.5, [[]], None],
                "n": -3,
            }
        },
        {"update": {"steps": []}, "steps": [1, {"steps": [2]}]},
        {"update": {"steps": {"not": "a list"}}},
        {"update": {"other": {"steps": [1]}}},
        {"update": None},
        {},
        [{"update": {"steps": [1]}}],
        12345,
        "steps",
    ],
)
@pytest.mark.parametrize("ensure_ascii", [False, True])
def test_a_document_cut_at_any_byte_decodes_like_the_whole(
    document: object, ensure_ascii: bool
) -> None:
    for indent in (None, 1):
        raw = json.dumps(document, ensure_ascii=ensure_ascii, indent=indent).encode()
        for cut in range(len(raw) + 1):
            assert _decode(raw, [cut]) == document
        assert _decode(raw, list(range(1, len(raw)))) == document


@pytest.mark.parametrize(
    "document",
    [
        b"",
        b"not json",
        b'{"update": {"steps": [1, 2]}} trailing',
        b'{"update": {"steps": [1, 2',
        b'{"update": {"steps": [1 2]}}',
        b'{"update": {"steps": [1, ]}}',
        b'{"update": {"steps": [], }}',
        b'{"update" {"steps": []}}',
        b'{"update": {"steps": [1]',
        b'{"update": {"steps": ["\xff"]}}',
        b"{update: 1}",
    ],
)
def test_what_is_not_json_is_refused_however_it_is_cut(document: bytes) -> None:
    with pytest.raises(ValueError):
        json.loads(document)
    for cut in range(len(document) + 1):
        with pytest.raises(ValueError):
            _decode(document, [cut])


def test_siblings_seen_so_far_come_with_each_element() -> None:
    seen: list[dict[str, object]] = []
    reader = JsonArrayReader(
        ("steps",), elements=None, on_element=lambda _v, _t, siblings: seen.append(dict(siblings))
    )
    reader.feed(b'{"before": [7], "steps": [1], "after": 2}')
    assert reader.close() == {"before": [7], "steps": None, "after": 2}
    assert seen == [{"before": [7], "steps": None}]


@pytest.mark.parametrize("spill_bytes", [0, 60, 10_000])
def test_a_spilled_list_reads_like_a_list(
    monkeypatch: pytest.MonkeyPatch, spill_bytes: int
) -> None:
    monkeypatch.setattr(bounded_json, "_SPILL_BYTES", spill_bytes)
    plain = [{"index": index, "text": f"é\ud800 {index}"} for index in range(20)]
    spilled: SpilledJsonList[dict[str, object]] = SpilledJsonList()
    for value in plain:
        spilled.append(value)
        assert spilled[-1] == value
    assert spilled == plain
    assert list(reversed(spilled)) == plain[::-1]
    assert spilled[3:9][::2] == plain[3:9][::2]
    assert spilled.select([5, 1]) == [plain[5], plain[1]]
    numbered = spilled.map(lambda index, value: {**value, "at": index})
    assert numbered[4:6] == [{**plain[4], "at": 4}, {**plain[5], "at": 5}]
    with pytest.raises(IndexError):
        spilled[20]
    # A value read from the list is the reader's own copy.
    spilled[0]["index"] = "changed"
    assert spilled[0] == plain[0]
    spilled.clear()
    assert spilled == []
    spilled.append(plain[1])
    assert spilled == [plain[1]]
    with pytest.raises(TypeError):
        spilled[:1].append(plain[2])


def test_history_survives_a_disk_that_cannot_be_written(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(bounded_json, "_SPILL_BYTES", 10)
    spilled: SpilledJsonList[str] = SpilledJsonList()
    values = [f"value {index}" for index in range(6)]
    for value in values[:3]:
        spilled.append(value)

    def refuse(*_args: object, **_kwargs: object) -> object:
        raise OSError("no space left on device")

    assert spilled._store._file is not None
    monkeypatch.setattr(spilled._store._file, "flush", refuse, raising=False)
    monkeypatch.setattr(tempfile, "TemporaryFile", refuse)
    for value in values[3:]:
        spilled.append(value)
    assert spilled == values

    never_spilled: SpilledJsonList[str] = SpilledJsonList()
    for value in values:
        never_spilled.append(value)
    assert never_spilled == values


def test_the_spill_file_has_no_name(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(bounded_json, "_SPILL_BYTES", 0)
    monkeypatch.setattr(tempfile, "tempdir", str(tmp_path))
    spilled: SpilledJsonList[str] = SpilledJsonList()
    spilled.append("private")
    assert spilled._store._file is not None
    assert list(tmp_path.iterdir()) == []


def test_a_finished_reader_lets_go_of_its_elements() -> None:
    """A snapshot's file is freed with it, not when garbage is next collected."""

    class _Owner:
        def __init__(self) -> None:
            self.elements: SpilledJsonList[object] = SpilledJsonList()
            self.reader = JsonArrayReader(("a",), elements=self.elements, on_element=self.add)

        def add(self, _value: object, text: str, _siblings: dict[str, object]) -> None:
            self.elements.append_text(text)

    collecting = gc.isenabled()
    gc.disable()
    try:
        owner = _Owner()
        owner.reader.feed(b'{"a": [1, 2]}')
        assert owner.reader.close() == {"a": [1, 2]}
        elements = weakref.ref(owner.elements)
        del owner
        assert elements() is None
    finally:
        if collecting:
            gc.enable()
