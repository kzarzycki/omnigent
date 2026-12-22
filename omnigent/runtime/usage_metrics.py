"""OpenTelemetry metrics for the LLM usage Omnigent persists in ``session_usage``.

The counters take each write's growth, so a metrics backend can chart tokens
and USD over time without reading the database. Labels stay low-cardinality:
model, token type, rate-limit window, the session's harness, host, agent and
project names, its repo and its owner, never a session id.

The ``reasoning`` token type is "of which": reasoning tokens are a subset of
``output`` (which stays as the harness reported it), so summing every
``token.type`` double-counts them. Harnesses that report no reasoning emit no
``reasoning`` series.
"""

from __future__ import annotations

import os
import re
import subprocess
from collections.abc import Mapping
from functools import lru_cache
from typing import Any

from opentelemetry import metrics as otel_metrics

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.runtime.telemetry import telemetry_guarded

_OTEL_METER_NAME = "omnigent.usage"
TOKENS_METRIC_NAME = "omnigent.usage.tokens"
COST_METRIC_NAME = "omnigent.usage.cost"
RATE_LIMIT_USED_METRIC_NAME = "omnigent.rate_limit.used_percent"
RATE_LIMIT_RESETS_AT_METRIC_NAME = "omnigent.rate_limit.resets_at"
BURN_RATE_TOKENS_METRIC_NAME = "omnigent.burn_rate.tokens_per_minute"
BURN_RATE_COST_METRIC_NAME = "omnigent.burn_rate.cost_per_minute"
CIRCUIT_BREAKER_EVENTS_METRIC_NAME = "omnigent.circuit_breaker.events"

# ``session_usage`` token keys, mapped to their ``token.type`` label.
_TOKEN_TYPES = {
    "input_tokens": "input",
    "cache_read_input_tokens": "cache_read",
    "cache_creation_input_tokens": "cache_creation",
    "output_tokens": "output",
    # A subset of "output", not additional to it.
    "reasoning_output_tokens": "reasoning",
}

_REPO_NAME = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_REPO_FROM_WORKSPACE = re.compile(
    rf"^(?:[a-z][a-z0-9+.-]*://(?:[^/@]+@)?[^/]+/|[^/@\s]+@[^:/\s]+:)"
    rf"(?P<repo>{_REPO_NAME}/{_REPO_NAME})/?(?:#.*)?$"
)


def repo_from_workspace(workspace: str | None) -> str:
    """
    Reduce a repository workspace to its low-cardinality ``owner/name``.

    :param workspace: A managed session's raw workspace, ``<url>[#<branch>]``,
        e.g. ``"https://github.com/o/r.git#main"`` or
        ``"git@github.com:o/r.git"``.
    :returns: ``"o/r"``, or ``""`` when it is not a repository reference (never a
        guess, e.g. a local path).
    """
    match = _REPO_FROM_WORKSPACE.match((workspace or "").strip())
    if match is None:
        return ""
    repo = match.group("repo")
    return repo.removesuffix(".git")


_REPO_FROM_PR = re.compile(rf"^(?P<repo>{_REPO_NAME}/{_REPO_NAME})#\d+")
_GIT_ORIGIN_TIMEOUT_S = 1.0
_MAX_ORIGIN_CACHE = 512
_origin_cache: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


def repo_from_pr(pr: str | None) -> str:
    """
    Read the repository out of a PR reference that names it.

    :param pr: A session's ``omni.pr`` label, e.g. ``"o/r#42"`` or ``"o/r#42,o/r#43"``.
    :returns: ``"o/r"``, or ``""`` for a bare number such as ``"42"``.
    """
    match = _REPO_FROM_PR.match((pr or "").strip())
    return match.group("repo") if match else ""


def repo_from_project_name(name: str | None) -> str:
    """
    Stand in for a repository with a project's name, when no git remote names one.

    :param name: A project name, e.g. ``"Market Research"``.
    :returns: The name lowercased with each run of other characters (``/`` included) as
        one ``-``, e.g. ``"market-research"``; the stripped name when nothing is left.
    """
    stripped = (name or "").strip()
    return re.sub(r"[^\w.]+", "-", stripped.lower()).strip("-") or stripped


def repo_from_git_origin(workspace: str | None) -> str:
    """
    Read ``owner/name`` from the ``origin`` remote of a local checkout.

    The answer, including "none", is cached per workspace path, and the lookup is bounded
    to about a second, so a slow or missing checkout costs the usage write at most once.

    :param workspace: A session's workspace path, e.g. ``"/work/checkout"``.
    :returns: ``"o/r"``, or ``""`` when the path is not a checkout of a hosted repository.
    """
    path = (workspace or "").strip()
    if not path:
        return ""
    cached = _origin_cache.get(path)
    if cached is not None:
        return cached
    repo = ""
    if os.path.isdir(path):
        try:
            out = subprocess.run(
                ["git", "-C", path, "config", "--get", "remote.origin.url"],
                capture_output=True,
                text=True,
                timeout=_GIT_ORIGIN_TIMEOUT_S,
                check=False,
                env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            )
            if out.returncode == 0:
                repo = repo_from_workspace(out.stdout.strip())
        except (OSError, subprocess.SubprocessError):
            repo = ""
    if len(_origin_cache) >= _MAX_ORIGIN_CACHE:
        _origin_cache.pop(next(iter(_origin_cache)))
    _origin_cache[path] = repo
    return repo


@lru_cache(maxsize=1)
def _instruments() -> tuple[Any, Any, Any, Any]:
    """Create the process-wide usage instruments on first use."""
    meter = otel_metrics.get_meter(_OTEL_METER_NAME)
    return (
        meter.create_counter(
            TOKENS_METRIC_NAME, unit="{token}", description="LLM tokens, by token type."
        ),
        meter.create_counter(COST_METRIC_NAME, unit="USD", description="Priced LLM spend."),
        meter.create_gauge(
            RATE_LIMIT_USED_METRIC_NAME,
            unit="%",
            description="Share of a subscription rate-limit window used, as last reported.",
        ),
        meter.create_gauge(
            RATE_LIMIT_RESETS_AT_METRIC_NAME,
            unit="s",
            description="Unix time a subscription rate-limit window resets, as last reported.",
        ),
    )


@telemetry_guarded
def record_usage_growth(
    growth: Mapping[str, Any],
    *,
    model: str | None,
    harness: str | None = None,
    host_name: str | None = None,
    agent_name: str | None = None,
    project_name: str | None = None,
    role: str | None = None,
    pr: str | None = None,
    user: str | None = None,
    repo: str | None = None,
) -> None:
    """
    Add one ``session_usage`` write's growth to the token and cost counters.

    :param growth: Increase per ``session_usage`` key, e.g.
        ``{"input_tokens": 12, "output_tokens": 350, "total_cost_usd": 0.02}``.
        Missing, zero and negative entries are skipped.
    :param model: Model the growth is attributed to, e.g. ``"claude-opus-4-8"``.
    :param harness: The session's canonical harness, e.g. ``"claude-native"``.
    :param host_name: Name of the host the session runs on, e.g. ``"laptop"``.
    :param agent_name: Name of the session's agent, e.g. ``"claude"``.
    :param project_name: Name of the session's project; empty when it has none.
    :param role: The session's ``omni.role`` label, e.g. ``"verifier"``; ``other``
        when it has none.
    :param pr: The session's ``omni.pr`` label, e.g. ``"123"``; empty when it has
        none.
    :param user: The session owner's user id, e.g. ``"alice"``; ``unknown``
        when it has none.
    :param repo: The session's repository as ``owner/name``, e.g. ``"o/r"``; empty
        when it has none.
    """
    tokens, cost, _, _ = _instruments()
    labels = {
        "model": model or "unknown",
        "omnigent.harness": harness or "unknown",
        "omnigent.host.name": host_name or "unknown",
        "omnigent.agent.name": agent_name or "unknown",
        "omnigent.project.name": project_name or "",
        "omnigent.role": role or "other",
        "omnigent.pr": pr or "",
        "omnigent.user": user or "unknown",
        "omnigent.repo": repo or "",
    }
    for key, token_type in _TOKEN_TYPES.items():
        amount = growth.get(key)
        if isinstance(amount, (int, float)) and amount > 0:
            tokens.add(int(amount), {**labels, "token.type": token_type})
    amount = growth.get("total_cost_usd")
    if isinstance(amount, (int, float)) and amount > 0:
        cost.add(float(amount), labels)


@telemetry_guarded
def record_rate_limits(rate_limits: Mapping[str, Any]) -> None:
    """
    Set the rate-limit gauges from one validated snapshot.

    :param rate_limits: ``{"limit_id": "codex", "primary": {"used_percent":
        80.0, "window_minutes": 10080, "resets_at": 1792874497}}``, as
        ``_coerce_rate_limits`` returns it.
    """
    _, _, used, resets_at = _instruments()
    for window in ("primary", "secondary"):
        snapshot = rate_limits.get(window)
        if not isinstance(snapshot, Mapping):
            continue
        labels = {
            "limit_id": str(rate_limits.get("limit_id")),
            "window": window,
            "window_minutes": int(snapshot.get("window_minutes") or 0),
        }
        used.set(float(snapshot["used_percent"]), labels)
        if snapshot.get("resets_at") is not None:
            resets_at.set(int(snapshot["resets_at"]), labels)


@lru_cache(maxsize=1)
def _burn_rate_instruments() -> tuple[Any, Any, Any]:
    """Create the process-wide burn-rate and circuit-breaker instruments on first use."""
    meter = otel_metrics.get_meter(_OTEL_METER_NAME)
    return (
        meter.create_gauge(
            BURN_RATE_TOKENS_METRIC_NAME,
            unit="{token}/min",
            description="Token burn rate over the breaker's sliding window.",
        ),
        meter.create_gauge(
            BURN_RATE_COST_METRIC_NAME,
            unit="USD/min",
            description="Priced spend rate over the breaker's sliding window.",
        ),
        meter.create_counter(
            CIRCUIT_BREAKER_EVENTS_METRIC_NAME,
            unit="{event}",
            description="Circuit-breaker warnings, cuts, escalations and resumes.",
        ),
    )


@telemetry_guarded
def record_burn_rate(
    *,
    scope: str,
    harness: str | None,
    user: str | None,
    window_minutes: float,
    weighted_tokens: float,
    raw_tokens: float,
    usd: float,
) -> None:
    """
    Set the burn-rate gauges from one window snapshot.

    :param scope: ``"session"`` (a root session's spawn tree) or ``"user"`` (the fleet).
    :param harness: The burning session's harness, e.g. ``"claude-native"``; ``None``
        for the user fleet.
    :param user: The owner's user id, e.g. ``"alice"``; ``unknown`` when it has none.
    :param window_minutes: Window length the totals cover, e.g. ``10.0``.
    :param weighted_tokens: Cache-weighted tokens in the window.
    :param raw_tokens: Raw total tokens in the window.
    :param usd: Priced spend in the window.
    """
    tokens, cost, _ = _burn_rate_instruments()
    labels = {
        "scope": scope,
        "omnigent.harness": harness or "all",
        "omnigent.user": user or "unknown",
    }
    minutes = max(window_minutes, 1e-9)
    tokens.set(weighted_tokens / minutes, {**labels, "token_mode": "weighted"})
    tokens.set(raw_tokens / minutes, {**labels, "token_mode": "raw"})
    cost.set(usd / minutes, labels)


@telemetry_guarded
def record_circuit_breaker_event(*, action: str, signal: str, scope: str, mode: str) -> None:
    """
    Count one circuit-breaker event.

    :param action: ``warn``, ``interrupt``, ``escalate_stop``, ``audit_trip`` or ``resume``.
    :param signal: ``usd``, ``weighted_tokens``, ``raw_tokens``, ``quota_velocity`` or
        ``retry_loop``.
    :param scope: ``session`` or ``user``.
    :param mode: ``audit`` or ``enforce``.
    """
    _, _, events = _burn_rate_instruments()
    events.add(1, {"action": action, "signal": signal, "scope": scope, "mode": mode})
