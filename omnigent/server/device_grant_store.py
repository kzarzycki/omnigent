"""Persistence for the OAuth 2.0 Device Authorization Grant (RFC 8628).

Backs a generic delegated-login mechanism: a browserless client requests
an authorization, the user approves it in a browser out-of-band, and the
client polls for a token — no user credential ever passes through the
client. The Slack integration is the first consumer, but nothing here is
Slack-specific — the initiating client identifies itself with a generic
``client_id`` (display + audit only).

Sibling to :class:`omnigent.server.accounts_store.SqlAlchemyAccountStore`
— same database, separate API surface. Modeled on that store's
atomic single-use redemption (``UPDATE … WHERE … + rowcount``) so a
device_code cannot be exchanged twice and a rotated refresh token
cannot be replayed, even under concurrent requests.

Secrets are never stored raw. The ``device_code`` and each
``refresh_token`` are kept only as HMAC-SHA256 digests, so a database
read cannot recover a usable token. Callers hash with
:func:`hash_secret` before lookup.

See ``designs/DEVICE_AUTH.md`` for the full flow and threat model.
"""

from __future__ import annotations

import collections
import hashlib
import hmac
import os
import secrets
import threading
import time
import weakref
from collections.abc import Callable
from typing import cast

from sqlalchemy import Engine, and_, delete, func, or_, select, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlDeviceGrant, current_workspace_id
from omnigent.db.enum_codecs import decode_device_grant_status, encode_device_grant_status
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import DeviceGrant
from omnigent.util.single_flight import SingleFlightGroup


def hash_secret(secret: str, key: bytes) -> str:
    """Return the HMAC-SHA256 hex digest of a secret.

    The server's one stored-secret form. Hashes the ``device_code`` and
    refresh tokens before they touch the database, and the machine
    client's configured secret in
    :mod:`omnigent.server.routes.client_credentials`. Keyed with the
    server's cookie secret so a leaked store or config alone (without
    the key) cannot be used to precompute a reverse lookup.

    :param secret: The raw secret string.
    :param key: HMAC key — the server's ``cookie_secret``.
    :returns: Hex-encoded HMAC-SHA256 digest (64 chars).
    """
    return hmac.new(key, secret.encode("utf-8"), hashlib.sha256).hexdigest()


def _to_device_grant(row: SqlDeviceGrant) -> DeviceGrant:
    """Convert a :class:`SqlDeviceGrant` row to a domain entity.

    Drops the hashed secrets — they never leave the store.
    """
    return DeviceGrant(
        id=row.id,
        user_code=row.user_code,
        status=decode_device_grant_status(row.status),
        client_id=row.client_id,
        user_id=row.user_id,
        created_at=row.created_at,
        expires_at=row.expires_at,
        approved_at=row.approved_at,
        last_polled_at=row.last_polled_at,
        account_generation=row.account_generation,
    )


_REVOCATION_CACHE_TTL_ENV = "OMNIGENT_DEVICE_GRANT_REVOCATION_CACHE_TTL_S"
_DEFAULT_REVOCATION_CACHE_TTL_S = 5.0
_DEFAULT_REVOCATION_CACHE_MAX_ENTRIES = 10_000

_LIVE_DEVICE_GRANT_STORES_LOCK = threading.Lock()
_LIVE_DEVICE_GRANT_STORES: weakref.WeakSet[DeviceGrantStore] = weakref.WeakSet()


def _revocation_cache_ttl_s() -> float:
    """Read the is_revoked cache TTL in seconds (<= 0 disables caching)."""
    raw = os.environ.get(_REVOCATION_CACHE_TTL_ENV)
    if raw is None:
        return _DEFAULT_REVOCATION_CACHE_TTL_S
    try:
        return max(float(raw), 0.0)
    except ValueError:
        return _DEFAULT_REVOCATION_CACHE_TTL_S


def invalidate_revocation_cache_for_engine(engine: Engine) -> None:
    """Clear is_revoked caches on all live stores bound to *engine*."""
    with _LIVE_DEVICE_GRANT_STORES_LOCK:
        stores = [store for store in _LIVE_DEVICE_GRANT_STORES if store._engine is engine]
    for store in stores:
        store.clear_revocation_cache()


class DeviceGrantStore:
    """SQLAlchemy-backed persistence for device-authorization grants.

    Concrete class (no ABC) — there is exactly one backend today, and a
    Protocol can be extracted later if a second appears. Constructor
    matches the other server stores so wiring in ``create_app`` is
    mechanical.

    :param storage_location: SQLAlchemy database URI. Shares the
        connection pool with the other stores via
        :func:`get_or_create_engine`.
    """

    def __init__(self, storage_location: str, *, schema_policy: SchemaPolicy = "create") -> None:
        self.storage_location = storage_location
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.device_grant_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.device_grant_store",
            immediate=True,
        )
        self._revocation_cache_ttl_s = _revocation_cache_ttl_s()
        self._revocation_cache_max_entries = _DEFAULT_REVOCATION_CACHE_MAX_ENTRIES
        self._revocation_cache: collections.OrderedDict[tuple[int, str], tuple[float, bool]] = (
            collections.OrderedDict()
        )
        self._revocation_cache_lock = threading.Lock()
        self._revocation_cache_clock: Callable[[], float] = time.monotonic
        self._revocation_cache_generation = 0
        self._revocation_single_flight: SingleFlightGroup[tuple[int, str], bool] = (
            SingleFlightGroup()
        )
        with _LIVE_DEVICE_GRANT_STORES_LOCK:
            _LIVE_DEVICE_GRANT_STORES.add(self)

    def clear_revocation_cache(self) -> None:
        """Drop all cached revocation entries and bump the invalidation generation."""
        with self._revocation_cache_lock:
            self._revocation_cache_generation += 1
            self._revocation_cache.clear()

    def _invalidate_revocation_cache(self, grant_id: str) -> None:
        ws_id = current_workspace_id()
        with self._revocation_cache_lock:
            self._revocation_cache_generation += 1
            self._revocation_cache.pop((ws_id, grant_id), None)

    def create_grant(
        self,
        grant_id: str,
        *,
        device_code_hash: str,
        user_code: str,
        client_id: str | None,
        created_at: int,
        expires_at: int,
    ) -> DeviceGrant:
        """Persist a new ``pending`` grant.

        The ``grant_id`` and ``device_code`` are generated by the
        caller (see :func:`secrets.token_urlsafe`); the store never
        sees the raw device_code, only its digest.

        :param grant_id: Opaque grant id (public — travels in JWTs).
        :param device_code_hash: HMAC digest of the secret device_code.
        :param user_code: Short human-readable verification code.
        :param client_id: RFC 8628 client identifier — a public string
            naming the requesting application (e.g. ``"slack"``); display +
            audit only.
        :param created_at: Unix epoch seconds.
        :param expires_at: Unix epoch seconds the device_code expires.
        :returns: The created :class:`DeviceGrant`.
        """

        def write(session: Session) -> DeviceGrant:
            row = SqlDeviceGrant(
                id=grant_id,
                device_code_hash=device_code_hash,
                user_code=user_code,
                status=encode_device_grant_status("pending"),
                client_id=client_id,
                user_id=None,
                refresh_token_hash=None,
                prev_refresh_token_hash=None,
                created_at=created_at,
                expires_at=expires_at,
                approved_at=None,
                last_polled_at=None,
            )
            session.add(row)
            session.flush()
            return _to_device_grant(row)

        grant = run_write_transaction(self._session_immediate, "insert_device_grant", write)
        self._invalidate_revocation_cache(grant_id)
        return grant

    def create_redeemed_grant(
        self,
        grant_id: str,
        *,
        user_id: str,
        client_id: str | None,
        refresh_token_hash: str,
        created_at: int,
    ) -> DeviceGrant:
        """Persist a grant born ``redeemed`` — no device-code consent step.

        Backs login-issued refresh grants: the user just proved their
        identity interactively (IdP browser flow or password prompt), so
        the RFC 8628 pending → approved dance would re-ask for consent
        already given. The row starts ``redeemed`` with its refresh-token
        digest set, exactly as if it had completed the device flow.

        The device_code/user_code columns are filled with discarded
        random material: no client ever polls with them, and ``pending``
        purge conditions never match a ``redeemed`` row.

        :param grant_id: Opaque grant id (public — travels in JWTs).
        :param user_id: The authenticated identity (the token ``sub``).
        :param client_id: Public client name for audit, e.g.
            ``"omnigent-cli"``.
        :param refresh_token_hash: HMAC digest of the initial refresh
            token. The store never sees the raw token.
        :param created_at: Unix epoch seconds; also ``approved_at``, the
            anchor for the grant's absolute lifetime.
        :returns: The created :class:`DeviceGrant`.
        """
        device_code_hash = secrets.token_urlsafe(32)
        user_code = secrets.token_urlsafe(16)

        def write(session: Session) -> DeviceGrant:
            generation = require_active_account(session, user_id)
            row = SqlDeviceGrant(
                account_generation=generation,
                id=grant_id,
                device_code_hash=device_code_hash,
                user_code=user_code,
                status=encode_device_grant_status("redeemed"),
                client_id=client_id,
                user_id=user_id,
                refresh_token_hash=refresh_token_hash,
                prev_refresh_token_hash=None,
                created_at=created_at,
                expires_at=created_at,
                approved_at=created_at,
                last_polled_at=None,
            )
            session.add(row)
            session.flush()
            return _to_device_grant(row)

        grant = run_write_transaction(
            self._session_immediate,
            "insert_redeemed_device_grant",
            write,
        )
        self._invalidate_revocation_cache(grant_id)
        return grant

    def authorize_access(self, grant_id: str) -> DeviceGrant | None:
        """Admit an access-token renewal under the same lock as deletion."""

        def write(session: Session) -> DeviceGrant | None:
            snapshot = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            if snapshot is None or snapshot.user_id is None:
                return None
            require_active_account(
                session, snapshot.user_id, generation=snapshot.account_generation
            )
            # A locking read avoids a stale MySQL repeatable-read snapshot after
            # waiting for deletion's account lock.
            row = session.execute(
                select(SqlDeviceGrant)
                .where(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.id == grant_id,
                )
                .with_for_update()
                .execution_options(populate_existing=True)
            ).scalar_one_or_none()
            if row is None or row.status != encode_device_grant_status("redeemed"):
                return None
            return _to_device_grant(row)

        return run_write_transaction(self._session_immediate, "authorize_grant_access", write)

    def get_by_user_code(self, user_code: str) -> DeviceGrant | None:
        """Look up a grant by its short verification code.

        Used by the browser consent page to show the initiating client
        before the identity approves. Returns ``None`` if unknown.
        """
        with self._session("select_device_grant_by_user_code") as session:
            row = (
                session.query(SqlDeviceGrant)
                .filter(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.user_code == user_code,
                )
                .one_or_none()
            )
            return _to_device_grant(row) if row is not None else None

    def get_by_id(self, grant_id: str) -> DeviceGrant | None:
        """Look up a grant by its id."""
        with self._session("select_device_grant_by_id") as session:
            row = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            return _to_device_grant(row) if row is not None else None

    def get_by_refresh_hash(self, refresh_token_hash: str) -> DeviceGrant | None:
        """Look up the grant currently holding this refresh-token digest.

        Only matches a live (``redeemed``) grant — a revoked grant has
        its ``refresh_token_hash`` cleared to ``NULL``, so a revoked
        token never resolves here. Returns ``None`` if unknown.
        """
        with self._session("select_device_grant_by_refresh_hash") as session:
            row = (
                session.query(SqlDeviceGrant)
                .filter(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.refresh_token_hash == refresh_token_hash,
                )
                .one_or_none()
            )
            return _to_device_grant(row) if row is not None else None

    def approve(
        self,
        grant_id: str,
        *,
        user_id: str,
        now_epoch_seconds: int,
    ) -> DeviceGrant | None:
        """Atomically bind a ``pending`` grant to an approving identity.

        A single ``UPDATE … WHERE status = pending`` + rowcount check
        makes approval race-safe: a concurrent double-submit cannot
        approve twice, and an already-denied/expired grant is left
        untouched. Sets both the approving ``user_id`` and the
        ``approved_at`` timestamp (which starts the grant's absolute
        lifetime clock).

        Approval binds the authenticated browser identity (``user_id``) to
        the grant — that is the only trust decision here. The ``client_id``
        recorded at creation is display + audit context, not an
        authorization key, so nothing re-filters on it.

        Returns the approved grant, or ``None`` if it was not pending
        (unknown, already decided, or expired).
        """

        def write(session: Session) -> DeviceGrant | None:
            generation = require_active_account(session, user_id)
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlDeviceGrant)
                    .where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            SqlDeviceGrant.id == grant_id,
                            SqlDeviceGrant.status == encode_device_grant_status("pending"),
                            SqlDeviceGrant.expires_at > now_epoch_seconds,
                        )
                    )
                    .values(
                        status=encode_device_grant_status("approved"),
                        user_id=user_id,
                        account_generation=generation,
                        approved_at=now_epoch_seconds,
                    )
                ),
            )
            if result.rowcount == 0:
                return None
            row = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            return _to_device_grant(row) if row is not None else None

        grant = run_write_transaction(self._session_immediate, "approve_device_grant", write)
        if grant is not None:
            self._invalidate_revocation_cache(grant_id)
        return grant

    def deny(self, grant_id: str) -> bool:
        """Mark a ``pending`` grant ``denied``. Returns True if it flipped."""

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlDeviceGrant)
                    .where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            SqlDeviceGrant.id == grant_id,
                            SqlDeviceGrant.status == encode_device_grant_status("pending"),
                        )
                    )
                    .values(status=encode_device_grant_status("denied"))
                ),
            )
            return result.rowcount == 1

        denied = run_write_transaction(self._session_immediate, "deny_device_grant", write)
        if denied:
            self._invalidate_revocation_cache(grant_id)
        return denied

    def poll_for_token(
        self,
        device_code_hash: str,
        *,
        now_epoch_seconds: int,
        min_interval_seconds: int,
    ) -> tuple[str, DeviceGrant | None]:
        """Resolve a token-poll by device_code digest.

        Enforces the RFC 8628 poll ``interval`` server-side and records
        ``last_polled_at`` so a client polling faster than allowed gets
        ``slow_down``. This is the read side of the flow — it does NOT
        redeem; :meth:`redeem_approved` performs the atomic single-use
        transition once the outcome is ``approved``.

        :returns: ``(outcome, grant)`` where outcome is one of
            ``"not_found"``, ``"expired"``, ``"slow_down"``,
            ``"pending"``, ``"denied"``, ``"approved"``, ``"revoked"``,
            ``"redeemed"``. ``grant`` is the row when found.
        """

        def write(session: Session) -> tuple[str, DeviceGrant | None]:
            row = (
                session.query(SqlDeviceGrant)
                .filter(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.device_code_hash == device_code_hash,
                )
                .one_or_none()
            )
            if row is None:
                return ("not_found", None)
            # slow_down: reject-and-record before any other outcome so an
            # aggressive poller is throttled regardless of grant state.
            if (
                row.last_polled_at is not None
                and now_epoch_seconds - row.last_polled_at < min_interval_seconds
            ):
                row.last_polled_at = now_epoch_seconds
                grant = _to_device_grant(row)
                return ("slow_down", grant)
            row.last_polled_at = now_epoch_seconds
            grant = _to_device_grant(row)
            status = decode_device_grant_status(row.status)
            if status in ("denied", "revoked", "redeemed"):
                return (status, grant)
            if row.expires_at <= now_epoch_seconds:
                return ("expired", grant)
            if status == "approved":
                return ("approved", grant)
            return ("pending", grant)

        return run_write_transaction(self._session_immediate, "poll_device_grant", write)

    def redeem_approved(
        self,
        grant_id: str,
        *,
        refresh_token_hash: str,
        now_epoch_seconds: int,
    ) -> DeviceGrant | None:
        """Atomically transition ``approved`` → ``redeemed`` and store the
        first refresh-token digest.

        A single ``UPDATE … WHERE status = approved`` + rowcount check
        guarantees the device_code is exchanged for tokens at most once,
        even if the client fires two concurrent polls after approval.

        Returns the redeemed grant, or ``None`` if it was not in the
        ``approved`` state (already redeemed, expired, revoked, …).
        """

        def write(session: Session) -> DeviceGrant | None:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlDeviceGrant)
                    .where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            SqlDeviceGrant.id == grant_id,
                            SqlDeviceGrant.status == encode_device_grant_status("approved"),
                            SqlDeviceGrant.expires_at > now_epoch_seconds,
                        )
                    )
                    .values(
                        status=encode_device_grant_status("redeemed"),
                        refresh_token_hash=refresh_token_hash,
                    )
                ),
            )
            if result.rowcount == 0:
                return None
            row = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            return _to_device_grant(row) if row is not None else None

        grant = run_write_transaction(self._session_immediate, "redeem_device_grant", write)
        if grant is not None:
            self._invalidate_revocation_cache(grant_id)
        return grant

    def rotate_refresh_token(
        self,
        grant_id: str,
        *,
        expected_hash: str,
        new_hash: str,
        now_epoch_seconds: int,
        max_lifetime_seconds: int,
    ) -> DeviceGrant | None:
        """Atomically rotate the refresh token.

        The ``WHERE refresh_token_hash = expected_hash`` clause is the
        reuse-detection lock: only the holder of the *current* refresh
        token can rotate it. A client presenting an already-rotated
        token will not match (rowcount 0) — the caller looks it up via
        :meth:`get_by_prev_refresh_hash` and, on a hit, revokes the
        grant as a theft signal.

        An absolute-lifetime clause (``approved_at > now - max_lifetime``)
        refuses rotation once the grant is older than
        ``max_lifetime_seconds``, so a delegated grant cannot refresh
        forever — the user must re-consent. This is distinct from reuse:
        the caller only reaches this method when the presented token is the
        current one (``get_by_refresh_hash`` matched), so a ``None`` return
        here means "aged out," not "replayed," and must not revoke.

        The just-superseded token's digest is preserved in
        ``prev_refresh_token_hash`` precisely so that replay can be
        detected. Only a ``redeemed`` (live) grant can rotate; a revoked
        or denied grant will not match.

        Returns the grant with the new token stored, or ``None`` on a
        stale/mismatched/expired token.
        """
        min_approved_at = now_epoch_seconds - max_lifetime_seconds

        def write(session: Session) -> DeviceGrant | None:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlDeviceGrant)
                    .where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            SqlDeviceGrant.id == grant_id,
                            SqlDeviceGrant.status == encode_device_grant_status("redeemed"),
                            SqlDeviceGrant.refresh_token_hash == expected_hash,
                            SqlDeviceGrant.approved_at > min_approved_at,
                        )
                    )
                    .values(refresh_token_hash=new_hash, prev_refresh_token_hash=expected_hash)
                ),
            )
            if result.rowcount == 0:
                return None
            row = session.get(SqlDeviceGrant, (current_workspace_id(), grant_id))
            return _to_device_grant(row) if row is not None else None

        return run_write_transaction(self._session_immediate, "rotate_refresh_token", write)

    def get_by_prev_refresh_hash(self, refresh_token_hash: str) -> DeviceGrant | None:
        """Look up a live grant whose *previous* refresh token was this one.

        Used for reuse detection: a client presenting an already-rotated
        refresh token matches here (not :meth:`get_by_refresh_hash`),
        signalling that a stale token was replayed — the caller revokes
        the grant. Only matches ``redeemed`` (live) grants; a revoked
        grant clears both hashes. Returns ``None`` if unknown.
        """
        with self._session("select_device_grant_by_previous_refresh_hash") as session:
            row = (
                session.query(SqlDeviceGrant)
                .filter(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.status == encode_device_grant_status("redeemed"),
                    SqlDeviceGrant.prev_refresh_token_hash == refresh_token_hash,
                )
                .one_or_none()
            )
            return _to_device_grant(row) if row is not None else None

    def revoke(self, grant_id: str) -> bool:
        """Revoke a grant: mark it ``revoked`` and clear its refresh token.

        Idempotent — revoking an already-revoked grant returns False
        (no row transitioned) but leaves it revoked. Backs
        ``/oauth/revoke`` and reuse-detection. Access tokens carrying
        this ``grant_id`` are rejected via the revocation denylist.
        """

        def write(session: Session) -> bool:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlDeviceGrant)
                    .where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            SqlDeviceGrant.id == grant_id,
                            SqlDeviceGrant.status != encode_device_grant_status("revoked"),
                        )
                    )
                    .values(
                        status=encode_device_grant_status("revoked"),
                        refresh_token_hash=None,
                        prev_refresh_token_hash=None,
                    )
                ),
            )
            return result.rowcount == 1

        revoked = run_write_transaction(self._session_immediate, "revoke_device_grant", write)
        self._invalidate_revocation_cache(grant_id)
        return revoked

    def peek_revoked_cache(self, grant_id: str) -> bool | None:
        """Return a fresh cached revocation state for *grant_id*, or ``None`` on miss."""
        if self._revocation_cache_ttl_s <= 0:
            return None
        cache_key = (current_workspace_id(), grant_id)
        now_mono = self._revocation_cache_clock()
        with self._revocation_cache_lock:
            cached = self._revocation_cache.get(cache_key)
            if cached is None:
                return None
            expiry, cached_revoked = cached
            if now_mono < expiry:
                self._revocation_cache.move_to_end(cache_key)
                return cached_revoked
            self._revocation_cache.pop(cache_key, None)
            return None

    def _revocation_cache_generation_now(self) -> int:
        with self._revocation_cache_lock:
            return self._revocation_cache_generation

    def is_revoked(self, grant_id: str) -> bool:
        """Return True if the grant is unknown or revoked.

        Fails closed: a grant_id with no row (purged, wrong server)
        counts as revoked so a token for a vanished grant is rejected.
        Consulted by the auth layer's revocation check for delegated
        access tokens.
        """
        ws_id = current_workspace_id()
        cache_key = (ws_id, grant_id)

        def _load(sampled_generation: int | None) -> bool:
            with self._session("select_device_grant_revocation_status") as session:
                row = session.get(SqlDeviceGrant, (ws_id, grant_id))
                revoked = (
                    True if row is None else decode_device_grant_status(row.status) == "revoked"
                )
            ttl = self._revocation_cache_ttl_s
            if sampled_generation is not None and ttl > 0:
                expiry = self._revocation_cache_clock() + ttl
                with self._revocation_cache_lock:
                    if self._revocation_cache_generation == sampled_generation:
                        self._revocation_cache[cache_key] = (expiry, revoked)
                        self._revocation_cache.move_to_end(cache_key)
                        while len(self._revocation_cache) > self._revocation_cache_max_entries:
                            self._revocation_cache.popitem(last=False)
            return revoked

        if self._revocation_cache_ttl_s <= 0:
            return _load(None)

        return self._revocation_single_flight.run(
            cache_key,
            generation=self._revocation_cache_generation_now,
            lookup=lambda: self.peek_revoked_cache(grant_id),
            load=_load,
        )

    def touch_login_grant(self, grant_id: str, now_epoch_seconds: int) -> None:
        """Record a renewal of a login grant, restarting its idle clock.

        Login grants never poll, so ``last_polled_at`` doubles as the time
        of their last successful refresh.
        """

        def write(session: Session) -> None:
            session.execute(
                update(SqlDeviceGrant)
                .where(
                    SqlDeviceGrant.workspace_id == current_workspace_id(),
                    SqlDeviceGrant.id == grant_id,
                )
                .values(last_polled_at=now_epoch_seconds)
            )

        run_write_transaction(self._session_immediate, "touch_login_grant_renewal", write)

    def purge_expired(
        self,
        now_epoch_seconds: int,
        *,
        max_lifetime_seconds: int | None = None,
        login_client_id: str | None = None,
        login_idle_seconds: int | None = None,
        login_cap_seconds: int | None = None,
    ) -> int:
        """Delete grants that can no longer yield a usable token.

        Two housekeeping buckets:

        - ``pending`` / ``denied`` rows whose ``device_code`` window has
          passed (``expires_at <= now``) — they can never be redeemed.
        - When ``max_lifetime_seconds`` is given, ``redeemed`` / ``revoked``
          rows older than that absolute lifetime — their refresh tokens are
          already refused by :meth:`rotate_refresh_token`, so the rows are
          dead weight.

        A live ``redeemed`` grant (within its lifetime) is always kept.
        Returns rows deleted.
        """
        conds = [
            and_(
                SqlDeviceGrant.expires_at <= now_epoch_seconds,
                SqlDeviceGrant.status.in_(
                    [
                        encode_device_grant_status("pending"),
                        encode_device_grant_status("denied"),
                    ]
                ),
            )
        ]
        if max_lifetime_seconds is not None:
            cutoff = now_epoch_seconds - max_lifetime_seconds
            settled = SqlDeviceGrant.status.in_(
                [
                    encode_device_grant_status("redeemed"),
                    encode_device_grant_status("revoked"),
                ]
            )
            sliding = login_client_id is not None and login_idle_seconds is not None
            fixed_lifetime = and_(
                settled,
                SqlDeviceGrant.approved_at.isnot(None),
                SqlDeviceGrant.approved_at <= cutoff,
            )
            if not sliding:
                conds.append(fixed_lifetime)
            else:
                # Sliding login grants die after idle days (or the optional
                # cap from login); every other grant keeps the fixed lifetime.
                idle_dead = func.coalesce(
                    SqlDeviceGrant.last_polled_at, SqlDeviceGrant.approved_at
                ) <= now_epoch_seconds - cast(int, login_idle_seconds)
                dead = [idle_dead]
                if login_cap_seconds is not None:
                    dead.append(
                        SqlDeviceGrant.approved_at <= now_epoch_seconds - login_cap_seconds
                    )
                conds.append(
                    and_(
                        fixed_lifetime,
                        or_(
                            SqlDeviceGrant.client_id.is_(None),
                            SqlDeviceGrant.client_id != login_client_id,
                        ),
                    )
                )
                conds.append(
                    and_(
                        settled,
                        SqlDeviceGrant.approved_at.isnot(None),
                        SqlDeviceGrant.client_id == login_client_id,
                        or_(*dead),
                    )
                )

        def write(session: Session) -> int:
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(SqlDeviceGrant).where(
                        and_(
                            SqlDeviceGrant.workspace_id == current_workspace_id(),
                            or_(*conds),
                        )
                    )
                ),
            )
            return result.rowcount

        deleted = run_write_transaction(
            self._session_immediate,
            "purge_expired_device_grants",
            write,
        )
        if deleted > 0:
            self.clear_revocation_cache()
        return deleted
