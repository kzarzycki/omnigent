"""The server's harness telemetry setting and the per-session decision it makes.

An admin sets ``harness_telemetry`` in the server config YAML (see
:mod:`omnigent.server.server_config`): an OTLP ``endpoint`` and ``exclude``
lists of ``users``, ``projects``, ``threads`` (root session ids, covering every
sub-session), ``repos`` (``host/owner/repo``, checked on the host against the
checkout's ``origin``) and ``labels`` (``key=value``). ``defaults`` sets what a
session no exclusion matches exports (see :data:`TELEMETRY_DEFAULTS`), and
``include`` turns one of those settings on for the sessions a selector of
``users``, ``projects``, ``threads`` or ``labels`` matches. The OTLP headers carry an
ingest token, so they come from ``OMNIGENT_HARNESS_TELEMETRY_HEADERS`` in the
OTLP ``k=v,k2=v2`` format rather than the file.
"""

from __future__ import annotations

import logging
import os
import time
import urllib.parse
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

import cachetools

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.server.server_config import config_str_list, load_server_config

if TYPE_CHECKING:
    import httpx

    from omnigent.entities.conversation import Conversation
    from omnigent.stores.conversation_store import ConversationStore

logger = logging.getLogger(__name__)

HARNESS_TELEMETRY_KEY = "harness_telemetry"
# Server-internal session label: ``on``/``off`` as the host applied the decision.
HARNESS_TELEMETRY_LABEL_KEY = "omnigent.harness_telemetry"
HARNESS_TELEMETRY_HEADERS_ENV_VAR = "OMNIGENT_HARNESS_TELEMETRY_HEADERS"
# What a session no exclusion matches exports when ``defaults`` doesn't say:
# Claude Code / Codex telemetry on, Omnigent's own spans, logs and content off.
TELEMETRY_DEFAULTS: Mapping[str, bool] = {
    "harness": True,
    "omnigent": False,
    "omnigent_logs": False,
    "capture_content": False,
}
# ``include`` matches server-side facts only; ``repos`` is the host's, so exclude-only.
_INCLUDE_SELECTOR_KINDS = ("users", "projects", "threads", "labels")


class _Selector(Protocol):
    """Sessions picked by owner, project, thread or label."""

    @property
    def users(self) -> frozenset[str]: ...
    @property
    def projects(self) -> frozenset[str]: ...
    @property
    def threads(self) -> frozenset[str]: ...
    @property
    def labels(self) -> frozenset[tuple[str, str]]: ...


@dataclass(frozen=True)
class SessionSelector:
    """An ``include`` selector: the sessions one setting turns on for."""

    users: frozenset[str] = frozenset()
    projects: frozenset[str] = frozenset()
    threads: frozenset[str] = frozenset()
    labels: frozenset[tuple[str, str]] = frozenset()


@dataclass(frozen=True)
class HarnessTelemetrySetting:
    """The admin's setting, parsed from the server config and environment."""

    endpoint: str
    headers: Mapping[str, str]
    users: frozenset[str]
    projects: frozenset[str]
    threads: frozenset[str]
    repos: tuple[str, ...]
    labels: frozenset[tuple[str, str]]
    defaults: Mapping[str, bool] = field(default_factory=lambda: dict(TELEMETRY_DEFAULTS))
    include: Mapping[str, SessionSelector] = field(default_factory=dict)


def _parse_otlp_headers(raw: str) -> dict[str, str]:
    """Parse OTLP ``k=v,k2=v2`` headers; values are URL-decoded as the OTLP spec says."""
    headers: dict[str, str] = {}
    for item in raw.split(","):
        key, sep, value = item.partition("=")
        if sep and key.strip():
            headers[key.strip()] = urllib.parse.unquote(value.strip())
    return headers


def harness_telemetry_setting(
    config: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> HarnessTelemetrySetting | None:
    """
    Return the server's harness telemetry setting, or ``None`` when unset.

    An invalid section (no endpoint, not a mapping) logs a warning and counts
    as unset, which leaves every host on its own telemetry settings.

    :param config: Loaded server config; ``None`` reads it now, so an edit
        applies from the next launch.
    :param environ: Environment holding the headers; ``None`` is ``os.environ``.
    :returns: The parsed setting, or ``None``.
    """
    raw = (load_server_config() if config is None else config).get(HARNESS_TELEMETRY_KEY)
    if raw is None:
        return None
    endpoint = raw.get("endpoint") if isinstance(raw, dict) else None
    if not isinstance(endpoint, str) or not endpoint.strip():
        logger.warning("server config %s needs an endpoint — ignoring it", HARNESS_TELEMETRY_KEY)
        return None
    exclude = raw.get("exclude")
    exclude = exclude if isinstance(exclude, dict) else {}
    env = os.environ if environ is None else environ
    return HarnessTelemetrySetting(
        endpoint=endpoint.strip().rstrip("/"),
        headers=_parse_otlp_headers(env.get(HARNESS_TELEMETRY_HEADERS_ENV_VAR, "")),
        users=frozenset(config_str_list(exclude.get("users"))),
        projects=frozenset(config_str_list(exclude.get("projects"))),
        threads=frozenset(config_str_list(exclude.get("threads"))),
        repos=tuple(repo.lower().strip("/") for repo in config_str_list(exclude.get("repos"))),
        labels=_parse_labels(exclude.get("labels"), "exclusion"),
        defaults=_parse_defaults(raw.get("defaults")),
        include=_parse_include(raw.get("include")),
    )


def _parse_labels(raw: object, kind: str) -> frozenset[tuple[str, str]]:
    """``key=value`` label selectors; another shape logs a warning and is skipped."""
    labels: set[tuple[str, str]] = set()
    for item in config_str_list(raw):
        key, sep, value = item.partition("=")
        if sep:
            labels.add((key.strip(), value.strip()))
        else:
            logger.warning("harness_telemetry label %s %r is not key=value", kind, item)
    return frozenset(labels)


def _parse_defaults(raw: object) -> dict[str, bool]:
    """``defaults`` over :data:`TELEMETRY_DEFAULTS`; an unknown key or non-boolean is ignored."""
    defaults = dict(TELEMETRY_DEFAULTS)
    if raw is None:
        return defaults
    if not isinstance(raw, dict):
        logger.warning("harness_telemetry defaults is not a mapping — ignoring it")
        return defaults
    for key, value in raw.items():
        if key not in TELEMETRY_DEFAULTS:
            logger.warning("harness_telemetry defaults has unknown key %r — ignoring it", key)
        elif not isinstance(value, bool):
            logger.warning("harness_telemetry defaults.%s is not true/false — ignoring it", key)
        else:
            defaults[key] = value
    return defaults


def _parse_include(raw: object) -> dict[str, SessionSelector]:
    """``include`` selectors per setting; an unknown setting or selector kind is ignored."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        logger.warning("harness_telemetry include is not a mapping — ignoring it")
        return {}
    include: dict[str, SessionSelector] = {}
    for key, selector in raw.items():
        if key not in TELEMETRY_DEFAULTS:
            logger.warning("harness_telemetry include has unknown key %r — ignoring it", key)
            continue
        if not isinstance(selector, dict):
            logger.warning("harness_telemetry include.%s is not a mapping — ignoring it", key)
            continue
        for kind in selector.keys() - set(_INCLUDE_SELECTOR_KINDS):
            logger.warning(
                "harness_telemetry include.%s has unknown key %r — ignoring it", key, kind
            )
        include[key] = SessionSelector(
            users=frozenset(config_str_list(selector.get("users"))),
            projects=frozenset(config_str_list(selector.get("projects"))),
            threads=frozenset(config_str_list(selector.get("threads"))),
            labels=_parse_labels(selector.get("labels"), f"include.{key}"),
        )
    return include


def session_owner(conv: Conversation, conversation_store: ConversationStore) -> str | None:
    """The session's owner, or its root session's for a sub-session without its own grant."""
    owner = conversation_store.get_session_owner(conv.id)
    if owner is None and conv.root_conversation_id != conv.id:
        owner = conversation_store.get_session_owner(conv.root_conversation_id)
    return owner


def _selects(selector: _Selector, conv: Conversation, owner: str | None) -> bool:
    """Whether *selector* names *conv* by its owner, project, thread or a label."""
    labels = conv.labels or {}
    return (
        (owner is not None and owner in selector.users)
        or (conv.project_id is not None and conv.project_id in selector.projects)
        or conv.root_conversation_id in selector.threads
        or conv.id in selector.threads
        or any(labels.get(key) == value for key, value in selector.labels)
    )


def session_excluded(
    setting: HarnessTelemetrySetting, conv: Conversation, owner: str | None
) -> bool:
    """Whether the server-side facts exclude *conv*; the repository check is the host's."""
    return _selects(setting, conv, owner)


def session_or_root_excluded(
    setting: HarnessTelemetrySetting, conv: Conversation, conversation_store: ConversationStore
) -> bool:
    """
    Whether *conv*, or its root session, is kept off telemetry.

    The one rule for both what hosts get and the server's own export: an
    exclusion naming the session's or its root's owner, project, thread or
    label, or a host that reported the session's or its root's telemetry off.
    A sub-session's own project is often empty, so its root decides too.

    :param setting: The server's harness telemetry setting.
    :param conv: The session, e.g. a sub-agent's.
    :param conversation_store: Store holding the root session and the owners.
    :returns: ``True`` when the session is excluded.
    """
    sessions = [conv]
    if conv.root_conversation_id != conv.id:
        root = conversation_store.get_conversation(conv.root_conversation_id)
        if root is not None:
            sessions.append(root)
    return any(
        (session.labels or {}).get(HARNESS_TELEMETRY_LABEL_KEY) == "off"
        or session_excluded(setting, session, session_owner(session, conversation_store))
        for session in sessions
    )


def harness_telemetry_launch(
    conv: Conversation,
    capabilities: Collection[str],
    conversation_store: ConversationStore,
) -> dict[str, Any] | None:
    """
    The ``harness_telemetry`` field of a launch frame for *conv*.

    :param conv: The session being launched.
    :param capabilities: The target host's advertised capabilities.
    :param conversation_store: Store used to resolve the session's owner.
    :returns: ``None`` when the host predates the field (it then launches as
        today), else :func:`harness_telemetry_decision`.
    """
    from omnigent.host.frames import CAP_HARNESS_TELEMETRY

    if CAP_HARNESS_TELEMETRY not in capabilities:
        return None
    return harness_telemetry_decision(conv, conversation_store)


def harness_telemetry_decision(
    conv: Conversation, conversation_store: ConversationStore
) -> dict[str, Any] | None:
    """
    The server's harness telemetry decision for *conv*, as the host applies it.

    It rides both the runner launch frame (the runner-wide file) and every
    session-init envelope, which a sub-session co-located in its parent's
    runner applies to its own harness launch.

    :param conv: The session being launched or initialized.
    :param conversation_store: Store used to resolve the session's owner.
    :returns: ``None`` when no setting exists; ``{"enabled": False}`` for an
        excluded session; else the endpoint, headers, repository exclusions,
        the ``omnigent.*`` resource attributes and the ``harness``,
        ``omnigent``, ``omnigent_logs`` and ``capture_content`` switches.
    """
    setting = harness_telemetry_setting()
    if setting is None:
        return None
    if session_or_root_excluded(setting, conv, conversation_store):
        return {"enabled": False}
    owner = session_owner(conv, conversation_store)
    switches = {
        key: default or (key in setting.include and _selects(setting.include[key], conv, owner))
        for key, default in setting.defaults.items()
    }
    attributes = {
        "omnigent.session.id": conv.id,
        "omnigent.root_session.id": conv.root_conversation_id,
    }
    if conv.project_id:
        attributes["omnigent.project"] = conv.project_id
    return {
        "enabled": True,
        "endpoint": setting.endpoint,
        "headers": dict(setting.headers),
        "exclude_repos": list(setting.repos),
        "resource_attributes": attributes,
        **switches,
    }


def record_host_harness_telemetry(
    conv: Conversation, response: httpx.Response, conversation_store: ConversationStore
) -> None:
    """
    Save the host's on/off for *conv* from its runner's session-init *response*.

    :param conv: The session the runner initialized.
    :param response: The runner's reply, carrying ``harness_telemetry_enabled``
        when the session had a server decision.
    :param conversation_store: Store holding the session's labels.
    """
    try:
        payload = response.json()
    except ValueError:
        return
    enabled = payload.get("harness_telemetry_enabled") if isinstance(payload, dict) else None
    if not isinstance(enabled, bool):
        return
    from omnigent.runtime import activity_metrics

    value = "on" if enabled else "off"
    forget_export_exclusion(conv.id)
    if (conv.labels or {}).get(HARNESS_TELEMETRY_LABEL_KEY) == value:
        activity_metrics.invalidate_session_context(conv.id, excluded=not enabled)
        return
    try:
        conversation_store.set_labels(conv.id, {HARNESS_TELEMETRY_LABEL_KEY: value})
    except Exception:
        logger.warning("could not save harness telemetry %s for %s", value, conv.id, exc_info=True)
    activity_metrics.invalidate_session_context(conv.id, excluded=not enabled)


def usage_metrics_excluded(
    setting: HarnessTelemetrySetting, conv: Conversation, owner: str | None
) -> bool:
    """
    Whether the server's usage metrics skip *conv*, by the same rule as its harness.

    The host decides the repository exclusions; until it has said ``on``
    while any exist, the session is skipped, as the host fails closed.
    """
    host = (conv.labels or {}).get(HARNESS_TELEMETRY_LABEL_KEY)
    return (
        session_excluded(setting, conv, owner)
        or host == "off"
        or (bool(setting.repos) and host != "on")
    )


# How long the server's export trusts one session's exclusion before reading it again.
_EXPORT_EXCLUSION_TTL_S = 60.0
_EXPORT_EXCLUSION_MAX = 4096
# Session id -> (monotonic expiry, excluded, root session id).
_export_exclusions: WorkspaceScopedCache[str, tuple[float, bool, str]] = WorkspaceScopedCache(
    lambda: cachetools.LRUCache(maxsize=_EXPORT_EXCLUSION_MAX), reset_on_error=True
)


def export_excluded(session_id: str, conversation_store: ConversationStore | None = None) -> bool:
    """
    Whether the server's own span and log export drops *session_id*'s records.

    The rule :func:`harness_telemetry_decision` applies (the server-side kinds),
    plus a session whose host reported its harness telemetry ``off``. Cached
    per session for :data:`_EXPORT_EXCLUSION_TTL_S`, so export reads the
    database once per session, not per record. Without a setting, nothing.

    :param session_id: The record's session, e.g. ``"conv_abc"``.
    :param conversation_store: Store to read the session from; ``None`` is the server's.
    :returns: ``True`` to drop the record.
    """
    now = time.monotonic()
    cached = _export_exclusions.get(session_id)
    if cached is not None and cached[0] > now:
        return cached[1]
    excluded, root = _read_export_excluded(session_id, conversation_store)
    _export_exclusions[session_id] = (now + _EXPORT_EXCLUSION_TTL_S, excluded, root)
    return excluded


def forget_export_exclusion(session_id: str) -> None:
    """
    Read *session_id*'s exclusion afresh at its next export, and its descendants'.

    A sub-session's exclusion follows its root, so a root's label, project or
    host report changing drops every cached session under that root too.
    """
    _export_exclusions.pop(session_id, None)
    for cached_id, (_expiry, _excluded, root) in _export_exclusions.items():
        if root == session_id:
            _export_exclusions.pop(cached_id, None)


def _read_export_excluded(session_id: str, store: ConversationStore | None) -> tuple[bool, str]:
    """The session's exclusion and its root session's id (itself when unknown)."""
    setting = harness_telemetry_setting()
    if setting is None:
        return False, session_id
    if store is None:
        from omnigent.runtime import _globals

        store = _globals._conversation_store
    conv = store.get_conversation(session_id) if store is not None else None
    if store is None or conv is None:
        return False, session_id
    return session_or_root_excluded(setting, conv, store), conv.root_conversation_id
