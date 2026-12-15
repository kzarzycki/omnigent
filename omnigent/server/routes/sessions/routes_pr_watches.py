"""PR watch routes and the GitHub webhook that feeds them."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os

from fastapi import APIRouter, Query, Request
from fastapi.responses import JSONResponse, Response

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server import pr_watches
from omnigent.server import session_pull_requests as server_prs
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ, AuthProvider
from omnigent.server.routes._auth_helpers import require_access as _require_access
from omnigent.server.routes._auth_helpers import require_user as _require_user
from omnigent.server.routes._errors import session_not_found as _session_not_found
from omnigent.server.schemas import (
    PrWatchCreateRequest,
    PrWatchListResponse,
    PrWatchResponse,
)
from omnigent.stores import ConversationStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.pr_watch_store import (
    MAX_PR_WATCHES_PER_SESSION,
    PrWatch,
    PrWatchLimitError,
)

_logger = logging.getLogger(__name__)

WEBHOOK_SECRET_ENV = "OMNIGENT_GITHUB_WEBHOOK_SECRET"  # pragma: allowlist secret
_MAX_WEBHOOK_BYTES = 5 * 1024 * 1024


def _response(watch: PrWatch) -> PrWatchResponse:
    return PrWatchResponse(
        session_id=watch.session_id,
        pr_url=watch.pr_url,
        provider=watch.provider,
        repository=watch.repository,
        number=watch.pr_number,
        events=watch.events,
        label=watch.label_filter,
        created_at=watch.created_at,
    )


def register_pr_watch_routes(
    router: APIRouter,
    *,
    conversation_store: ConversationStore,
    auth_provider: AuthProvider | None = None,
    permission_store: PermissionStore | None = None,
) -> None:
    """Register the session PR watch routes on router."""

    def _store():
        store = pr_watches.get_store()
        if store is None:
            raise OmnigentError(
                "PR watches need a SQL storage backend.", code=ErrorCode.INVALID_INPUT
            )
        return store

    async def _vouch_for(session_id: str, pr_url: str) -> None:
        """Refuse a PR the session's synced linked-PR list does not hold."""
        pr_store = server_prs.open_store(conversation_store)
        if pr_store is None:
            return
        try:
            stored = await asyncio.to_thread(pr_store.read, session_id)
        except Exception:  # Storage trouble must not block watching.
            _logger.warning("Could not read session pull requests", exc_info=True)
            return
        try:
            server_prs.vouch(stored, pr_url)
        except server_prs.NotAssociatedError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.FORBIDDEN) from None

    async def _live_session(session_id: str) -> None:
        conv = await asyncio.to_thread(conversation_store.get_conversation, session_id)
        if conv is None:
            raise _session_not_found()
        if conv.archived:
            raise OmnigentError(f"Session {session_id!r} is archived.", code=ErrorCode.CONFLICT)

    @router.post("/sessions/{session_id}/pr-watches", response_model=PrWatchResponse)
    async def create_pr_watch(
        request: Request, session_id: str, body: PrWatchCreateRequest
    ) -> PrWatchResponse | JSONResponse:
        """
        Watch a pull request: wake this session when it changes in a watched way.

        Creating the same watch again updates its events. Requires edit access.

        :raises OmnigentError: 400 for a bad URL, event list or label, 404 for an
            unknown session, 409 for an archived session or when the session
            already holds the most watches one session can.
        """
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        parsed = pr_watches.parse_pr_url(body.pr_url)
        if parsed is None:
            raise OmnigentError(
                "pr_url must be a pull request URL like https://github.com/owner/repo/pull/1.",
                code=ErrorCode.INVALID_INPUT,
            )
        if parsed.host not in pr_watches.allowed_github_hosts():
            raise OmnigentError(
                f"{parsed.host!r} is not a configured GitHub host; github.com and hosts in "
                "OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS can be watched.",
                code=ErrorCode.INVALID_INPUT,
            )
        unknown = sorted(set(body.events) - set(pr_watches.PR_WATCH_EVENTS))
        if unknown:
            raise OmnigentError(
                f"Unknown events {unknown}; expected some of {list(pr_watches.PR_WATCH_EVENTS)}.",
                code=ErrorCode.INVALID_INPUT,
            )
        events = [e for e in pr_watches.PR_WATCH_EVENTS if e in body.events]
        label = body.label.strip() if body.label is not None else None
        if body.label is not None and not label:
            raise OmnigentError("label must not be empty.", code=ErrorCode.INVALID_INPUT)
        if label is not None and "label_added" not in events:
            raise OmnigentError(
                "label is only allowed with the label_added event.",
                code=ErrorCode.INVALID_INPUT,
            )
        await _live_session(session_id)
        await _vouch_for(session_id, parsed.url)
        existing = await asyncio.to_thread(_store().get_watch, session_id, parsed.url)
        try:
            watch = await asyncio.to_thread(
                _store().upsert_watch,
                session_id,
                parsed.url,
                provider=parsed.provider,
                repository=parsed.repository,
                pr_number=parsed.number,
                events=events,
                label_filter=label,
            )
        except PrWatchLimitError:
            raise OmnigentError(
                f"Session {session_id!r} already watches {MAX_PR_WATCHES_PER_SESSION} pull "
                "requests, the most one session can; unwatch one first.",
                code=ErrorCode.CONFLICT,
            ) from None
        if watch.last_snapshot is None:
            seeded = await pr_watches.seed_baseline(watch)
            if not seeded:
                if existing is None:
                    await asyncio.to_thread(_store().delete_watch, session_id, parsed.url)
                return JSONResponse(
                    {
                        "error": {
                            "code": "upstream_unavailable",
                            "message": (
                                "Could not read the pull request's current state to establish "
                                "a watch baseline."
                            ),
                        }
                    },
                    status_code=503,
                )
        return _response(watch)

    @router.delete("/sessions/{session_id}/pr-watches", status_code=204)
    async def delete_pr_watch(
        request: Request, session_id: str, pr_url: str = Query(min_length=1)
    ) -> Response:
        """Stop watching a pull request. Idempotent. Requires edit access."""
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_EDIT, permission_store, conversation_store
        )
        parsed = pr_watches.parse_pr_url(pr_url)
        await asyncio.to_thread(
            _store().delete_watch, session_id, parsed.url if parsed else pr_url
        )
        return Response(status_code=204)

    @router.get("/sessions/{session_id}/pr-watches")
    async def list_pr_watches(
        request: Request,
        session_id: str,
        after: str | None = Query(default=None, description="Previous page's ``last_id``."),
        limit: int = Query(default=100, ge=1, le=100),
    ) -> PrWatchListResponse:
        """List one page of this session's PR watches, by PR URL. Requires read access."""
        user_id = _require_user(request, auth_provider)
        await _require_access(
            user_id, session_id, LEVEL_READ, permission_store, conversation_store
        )
        rows = await asyncio.to_thread(
            _store().list_watches, session_id, limit=limit + 1, after=after
        )
        page = rows[:limit]
        return PrWatchListResponse(
            data=[_response(w) for w in page],
            first_id=page[0].pr_url if page else None,
            last_id=page[-1].pr_url if page else None,
            has_more=len(rows) > limit,
        )


def create_github_webhook_router() -> APIRouter:
    """Router for ``POST /v1/webhooks/github``, which fails closed without a secret."""
    router = APIRouter(prefix="/v1", tags=["webhooks"])

    @router.post("/webhooks/github")
    async def github_webhook(request: Request) -> Response:
        """
        Receive a signed GitHub webhook and wake the sessions watching its PR.

        Needs ``OMNIGENT_GITHUB_WEBHOOK_SECRET``: 404 without one, 401 for a
        missing or wrong ``X-Hub-Signature-256``.
        """
        secret = os.environ.get(WEBHOOK_SECRET_ENV, "")
        if not secret:
            return JSONResponse({"error": "not found"}, status_code=404)
        raw = await request.body()
        if len(raw) > _MAX_WEBHOOK_BYTES:
            return JSONResponse({"error": "payload too large"}, status_code=413)
        sent = request.headers.get("X-Hub-Signature-256", "")
        expected = "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not sent or not hmac.compare_digest(sent, expected):
            return JSONResponse({"error": "invalid signature"}, status_code=401)
        try:
            payload = json.loads(raw)
        except ValueError:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        if not isinstance(payload, dict):
            return JSONResponse({"error": "invalid JSON"}, status_code=400)
        event = request.headers.get("X-GitHub-Event", "")
        recorded = await pr_watches.ingest_webhook_event(event, payload)
        return JSONResponse({"recorded": recorded})

    return router
