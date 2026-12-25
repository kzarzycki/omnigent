"""File changes wake a waiter by event, and no change is lost when events are missing."""

from __future__ import annotations

import asyncio
import os
import select
import sys
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

import pytest

from omnigent.util import file_watch
from omnigent.util.file_watch import FileChangeWaiter, file_signatures

_HAS_EVENTS = sys.platform.startswith("linux") or hasattr(select, "kqueue")
# Far above any event's delay, so a wait that ends by timeout fails the test.
_LONG_S = 30.0

pytestmark = pytest.mark.asyncio


def _append(path: Path) -> None:
    with path.open("a") as handle:
        handle.write("more\n")


def _replace(path: Path) -> None:
    fresh = path.with_suffix(".tmp")
    fresh.write_text("replaced\n")
    os.replace(fresh, path)


@pytest.mark.skipif(not _HAS_EVENTS, reason="no file events on this platform")
@pytest.mark.parametrize(
    "exists,change",
    [(True, _append), (True, _replace), (False, _append), (True, Path.unlink)],
    ids=["append", "replace", "create", "delete"],
)
async def test_a_change_ends_the_wait(
    tmp_path: Path, exists: bool, change: Callable[[Path], None]
) -> None:
    watched = tmp_path / "watched.jsonl"
    if exists:
        watched.write_text("first\n")
    waiter = FileChangeWaiter()
    try:
        waiting = asyncio.create_task(waiter.wait(file_signatures([watched]), _LONG_S))
        while waiter._watch is not None and not _armed(waiter):
            await asyncio.sleep(0)
        change(watched)
        async with asyncio.timeout(10):
            assert await waiting is True
        assert waiter.event_driven
    finally:
        waiter.close()


def _armed(waiter: FileChangeWaiter) -> bool:
    watch = waiter._watch
    return bool(getattr(watch, "_watches", None) or getattr(watch, "_open", None))


async def test_a_change_made_before_the_wait_returns_at_once(tmp_path: Path) -> None:
    """A write that lands while the caller reads is not slept on."""
    watched = tmp_path / "watched.jsonl"
    watched.write_text("first\n")
    seen = file_signatures([watched])
    _append(watched)
    waiter = FileChangeWaiter()
    try:
        async with asyncio.timeout(10):
            assert await waiter.wait(seen, _LONG_S) is True
    finally:
        waiter.close()


async def test_other_files_in_the_directory_do_not_end_the_wait(tmp_path: Path) -> None:
    """The forwarder writes its own cursors beside the files it reads."""
    watched = tmp_path / "watched.jsonl"
    watched.write_text("first\n")
    waiter = FileChangeWaiter()
    try:
        waiting = asyncio.create_task(waiter.wait(file_signatures([watched]), 0.2))
        for turn in range(5):
            (tmp_path / "cursor.json").write_text(str(turn))
            await asyncio.sleep(0.01)
        assert await waiting is False
    finally:
        waiter.close()


async def test_without_events_the_wait_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse() -> None:
        raise OSError(24, "inotify instance limit reached")

    monkeypatch.setattr(file_watch, "_open_watch", refuse)
    watched = tmp_path / "watched.jsonl"
    watched.write_text("first\n")
    seen = file_signatures([watched])
    waiter = FileChangeWaiter()
    assert not waiter.event_driven
    assert await waiter.wait(seen, 0.01) is False
    _append(watched)
    assert await waiter.wait(seen, 0.01) is True


async def test_a_change_without_its_event_ends_event_waits_for_good(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mount that reports no events is found out on the first missed change."""
    if not _HAS_EVENTS:
        pytest.skip("no file events on this platform")
    watched = tmp_path / "watched.jsonl"
    watched.write_text("first\n")
    waiter = FileChangeWaiter()
    monkeypatch.setattr(waiter._watch, "follow", lambda _paths: None)
    seen = file_signatures([watched])
    compared = threading.Event()

    def signatures(paths: Iterable[Path]) -> dict[Path, file_watch.FileSignature | None]:
        found = file_signatures(paths)
        compared.set()
        return found

    monkeypatch.setattr(file_watch, "file_signatures", signatures)
    waiting = asyncio.create_task(waiter.wait(seen, 0.2))
    assert await asyncio.to_thread(compared.wait, 10)
    _append(watched)
    assert await waiting is True
    assert not waiter.event_driven
