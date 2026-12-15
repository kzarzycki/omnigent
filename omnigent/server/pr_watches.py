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
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

import httpx

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.git_providers import ParsedPullRequest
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

PostMessage = Callable[[str, str | None, str], Awaitable[object]]

_RETRY_BASE_S = 1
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
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PrSnapshot:
        """Rebuild a snapshot from its stored form."""
        reviews = data.get("reviews")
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


def diff(prev: PrSnapshot | None, new: PrSnapshot) -> list[Transition]:
    """The transitions from ``prev`` to ``new``.

    With no previous snapshot only terminal state counts: history is the
    baseline, not news.
    """
    found: list[Transition] = []
    if prev is not None:
        if new.checks_settled and new.checks_conclusion and new.head_sha:
            was = (prev.head_sha, prev.checks_settled, prev.checks_conclusion)
            if was != (new.head_sha, True, new.checks_conclusion):
                found.append(
                    _checks_transition(new.head_sha, new.checks_conclusion),
                )
        for label in sorted(set(new.labels) - set(prev.labels)):
            found.append(_label_transition(label, new.head_sha))
        for review_id in sorted(set(new.review_ids) - set(prev.review_ids)):
            found.append(_review_transition(review_id, new.reviews.get(review_id, "")))
    if new.is_merged and not (prev is not None and prev.is_merged):
        found.append(_MERGED)
    elif new.is_closed_unmerged and not (prev is not None and prev.state == "CLOSED"):
        found.append(_CLOSED)
    return found


_MERGED = Transition("merged", "merged", "merged", {})
_CLOSED = Transition("closed", "closed", "closed without merging", {})


def _checks_transition(head_sha: str, conclusion: str) -> Transition:
    return Transition(
        "checks_settled",
        f"checks_settled:{head_sha}:{conclusion}",
        f"checks {conclusion}",
        {"head_sha": head_sha, "conclusion": conclusion},
    )


def _label_transition(label: str, head_sha: str | None = None) -> Transition:
    key = f"label_added:{label}:{head_sha}" if head_sha else f"label_added:{label}"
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


class GitHubFetcher:
    """Fetches PR state from the GitHub REST API (github.com or Enterprise)."""

    def __init__(
        self,
        token: str | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        """
        :param token: API token; defaults to ``OMNIGENT_GITHUB_TOKEN``,
            ``GITHUB_TOKEN`` or ``GH_TOKEN``. Unauthenticated reads are rate limited.
        :param transport: Optional httpx transport (used in tests).
        """
        self._token = token
        self._transport = transport

    def _headers(self) -> dict[str, str]:
        token = self._token or next(
            (
                value
                for name in ("OMNIGENT_GITHUB_TOKEN", "GITHUB_TOKEN", "GH_TOKEN")
                if (value := os.environ.get(name))
            ),
            None,
        )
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
        with their own ``If-None-Match`` ETags even on a PR 304.
        """
        base = f"{self._api(pr.host)}/repos/{pr.repository}"
        headers = self._headers()
        etags = self._parse_etags(etag)
        new_etags = dict(etags)
        want_checks = wanted_events is None or "checks_settled" in wanted_events
        want_reviews = wanted_events is None or "review_submitted" in wanted_events

        async with httpx.AsyncClient(
            timeout=20.0, headers=headers, transport=self._transport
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

            # Checks: send conditional ETags when the head SHA matches prev.
            checks_changed = False
            settled = prev.checks_settled if prev is not None and sha == prev.head_sha else False
            conclusion = (
                prev.checks_conclusion if prev is not None and sha == prev.head_sha else None
            )
            if sha and want_checks:
                same_sha = prev is not None and prev.head_sha == sha
                runs_hdr = (
                    {"If-None-Match": etags["runs"]} if same_sha and etags.get("runs") else {}
                )
                status_hdr = (
                    {"If-None-Match": etags["status"]} if same_sha and etags.get("status") else {}
                )
                runs = await client.get(
                    f"{base}/commits/{sha}/check-runs?per_page=100", headers=runs_hdr
                )
                statuses = await client.get(f"{base}/commits/{sha}/status", headers=status_hdr)
                if runs.status_code == 200 or statuses.status_code == 200:
                    checks_changed = True
                    if runs.status_code == 304:
                        runs = await client.get(f"{base}/commits/{sha}/check-runs?per_page=100")
                    if statuses.status_code == 304:
                        statuses = await client.get(f"{base}/commits/{sha}/status")
                    if runs_etag := runs.headers.get("ETag"):
                        new_etags["runs"] = runs_etag
                    if status_etag := statuses.headers.get("ETag"):
                        new_etags["status"] = status_etag
                    settled, conclusion = _settle(
                        runs.json() if runs.status_code == 200 else {},
                        statuses.json() if statuses.status_code == 200 else {},
                    )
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
                reviews = await client.get(
                    f"{base}/pulls/{pr.number}/reviews?per_page=100", headers=rev_hdr
                )
                if reviews.status_code == 200:
                    reviews_changed = True
                    if rev_etag := reviews.headers.get("ETag"):
                        new_etags["reviews"] = rev_etag
                    review_map = {
                        str(item["id"]): f"{(item.get('user') or {}).get('login', 'someone')} "
                        f"{item.get('state', '')}".strip()
                        for item in reviews.json()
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
    status_total = int(statuses.get("total_count") or 0)
    if not run_list and not status_total:
        return False, None
    if any(run.get("status") != "completed" for run in run_list):
        return False, None
    if status_total and statuses.get("state") == "pending":
        return False, None
    failing = any(run.get("conclusion") in _FAILING for run in run_list) or statuses.get(
        "state"
    ) in ("failure", "error")
    return True, "failure" if failing else "success"


def parse_pr_url(url: str) -> ParsedPullRequest | None:
    """Parse a PR URL (github.com or Enterprise), or ``None``."""
    return _GITHUB.parse_pr_url(url, _NoInstances())


class _NoInstances:
    def hosts_for(self, provider_id: str) -> frozenset[str]:  # noqa: ARG002
        return frozenset()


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
        recorded += await _apply(watch, diff(prev, snapshot), snapshot, etag)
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
    store = _store
    if store is None:
        return 0
    watches = await asyncio.to_thread(
        store.list_watches_for_pr, pr_url, all_workspaces=all_workspaces
    )
    recorded = 0
    for watch in watches:
        snapshot = None
        if patch is not None and watch.last_snapshot:
            snapshot = patch(PrSnapshot.from_dict(watch.last_snapshot))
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
    """Post one pending delivery, or reschedule it. Never raises."""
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
            try:
                conv = await asyncio.to_thread(conversations.get_conversation, sid)
                if conv is None or conv.archived:
                    await asyncio.to_thread(store.mark_delivery_dropped, sid, url, event_key)
                    return
                if post is None:
                    raise RuntimeError("PR watch delivery is not configured")
                from omnigent.server.session_subscriptions import _owner

                owner = await asyncio.to_thread(_owner, conversations, conv)
                await post(sid, owner, delivery.message_text)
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
            parsed = parse_pr_url(pr_url)
            if parsed is None:
                return 0
            etags = {w.etag for w in group}
            all_have_baseline = all(w.last_snapshot for w in group)
            same_baseline = (
                all_have_baseline
                and len({json.dumps(w.last_snapshot, sort_keys=True) for w in group}) == 1
            )
            etag = next(iter(etags)) if len(etags) == 1 and same_baseline else None
            prev_snapshot = (
                PrSnapshot.from_dict(group[0].last_snapshot)
                if etag is not None and group[0].last_snapshot
                else None
            )
            wanted_events = frozenset(e for w in group for e in w.events)
            try:
                if isinstance(fetcher, GitHubFetcher):
                    result = await fetcher.fetch(
                        parsed, etag, prev=prev_snapshot, wanted_events=wanted_events
                    )
                else:
                    result = await fetcher.fetch(parsed, etag)
                if isinstance(result, NotModified):
                    return 0
                with workspace_scope(workspace_id):
                    return await observe_snapshot(pr_url, result.snapshot, result.etag)
            except asyncio.CancelledError:
                raise
            except Exception:
                _logger.warning("Could not poll PR watch %s", pr_url, exc_info=True)
                return 0

    counts = await asyncio.gather(*(poll(ws, url, grp) for (ws, url), grp in groups.items()))
    return sum(counts)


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
    return PrSnapshot(
        state=state,
        merged=state == "MERGED",
        labels=snapshot.labels,
        checks_conclusion=snapshot.checks_conclusion,
        checks_settled=snapshot.checks_settled,
        head_sha=snapshot.head_sha,
        review_ids=snapshot.review_ids,
        reviews=snapshot.reviews,
    )


# ── webhooks ────────────────────────────────────────────────────────────


def _html_url(host_url: str | None, repository: str, number: int) -> str | None:
    if not host_url or not repository or not number:
        return None
    parsed = parse_pr_url(f"{host_url.rstrip('/')}/{repository}/pull/{number}")
    return parsed.url if parsed else None


async def ingest_webhook_event(event: str, payload: Mapping[str, Any]) -> int:
    """
    Turn a GitHub webhook into generic transitions and apply them.

    Handles ``pull_request`` (``labeled``, ``closed``), ``pull_request_review``
    (``submitted``), ``check_suite`` (``completed``) and ``status``.

    :returns: Number of new wakes recorded.
    """
    action = payload.get("action")
    repo = payload.get("repository") or {}
    repository = str(repo.get("full_name") or "").lower()
    base_url = _origin(str(repo.get("html_url") or ""))
    pulls: list[tuple[str, list[Transition], Callable[[PrSnapshot], PrSnapshot] | None]] = []
    if event == "pull_request":
        pr = payload.get("pull_request") or {}
        url = parse_pr_url(str(pr.get("html_url") or ""))
        if url is None:
            return 0
        if action == "labeled":
            label = (payload.get("label") or {}).get("name")
            head_sha = (pr.get("head") or {}).get("sha")
            head_sha_str = head_sha if isinstance(head_sha, str) and head_sha else None
            if isinstance(label, str) and label:
                added = _label_transition(label, head_sha_str)
                pulls.append(
                    (url.url, [added], lambda s, n=label: _with_labels(s, {*s.labels, n}))
                )
        elif action == "closed":
            merged = bool(pr.get("merged"))
            pulls.append(
                (
                    url.url,
                    [_MERGED if merged else _CLOSED],
                    lambda s, m=merged: _with_state(s, "MERGED" if m else "CLOSED"),
                )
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
        pulls.append(
            (url.url, [_review_transition(rid, text)], lambda s: _with_review(s, rid, text))
        )
    elif event == "check_suite" and action == "completed":
        suite = payload.get("check_suite") or {}
        sha, conclusion = suite.get("head_sha"), _verdict(suite.get("conclusion"))
        if not sha or conclusion is None:
            return 0
        for item in suite.get("pull_requests") or ():
            number = item.get("number")
            url_text = _html_url(base_url, repository, number) if isinstance(number, int) else None
            if url_text:
                pulls.append(
                    (
                        url_text,
                        [_checks_transition(sha, conclusion)],
                        lambda s, a=sha, c=conclusion: _with_checks(s, a, c),
                    )
                )
    elif event == "status":
        sha, conclusion = payload.get("sha"), _verdict(payload.get("state"))
        if not sha or conclusion is None or _store is None:
            return 0
        watches = await asyncio.to_thread(_store.list_all_active_watches, all_workspaces=True)
        for url_text in sorted(
            {
                w.pr_url
                for w in watches
                if w.repository == repository and (w.last_snapshot or {}).get("head_sha") == sha
            }
        ):
            pulls.append(
                (
                    url_text,
                    [_checks_transition(sha, conclusion)],
                    lambda s, a=sha, c=conclusion: _with_checks(s, a, c),
                )
            )
    recorded = 0
    for url_text, transitions, patch in pulls:
        recorded += await observe_transitions(
            url_text, transitions, patch=patch, all_workspaces=True
        )
    return recorded


def _origin(url: str) -> str | None:
    parsed = parse_pr_url(f"{url.rstrip('/')}/pull/1") if url else None
    return f"https://{parsed.host}" if parsed else None


def _verdict(value: object) -> str | None:
    """Map a conclusion or commit status to success/failure; ``None`` if unsettled."""
    if not isinstance(value, str) or value in ("pending", "queued", "in_progress", ""):
        return None
    return "failure" if value in _FAILING else "success"


def _with_labels(s: PrSnapshot, labels: set[str]) -> PrSnapshot:
    return PrSnapshot(
        s.state,
        s.merged,
        tuple(sorted(labels)),
        s.checks_conclusion,
        s.checks_settled,
        s.head_sha,
        s.review_ids,
        s.reviews,
    )


def _with_review(s: PrSnapshot, review_id: str, text: str) -> PrSnapshot:
    return PrSnapshot(
        s.state,
        s.merged,
        s.labels,
        s.checks_conclusion,
        s.checks_settled,
        s.head_sha,
        tuple(sorted({*s.review_ids, review_id})),
        {**s.reviews, review_id: text},
    )


def _with_checks(s: PrSnapshot, sha: str, conclusion: str) -> PrSnapshot:
    return PrSnapshot(s.state, s.merged, s.labels, conclusion, True, sha, s.review_ids, s.reviews)
