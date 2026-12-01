"""Minimum host build: refuse new sessions on hosts below it, from an optional date.

A nudge (the update banner) can be ignored. When a protocol change makes old
hosts fail in confusing ways, the deploy sets a minimum host version and,
optionally, the date it takes effect. Before the date the host update banner
says from when the update is required; from the date,
:func:`require_minimum_host_build` refuses to start new runners on a host below
the minimum, naming the update command. Running sessions are untouched: the
check runs only on the launch path, never on a live tunnel.

Deploy settings (all optional; unset means no minimum):

- ``OMNIGENT_MIN_HOST_VERSION``: lowest host version allowed, e.g. ``"0.20.0"``.
- ``OMNIGENT_MIN_HOST_VERSION_FROM``: ISO date (``"2026-12-15"``) or datetime
  from which it is enforced, UTC when no offset is given. Unset means enforced now.
- ``OMNIGENT_DEPLOY_UPDATE_COMMAND``: the command that updates a host, named in
  the refusal (shared with the update banner).
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from datetime import UTC, date, datetime

from fastapi import HTTPException
from packaging.version import InvalidVersion, Version

from omnigent.host.frames import HostHelloFrame
from omnigent.server.host_registry import HostConnection

_logger = logging.getLogger(__name__)

MIN_HOST_VERSION_ENV = "OMNIGENT_MIN_HOST_VERSION"
MIN_HOST_VERSION_FROM_ENV = "OMNIGENT_MIN_HOST_VERSION_FROM"
_UPDATE_COMMAND_ENV = "OMNIGENT_DEPLOY_UPDATE_COMMAND"


def release_tuple(version: str) -> tuple[int, int, int] | None:
    """Parse the release component of a reported version, PEP 440 style.

    Handles every shape omnigent has shipped — ``"0.6.0"``, ``"0.6.0rc1"``,
    ``"0.13.0.dev0"`` — so a prerelease of an old daemon is still judged
    against a floor rather than falling through as unparseable.

    :param version: Hello-reported version.
    :returns: The release tuple padded to ``(major, minor, patch)``, or
        ``None`` when the version isn't PEP 440 at all.
    """
    try:
        release = Version(version).release
    except InvalidVersion:
        return None
    padded = (*release, 0, 0, 0)[:3]
    return (padded[0], padded[1], padded[2])


@dataclass(frozen=True)
class MinHostBuild:
    """The deploy's minimum host build.

    :param version: The minimum as configured, e.g. ``"0.20.0"``.
    :param release: ``version`` parsed for comparison.
    :param required_from: When the minimum starts being enforced, or ``None``
        for already enforced.
    :param command: The deploy's host update command, or ``None``.
    """

    version: str
    release: tuple[int, int, int]
    required_from: datetime | None
    command: str | None

    def enforced(self, now: datetime) -> bool:
        """Whether the minimum applies at ``now``."""
        return self.required_from is None or now >= self.required_from

    def below(self, hello: HostHelloFrame) -> bool:
        """Whether the host's version is under the minimum.

        An unparseable host version stays permissive, as the harness-setup floor does.
        """
        release = release_tuple(hello.version)
        return release is not None and release < self.release


def _parse_from(raw: str) -> datetime | None:
    """Parse an ISO date or datetime as UTC; ``None`` when it is not one."""
    try:
        if len(raw) <= 10:
            day = date.fromisoformat(raw)
            return datetime(day.year, day.month, day.day, tzinfo=UTC)
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def configured_min_host_build() -> MinHostBuild | None:
    """Read the deploy's minimum host build; ``None`` when unset or malformed.

    A malformed setting is logged and ignored: refusing every host over a typo
    would be worse than the missing floor.
    """
    raw_version = (os.environ.get(MIN_HOST_VERSION_ENV) or "").strip()
    if not raw_version:
        return None
    release = release_tuple(raw_version)
    if release is None:
        _logger.warning("Ignoring %s=%r: not a version", MIN_HOST_VERSION_ENV, raw_version)
        return None
    required_from = None
    raw_from = (os.environ.get(MIN_HOST_VERSION_FROM_ENV) or "").strip()
    if raw_from:
        required_from = _parse_from(raw_from)
        if required_from is None:
            _logger.warning(
                "Ignoring %s=%r: not an ISO date; %s is not enforced",
                MIN_HOST_VERSION_FROM_ENV,
                raw_from,
                MIN_HOST_VERSION_ENV,
            )
            return None
    command = (os.environ.get(_UPDATE_COMMAND_ENV) or "").strip() or None
    return MinHostBuild(raw_version, release, required_from, command)


def min_build_notice(
    hello: HostHelloFrame, now: datetime | None = None
) -> dict[str, str | bool | None] | None:
    """What the update banner says about the minimum, or ``None`` when it does not apply.

    :param hello: The host's connect hello.
    :param now: Clock override for tests.
    :returns: ``{"minimum", "required_from", "required"}`` — the minimum version,
        the ISO date it applies from (``None`` when already enforced) and whether
        it is enforced now — for a host below the minimum.
    """
    policy = configured_min_host_build()
    if policy is None or not policy.below(hello):
        return None
    now = now or datetime.now(UTC)
    return {
        "minimum": policy.version,
        "required_from": policy.required_from.isoformat() if policy.required_from else None,
        "required": policy.enforced(now),
    }


def require_minimum_host_build(conn: HostConnection, now: datetime | None = None) -> None:
    """Refuse a new session launch on a host below the enforced minimum build.

    Only the launch path calls this, so a session already running on the host
    keeps running.

    :param conn: The host's live connection (its hello carries the version).
    :param now: Clock override for tests.
    :raises HTTPException: 409 naming the update command when the host is below
        a minimum that is enforced now.
    """
    policy = configured_min_host_build()
    if policy is None:
        return
    hello = conn.hello
    if not policy.below(hello):
        return
    if not policy.enforced(now or datetime.now(UTC)):
        return
    how = f"run `{policy.command}` on it" if policy.command else "update omnigent on it"
    raise HTTPException(
        status_code=409,
        detail=(
            f"host '{hello.name}' runs omnigent {hello.version}, below the minimum "
            f"{policy.version} this server requires for new sessions — {how} and retry. "
            "Sessions already running on it are not affected."
        ),
    )
