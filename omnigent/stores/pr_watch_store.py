"""Persistent store of linked-PR watches and their durable wake outbox.

A watch is a row ``(session, pr_url)`` naming the generic forge events the
session wants a wake for. Every wake goes through an outbox row whose primary key
includes the event key, so a repeated poll or a re-sent webhook is deduplicated
atomically by the database. Rows are workspace scoped; the background poller reads
across workspaces and acts on each row under its own workspace.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass
from typing import Any, cast

from sqlalchemy import CursorResult, delete, func, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.db_models import SqlPrWatch, SqlPrWatchDelivery, current_workspace_id
from omnigent.db.utils import (
    NamedManagedSessionMaker,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)

MAX_PR_WATCHES_PER_SESSION = 50

PENDING = "pending"
DELIVERED = "delivered"
DROPPED = "dropped"


def _rowcount(result: object) -> int:
    """Rows a DML statement matched."""
    return int(cast(CursorResult[Any], result).rowcount or 0)


class PrWatchLimitError(Exception):
    """The session already holds the most PR watches one session can."""


@dataclass(frozen=True)
class PrWatch:
    """One watch row."""

    workspace_id: int
    session_id: str
    pr_url: str
    provider: str
    repository: str
    pr_number: int
    events: list[str]
    label_filter: str | None
    etag: str | None
    last_snapshot: dict[str, Any] | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class PrWatchDelivery:
    """One outbox row."""

    workspace_id: int
    session_id: str
    pr_url: str
    event_key: str
    event_type: str
    payload: dict[str, Any]
    message_text: str
    state: str
    due_at: int
    attempts: int
    lease_until: int | None = None
    message_stable_id: str | None = None


def _watch(row: SqlPrWatch) -> PrWatch:
    snapshot = json.loads(row.last_snapshot_json) if row.last_snapshot_json else None
    return PrWatch(
        workspace_id=row.workspace_id,
        session_id=row.session_id,
        pr_url=row.pr_url,
        provider=row.provider,
        repository=row.repository,
        pr_number=row.pr_number,
        events=list(json.loads(row.events_json)),
        label_filter=row.label_filter,
        etag=row.etag,
        last_snapshot=snapshot if isinstance(snapshot, dict) else None,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _delivery(row: SqlPrWatchDelivery) -> PrWatchDelivery:
    return PrWatchDelivery(
        workspace_id=row.workspace_id,
        session_id=row.session_id,
        pr_url=row.pr_url,
        event_key=row.event_key,
        event_type=row.event_type,
        payload=json.loads(row.payload_json),
        message_text=row.message_text,
        state=row.state,
        due_at=row.due_at,
        attempts=row.attempts,
        lease_until=row.lease_until,
        message_stable_id=row.message_stable_id,
    )


class PrWatchStore:
    """SQLAlchemy-backed store of PR watches and deliveries."""

    def __init__(self, storage_location: str) -> None:
        """Open the store.

        :param storage_location: SQLAlchemy URI of the session metadata database.
        """
        self.storage_location = storage_location
        engine = get_or_create_engine(storage_location)
        self._session: NamedManagedSessionMaker = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.pr_watch"
        )
        self._session_immediate: NamedManagedSessionMaker = make_named_managed_session_maker(
            engine, query_name_prefix="omnigent.pr_watch", immediate=True
        )

    # ── watches ──────────────────────────────────────────────────────────

    def upsert_watch(
        self,
        session_id: str,
        pr_url: str,
        *,
        provider: str,
        repository: str,
        pr_number: int,
        events: list[str],
        label_filter: str | None,
    ) -> PrWatch:
        """Create the watch, or update the events of an existing one (idempotent).

        :raises PrWatchLimitError: The session already holds the maximum watches.
        """
        now = now_epoch()
        ws = current_workspace_id()

        def write(session: Session) -> SqlPrWatch:
            row = session.get(SqlPrWatch, (ws, session_id, pr_url))
            if row is None:
                count = session.scalar(
                    select(func.count())
                    .select_from(SqlPrWatch)
                    .where(SqlPrWatch.workspace_id == ws, SqlPrWatch.session_id == session_id)
                )
                if (count or 0) >= MAX_PR_WATCHES_PER_SESSION:
                    raise PrWatchLimitError(session_id)
                # A fresh registration after an unwatch or terminal end starts a new
                # watch lifecycle, so settled rows from an earlier watch do not suppress
                # transitions on this one.
                session.execute(
                    delete(SqlPrWatchDelivery).where(
                        SqlPrWatchDelivery.workspace_id == ws,
                        SqlPrWatchDelivery.session_id == session_id,
                        SqlPrWatchDelivery.pr_url == pr_url,
                        SqlPrWatchDelivery.state != "pending",
                    )
                )
                row = SqlPrWatch(
                    workspace_id=ws,
                    session_id=session_id,
                    pr_url=pr_url,
                    provider=provider,
                    repository=repository,
                    pr_number=pr_number,
                    events_json=json.dumps(events),
                    label_filter=label_filter,
                    created_at=now,
                    updated_at=now,
                )
                session.add(row)
            else:
                row.events_json = json.dumps(events)
                row.label_filter = label_filter
                row.updated_at = now
            session.flush()
            session.expunge(row)
            return row

        return _watch(run_write_transaction(self._session_immediate, "upsert_watch", write))

    def delete_watch(self, session_id: str, pr_url: str, *, drop_pending: bool = True) -> bool:
        """Delete one watch, dropping its pending deliveries by default; ``True`` if it existed."""
        ws = current_workspace_id()

        def write(session: Session) -> bool:
            removed = _rowcount(
                session.execute(
                    delete(SqlPrWatch).where(
                        SqlPrWatch.workspace_id == ws,
                        SqlPrWatch.session_id == session_id,
                        SqlPrWatch.pr_url == pr_url,
                    )
                )
            )
            if drop_pending:
                self._drop_pending(session, ws, session_id, pr_url)
            return bool(removed)

        return run_write_transaction(self._session_immediate, "delete_watch", write)

    def delete_watches_for_session(self, session_id: str) -> int:
        """Delete every watch of a session and drop its pending deliveries."""
        ws = current_workspace_id()

        def write(session: Session) -> int:
            removed = _rowcount(
                session.execute(
                    delete(SqlPrWatch).where(
                        SqlPrWatch.workspace_id == ws, SqlPrWatch.session_id == session_id
                    )
                )
            )
            self._drop_pending(session, ws, session_id, None)
            return removed

        return run_write_transaction(self._session_immediate, "delete_watches_for_session", write)

    @staticmethod
    def _drop_pending(session: Session, ws: int, session_id: str, pr_url: str | None) -> None:
        conditions = [
            SqlPrWatchDelivery.workspace_id == ws,
            SqlPrWatchDelivery.session_id == session_id,
            SqlPrWatchDelivery.state == PENDING,
        ]
        if pr_url is not None:
            conditions.append(SqlPrWatchDelivery.pr_url == pr_url)
        session.execute(
            update(SqlPrWatchDelivery)
            .where(*conditions)
            .values(state=DROPPED, updated_at=now_epoch())
        )

    def get_watch(self, session_id: str, pr_url: str) -> PrWatch | None:
        """Return one watch, or ``None``."""
        with self._session("get_watch") as session:
            row = session.get(SqlPrWatch, (current_workspace_id(), session_id, pr_url))
            return _watch(row) if row is not None else None

    def list_watches(
        self, session_id: str, *, limit: int = 100, after: str | None = None
    ) -> list[PrWatch]:
        """List a session's watches ordered by PR URL, after the cursor ``after``."""
        query = select(SqlPrWatch).where(
            SqlPrWatch.workspace_id == current_workspace_id(), SqlPrWatch.session_id == session_id
        )
        if after:
            query = query.where(SqlPrWatch.pr_url > after)
        with self._session("list_watches") as session:
            rows = session.scalars(query.order_by(SqlPrWatch.pr_url).limit(limit))
            return [_watch(row) for row in rows]

    def list_all_active_watches(self, *, all_workspaces: bool = False) -> list[PrWatch]:
        """List every watch, in the current workspace or in all of them."""
        query = select(SqlPrWatch)
        if not all_workspaces:
            query = query.where(SqlPrWatch.workspace_id == current_workspace_id())
        with self._session("list_all_active_watches") as session:
            rows = session.scalars(
                query.order_by(SqlPrWatch.workspace_id, SqlPrWatch.pr_url, SqlPrWatch.session_id)
            )
            return [_watch(row) for row in rows]

    def list_watches_for_pr(self, pr_url: str, *, all_workspaces: bool = False) -> list[PrWatch]:
        """List the watches on one PR."""
        query = select(SqlPrWatch).where(SqlPrWatch.pr_url == pr_url)
        if not all_workspaces:
            query = query.where(SqlPrWatch.workspace_id == current_workspace_id())
        with self._session("list_watches_for_pr") as session:
            return [_watch(row) for row in session.scalars(query.order_by(SqlPrWatch.session_id))]

    def update_watch_snapshot(
        self,
        session_id: str,
        pr_url: str,
        *,
        snapshot: dict[str, Any],
        etag: str | None = None,
    ) -> None:
        """Persist the observed snapshot; ``etag`` replaces the stored one when given."""
        ws = current_workspace_id()

        def write(session: Session) -> None:
            row = session.get(SqlPrWatch, (ws, session_id, pr_url))
            if row is None:
                return
            row.last_snapshot_json = json.dumps(snapshot, sort_keys=True)
            if etag is not None:
                row.etag = etag
            row.updated_at = now_epoch()

        run_write_transaction(self._session_immediate, "update_watch_snapshot", write)

    # ── deliveries ───────────────────────────────────────────────────────

    def record_delivery(
        self,
        session_id: str,
        pr_url: str,
        *,
        event_key: str,
        event_type: str,
        payload: dict[str, Any],
        message_text: str,
    ) -> bool:
        """Insert a pending delivery; ``False`` when that event key already exists."""
        ws = current_workspace_id()
        now = now_epoch()

        def write(session: Session) -> bool:
            if session.get(SqlPrWatchDelivery, (ws, session_id, pr_url, event_key)) is not None:
                return False
            try:
                with session.begin_nested():
                    session.add(
                        SqlPrWatchDelivery(
                            workspace_id=ws,
                            session_id=session_id,
                            pr_url=pr_url,
                            event_key=event_key,
                            event_type=event_type,
                            payload_json=json.dumps(payload, sort_keys=True),
                            message_text=message_text,
                            state=PENDING,
                            due_at=now,
                            attempts=0,
                            message_stable_id=uuid.uuid4().hex,
                            created_at=now,
                            updated_at=now,
                        )
                    )
            except IntegrityError:
                return False
            return True

        return run_write_transaction(self._session_immediate, "record_delivery", write)

    def get_delivery(self, session_id: str, pr_url: str, event_key: str) -> PrWatchDelivery | None:
        """Return one outbox row, or ``None``."""
        with self._session("get_delivery") as session:
            row = session.get(
                SqlPrWatchDelivery, (current_workspace_id(), session_id, pr_url, event_key)
            )
            return _delivery(row) if row is not None else None

    def list_deliveries(
        self, session_id: str, *, state: str | None = None
    ) -> list[PrWatchDelivery]:
        """List a session's outbox rows, oldest first."""
        query = select(SqlPrWatchDelivery).where(
            SqlPrWatchDelivery.workspace_id == current_workspace_id(),
            SqlPrWatchDelivery.session_id == session_id,
        )
        if state is not None:
            query = query.where(SqlPrWatchDelivery.state == state)
        with self._session("list_deliveries") as session:
            rows = session.scalars(
                query.order_by(SqlPrWatchDelivery.created_at, SqlPrWatchDelivery.event_key)
            )
            return [_delivery(row) for row in rows]

    def _settle(self, session_id: str, pr_url: str, event_key: str, state: str) -> bool:
        ws = current_workspace_id()

        def write(session: Session) -> bool:
            result = session.execute(
                update(SqlPrWatchDelivery)
                .where(
                    SqlPrWatchDelivery.workspace_id == ws,
                    SqlPrWatchDelivery.session_id == session_id,
                    SqlPrWatchDelivery.pr_url == pr_url,
                    SqlPrWatchDelivery.event_key == event_key,
                    SqlPrWatchDelivery.state == PENDING,
                )
                .values(state=state, lease_until=None, updated_at=now_epoch())
            )
            return bool(_rowcount(result))

        return run_write_transaction(self._session_immediate, "settle_delivery", write)

    def mark_delivery_delivered(self, session_id: str, pr_url: str, event_key: str) -> bool:
        """Settle a pending delivery as posted."""
        return self._settle(session_id, pr_url, event_key, DELIVERED)

    def mark_delivery_dropped(self, session_id: str, pr_url: str, event_key: str) -> bool:
        """Settle a pending delivery without posting it."""
        return self._settle(session_id, pr_url, event_key, DROPPED)

    def reschedule_delivery(
        self, session_id: str, pr_url: str, event_key: str, *, due_at: int
    ) -> None:
        """Leave a delivery pending for a later attempt and count the failed one."""
        ws = current_workspace_id()

        def write(session: Session) -> None:
            session.execute(
                update(SqlPrWatchDelivery)
                .where(
                    SqlPrWatchDelivery.workspace_id == ws,
                    SqlPrWatchDelivery.session_id == session_id,
                    SqlPrWatchDelivery.pr_url == pr_url,
                    SqlPrWatchDelivery.event_key == event_key,
                    SqlPrWatchDelivery.state == PENDING,
                )
                .values(
                    due_at=due_at,
                    attempts=SqlPrWatchDelivery.attempts + 1,
                    lease_until=None,
                    updated_at=now_epoch(),
                )
            )

        run_write_transaction(self._session_immediate, "reschedule_delivery", write)

    def claim_delivery(
        self,
        session_id: str,
        pr_url: str,
        event_key: str,
        *,
        now: int,
        lease_until: int,
    ) -> bool:
        """Atomically take a pending, due, unleased delivery; ``False`` if it is not claimable."""
        ws = current_workspace_id()

        def write(session: Session) -> bool:
            result = session.execute(
                update(SqlPrWatchDelivery)
                .where(
                    SqlPrWatchDelivery.workspace_id == ws,
                    SqlPrWatchDelivery.session_id == session_id,
                    SqlPrWatchDelivery.pr_url == pr_url,
                    SqlPrWatchDelivery.event_key == event_key,
                    SqlPrWatchDelivery.state == PENDING,
                    SqlPrWatchDelivery.due_at <= now,
                    or_(
                        SqlPrWatchDelivery.lease_until.is_(None),
                        SqlPrWatchDelivery.lease_until <= now,
                    ),
                )
                .values(lease_until=lease_until, updated_at=now_epoch())
            )
            return _rowcount(result) == 1

        return run_write_transaction(self._session_immediate, "claim_delivery", write)

    def is_delivery_still_claimed(
        self, session_id: str, pr_url: str, event_key: str, *, lease_until: int
    ) -> bool:
        """Whether the delivery is still pending under the lease the caller took."""
        with self._session("is_delivery_still_claimed") as session:
            row = session.get(
                SqlPrWatchDelivery, (current_workspace_id(), session_id, pr_url, event_key)
            )
            return row is not None and row.state == PENDING and row.lease_until == lease_until

    def list_due_deliveries(
        self, *, now: int | None = None, limit: int = 100
    ) -> list[PrWatchDelivery]:
        """List pending deliveries due at ``now``, across workspaces."""
        cutoff = now_epoch() if now is None else now
        with self._session("list_due_deliveries") as session:
            rows = session.scalars(
                select(SqlPrWatchDelivery)
                .where(
                    SqlPrWatchDelivery.state == PENDING,
                    SqlPrWatchDelivery.due_at <= cutoff,
                    or_(
                        SqlPrWatchDelivery.lease_until.is_(None),
                        SqlPrWatchDelivery.lease_until <= cutoff,
                    ),
                )
                .order_by(SqlPrWatchDelivery.due_at, SqlPrWatchDelivery.event_key)
                .limit(limit)
            )
            return [_delivery(row) for row in rows]

    def prune_settled_deliveries(self, *, older_than: int) -> int:
        """Delete settled deliveries last updated before ``older_than``, across workspaces."""

        def write(session: Session) -> int:
            result = session.execute(
                delete(SqlPrWatchDelivery).where(
                    SqlPrWatchDelivery.state != PENDING,
                    SqlPrWatchDelivery.updated_at < older_than,
                )
            )
            return _rowcount(result)

        return run_write_transaction(self._session_immediate, "prune_settled_deliveries", write)
