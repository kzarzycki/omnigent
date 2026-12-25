"""The host's side of a runner that several top-level sessions use.

An ACP agent entry with ``shared_worker: true`` opts in. The server picks the runner
(:mod:`omnigent.server.shared_runners`); this module holds what the host does differently
when it starts one or gives it another session.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from omnigent._platform import IS_WINDOWS
from omnigent.onboarding.acp_auth import acp_agents
from omnigent.process_logging import data_dir

_logger = logging.getLogger(__name__)


def shared_worker_agent_slugs() -> list[str] | None:
    """Slugs of the ACP agent entries that opt in, or ``None`` where none can share.

    A malformed config is logged and reads as no agent, so the host still connects.
    """
    if IS_WINDOWS:
        return None
    try:
        return [agent.slug for agent in acp_agents() if agent.shared_worker]
    except Exception as exc:  # noqa: BLE001 - any config error must not keep the host offline
        _logger.warning("Ignoring acp.agents shared_worker: %s", exc)
        return []


def shared_runner_directory() -> Path:
    """Working directory of a shared runner: no session's workspace, so none can delete it."""
    directory = data_dir() / "shared-runner"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def log_slug(value: str) -> str:
    """*value* as it appears in a runner log's file name, as ``debug logs --session`` reads it."""
    return re.sub(r"[^\w-]", "", value)[:32]


def link_session_log(log_path: Path, session_id: str) -> None:
    """Give a shared runner's log a second name that carries *session_id*.

    A hard link, since ``debug logs`` skips symlinks and finds a session by file name.
    """
    name = f"runner-{log_slug(session_id)}-{log_path.name.removeprefix('runner-')}"
    try:
        os.link(log_path, log_path.with_name(name))
    except FileExistsError:
        return
    except OSError:
        _logger.warning(
            "Could not name the shared runner log %s for session %s",
            log_path,
            session_id,
            exc_info=True,
            extra={"session_id": session_id},
        )
