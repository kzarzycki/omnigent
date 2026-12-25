"""Wait for any of a few files to change, by OS event where there is one.

inotify (Linux) or kqueue (macOS, BSD) only says *when* to look. Whether a file
changed is decided by comparing its signature with one taken before the caller last
read it, so an event that comes early, twice or not at all never hides a change.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import errno
import logging
import os
import select
import sys
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

_logger = logging.getLogger(__name__)

_kqueue: Any = select  # The module's kqueue names exist only on macOS and BSD.

_IN_MODIFY = 0x002
_IN_ATTRIB = 0x004
_IN_MOVED_TO = 0x080
_IN_CREATE = 0x100
_IN_DELETE = 0x200
_IN_ONLYDIR = 0x01000000
_INOTIFY_MASK = _IN_MODIFY | _IN_ATTRIB | _IN_MOVED_TO | _IN_CREATE | _IN_DELETE | _IN_ONLYDIR

FileSignature = tuple[int, int, int]
Signatures = Mapping[Path, FileSignature | None]


def file_signatures(paths: Iterable[Path]) -> dict[Path, FileSignature | None]:
    """Return each path's ``(inode, size, mtime_ns)``, or ``None`` when it is absent."""
    signatures: dict[Path, FileSignature | None] = {}
    for path in paths:
        try:
            found = path.stat()
        except OSError:
            signatures[path] = None
        else:
            signatures[path] = (found.st_ino, found.st_size, found.st_mtime_ns)
    return signatures


async def _differs(seen: Signatures) -> bool:
    """Whether any file changed since *seen*; off the loop, as a stat can block."""
    return await asyncio.to_thread(file_signatures, seen) != seen


class _Inotify:
    """Watches the directories holding the files, so a create or a replace is seen too."""

    def __init__(self) -> None:
        self._libc = ctypes.CDLL(None, use_errno=True)
        self.fd: int = self._libc.inotify_init1(os.O_NONBLOCK | os.O_CLOEXEC)
        if self.fd < 0:
            raise OSError(ctypes.get_errno(), "inotify_init1 failed")
        self._watches: dict[Path, int] = {}

    def follow(self, paths: Iterable[Path]) -> None:
        wanted = {path.parent for path in paths}
        for gone in self._watches.keys() - wanted:
            self._libc.inotify_rm_watch(self.fd, self._watches.pop(gone))
        for directory in wanted:
            # Adding a watched directory again returns its watch, and renews one whose
            # directory was removed and made again.
            watch = self._libc.inotify_add_watch(
                self.fd, os.fsencode(directory), ctypes.c_uint32(_INOTIFY_MASK)
            )
            if watch >= 0:
                self._watches[directory] = watch
                continue
            self._watches.pop(directory, None)
            code = ctypes.get_errno()
            if code not in (errno.ENOENT, errno.ENOTDIR):
                raise OSError(code, "inotify_add_watch failed")

    def drain(self) -> None:
        with contextlib.suppress(BlockingIOError):
            while os.read(self.fd, 65536):
                pass

    def close(self) -> None:
        os.close(self.fd)


class _Kqueue:
    """Watches each file for writes and its directory for a create or a replace."""

    def __init__(self) -> None:
        self._queue = _kqueue.kqueue()
        self.fd: int = self._queue.fileno()
        self._open: dict[Path, tuple[int, int]] = {}

    def follow(self, paths: Iterable[Path]) -> None:
        wanted = {target for path in paths for target in (path, path.parent)}
        for target in self._open.keys() - wanted:
            os.close(self._open.pop(target)[1])  # Closing a descriptor ends its watch.
        for target in wanted:
            try:
                inode = target.stat().st_ino
            except OSError:
                inode = None
            held = self._open.get(target)
            if held is not None and held[0] == inode:
                continue
            if held is not None:
                os.close(self._open.pop(target)[1])
            if inode is None:
                continue
            try:
                descriptor = os.open(target, getattr(os, "O_EVTONLY", os.O_RDONLY))
            except FileNotFoundError:
                continue
            self._open[target] = (inode, descriptor)
            event = _kqueue.kevent(
                descriptor,
                filter=_kqueue.KQ_FILTER_VNODE,
                flags=_kqueue.KQ_EV_ADD | _kqueue.KQ_EV_CLEAR,
                fflags=_kqueue.KQ_NOTE_WRITE
                | _kqueue.KQ_NOTE_EXTEND
                | _kqueue.KQ_NOTE_ATTRIB
                | _kqueue.KQ_NOTE_RENAME
                | _kqueue.KQ_NOTE_DELETE,
            )
            self._queue.control([event], 0, 0)

    def drain(self) -> None:
        while self._queue.control(None, 64, 0):
            pass

    def close(self) -> None:
        for _, descriptor in self._open.values():
            os.close(descriptor)
        self._open.clear()
        self._queue.close()


def _open_watch() -> _Inotify | _Kqueue | None:
    if sys.platform.startswith("linux"):
        return _Inotify()
    if hasattr(select, "kqueue"):
        return _Kqueue()
    return None


class FileChangeWaiter:
    """
    Waits for a change to a set of files, up to a timeout.

    :attr:`event_driven` turns ``False`` for good when the platform has no events, the
    watch cannot be made (such as an exhausted inotify limit), or a change arrives
    without its event (such as on a network mount). The caller then polls as if there
    were no watcher. Use from one event loop, and close it.
    """

    def __init__(self) -> None:
        self._changed = asyncio.Event()
        self._watch: _Inotify | _Kqueue | None = None
        try:
            self._watch = _open_watch()
            if self._watch is not None:
                asyncio.get_running_loop().add_reader(self._watch.fd, self._on_event)
        except (OSError, AttributeError, NotImplementedError) as exc:
            self._fall_back(exc)

    @property
    def event_driven(self) -> bool:
        """Whether changes are announced by the OS."""
        return self._watch is not None

    def _on_event(self) -> None:
        assert self._watch is not None
        self._watch.drain()
        self._changed.set()

    def _fall_back(self, reason: object) -> None:
        _logger.info("File events unavailable; polling instead: %s", reason)
        self.close()

    async def wait(self, seen: Signatures, timeout_s: float) -> bool:
        """
        Return once a file differs from *seen*, or after *timeout_s*.

        :param seen: :func:`file_signatures` taken before the caller read the files, so a
            write during that read returns at once.
        :param timeout_s: The longest wait; without events, this is the poll interval.
        :returns: Whether a file changed.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        if self._watch is not None:
            try:
                self._watch.follow(seen)
            except OSError as exc:
                self._fall_back(exc)
        while True:
            self._changed.clear()
            # Compared after the watch is armed: a change is either seen here or announced.
            if await _differs(seen):
                return True
            remaining = deadline - loop.time()
            if remaining <= 0:
                return False
            if self._watch is None:
                await asyncio.sleep(remaining)
                continue
            try:
                async with asyncio.timeout(remaining):
                    await self._changed.wait()
            except TimeoutError:
                await asyncio.sleep(0)  # Let an event that is already queued be read.
                if not self._changed.is_set() and await _differs(seen):
                    self._fall_back("a change arrived without its event")
                    return True

    def close(self) -> None:
        """Stop watching; later waits poll."""
        watch, self._watch = self._watch, None
        if watch is not None:
            with contextlib.suppress(RuntimeError):
                asyncio.get_running_loop().remove_reader(watch.fd)
            watch.close()
