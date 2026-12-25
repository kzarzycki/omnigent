"""Wake sessions when a linked pull request changes in a generic forge-level way.

A watch is a row ``(session, pr_url)`` plus the events the session wants:
``checks_settled``, ``label_added``, ``review_submitted``, ``merged`` and
``closed``. Nothing here knows what a label or a verdict means to a workflow.

Observations arrive from three places: the background poller (conditional GETs
with ETags, one fetch per PR however many sessions watch it), GitHub webhooks
and the runner-reported PR states. Each is diffed against the watch's last
snapshot. A transition is recorded in a durable outbox whose primary key is the
event key, so a repeated poll or webhook is a no-op, then published on the
session's SSE stream and posted as a ``[System: ...]`` message with
``delivery="queue_on_idle"``, so a busy session hears it after its turn and an
idle-reaped runner is relaunched. A failed post stays pending and is retried
with backoff, also after a server restart. A watch whose PR merged or closed is
removed after its terminal wake is recorded.

The server configures this module once in ``create_app``; until then every
entry point is a no-op.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Protocol

import httpx

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.git_providers import EnvInstances, ParsedPullRequest
from omnigent.git_providers.github import PROVIDER as _GITHUB
from omnigent.runtime import session_stream
from omnigent.stores import ConversationStore
from omnigent.stores.pr_watch_store import PrWatch, PrWatchDelivery, PrWatchStore

_logger = logging.getLogger(__name__)

PR_WATCH_EVENTS: tuple[str, ...] = (
    "checks_settled",
    "label_added",
    "review_submitted",
    "merged",
    "closed",
)
_TERMINAL = ("merged", "closed")

PostMessage = Callable[..., Awaitable[object]]


def delivery_stable_id(workspace_id: int, session_id: str, pr_url: str, event_key: str) -> str:
    """Deterministic 32-hex message id for durable deduplication across retries."""
    return uuid.uuid5(
        uuid.NAMESPACE_URL, f"pr-watch:{workspace_id}:{session_id}:{pr_url}:{event_key}"
    ).hex


def _invoke_poster(
    post: PostMessage,
    session_id: str,
    owner: str | None,
    text: str,
    stable_id: str,
) -> Awaitable[object]:
    """Pass ``stable_id`` to posters that accept it; test doubles get 3 positional args."""
    try:
        params = inspect.signature(post).parameters
    except (TypeError, ValueError):
        return post(session_id, owner, text)
    if "stable_id" in params or any(
        p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()
    ):
        return post(session_id, owner, text, stable_id=stable_id)
    return post(session_id, owner, text)


_RETRY_BASE_S = 1
_LEASE_S = 60
_SEED_TIMEOUT_S = 5.0
_RETRY_CAP_S = 600
_SETTLED_RETENTION_S = 7 * 24 * 3600
_DEFAULT_POLL_S = 60.0
_INITIAL_DELAY_S = 2.0
_FETCH_CONCURRENCY = 4
_DUE_BATCH = 100
_FAILING = frozenset(
    {"failure", "error", "timed_out", "cancelled", "action_required", "startup_failure"}
)

_store: PrWatchStore | None = None
_conversation_store: ConversationStore | None = None
_post_on_idle: PostMessage | None = None
_fetcher: PrStateFetcher | None = None
# custom-lint: disable-next=workspace-scoped-cache -- keyed by workspace in the tuple
_inflight: set[tuple[int, str, str, str]] = set()
_loop: asyncio.AbstractEventLoop | None = None
# custom-lint: disable-next=workspace-scoped-cache -- task objects
_tasks: set[asyncio.Task[Any]] = set()


# ── snapshots ───────────────────────────────────────────────────────────


@dataclass(frozen=True)
class PrSnapshot:
    """The generic state of one PR at one fetch.

    :ivar state: ``"OPEN"``, ``"CLOSED"`` or ``"MERGED"``.
    :ivar merged: Whether the PR is merged.
    :ivar labels: Label names.
    :ivar checks_conclusion: ``"success"`` or ``"failure"`` once settled, else ``None``.
    :ivar checks_settled: Whether no check on ``head_sha`` is still pending.
    :ivar head_sha: The PR head commit.
    :ivar review_ids: Ids of the reviews submitted so far.
    :ivar reviews: Short description per review id, e.g. ``"alice APPROVED"``.
    """

    state: str = "OPEN"
    merged: bool = False
    labels: tuple[str, ...] = ()
    checks_conclusion: str | None = None
    checks_settled: bool = False
    head_sha: str | None = None
    review_ids: tuple[str, ...] = ()
    reviews: Mapping[str, str] = field(default_factory=dict)
    # How often each label was added and checks settled again, so a repeat on the same
    # commit is a new event with its own key rather than a duplicate of the first.
    label_epochs: Mapping[str, int] = field(default_factory=dict)
    checks_epoch: int = 0

    def to_dict(self) -> dict[str, Any]:
        """JSON form stored on the watch."""
        return {
            "state": self.state,
            "merged": self.merged,
            "labels": sorted(self.labels),
            "checks_conclusion": self.checks_conclusion,
            "checks_settled": self.checks_settled,
            "head_sha": self.head_sha,
            "review_ids": sorted(self.review_ids),
            "reviews": dict(self.reviews),
            "label_epochs": dict(self.label_epochs),
            "checks_epoch": self.checks_epoch,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrSnapshot:
        """Rebuild a snapshot from its stored form."""
        reviews = data.get("reviews")
        epochs = data.get("label_epochs")
        checks_epoch = data.get("checks_epoch")
        return cls(
            state=str(data.get("state") or "OPEN"),
            merged=bool(data.get("merged")),
            labels=tuple(str(x) for x in data.get("labels") or ()),
            checks_conclusion=data.get("checks_conclusion"),
            checks_settled=bool(data.get("checks_settled")),
            head_sha=data.get("head_sha"),
            review_ids=tuple(str(x) for x in data.get("review_ids") or ()),
            reviews={str(k): str(v) for k, v in reviews.items()}
            if isinstance(reviews, Mapping)
            else {},
            label_epochs={str(k): int(v) for k, v in epochs.items() if isinstance(v, int)}
            if isinstance(epochs, Mapping)
            else {},
            checks_epoch=checks_epoch if isinstance(checks_epoch, int) else 0,
        )

    @property
    def is_merged(self) -> bool:
        """Whether the PR is merged."""
        return self.merged or self.state == "MERGED"

    @property
    def is_closed_unmerged(self) -> bool:
        """Whether the PR is closed without a merge."""
        return self.state == "CLOSED" and not self.is_merged


@dataclass(frozen=True)
class Transition:
    """One generic change of a PR.

    :ivar event_type: One of :data:`PR_WATCH_EVENTS`.
    :ivar event_key: Deterministic identity, e.g. ``"label_added:ready"``.
    :ivar summary: Short human text for the wake.
    :ivar details: Event specifics for the SSE payload.
    """

    event_type: str
    event_key: str
    summary: str
    details: dict[str, Any]


def advance_snapshot(
    prev: PrSnapshot | None, new: PrSnapshot
) -> tuple[list[Transition], PrSnapshot]:
    """The transitions from ``prev`` to ``new``, and ``new`` carrying the updated epochs.

    With no previous snapshot only terminal state counts: history is the
    baseline, not news. A label added again, or checks settling again on the
    same commit, gets an epoch-suffixed key so it is a new event, while the
    same observation repeated stays a duplicate.
    """
    found: list[Transition] = []
    epochs = dict(prev.label_epochs) if prev is not None else {}
    checks_epoch = prev.checks_epoch if prev is not None else 0
    if prev is not None:
        if new.head_sha != prev.head_sha:
            checks_epoch = 0
        if new.checks_settled and new.checks_conclusion and new.head_sha:
            was = (prev.head_sha, prev.checks_settled, prev.checks_conclusion)
            if was != (new.head_sha, True, new.checks_conclusion):
                checks_epoch = checks_epoch + 1
                found.append(_checks_transition(new.head_sha, new.checks_conclusion, checks_epoch))
        for label in sorted(set(new.labels) - set(prev.labels)):
            epochs[label] = epochs.get(label, 0) + 1
            found.append(_label_transition(label, new.head_sha, epochs[label]))
        for review_id in sorted(set(new.review_ids) - set(prev.review_ids)):
            found.append(_review_transition(review_id, new.reviews.get(review_id, "")))
    if new.is_merged and not (prev is not None and prev.is_merged):
        found.append(_MERGED)
    elif new.is_closed_unmerged and not (prev is not None and prev.state == "CLOSED"):
        found.append(_CLOSED)
    return found, replace(new, label_epochs=epochs, checks_epoch=checks_epoch)


def diff(prev: PrSnapshot | None, new: PrSnapshot) -> list[Transition]:
    """The transitions from ``prev`` to ``new``; see :func:`advance_snapshot`."""
    return advance_snapshot(prev, new)[0]


_MERGED = Transition("merged", "merged", "merged", {})
_CLOSED = Transition("closed", "closed", "closed without merging", {})


def _checks_transition(head_sha: str, conclusion: str, epoch: int = 1) -> Transition:
    key = f"checks_settled:{head_sha}:{conclusion}"
    if epoch > 1:
        key += f":e{epoch}"
    return Transition(
        "checks_settled",
        key,
        f"checks {conclusion}",
        {"head_sha": head_sha, "conclusion": conclusion},
    )


def _label_transition(label: str, head_sha: str | None = None, epoch: int = 1) -> Transition:
    key = f"label_added:{label}:{head_sha}" if head_sha else f"label_added:{label}"
    if epoch > 1:
        key += f":e{epoch}"
    details: dict[str, Any] = {"label": label}
    if head_sha:
        details["head_sha"] = head_sha
    return Transition("label_added", key, f"label {label}", details)


def _review_transition(review_id: str, text: str) -> Transition:
    return Transition(
        "review_submitted",
        f"review_submitted:{review_id}",
        text or f"review {review_id}",
        {"review_id": review_id, "review": text},
    )


def _wanted(watch: PrWatch, transition: Transition) -> bool:
    if transition.event_type not in watch.events:
        return False
    if transition.event_type == "label_added" and watch.label_filter is not None:
        return transition.details.get("label") == watch.label_filter
    return True


def wake_text(watch: PrWatch, transition: Transition) -> str:
    """The one-line message a session is woken with."""
    return (
        f"[System: PR {watch.repository}#{watch.pr_number} {transition.event_type} "
        f"({transition.summary}) \u2014 {watch.pr_url}]"
    )


# ── fetching ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class NotModified:
    """The conditional request matched: nothing changed."""


@dataclass(frozen=True)
class Fetched:
    """A fresh read of a PR."""

    snapshot: PrSnapshot
    etag: str | None = None


class PrStateFetcher(Protocol):
    """Reads one PR's state; replaceable in tests."""

    async def fetch(self, pr: ParsedPullRequest, etag: str | None) -> NotModified | Fetched:
        """Fetch ``pr``, sending ``etag`` as ``If-None-Match`` when given."""
        ...


def allowed_github_hosts() -> frozenset[str]:
    """Hosts a watch may name: github.com plus the operator's configured Enterprise hosts."""
    return frozenset({"github.com"}) | EnvInstances().hosts_for("github")


@dataclass
class _Pages:
    """One paginated GitHub list read."""

    not_modified: bool = False
    items: list[Any] = field(default_factory=list)
    total_count: int | None = None
    truncated: bool = False
    pages: int = 0
    etag: str | None = None
    first_body: dict[str, Any] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        """Whether every item the endpoint holds was read."""
        if self.truncated:
            return False
        return self.total_count is None or self.total_count <= len(self.items)


_MAX_PAGES = 20
_NEXT_LINK = re.compile(r'<([^>]+)>\s*;\s*rel="next"')


async def _get_paginated(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: Mapping[str, str],
    item_key: str | None = None,
    max_pages: int = _MAX_PAGES,
) -> _Pages:
    """Read every page of a list endpoint, following ``Link: rel="next"``.

    The first request carries ``headers`` (a conditional ``If-None-Match``); a 304
    there returns ``not_modified``. Any other non-200 raises. The ETag is kept
    only for a single-page result, since a later page can change behind an
    unchanged first page.
    """
    result = _Pages()
    next_url: str | None = url
    first = True
    while next_url is not None:
        if result.pages >= max_pages:
            result.truncated = True
            break
        response = await client.get(next_url, headers=headers if first else {})
        if first and response.status_code == 304:
            result.not_modified = True
            return result
        response.raise_for_status()
        body = response.json()
        if first:
            result.etag = response.headers.get("ETag")
            if isinstance(body, dict):
                result.first_body = body
                if item_key is not None:
                    total = body.get("total_count")
                    result.total_count = total if isinstance(total, int) else None
        items = body.get(item_key) if item_key is not None and isinstance(body, dict) else body
        result.items.extend(items or [])
        result.pages += 1
        link = _NEXT_LINK.search(response.headers.get("Link", ""))
        next_url = link.group(1) if link else None
        first = False
    if result.pages > 1:
        result.etag = None
    return result


class GitHubFetcher:
    """Fetches PR state from the GitHub REST API (github.com or a configured Enterprise host)."""

    def __init__(
        self,
        token: str | None = None,
        *,
        enterprise_token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """
        :param token: Token for github.com only; defaults to ``OMNIGENT_GITHUB_TOKEN``,
            ``GITHUB_TOKEN`` or ``GH_TOKEN``. Unauthenticated reads are rate limited.
        :param enterprise_token: Token for configured Enterprise hosts; defaults to
            ``OMNIGENT_GITHUB_ENTERPRISE_TOKEN``. A github.com token is never sent there.
        :param transport: Optional httpx transport (used in tests).
        """
        self._token = token
        self._enterprise_token = enterprise_token
        self._transport = transport

    def _headers(self, host: str) -> dict[str, str]:
        if host == "github.com":
            token = self._token or next(
                (
                    value
                    for name in ("OMNIGENT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
                    if (value := os.environ.get(name))
                ),
                None,
            )
        else:
            token = self._enterprise_token or os.environ.get("OMNIGENT_GITHUB_ENTERPRISE_TOKEN")
        headers = {"Accept": "application/vnd.github+json"}
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    @staticmethod
    def _api(host: str) -> str:
        return "https://api.github.com" if host == "github.com" else f"https://{host}/api/v3"

    @staticmethod
    def _parse_etags(etag: str | None) -> dict[str, str]:
        if not etag:
            return {}
        if etag.startswith("{"):
            try:
                loaded = json.loads(etag)
                if isinstance(loaded, dict):
                    return {str(k): str(v) for k, v in loaded.items() if isinstance(v, str) and v}
            except ValueError:
                pass
        return {"pr": etag}

    @staticmethod
    def _encode_etags(etags: Mapping[str, str]) -> str | None:
        cleaned = {k: v for k, v in etags.items() if v}
        if not cleaned:
            return None
        if set(cleaned) == {"pr"}:
            return cleaned["pr"]
        return json.dumps(cleaned, sort_keys=True, separators=(",", ":"))

    async def fetch_closed_at(self, pr: ParsedPullRequest) -> int | None:
        """
        When the PR was merged or closed, in epoch seconds; ``None`` while it is open.

        :raises ValueError: ``pr`` is on a host the operator has not configured, or the
            answer doesn't say.
        :raises httpx.HTTPError: The read failed.
        """
        if pr.host not in allowed_github_hosts():
            raise ValueError(f"Unconfigured GitHub host: {pr.host}")
        async with httpx.AsyncClient(
            timeout=20.0, headers=self._headers(pr.host), transport=self._transport
        ) as client:
            response = await client.get(
                f"{self._api(pr.host)}/repos/{pr.repository}/pulls/{pr.number}"
            )
            response.raise_for_status()
        body = response.json()
        state = body.get("state") if isinstance(body, dict) else None
        if state == "open":
            return None
        closed_at = body.get("closed_at") if state == "closed" else None
        if not isinstance(closed_at, str):
            raise ValueError(f"No close time for {pr.url}")
        return int(datetime.fromisoformat(closed_at).timestamp())

    async def fetch(
        self,
        pr: ParsedPullRequest,
        etag: str | None,
        *,
        prev: PrSnapshot | None = None,
        wanted_events: frozenset[str] | None = None,
    ) -> NotModified | Fetched:
        """Fetch the PR, its checks and its reviews using per-endpoint ETags.

        GitHub's ``GET /pulls/{n}`` ETag does not reliably change when commit
        checks settle or reviews arrive, so when callers watch those events and
        ``prev`` is known, check-runs, commit status and reviews are polled
        with their own ``If-None-Match`` ETags even on a PR 304. A failed or
        partial read raises, so the last good snapshot stays; checks that were
        not fully read never settle.

        :raises ValueError: ``pr`` is on a host the operator has not configured.
        """
        if pr.host not in allowed_github_hosts():
            raise ValueError(f"Unconfigured GitHub host: {pr.host}")
        base = f"{self._api(pr.host)}/repos/{pr.repository}"
        etags = self._parse_etags(etag)
        new_etags = dict(etags)
        want_checks = wanted_events is None or "checks_settled" in wanted_events
        want_reviews = wanted_events is None or "review_submitted" in wanted_events

        async with httpx.AsyncClient(
            timeout=20.0, headers=self._headers(pr.host), transport=self._transport
        ) as client:
            pr_headers = {"If-None-Match": etags["pr"]} if etags.get("pr") else {}
            response = await client.get(f"{base}/pulls/{pr.number}", headers=pr_headers)
            pr_changed = response.status_code != 304
            if pr_changed:
                response.raise_for_status()
                body = response.json()
                if pr_etag := response.headers.get("ETag"):
                    new_etags["pr"] = pr_etag
                sha = (body.get("head") or {}).get("sha")
                merged = bool(body.get("merged"))
                state = "MERGED" if merged else str(body.get("state", "open")).upper()
                labels = tuple(sorted(x["name"] for x in body.get("labels") or ()))
            elif prev is None:
                return NotModified()
            else:
                sha = prev.head_sha
                merged = prev.merged
                state = prev.state
                labels = prev.labels

            same_sha = prev is not None and prev.head_sha == sha
            checks_changed = False
            settled = prev.checks_settled if same_sha and prev is not None else False
            conclusion = prev.checks_conclusion if same_sha and prev is not None else None
            if sha and want_checks:
                runs_hdr = (
                    {"If-None-Match": etags["runs"]} if same_sha and etags.get("runs") else {}
                )
                status_hdr = (
                    {"If-None-Match": etags["status"]} if same_sha and etags.get("status") else {}
                )
                runs = await _get_paginated(
                    client,
                    f"{base}/commits/{sha}/check-runs?per_page=100",
                    headers=runs_hdr,
                    item_key="check_runs",
                )
                statuses = await _get_paginated(
                    client,
                    f"{base}/commits/{sha}/status?per_page=100",
                    headers=status_hdr,
                    item_key="statuses",
                )
                if not runs.not_modified or not statuses.not_modified:
                    checks_changed = True
                    if runs.not_modified:
                        runs = await _get_paginated(
                            client,
                            f"{base}/commits/{sha}/check-runs?per_page=100",
                            headers={},
                            item_key="check_runs",
                        )
                    if statuses.not_modified:
                        statuses = await _get_paginated(
                            client,
                            f"{base}/commits/{sha}/status?per_page=100",
                            headers={},
                            item_key="statuses",
                        )
                    if runs.etag:
                        new_etags["runs"] = runs.etag
                    else:
                        new_etags.pop("runs", None)
                    if statuses.etag:
                        new_etags["status"] = statuses.etag
                    else:
                        new_etags.pop("status", None)
                    has_status_list = "statuses" in statuses.first_body
                    status_complete = (
                        statuses.complete if has_status_list else not statuses.truncated
                    )
                    if runs.complete and status_complete:
                        status_payload = {
                            **statuses.first_body,
                            "statuses": statuses.items,
                        }
                        settled, conclusion = _settle({"check_runs": runs.items}, status_payload)
                    else:
                        settled, conclusion = False, None
                elif not same_sha:
                    new_etags.pop("runs", None)
                    new_etags.pop("status", None)

            reviews_changed = False
            review_map: dict[str, str] = dict(prev.reviews) if prev is not None else {}
            if want_reviews:
                rev_hdr = (
                    {"If-None-Match": etags["reviews"]}
                    if prev is not None and etags.get("reviews")
                    else {}
                )
                reviews = await _get_paginated(
                    client, f"{base}/pulls/{pr.number}/reviews?per_page=100", headers=rev_hdr
                )
                if not reviews.not_modified:
                    reviews_changed = True
                    if reviews.etag:
                        new_etags["reviews"] = reviews.etag
                    else:
                        new_etags.pop("reviews", None)
                    review_map = {
                        str(item["id"]): f"{(item.get('user') or {}).get('login', 'someone')} "
                        f"{item.get('state', '')}".strip()
                        for item in reviews.items
                        if item.get("id") is not None and item.get("state") != "PENDING"
                    }

        if not pr_changed and not checks_changed and not reviews_changed:
            return NotModified()
        return Fetched(
            PrSnapshot(
                state=state,
                merged=merged,
                labels=labels,
                checks_conclusion=conclusion,
                checks_settled=settled,
                head_sha=sha,
                review_ids=tuple(sorted(review_map)),
                reviews=review_map,
            ),
            self._encode_etags(new_etags),
        )


def _settle(runs: Mapping[str, Any], statuses: Mapping[str, Any]) -> tuple[bool, str | None]:
    """Whether the checks on a commit are settled, and the verdict if so."""
    run_list = runs.get("check_runs") or []
    status_list = statuses.get("statuses") or []
    status_total = int(statuses.get("total_count") or len(status_list) or 0)
    if not run_list and not status_total:
        return False, None
    if any(run.get("status") != "completed" for run in run_list):
        return False, None
    if any(item.get("state") == "pending" for item in status_list):
        return False, None
    if status_list and status_total > len(status_list):
        return False, None
    if status_total and statuses.get("state") == "pending":
        return False, None
    failing = (
        any(run.get("conclusion") in _FAILING for run in run_list)
        or any(item.get("state") in ("failure", "error") for item in status_list)
        or statuses.get("state") in ("failure", "error")
    )
    return True, "failure" if failing else "success"


def parse_pr_url(url: str) -> ParsedPullRequest | None:
    """Parse a PR URL (github.com or Enterprise), or ``None``."""
    return _GITHUB.parse_pr_url(url, EnvInstances())


# ── configuration ───────────────────────────────────────────────────────


def open_store(conversation_store: object) -> PrWatchStore | None:
    """The watch store beside the session metadata, or ``None`` without a SQL backend."""
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    try:
        return PrWatchStore(location)
    except Exception:
        _logger.warning("PR watch storage is unavailable", exc_info=True)
        return None


def configure(
    conversation_store: ConversationStore | None,
    post_on_idle: PostMessage | None,
    *,
    fetcher: PrStateFetcher | None = None,
    store: PrWatchStore | None = None,
) -> None:
    """
    Wire the stores and the message poster; ``None`` conversation store disables delivery.

    :param conversation_store: The server's conversation store.
    :param post_on_idle: Posts text into a session with ``delivery="queue_on_idle"``.
    :param fetcher: PR state reader; defaults to the GitHub REST fetcher.
    :param store: Watch store; defaults to one beside the session metadata.
    """
    global _store, _conversation_store, _post_on_idle, _fetcher
    _conversation_store = conversation_store
    _post_on_idle = post_on_idle
    _fetcher = fetcher or GitHubFetcher()
    _store = store or (open_store(conversation_store) if conversation_store else None)
    _inflight.clear()


def set_loop(loop: asyncio.AbstractEventLoop | None) -> None:
    """Remember the server loop so worker threads can hand observations to it."""
    global _loop
    _loop = loop


def get_store() -> PrWatchStore | None:
    """The configured watch store, or ``None``."""
    return _store


def poll_interval_s() -> float:
    """Seconds between polls, from ``OMNIGENT_PR_WATCH_POLL_S``."""
    try:
        return max(5.0, float(os.environ.get("OMNIGENT_PR_WATCH_POLL_S", _DEFAULT_POLL_S)))
    except ValueError:
        return _DEFAULT_POLL_S


# ── observation ─────────────────────────────────────────────────────────


async def observe_snapshot(pr_url: str, snapshot: PrSnapshot, etag: str | None = None) -> int:
    """
    Diff a fresh snapshot of ``pr_url`` against each watch in this workspace.

    :returns: Number of new wakes recorded.
    """
    store = _store
    if store is None:
        return 0
    watches = await asyncio.to_thread(store.list_watches_for_pr, pr_url)
    recorded = 0
    for watch in watches:
        prev = PrSnapshot.from_dict(watch.last_snapshot) if watch.last_snapshot else None
        transitions, advanced = advance_snapshot(prev, snapshot)
        recorded += await _apply(watch, transitions, advanced, etag)
    return recorded


async def observe_transitions(
    pr_url: str,
    transitions: list[Transition],
    *,
    patch: Callable[[PrSnapshot], PrSnapshot] | None = None,
    all_workspaces: bool = False,
) -> int:
    """
    Apply transitions a webhook or runner report named directly.

    :param patch: Updates a watch's stored snapshot, when it has one.
    :param all_workspaces: Match watches across all workspaces (used by
        unauthenticated webhooks that carry no workspace context).
    :returns: Number of new wakes recorded.
    """

    def build(prev: PrSnapshot | None) -> tuple[list[Transition], PrSnapshot | None]:
        return transitions, patch(prev) if patch is not None and prev is not None else None

    return await observe_with(pr_url, build, all_workspaces=all_workspaces)


async def observe_with(
    pr_url: str,
    build: Callable[[PrSnapshot | None], tuple[list[Transition], PrSnapshot | None]],
    *,
    all_workspaces: bool = False,
) -> int:
    """
    Apply what ``build`` derives from each watch's stored snapshot (``None`` before a baseline).

    :returns: Number of new wakes recorded.
    """
    store = _store
    if store is None:
        return 0
    watches = await asyncio.to_thread(
        store.list_watches_for_pr, pr_url, all_workspaces=all_workspaces
    )
    recorded = 0
    for watch in watches:
        prev = PrSnapshot.from_dict(watch.last_snapshot) if watch.last_snapshot else None
        transitions, snapshot = build(prev)
        with workspace_scope(watch.workspace_id):
            recorded += await _apply(watch, transitions, snapshot, None)
    return recorded


async def _apply(
    watch: PrWatch,
    transitions: list[Transition],
    snapshot: PrSnapshot | None,
    etag: str | None,
) -> int:
    store = _store
    assert store is not None
    recorded = 0
    for transition in transitions:
        if not _wanted(watch, transition):
            continue
        payload = {
            "type": "pr.watch.event",
            "conversation_id": watch.session_id,
            "pr_url": watch.pr_url,
            "repository": watch.repository,
            "number": watch.pr_number,
            "event": transition.event_type,
            "event_key": transition.event_key,
            "details": transition.details,
        }
        fresh = await asyncio.to_thread(
            store.record_delivery,
            watch.session_id,
            watch.pr_url,
            event_key=transition.event_key,
            event_type=transition.event_type,
            payload=payload,
            message_text=wake_text(watch, transition),
        )
        if not fresh:
            continue
        recorded += 1
        session_stream.publish(watch.session_id, payload)
    terminal = any(t.event_type in _TERMINAL for t in transitions)
    if terminal:
        await asyncio.to_thread(
            store.delete_watch, watch.session_id, watch.pr_url, drop_pending=False
        )
    elif snapshot is not None:
        await asyncio.to_thread(
            store.update_watch_snapshot,
            watch.session_id,
            watch.pr_url,
            snapshot=snapshot.to_dict(),
            etag=etag,
        )
    if recorded:
        await _deliver_pending(watch.session_id, watch.pr_url)
    return recorded


# ── delivery ────────────────────────────────────────────────────────────


async def _deliver_pending(session_id: str, pr_url: str) -> None:
    store = _store
    if store is None:
        return
    rows = await asyncio.to_thread(store.list_deliveries, session_id, state="pending")
    for row in rows:
        if row.pr_url == pr_url:
            await _deliver(row)


async def _deliver(delivery: PrWatchDelivery) -> None:
    """Claim one pending delivery and post it, or reschedule it. Never raises.

    The claim is an atomic lease in the database, so a row another attempt holds,
    or one an unwatch dropped after this batch was read, is skipped. A post that
    succeeds but whose settle fails keeps the lease, so a retry waits it out
    instead of posting twice.
    """
    store, conversations, post = _store, _conversation_store, _post_on_idle
    if store is None or conversations is None:
        return
    key = (delivery.workspace_id, delivery.session_id, delivery.pr_url, delivery.event_key)
    if key in _inflight:
        return
    _inflight.add(key)
    try:
        with workspace_scope(delivery.workspace_id):
            sid, url, event_key = delivery.session_id, delivery.pr_url, delivery.event_key
            now = int(time.time())
            lease_until = now + _LEASE_S
            try:
                claimed = await asyncio.to_thread(
                    store.claim_delivery, sid, url, event_key, now=now, lease_until=lease_until
                )
            except Exception:
                _logger.warning("Could not claim a PR wake for %s", sid, exc_info=True)
                return
            if not claimed:
                return
            try:
                conv = await asyncio.to_thread(conversations.get_conversation, sid)
                if conv is None or conv.archived:
                    await asyncio.to_thread(store.mark_delivery_dropped, sid, url, event_key)
                    return
                if post is None:
                    raise RuntimeError("PR watch delivery is not configured")
                from omnigent.server.session_subscriptions import _owner

                owner = await asyncio.to_thread(_owner, conversations, conv)
                # Explicit unwatch/archive/delete marks pending rows dropped, whereas
                # terminal cleanup leaves co-event rows pending; checking our lease
                # distinguishes cancellation from terminal cleanup.
                if not await asyncio.to_thread(
                    store.is_delivery_still_claimed, sid, url, event_key, lease_until=lease_until
                ):
                    return
                stable_id = delivery.message_stable_id or delivery_stable_id(
                    delivery.workspace_id, sid, url, event_key
                )
                if await asyncio.to_thread(conversations.get_item, sid, stable_id) is not None:
                    await asyncio.to_thread(store.mark_delivery_delivered, sid, url, event_key)
                    return
                await _invoke_poster(post, sid, owner, delivery.message_text, stable_id)
            except Exception:
                _logger.warning(
                    "Could not deliver a PR wake to %s (attempt %d)",
                    delivery.session_id,
                    delivery.attempts + 1,
                    exc_info=True,
                )
                due = int(time.time()) + min(
                    _RETRY_BASE_S * 2 ** min(delivery.attempts, 16), _RETRY_CAP_S
                )
                try:
                    await asyncio.to_thread(
                        store.reschedule_delivery, sid, url, event_key, due_at=due
                    )
                except Exception:
                    _logger.warning("Could not reschedule a PR wake", exc_info=True)
                return
            try:
                await asyncio.to_thread(store.mark_delivery_delivered, sid, url, event_key)
            except Exception:
                # The lease stays held until it expires, so a retry does not post it again.
                _logger.warning("Could not settle a PR wake", exc_info=True)
    finally:
        _inflight.discard(key)


async def retry_due_deliveries() -> int:
    """Post pending wakes that are due. Never raises.

    :returns: Number of deliveries attempted.
    """
    store = _store
    if store is None:
        return 0
    try:
        batch = await asyncio.to_thread(store.list_due_deliveries, limit=_DUE_BATCH)
        for delivery in batch:
            await _deliver(delivery)
        return len(batch)
    except Exception:
        _logger.warning("PR wake retry sweep failed", exc_info=True)
        return 0


async def prune_settled_deliveries() -> int:
    """Delete settled outbox rows past their retention. Never raises."""
    store = _store
    if store is None:
        return 0
    try:
        return await asyncio.to_thread(
            store.prune_settled_deliveries, older_than=int(time.time()) - _SETTLED_RETENTION_S
        )
    except Exception:
        _logger.warning("PR wake prune failed", exc_info=True)
        return 0


async def cleanup_session(session_id: str) -> int:
    """Drop a session's watches and its pending wakes. Never raises.

    :returns: Number of watches removed.
    """
    store = _store
    if store is None:
        return 0
    try:
        return await asyncio.to_thread(store.delete_watches_for_session, session_id)
    except Exception:
        _logger.warning("Could not drop PR watches of %s", session_id, exc_info=True)
        return 0


# ── polling ─────────────────────────────────────────────────────────────


async def _fetch(
    fetcher: PrStateFetcher,
    parsed: ParsedPullRequest,
    etag: str | None,
    prev: PrSnapshot | None,
    wanted_events: frozenset[str] | None,
) -> NotModified | Fetched:
    if isinstance(fetcher, GitHubFetcher):
        return await fetcher.fetch(parsed, etag, prev=prev, wanted_events=wanted_events)
    return await fetcher.fetch(parsed, etag)


async def _poll_group(
    fetcher: PrStateFetcher,
    workspace_id: int,
    pr_url: str,
    group: list[PrWatch],
    *,
    conditional: bool = True,
) -> int:
    """Fetch one PR once for every session in a workspace that watches it. Never raises."""
    parsed = parse_pr_url(pr_url)
    if parsed is None:
        return 0
    etags = {w.etag for w in group}
    all_have_baseline = all(w.last_snapshot for w in group)
    same_baseline = (
        all_have_baseline
        and len({json.dumps(w.last_snapshot, sort_keys=True) for w in group}) == 1
    )
    etag = next(iter(etags)) if conditional and len(etags) == 1 and same_baseline else None
    prev_snapshot = (
        PrSnapshot.from_dict(group[0].last_snapshot)
        if etag is not None and group[0].last_snapshot
        else None
    )
    wanted_events = frozenset(e for w in group for e in w.events)
    try:
        result = await _fetch(fetcher, parsed, etag, prev_snapshot, wanted_events)
        if isinstance(result, NotModified):
            return 0
        with workspace_scope(workspace_id):
            return await observe_snapshot(pr_url, result.snapshot, result.etag)
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.warning("Could not poll PR watch %s", pr_url, exc_info=True)
        return 0


async def poll_once() -> int:
    """
    Fetch every watched PR once and apply what changed. Never raises.

    A PR watched by several sessions is fetched once. A stored ETag is sent
    only when every watcher already has a baseline it describes.

    :returns: Number of new wakes recorded.
    """
    store, fetcher = _store, _fetcher
    if store is None or fetcher is None:
        return 0
    try:
        watches = await asyncio.to_thread(store.list_all_active_watches, all_workspaces=True)
    except Exception:
        _logger.warning("Could not list PR watches", exc_info=True)
        return 0
    groups: dict[tuple[int, str], list[PrWatch]] = {}
    for watch in watches:
        groups.setdefault((watch.workspace_id, watch.pr_url), []).append(watch)
    limit = asyncio.Semaphore(_FETCH_CONCURRENCY)

    async def poll(workspace_id: int, pr_url: str, group: list[PrWatch]) -> int:
        async with limit:
            return await _poll_group(fetcher, workspace_id, pr_url, group)

    counts = await asyncio.gather(*(poll(ws, url, grp) for (ws, url), grp in groups.items()))
    return sum(counts)


async def poll_pr_url(pr_url: str, *, only_sha: str | None = None) -> int:
    """
    Re-read one PR now, unconditionally, for every watcher in every workspace. Never raises.

    :param only_sha: When given, watchers whose known head commit differs are
        left out: an event for an older commit says nothing about the current one.
    :returns: Number of new wakes recorded.
    """
    store, fetcher = _store, _fetcher
    if store is None or fetcher is None:
        return 0
    try:
        watches = await asyncio.to_thread(store.list_watches_for_pr, pr_url, all_workspaces=True)
    except Exception:
        _logger.warning("Could not list PR watches", exc_info=True)
        return 0
    groups: dict[int, list[PrWatch]] = {}
    for watch in watches:
        known = (watch.last_snapshot or {}).get("head_sha")
        if only_sha is not None and known and known != only_sha:
            continue
        groups.setdefault(watch.workspace_id, []).append(watch)
    counts = [
        await _poll_group(fetcher, ws, pr_url, group, conditional=False)
        for ws, group in groups.items()
    ]
    return sum(counts)


async def seed_baseline(watch: PrWatch) -> bool:
    """
    Record a new watch's current PR state, so the first poll diffs against it.

    A PR already merged or closed settles at once. Returns ``True`` once a
    baseline (or terminal outcome) is captured, or ``False`` when the read
    fails or times out so registration can fail closed instead of silently
    absorbing events added after acknowledgement.
    """
    store, fetcher = _store, _fetcher
    parsed = parse_pr_url(watch.pr_url)
    if watch.last_snapshot is not None:
        return True
    if store is None or fetcher is None or parsed is None:
        return False
    try:
        result = await asyncio.wait_for(
            _fetch(fetcher, parsed, None, None, frozenset(watch.events)), _SEED_TIMEOUT_S
        )
        if isinstance(result, NotModified):
            return False
        with workspace_scope(watch.workspace_id):
            transitions, advanced = advance_snapshot(None, result.snapshot)
            await _apply(watch, transitions, advanced, result.etag)
        return True
    except asyncio.CancelledError:
        raise
    except Exception:
        _logger.warning("Could not read the baseline of PR watch %s", watch.pr_url, exc_info=True)
        return False


async def run_loop() -> None:
    """Poll watched PRs and retry due wakes, forever."""
    await asyncio.sleep(_INITIAL_DELAY_S)
    last_poll = 0.0
    while True:
        try:
            await retry_due_deliveries()
            if time.monotonic() - last_poll >= poll_interval_s():
                last_poll = time.monotonic()
                await poll_once()
                await prune_settled_deliveries()
        except asyncio.CancelledError:
            raise
        except Exception:
            _logger.warning("PR watch maintenance failed", exc_info=True)
        await asyncio.sleep(min(poll_interval_s(), 15.0))


# ── runner-reported states ──────────────────────────────────────────────


def note_pr_state(pr_url: str, state: str) -> None:
    """Feed a host-reported PR state in from any thread. Never raises."""
    if state not in ("MERGED", "CLOSED") or _store is None or _loop is None:
        return
    transition = _MERGED if state == "MERGED" else _CLOSED
    workspace_id = current_workspace_id()

    async def run() -> None:
        with workspace_scope(workspace_id):
            await observe_transitions(pr_url, [transition], patch=lambda s: _with_state(s, state))

    try:
        loop = _loop
        if loop.is_closed():
            return
        asyncio.run_coroutine_threadsafe(run(), loop)
    except Exception:
        _logger.warning("Could not hand a PR state to the watches", exc_info=True)


def _with_state(snapshot: PrSnapshot, state: str) -> PrSnapshot:
    return replace(snapshot, state=state, merged=state == "MERGED")


# ── webhooks ────────────────────────────────────────────────────────────


def _html_url(host_url: str | None, repository: str, number: int) -> str | None:
    if not host_url or not repository or not number:
        return None
    parsed = parse_pr_url(f"{host_url.rstrip('/')}/{repository}/pull/{number}")
    return parsed.url if parsed else None


async def ingest_webhook_event(event: str, payload: Mapping[str, Any]) -> int:
    """
    Turn a GitHub webhook into wakes.

    ``pull_request`` (``labeled``, ``closed``) and ``pull_request_review``
    (``submitted``) name their transition directly. ``check_suite`` (``completed``) and
    ``status`` only say that checks moved: the PR is re-read in full, since one suite or
    status context says nothing about the other checks on the current head.

    :returns: Number of new wakes recorded.
    """
    action = payload.get("action")
    repo = payload.get("repository") or {}
    repository = str(repo.get("full_name") or "").lower()
    base_url = _origin(str(repo.get("html_url") or ""))
    recorded = 0
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        url = parse_pr_url(str(pr.get("html_url") or ""))
        if url is None:
            return 0
        if action == "labeled":
            label = (payload.get("label") or {}).get("name")
            head = (pr.get("head") or {}).get("sha")
            head_sha = head if isinstance(head, str) and head else None
            if isinstance(label, str) and label:
                recorded += await observe_with(
                    url.url,
                    lambda prev, n=label, h=head_sha: _labeled(prev, n, h),
                    all_workspaces=True,
                )
        elif action == "unlabeled":
            label = (payload.get("label") or {}).get("name")
            if isinstance(label, str) and label:
                await observe_with(
                    url.url,
                    lambda prev, n=label: _unlabeled(prev, n),
                    all_workspaces=True,
                )
        elif action == "closed":
            merged = bool(pr.get("merged"))
            recorded += await observe_transitions(
                url.url,
                [_MERGED if merged else _CLOSED],
                patch=lambda s, m=merged: _with_state(s, "MERGED" if m else "CLOSED"),
                all_workspaces=True,
            )
    elif event == "pull_request_review" and action == "submitted":
        review = payload.get("review") or {}
        pr = payload.get("pull_request") or {}
        url = parse_pr_url(str(pr.get("html_url") or ""))
        if url is None or review.get("id") is None:
            return 0
        rid = str(review["id"])
        who = (review.get("user") or {}).get("login", "someone")
        text = f"{who} {str(review.get('state', '')).upper()}".strip()
        recorded += await observe_transitions(
            url.url,
            [_review_transition(rid, text)],
            patch=lambda s: _with_review(s, rid, text),
            all_workspaces=True,
        )
    elif event == "check_suite" and action == "completed":
        suite = payload.get("check_suite") or {}
        sha = suite.get("head_sha")
        if not isinstance(sha, str) or not sha:
            return 0
        for item in suite.get("pull_requests") or ():
            number = item.get("number")
            url_text = _html_url(base_url, repository, number) if isinstance(number, int) else None
            if url_text:
                recorded += await poll_pr_url(url_text, only_sha=sha)
    elif event == "status":
        sha = payload.get("sha")
        if not isinstance(sha, str) or not sha or _store is None:
            return 0
        watches = await asyncio.to_thread(_store.list_all_active_watches, all_workspaces=True)
        urls = sorted(
            {
                w.pr_url
                for w in watches
                if w.repository == repository and (w.last_snapshot or {}).get("head_sha") == sha
            }
        )
        for url_text in urls:
            recorded += await poll_pr_url(url_text, only_sha=sha)
    return recorded


def _labeled(
    prev: PrSnapshot | None, label: str, head_sha: str | None
) -> tuple[list[Transition], PrSnapshot | None]:
    """The wake and the next snapshot for a ``labeled`` webhook."""
    if prev is None:
        return [_label_transition(label, head_sha)], None
    if label in prev.labels:
        return [], None
    new = replace(prev, labels=tuple(sorted({*prev.labels, label})), head_sha=prev.head_sha)
    transitions, advanced = advance_snapshot(prev, new)
    return transitions, advanced


def _unlabeled(prev: PrSnapshot | None, label: str) -> tuple[list[Transition], PrSnapshot | None]:
    """Remove *label* from the stored snapshot while preserving its epoch counter."""
    if prev is None or label not in prev.labels:
        return [], None
    return [], replace(prev, labels=tuple(item for item in prev.labels if item != label))


def _origin(url: str) -> str | None:
    parsed = parse_pr_url(f"{url.rstrip('/')}/pull/1") if url else None
    return f"https://{parsed.host}" if parsed else None


def _with_review(s: PrSnapshot, review_id: str, text: str) -> PrSnapshot:
    return replace(
        s,
        review_ids=tuple(sorted({*s.review_ids, review_id})),
        reviews={**s.reviews, review_id: text},
    )
