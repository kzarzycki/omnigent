"""Read a growing Claude transcript without holding, or re-reading, all of it."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Hashable, Iterator
from pathlib import Path
from typing import BinaryIO, Generic, Protocol, TypeVar

# Bytes compared at each end of the consumed part to notice an in-place rewrite.
# ponytail: a rewrite that keeps both ends in place and also grows the file goes unseen;
# comparing more would mean re-reading the transcript. Removing a record shifts the end.
_FINGERPRINT_BYTES = 1024
_BACKWARD_BLOCK_BYTES = 64 * 1024


class TranscriptFold(Protocol):
    """A running result over a transcript's records, in file order."""

    @property
    def carried(self) -> int:
        """How many entries the fold holds, for the reader's memory bound."""
        ...

    def add(self, line: bytes) -> None:
        """Fold in one complete, newline-terminated record."""
        ...


FoldT = TypeVar("FoldT", bound=TranscriptFold)
ResultT = TypeVar("ResultT")


def transcript_version(status: os.stat_result) -> tuple[int, int, int, int]:
    """Identify a transcript's file and content, so an unchanged one need not be read."""
    return (status.st_dev, status.st_ino, status.st_size, status.st_mtime_ns)


class _Progress(Generic[FoldT]):
    """A fold and how much of which file it has consumed."""

    def __init__(self, fold: FoldT) -> None:
        self.fold = fold
        self._version: tuple[int, int, int, int] | None = None
        self._offset = 0
        self._head = b""
        self._tail = b""

    def continues_in(self, handle: BinaryIO, status: os.stat_result) -> bool:
        """Whether the file still starts with everything consumed so far."""
        version = transcript_version(status)
        if version == self._version:
            return True
        if self._version is None or version[:2] != self._version[:2]:
            return False
        # An append always grows the file: the same or a smaller size means a rewrite.
        if status.st_size <= self._version[2]:
            return False
        handle.seek(0)
        if handle.read(len(self._head)) != self._head:
            return False
        handle.seek(self._offset - len(self._tail))
        return handle.read(len(self._tail)) == self._tail

    def advance(self, handle: BinaryIO, status: os.stat_result) -> None:
        """Fold in the complete records after the consumed part; a partial last one waits."""
        handle.seek(self._offset)
        while (line := handle.readline()).endswith(b"\n"):
            self.fold.add(line)
            self._offset += len(line)
            if len(self._head) < _FINGERPRINT_BYTES:
                self._head = (self._head + line)[:_FINGERPRINT_BYTES]
            self._tail = (self._tail + line[-_FINGERPRINT_BYTES:])[-_FINGERPRINT_BYTES:]
        self._version = transcript_version(status)


class IncrementalTranscriptReader(Generic[FoldT]):
    """
    Keep a fold per transcript and feed it only the records appended since the last read.

    The result equals folding the whole file: a transcript that shrank, was replaced or was
    rewritten in place is folded again from its start, as is one whose fold was dropped to
    stay inside the bounds or whose last read failed. Safe to share between threads.

    :param max_transcripts: Folds kept, least recently read dropped first.
    :param max_carried: Entries kept over all folds, dropped in the same order.
    """

    def __init__(self, *, max_transcripts: int, max_carried: int) -> None:
        self._max_transcripts = max_transcripts
        self._max_carried = max_carried
        self._progress: dict[tuple[Path, Hashable], _Progress[FoldT]] = {}
        self._lock = threading.Lock()

    def read(
        self,
        path: Path,
        *,
        variant: Hashable,
        new_fold: Callable[[], FoldT],
        summarize: Callable[[FoldT], ResultT],
        open_file: Callable[[Path], BinaryIO] | None = None,
    ) -> ResultT:
        """
        Bring *path*'s fold up to date and summarize it.

        :param path: Transcript JSONL path.
        :param variant: Separates folds that read one transcript differently.
        :param new_fold: Makes an empty fold.
        :param summarize: Turns the fold into a result that shares no state with it.
        :param open_file: Optional opener for confined transcript reads.
        :returns: What *summarize* returned.
        :raises OSError: If the transcript cannot be read; its fold is dropped.
        """
        key = (path, variant)
        # Taken out while in use, so a concurrent read of the same file folds its own copy.
        with self._lock:
            progress = self._progress.pop(key, None)
        with path.open("rb") if open_file is None else open_file(path) as handle:
            status = os.fstat(handle.fileno())
            if progress is None or not progress.continues_in(handle, status):
                progress = _Progress(new_fold())
            progress.advance(handle, status)
        result = summarize(progress.fold)
        with self._lock:
            self._progress.pop(key, None)
            self._progress[key] = progress
            carried = sum(kept.fold.carried for kept in self._progress.values())
            while len(self._progress) > 1 and (
                len(self._progress) > self._max_transcripts or carried > self._max_carried
            ):
                dropped = self._progress.pop(next(iter(self._progress)))
                carried -= dropped.fold.carried
        return result


def read_edge_lines(
    path: Path,
    *,
    head: int,
    tail: int,
    open_file: Callable[[Path], BinaryIO] | None = None,
) -> Iterator[bytes]:
    """
    Yield a file's first *head* and last *tail* lines, each line once, in file order.

    :param path: File to read.
    :param head: Lines wanted from the start, e.g. ``200``.
    :param tail: Lines wanted from the end, e.g. ``200``.
    :param open_file: Optional opener for confined transcript reads.
    :returns: Raw lines; the last one may lack its newline.
    """
    with path.open("rb") if open_file is None else open_file(path) as handle:
        for _ in range(head):
            line = handle.readline()
            if not line:
                return
            yield line
        head_end = handle.tell()
        handle.seek(max(head_end, _last_lines_offset(handle, tail)))
        yield from handle


def _last_lines_offset(handle: BinaryIO, count: int) -> int:
    """Return where the last *count* lines start, reading backwards block by block."""
    # A newline ending the file closes the last line rather than starting another.
    block_end = max(0, handle.seek(0, os.SEEK_END) - 1)
    remaining = count
    while block_end > 0:
        block_start = max(0, block_end - _BACKWARD_BLOCK_BYTES)
        handle.seek(block_start)
        block = handle.read(block_end - block_start)
        newline = len(block)
        while (newline := block.rfind(b"\n", 0, newline)) >= 0:
            remaining -= 1
            if remaining == 0:
                return block_start + newline + 1
        block_end = block_start
    return 0
