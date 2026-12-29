"""Read and hold JSON histories of any length in a bounded amount of memory."""

from __future__ import annotations

import codecs
import json
import logging
import re
import tempfile
from collections.abc import Callable, Iterable, Sequence
from typing import IO, Generic, TypeVar, cast, overload

_logger = logging.getLogger(__name__)

ValueT = TypeVar("ValueT")

# Bytes a SpilledJsonList holds in memory before it moves them to its file.
_SPILL_BYTES = 4 * 1024 * 1024
_WHITESPACE = re.compile(r"[ \t\n\r]*")
# A number or a literal, up to what may follow a value.
_SCALAR = re.compile(r"[^ \t\n\r,\]}]*")


class _SpillStore:
    """Encoded values, in memory up to a limit and then in an unnamed temporary file."""

    def __init__(self) -> None:
        # Each value is its bytes, or its (offset, length) in the file.
        self._entries: list[bytes | tuple[int, int]] = []
        self._in_memory: list[int] = []
        self._in_memory_bytes = 0
        self._file: IO[bytes] | None = None
        self._can_spill = True

    def __len__(self) -> int:
        return len(self._entries)

    def append(self, raw: bytes) -> None:
        self._in_memory.append(len(self._entries))
        self._entries.append(raw)
        self._in_memory_bytes += len(raw)
        if self._in_memory_bytes > _SPILL_BYTES and self._can_spill:
            self._spill()

    def read(self, index: int) -> bytes:
        entry = self._entries[index]
        if isinstance(entry, bytes):
            return entry
        assert self._file is not None
        offset, length = entry
        self._file.seek(offset)
        return self._file.read(length)

    def _spill(self) -> None:
        """Move the values held in memory to the file; keep them if it cannot be written."""
        spilled: list[tuple[int, int]] = []
        try:
            if self._file is None:
                # Open for as long as the list is.
                self._file = tempfile.TemporaryFile(prefix="omnigent-history-")  # noqa: SIM115
            offset = self._file.seek(0, 2)
            for index in self._in_memory:
                raw = cast("bytes", self._entries[index])
                self._file.write(raw)
                spilled.append((offset, len(raw)))
                offset += len(raw)
            self._file.flush()
        except OSError:
            # A full disk costs memory here, never history.
            self._can_spill = False
            _logger.warning("Could not spill history to disk; keeping it in memory", exc_info=True)
            return
        for index, entry in zip(self._in_memory, spilled, strict=True):
            self._entries[index] = entry
        self._in_memory.clear()
        self._in_memory_bytes = 0


class SpilledJsonList(Sequence[ValueT], Generic[ValueT]):
    """
    A list of JSON values that keeps only a few megabytes of them in memory.

    The rest is in a temporary file with no name, which only this user can read and which
    goes away with the list. Every read decodes a new copy, so changing a value that was
    read changes nothing here. Slices share the file. Not safe to share between threads
    that use it at the same time.
    """

    def __init__(self) -> None:
        self._store = _SpillStore()
        self._indexes: Sequence[int] | None = None
        self._transform: Callable[[int, ValueT], ValueT] | None = None

    def append(self, value: ValueT) -> None:
        """Add *value* at the end."""
        self.append_text(json.dumps(value, separators=(",", ":")))

    def append_text(self, text: str) -> None:
        """Add the value whose JSON is *text*."""
        if self._indexes is not None:
            raise TypeError("cannot append to a view of a SpilledJsonList")
        self._store.append(text.encode("utf-8", "surrogatepass"))

    def clear(self) -> None:
        """Drop every value and the file."""
        self._store = _SpillStore()
        self._indexes = None

    def select(self, positions: Iterable[int]) -> SpilledJsonList[ValueT]:
        """Return a view of the values at *positions*, in that order."""
        indexes = self._all_indexes()
        return self._view([indexes[position] for position in positions], self._transform)

    def map(self, transform: Callable[[int, ValueT], ValueT]) -> SpilledJsonList[ValueT]:
        """
        Return a view that passes each value through *transform* when it is read.

        :param transform: Takes the value's position in the original list and the value.
        """
        return self._view(self._all_indexes(), transform)

    def _all_indexes(self) -> Sequence[int]:
        return range(len(self._store)) if self._indexes is None else self._indexes

    def _view(
        self, indexes: Sequence[int], transform: Callable[[int, ValueT], ValueT] | None
    ) -> SpilledJsonList[ValueT]:
        view: SpilledJsonList[ValueT] = SpilledJsonList()
        view._store = self._store
        view._indexes = indexes
        view._transform = transform
        return view

    def __len__(self) -> int:
        return len(self._all_indexes())

    @overload
    def __getitem__(self, position: int) -> ValueT: ...

    @overload
    def __getitem__(self, position: slice) -> SpilledJsonList[ValueT]: ...

    def __getitem__(self, position: int | slice) -> ValueT | SpilledJsonList[ValueT]:
        if isinstance(position, slice):
            return self._view(self._all_indexes()[position], self._transform)
        index = self._all_indexes()[position]
        value = cast(
            "ValueT", json.loads(self._store.read(index).decode("utf-8", "surrogatepass"))
        )
        return value if self._transform is None else self._transform(index, value)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, (list, SpilledJsonList)):
            return NotImplemented
        return len(self) == len(other) and all(
            mine == theirs for mine, theirs in zip(self, other, strict=True)
        )

    __hash__ = None  # type: ignore[assignment]


class _NeedMoreText(Exception):
    """The buffered text ends inside the token being read."""


def _ignore_element(_value: object, _text: str, _siblings: dict[str, object]) -> None:
    """Stand in for the callback of a reader that is done."""


class JsonArrayReader:
    """
    Decode one JSON document fed in pieces, handing over one array's elements singly.

    Everything outside that array is decoded as ``json.loads`` would, so the document may
    have any shape. Only the text of the value being read is buffered.

    :param path: Object keys leading to the array, e.g. ``("steps",)``.
    :param elements: Stands in for the array in the decoded document.
    :param on_element: Called with each element, its JSON text and the members of the
        object holding the array that came before the array.
    """

    def __init__(
        self,
        path: tuple[str, ...],
        *,
        elements: object,
        on_element: Callable[[object, str, dict[str, object]], None],
    ) -> None:
        self._path = path
        self._elements = elements
        self._on_element = on_element
        self._decode = json.JSONDecoder().raw_decode
        self._bytes = codecs.getincrementaldecoder("utf-8")("surrogatepass")
        self._pieces: list[str] = []
        self._pieces_length = 0
        self._wanted = 1
        self._text = ""
        self._position = 0
        self._root: object = None
        # The objects entered on the way to the array, outermost first, and the key being read.
        self._objects: list[dict[str, object]] = []
        self._key: str | None = None
        self._next: Callable[[bool], None] | None = self._read_value

    def feed(self, data: bytes) -> None:
        """
        Take the document's next bytes, cut anywhere.

        :raises ValueError: If the document is already known not to be JSON.
        """
        piece = self._bytes.decode(data)
        self._pieces.append(piece)
        self._pieces_length += len(piece)
        # Waiting for twice the text that was too short keeps a long value's cost linear.
        if self._pieces_length >= self._wanted:
            self._read(final=False)

    def close(self) -> object:
        """
        Return the document, with *elements* in the array's place.

        :raises ValueError: If the bytes fed are not one whole JSON document.
        """
        try:
            self._pieces.append(self._bytes.decode(b"", final=True))
            self._read(final=True)
        finally:
            # These refer back to the reader and its owner, which would keep the elements,
            # and the file they may be in, until a garbage collection.
            self._next = None
            self._on_element = _ignore_element
        return self._root

    def _read(self, *, final: bool) -> None:
        self._text = "".join(self._pieces)
        self._position = 0
        try:
            while self._next is not None:
                self._next(final)
            position = self._skip_whitespace()
            if position < len(self._text):
                raise json.JSONDecodeError("Extra data", self._text, position)
            self._position = position
        except _NeedMoreText:
            pass
        rest = self._text[self._position :]
        self._text = ""
        self._pieces = [rest]
        self._pieces_length = len(rest)
        self._wanted = 2 * len(rest) + 1

    def _skip_whitespace(self, position: int | None = None) -> int:
        match = _WHITESPACE.match(self._text, self._position if position is None else position)
        assert match is not None
        return match.end()

    def _peek(self, final: bool, position: int | None = None) -> tuple[str, int]:
        """Return the next character that is not whitespace, and where it is."""
        found = self._skip_whitespace(position)
        if found < len(self._text):
            return self._text[found], found
        if final:
            raise json.JSONDecodeError("Unexpected end of document", self._text, found)
        raise _NeedMoreText

    def _take(self, final: bool, position: int) -> tuple[object, int]:
        """Decode the whole value at *position* and return it with its end."""
        if not final and self._text[position] not in '"{[':
            # What reads as a whole number may be the start of a longer one: 1 of 1.5.
            scalar = _SCALAR.match(self._text, position)
            assert scalar is not None
            if scalar.end() == len(self._text):
                raise _NeedMoreText
        try:
            return self._decode(self._text, position)
        except json.JSONDecodeError:
            if final:
                raise
            raise _NeedMoreText from None

    def _attach(self, value: object) -> None:
        if self._objects:
            assert self._key is not None
            self._objects[-1][self._key] = value
        else:
            self._root = value

    def _read_value(self, final: bool) -> None:
        character, position = self._peek(final)
        depth = len(self._objects)
        on_path = depth == 0 or self._key == self._path[depth - 1]
        if on_path and depth < len(self._path) and character == "{":
            entered: dict[str, object] = {}
            self._attach(entered)
            self._objects.append(entered)
            self._position = position + 1
            self._next = self._read_first_key
        elif on_path and depth == len(self._path) and character == "[":
            self._attach(self._elements)
            self._position = position + 1
            self._next = self._read_first_element
        else:
            value, self._position = self._take(final, position)
            self._attach(value)
            self._next = self._read_separator if self._objects else None

    def _read_first_key(self, final: bool) -> None:
        character, position = self._peek(final)
        if character == "}":
            self._leave_object(position)
        else:
            self._read_key(final)

    def _read_key(self, final: bool) -> None:
        character, position = self._peek(final)
        if character != '"':
            raise json.JSONDecodeError("Expecting property name", self._text, position)
        key, end = self._take(final, position)
        character, position = self._peek(final, end)
        if character != ":":
            raise json.JSONDecodeError("Expecting ':' delimiter", self._text, position)
        self._key = cast("str", key)
        self._position = position + 1
        self._next = self._read_value

    def _read_separator(self, final: bool) -> None:
        character, position = self._peek(final)
        if character == "}":
            self._leave_object(position)
        elif character == ",":
            self._position = position + 1
            self._next = self._read_key
        else:
            raise json.JSONDecodeError("Expecting ',' delimiter", self._text, position)

    def _leave_object(self, position: int) -> None:
        self._objects.pop()
        self._position = position + 1
        self._next = self._read_separator if self._objects else None

    def _read_first_element(self, final: bool) -> None:
        character, position = self._peek(final)
        if character == "]":
            self._position = position + 1
            self._next = self._read_separator
        else:
            self._read_element(final)

    def _read_element(self, final: bool) -> None:
        _, position = self._peek(final)
        value, end = self._take(final, position)
        self._on_element(value, self._text[position:end], self._objects[-1])
        self._position = end
        self._next = self._read_element_separator

    def _read_element_separator(self, final: bool) -> None:
        character, position = self._peek(final)
        if character == "]":
            self._next = self._read_separator
        elif character == ",":
            self._next = self._read_element
        else:
            raise json.JSONDecodeError("Expecting ',' delimiter", self._text, position)
        self._position = position + 1
