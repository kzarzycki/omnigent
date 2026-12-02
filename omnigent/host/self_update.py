"""Run the updater a host's owner configured, for the web UI's "Update now".

The server never sends a command: it sends a target build. The program that runs
is the one the owner set in ``OMNIGENT_HOST_UPDATER`` on this machine (kept in
the launch agent's environment by ``omnigent host enable``), and it receives
only the target, as its last argument and in ``OMNIGENT_UPDATE_TARGET``.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shlex
import signal

from omnigent.host.frames import HostUpdateFrame, HostUpdateResultFrame

_logger = logging.getLogger(__name__)

HOST_UPDATER_ENV_VAR = "OMNIGENT_HOST_UPDATER"
UPDATE_TARGET_ENV_VAR = "OMNIGENT_UPDATE_TARGET"

# An updater that has not ended after this long is stopped and reported as failed.
UPDATER_TIMEOUT_S = 900.0
_OUTPUT_TAIL_LINES = 20
_OUTPUT_TAIL_CHARS = 2000
# A commit or version, never an option or a path: it becomes an argv entry.
_TARGET_PATTERN = re.compile(r"^[0-9A-Za-z][0-9A-Za-z._+-]{0,63}$")


def configured_updater_argv() -> list[str] | None:
    """The owner's updater as an argv list, or ``None`` when none is usable.

    :returns: e.g. ``["/Users/me/bin/update-host.sh"]`` for
        ``OMNIGENT_HOST_UPDATER=/Users/me/bin/update-host.sh``.
    """
    raw = (os.environ.get(HOST_UPDATER_ENV_VAR) or "").strip()
    if not raw:
        return None
    try:
        argv = shlex.split(raw)
    except ValueError:
        _logger.warning("Ignoring unparsable %s", HOST_UPDATER_ENV_VAR)
        return None
    return argv or None


def _tail(text: str) -> str:
    """The last lines of the updater's output, bounded in lines and characters."""
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    tail = "\n".join(lines[-_OUTPUT_TAIL_LINES:])
    return tail[-_OUTPUT_TAIL_CHARS:]


def _failed(frame: HostUpdateFrame, error: str, **fields: object) -> HostUpdateResultFrame:
    return HostUpdateResultFrame(
        request_id=frame.request_id,
        status="failed",
        error=error,
        **fields,  # type: ignore[arg-type]
    )


async def run_updater(frame: HostUpdateFrame) -> HostUpdateResultFrame:
    """Run the configured updater for ``frame.target`` and report how it ended.

    Never raises. The updater runs in its own session so one that restarts this
    host (as a detached ``launchctl kickstart`` does) is not killed with it.

    :param frame: The update request.
    :returns: ``finished`` on exit 0, ``failed`` otherwise, with the output tail.
    """
    argv = configured_updater_argv()
    if argv is None:
        return _failed(frame, f"no updater is configured on this host ({HOST_UPDATER_ENV_VAR})")
    if not _TARGET_PATTERN.match(frame.target):
        return _failed(frame, "the update target is not a commit or version")
    env = {**os.environ, UPDATE_TARGET_ENV_VAR: frame.target}
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            frame.target,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            env=env,
            start_new_session=True,
        )
    except (OSError, ValueError) as exc:
        return _failed(frame, f"could not start the updater: {exc}")
    try:
        output, _ = await asyncio.wait_for(proc.communicate(), timeout=UPDATER_TIMEOUT_S)
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(proc.pid, signal.SIGTERM)
        return _failed(frame, f"the updater did not finish within {UPDATER_TIMEOUT_S:.0f}s")
    tail = _tail(output.decode("utf-8", errors="replace"))
    code = proc.returncode
    if code == 0:
        return HostUpdateResultFrame(
            request_id=frame.request_id, status="finished", exit_code=0, output_tail=tail
        )
    return _failed(
        frame,
        f"the updater exited with status {code}",
        exit_code=code,
        output_tail=tail,
    )
