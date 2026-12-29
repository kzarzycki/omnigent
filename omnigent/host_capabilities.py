"""Capability tags: what a host or a cloud sandbox kind has.

A capability is a lowercase namespaced tag such as ``os:macos``, ``tool:xcode``,
``device:iphone-15`` or ``login:browser``. A host qualifies for a session start
when the start's ``needs`` are a subset of the host's capabilities. Tags carry no
versions and no values.
"""

from __future__ import annotations

import math
import re
import shutil
import sys
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

import yaml

# ``namespace:name``, both lowercase; the name may hold ``. _ -``.
_TAG_RE = re.compile(r"^[a-z][a-z0-9_-]*:[a-z0-9][a-z0-9._-]*$")
_MAX_TAG_LEN = 64
_MAX_TAGS = 64

#: What a cloud sandbox kind declares, keyed by kind name. Reported in
#: ``GET /v1/info`` as ``cloud_kind_capabilities``.
CLOUD_KIND_CAPABILITIES: dict[str, list[str]] = {
    "agy-cloud": ["os:linux"],
    "claude-cloud": ["os:linux"],
    "codex-cloud": ["os:linux"],
}


def is_capability_tag(value: object) -> bool:
    """Whether *value* is a well-formed capability tag, e.g. ``"tool:xcode"``."""
    return isinstance(value, str) and len(value) <= _MAX_TAG_LEN and bool(_TAG_RE.match(value))


def normalize_capability_tags(tags: object) -> list[str]:
    """Return the sorted, de-duplicated well-formed tags of *tags*.

    Malformed entries (not a string, wrong shape) are dropped, so an older or
    sloppy host cannot break the listing.
    """
    if not isinstance(tags, (list, tuple, set, frozenset)):
        return []
    found = {t for t in tags if is_capability_tag(t)}
    return sorted(found)[:_MAX_TAGS]


def detected_os_tag() -> str:
    """The ``os:`` tag of the machine running this process."""
    if sys.platform == "darwin":
        return "os:macos"
    if sys.platform.startswith("win"):
        return "os:windows"
    return "os:linux"


def load_host_capability_tags(path: Path) -> list[str]:
    """Read ``host.capabilities`` from the host's ``config.yaml``.

    :param path: The host's config file.
    :returns: The configured tags plus the detected ``os:`` tag, sorted. Only the
        detected ``os:`` tag when the file or key is missing.
    :raises ValueError: If a configured tag is malformed or the value is no list.
    """
    configured: list[object] = []
    if path.exists():
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
        section = cfg.get("host") if isinstance(cfg, dict) else None
        if isinstance(section, dict) and "capabilities" in section:
            value = section["capabilities"]
            if not isinstance(value, list):
                raise ValueError(f"host.capabilities in {path} must be a list, got {value!r}.")
            configured = value
    bad = [t for t in configured if not is_capability_tag(t)]
    if bad:
        raise ValueError(
            f"host.capabilities in {path} must be lowercase namespaced tags such as "
            f"'tool:xcode'; got {bad!r}."
        )
    return normalize_capability_tags([*configured, detected_os_tag()])


#: How a host takes new work: ``auto`` lets a scheduler pick it, ``manual``
#: only takes sessions started on it by name.
PLACEMENTS = ("auto", "manual")


@dataclass(frozen=True)
class HostPlacement:
    """A host's ``host.placement``, ``host.max_load`` and ``host.max_running_sessions``."""

    placement: str = "auto"
    max_load: float | None = None
    max_running_sessions: int | None = None


def load_host_placement(path: Path) -> HostPlacement:
    """Read the host's admission settings from its ``config.yaml``.

    Reads ``host.placement``, ``host.max_load`` and ``host.max_running_sessions``.
    The last limits sessions that run on the host: a cloud bridge (``acp:claude-cloud``,
    ``acp:agy-cloud``) neither takes a slot nor is refused one.

    :param path: The host's config file.
    :returns: The settings; ``auto`` and no limits when the file or a key is
        missing.
    :raises ValueError: If ``placement`` is not ``auto``/``manual``,
        ``max_load`` is not a positive finite number or ``max_running_sessions``
        is not a positive integer.
    """
    if not path.exists():
        return HostPlacement()
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    section = cfg.get("host") if isinstance(cfg, dict) else None
    if not isinstance(section, dict):
        return HostPlacement()
    placement = section.get("placement")
    if placement is None:
        placement = "auto"
    elif not isinstance(placement, str) or placement not in PLACEMENTS:
        raise ValueError(
            f"host.placement in {path} must be 'auto' or 'manual', got {placement!r}."
        )
    max_load = section.get("max_load")
    if max_load is not None and (
        isinstance(max_load, bool)
        or not isinstance(max_load, (int, float))
        or not math.isfinite(max_load)
        or max_load <= 0
    ):
        raise ValueError(f"host.max_load in {path} must be a positive number, got {max_load!r}.")
    max_running = section.get("max_running_sessions")
    if max_running is not None and (
        isinstance(max_running, bool) or not isinstance(max_running, int) or max_running <= 0
    ):
        raise ValueError(
            f"host.max_running_sessions in {path} must be a positive integer, got {max_running!r}."
        )
    return HostPlacement(
        placement,
        None if max_load is None else float(max_load),
        max_running,
    )


def load_host_agent_wrapper(path: Path) -> tuple[str, ...]:
    """Read ``host.agent_wrapper`` from the host's ``config.yaml``.

    The wrapper is a command prefix, e.g. ``["taskpolicy", "-b"]``, put in front
    of every session runner the host spawns so they all inherit its limits.

    :param path: The host's config file.
    :returns: The command tokens; empty when the file or key is missing or null.
    :raises ValueError: If the value is not a non-empty list of non-empty strings,
        or its executable is neither a path to an executable file nor on ``PATH``.
    """
    if not path.exists():
        return ()
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    section = cfg.get("host") if isinstance(cfg, dict) else None
    if not isinstance(section, dict) or section.get("agent_wrapper") is None:
        return ()
    value = section["agent_wrapper"]
    if (
        not isinstance(value, list)
        or not value
        or not all(isinstance(t, str) and t.strip() for t in value)
    ):
        raise ValueError(
            f"host.agent_wrapper in {path} must be a non-empty list of non-empty "
            f"strings such as ['taskpolicy', '-b'], got {value!r}."
        )
    if shutil.which(value[0]) is None:
        raise ValueError(
            f"host.agent_wrapper in {path}: executable {value[0]!r} was not found on PATH."
        )
    return tuple(value)


def missing_needs(needs: Iterable[str], capabilities: Iterable[str] | None) -> list[str]:
    """The needs that *capabilities* lacks, in sorted order; empty when it qualifies."""
    have = set(capabilities or ())
    return sorted(set(needs) - have)
