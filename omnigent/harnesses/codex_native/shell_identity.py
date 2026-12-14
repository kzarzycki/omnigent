"""Where a native Codex shell reads which Omnigent session it is in right now.

The app-server's env is fixed at launch, but each non-interactive bash it spawns sources
``$BASH_ENV`` first. The launch points ``BASH_ENV`` at ``session-env.sh``, which the
forwarder rewrites on every native ``/clear`` rotation: it sources the user's own
``BASH_ENV`` (saved in ``OMNIGENT_ORIG_BASH_ENV``), then exports the current
``OMNIGENT_SESSION_ID`` and ``OMNIGENT_SESSION_URL`` (or unsets the URL with no server
URL). So a new shell names the rotated session. Shells that do not read ``BASH_ENV`` can read
``session-identity.json``, named by ``OMNIGENT_SESSION_IDENTITY_FILE``, e.g.
``jq -r .session_id "$OMNIGENT_SESSION_IDENTITY_FILE"`` and ``.session_url``.
"""

from __future__ import annotations

import json
import os
import shlex
import tempfile
from pathlib import Path

from omnigent.debug_logging import (
    SESSION_ID_ENV_VAR,
    SESSION_URL_ENV_VAR,
    build_session_identity_env,
)

IDENTITY_FILE_ENV_VAR = "OMNIGENT_SESSION_IDENTITY_FILE"
_IDENTITY_FILE = "session-identity.json"
_ENV_FILE = "session-env.sh"
# The user's own BASH_ENV, which the launch replaces with the env file; the file sources it first.
ORIG_BASH_ENV_VAR = "OMNIGENT_ORIG_BASH_ENV"


def env_file_for_bridge_dir(bridge_dir: Path) -> Path:
    """Return the shell env file (the launch's ``BASH_ENV``) for a bridge directory."""
    return bridge_dir / _ENV_FILE


def identity_file_for_bridge_dir(bridge_dir: Path) -> Path:
    """Return the identity file path for a bridge directory."""
    return bridge_dir / _IDENTITY_FILE


def write_shell_identity(
    bridge_dir: Path,
    *,
    session_id: str,
    primary_session_id: str,
    server_url: str | None = None,
) -> None:
    """
    Atomically write the identity a shell should see.

    :param bridge_dir: Native Codex bridge directory.
    :param session_id: Current Omnigent session id, e.g. ``"conv_new"``.
    :param primary_session_id: Session a new sub-agent files under.
    :param server_url: Omnigent server base URL; ``None`` falls back to ``RUNNER_SERVER_URL``.
        With neither, the file carries no ``session_url``.
    """
    bridge_dir.mkdir(parents=True, exist_ok=True)
    fields = {"session_id": session_id, "primary_session_id": primary_session_id}
    identity = build_session_identity_env(
        session_id, server_url or os.environ.get("RUNNER_SERVER_URL")
    )
    if SESSION_URL_ENV_VAR in identity:
        fields["session_url"] = identity[SESSION_URL_ENV_VAR]
    # The env file first: a shell started between the two writes sees the new session.
    _atomic_write(env_file_for_bridge_dir(bridge_dir), _env_file_text(identity))
    _atomic_write(identity_file_for_bridge_dir(bridge_dir), json.dumps(fields))


def _env_file_text(identity: dict[str, str]) -> str:
    """Shell text exporting this session's identity after sourcing the user's own BASH_ENV."""
    lines = [
        "# Written by Omnigent on every session rotation; sourced via BASH_ENV by each shell.",
        f'if [ -n "${{{ORIG_BASH_ENV_VAR}:-}}" ] && [ -r "${ORIG_BASH_ENV_VAR}" ]; then',
        f'  . "${ORIG_BASH_ENV_VAR}"',
        "fi",
        f"export {SESSION_ID_ENV_VAR}={shlex.quote(identity[SESSION_ID_ENV_VAR])}",
    ]
    if SESSION_URL_ENV_VAR in identity:
        lines.append(f"export {SESSION_URL_ENV_VAR}={shlex.quote(identity[SESSION_URL_ENV_VAR])}")
    else:
        lines.append(f"unset {SESSION_URL_ENV_VAR}")
    return "\n".join(lines) + "\n"


def _atomic_write(path: Path, text: str) -> None:
    """Write *text* to *path* so a concurrent reader sees the old or the new content whole."""
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".identity-")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_shell_identity(bridge_dir: Path) -> dict[str, str] | None:
    """Return the identity file's content, or ``None`` when absent or malformed."""
    try:
        raw = json.loads(identity_file_for_bridge_dir(bridge_dir).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    session_id, primary = raw.get("session_id"), raw.get("primary_session_id")
    if not isinstance(session_id, str) or not isinstance(primary, str):
        return None
    identity = {"session_id": session_id, "primary_session_id": primary}
    if isinstance(url := raw.get("session_url"), str):
        identity["session_url"] = url
    return identity


def rotate_shell_identity(bridge_dir: Path, *, old_session_id: str, new_session_id: str) -> None:
    """
    Point the shell identity at a replacement session.

    A top-level session is its own primary, so its rotated session is too; a
    sub-agent's primary stays its parent. Does nothing for a launch that wrote
    no identity file.

    :param bridge_dir: Native Codex bridge directory.
    :param old_session_id: Session rotated away from.
    :param new_session_id: Replacement session.
    """
    current = read_shell_identity(bridge_dir)
    if current is None:
        return
    primary = current["primary_session_id"]
    if primary == old_session_id:
        primary = new_session_id
    write_shell_identity(bridge_dir, session_id=new_session_id, primary_session_id=primary)
