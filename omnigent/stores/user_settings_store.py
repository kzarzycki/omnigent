"""Per-user settings the server applies on the user's behalf.

Values live in the ``preferences`` table beside the session metadata, so any
deployment with a SQL conversation store has them without extra wiring.
Account deletion already removes a user's ``preferences`` rows.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

import zstandard
from sqlalchemy import LargeBinary, delete, select, type_coerce
from sqlalchemy.orm import Session

from omnigent.db.account_authority import lock_account, require_active_account
from omnigent.db.compression import decode
from omnigent.db.db_models import SqlPreference, current_workspace_id
from omnigent.db.preference_rows import upsert_preference_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    run_write_transaction,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.circuit_breaker_preferences import BreakerPreferences
from omnigent.server.server_config import (
    SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
    InboxBadgeMode,
    normalize_session_title_instructions,
    parse_inbox_badge_mode,
)

if TYPE_CHECKING:
    from omnigent.entities.conversation import Conversation

_logger = logging.getLogger(__name__)

SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY = "session_title_instructions"
THINKING_SUMMARIES_PREFERENCE_KEY = "thinking_summaries"
CIRCUIT_BREAKER_PREFERENCE_KEY = "circuit_breaker"
INBOX_BADGE_PREFERENCE_KEY = "inbox_badge"
# The admin's workspace-wide breaker override, under the reserved workspace owner.
CIRCUIT_BREAKER_ADMIN_KEY = "circuit_breaker.v1.admin_override"
# Same reserved owner as :mod:`omnigent.stores.proactive_agent_settings_store`.
WORKSPACE_SETTINGS_USER = "__workspace_settings__"
MANAGED_MEMORY_PREFERENCE_KEY = "managed_memory_enabled"
# UTF-8 needs at most four bytes per character.
_MAX_DECODED_BYTES = SESSION_TITLE_INSTRUCTIONS_MAX_CHARS * 4
# The only stored value; turning the setting off deletes the row.
_THINKING_SUMMARIES_ON = "true"


class UserSettingsStore:
    """Read and write one user's server-applied settings.

    ``user_id=None`` is single-user mode and maps to the reserved ``local``
    namespace, matching the other per-user preference readers.
    """

    def __init__(self, storage_location: str) -> None:
        """
        :param storage_location: SQLAlchemy database URI of the Omnigent DB,
            e.g. ``"sqlite:///chat.db"``.
        """
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.user_settings_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.user_settings_store", immediate=True
        )
        # The burn-rate breaker reads these on its evaluation path, so a user's value is
        # read once and kept until this process writes it.
        self._breaker_cache: dict[tuple[int, str], BreakerPreferences] = {}
        self._breaker_lock = threading.RLock()

    def get_managed_memory_enabled(self, *, user_id: str | None, strict: bool = False) -> bool:
        """Return the workspace user's choice; an unset preference stays enabled."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session("read_managed_memory_enabled") as session:
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == MANAGED_MEMORY_PREFERENCE_KEY,
                )
            )
        if raw is None:
            return True
        # Unexpected stored values must not silently re-enable memory.
        try:
            value = decode(raw, max_decoded_bytes=16)
            if value not in ("true", "false"):
                raise ValueError("Invalid managed memory preference")
            return value == "true"
        except (ValueError, zstandard.ZstdError):
            _logger.warning("Stored managed memory preference is unreadable; disabling memory")
            if strict:
                raise
            return False

    def save_managed_memory_enabled(self, enabled: bool, *, user_id: str | None) -> bool:
        """Persist the authenticated user's choice without changing session settings."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            upsert_preference_row(
                session,
                user_id=preference_user_id,
                key=MANAGED_MEMORY_PREFERENCE_KEY,
                value="true" if enabled else "false",
            )

        run_write_transaction(self._session_immediate, "save_managed_memory_enabled", write)
        return enabled

    def _read_value(self, key: str, *, user_id: str | None, operation: str) -> str | None:
        """Return the user's decoded value for ``key``, or ``None`` when unset or unreadable."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id
        with self._session(operation) as session:
            # Decode raw bytes here so a malformed value cannot fail in the ORM result processor.
            raw = session.scalar(
                select(type_coerce(SqlPreference.value, LargeBinary)).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == key,
                )
            )
        if raw is None:
            return None
        try:
            return decode(raw, max_decoded_bytes=_MAX_DECODED_BYTES)
        except (ValueError, zstandard.ZstdError):
            _logger.warning("stored %s setting is unreadable — ignoring it", key)
            return None

    def _write_value(
        self, key: str, value: str | None, *, user_id: str | None, operation: str
    ) -> None:
        """Store ``value`` for ``key``, or delete the row when ``value`` is ``None``."""
        preference_user_id = RESERVED_USER_LOCAL if user_id is None else user_id

        def write(session: Session) -> None:
            require_active_account(session, user_id)
            if value is not None:
                upsert_preference_row(session, user_id=preference_user_id, key=key, value=value)
                return
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == preference_user_id,
                    SqlPreference.key == key,
                )
            )

        run_write_transaction(self._session_immediate, operation, write)

    def get_session_title_instructions(self, *, user_id: str | None) -> str | None:
        """Return the user's saved title instructions, or ``None`` when unset or invalid."""
        value = self._read_value(
            SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
            user_id=user_id,
            operation="read_session_title_instructions",
        )
        if value is None:
            return None
        return normalize_session_title_instructions(
            value, source="saved session title instructions"
        )

    def save_session_title_instructions(
        self, instructions: str | None, *, user_id: str | None
    ) -> str | None:
        """Save or clear the user's title instructions.

        :param instructions: New instructions; ``None`` or blank clears them.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The stored, stripped instructions, or ``None`` when cleared.
        :raises ValueError: If the instructions exceed the character limit.
        """
        value = instructions.strip() if instructions else ""
        if len(value) > SESSION_TITLE_INSTRUCTIONS_MAX_CHARS:
            limit = SESSION_TITLE_INSTRUCTIONS_MAX_CHARS
            raise ValueError(f"Session title instructions exceed {limit} characters")
        self._write_value(
            SESSION_TITLE_INSTRUCTIONS_PREFERENCE_KEY,
            value or None,
            user_id=user_id,
            operation="save_session_title_instructions",
        )
        return value or None

    def get_thinking_summaries(self, *, user_id: str | None) -> bool:
        """Return whether the user asks harnesses for thinking summaries; unset is ``False``."""
        value = self._read_value(
            THINKING_SUMMARIES_PREFERENCE_KEY, user_id=user_id, operation="read_thinking_summaries"
        )
        return value == _THINKING_SUMMARIES_ON

    def save_thinking_summaries(self, enabled: bool, *, user_id: str | None) -> bool:
        """Turn the user's thinking summaries on or off; off removes the stored row.

        :param enabled: Whether sessions the user starts ask for thinking summaries.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The saved value.
        """
        self._write_value(
            THINKING_SUMMARIES_PREFERENCE_KEY,
            _THINKING_SUMMARIES_ON if enabled else None,
            user_id=user_id,
            operation="save_thinking_summaries",
        )
        return enabled

    def get_inbox_badge(self, *, user_id: str | None) -> InboxBadgeMode | None:
        """Return the user's own sidebar-badge choice, or ``None`` to follow the server default.

        An unreadable or unknown stored value also reads as ``None``.
        """
        value = self._read_value(
            INBOX_BADGE_PREFERENCE_KEY, user_id=user_id, operation="read_inbox_badge"
        )
        mode = parse_inbox_badge_mode(value)
        if value is not None and mode is None:
            _logger.warning(
                "stored %s setting is not a known mode — ignoring it", INBOX_BADGE_PREFERENCE_KEY
            )
        return mode

    def save_inbox_badge(
        self, mode: InboxBadgeMode | None, *, user_id: str | None
    ) -> InboxBadgeMode | None:
        """Save the user's sidebar-badge choice; ``None`` deletes the row (follow the default).

        :param mode: ``"all"``, ``"approvals_only"``, or ``None`` to clear the choice.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The saved choice.
        """
        self._write_value(
            INBOX_BADGE_PREFERENCE_KEY, mode, user_id=user_id, operation="save_inbox_badge"
        )
        return mode

    def get_circuit_breaker_admin_override(self) -> str | None:
        """Return the admin's saved workspace-wide breaker override as JSON, or ``None``."""
        return self._read_value(
            CIRCUIT_BREAKER_ADMIN_KEY,
            user_id=WORKSPACE_SETTINGS_USER,
            operation="read_circuit_breaker_admin_override",
        )

    def save_circuit_breaker_admin_override(
        self, value: str | None, *, actor: str | None, require_admin: bool = False
    ) -> None:
        """Save, or with ``None`` clear, the workspace-wide breaker override on *actor*'s behalf.

        The route checked the actor before calling; the actor's account is checked again under
        its lock in the write's transaction, so a request in flight when the actor was deleted
        or demoted cannot land.

        :param value: The override as JSON; ``None`` deletes it.
        :param actor: The admin making the change; ``None`` is single-user mode.
        :param require_admin: Re-check that an account actor is still an admin.
        :raises OmnigentError: When the actor's account was revoked or is no longer an admin.
        """

        def write(session: Session) -> None:
            require_active_account(session, actor)
            if require_admin and actor is not None:
                row = lock_account(session, actor)
                if row is not None and not row.is_admin:
                    raise OmnigentError(
                        "Admin privileges required to change the circuit breaker",
                        code=ErrorCode.FORBIDDEN,
                    )
            if value is not None:
                upsert_preference_row(
                    session,
                    user_id=WORKSPACE_SETTINGS_USER,
                    key=CIRCUIT_BREAKER_ADMIN_KEY,
                    value=value,
                )
                return
            session.execute(
                delete(SqlPreference).where(
                    SqlPreference.workspace_id == current_workspace_id(),
                    SqlPreference.user_id == WORKSPACE_SETTINGS_USER,
                    SqlPreference.key == CIRCUIT_BREAKER_ADMIN_KEY,
                )
            )

        run_write_transaction(
            self._session_immediate, "save_circuit_breaker_admin_override", write
        )

    def get_circuit_breaker_preferences(self, *, user_id: str | None) -> BreakerPreferences:
        """Return the user's burn-rate breaker preferences; unset or unreadable is empty.

        The value is cached in memory after the first read and replaced on every write
        through this store, so the breaker's evaluation path makes no database query.

        :param user_id: The authenticated user, or ``None`` in single-user mode.
        """
        cache_key = (current_workspace_id(), RESERVED_USER_LOCAL if user_id is None else user_id)
        with self._breaker_lock:
            cached = self._breaker_cache.get(cache_key)
        if cached is not None:
            return cached
        prefs = BreakerPreferences.from_json(
            self._read_value(
                CIRCUIT_BREAKER_PREFERENCE_KEY,
                user_id=user_id,
                operation="read_circuit_breaker_preferences",
            )
        )
        with self._breaker_lock:
            return self._breaker_cache.setdefault(cache_key, prefs)

    def save_circuit_breaker_preferences(
        self, prefs: BreakerPreferences, *, user_id: str | None
    ) -> BreakerPreferences:
        """Save the user's burn-rate breaker preferences; empty preferences delete the row.

        :param prefs: The preferences to store, already checked against the server's ceiling.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The saved preferences.
        """
        return self.update_circuit_breaker_preferences(lambda _current: prefs, user_id=user_id)

    def update_circuit_breaker_preferences(
        self,
        change: Callable[[BreakerPreferences], BreakerPreferences],
        *,
        user_id: str | None,
    ) -> BreakerPreferences:
        """Read, change and save the user's breaker preferences as one step in this process.

        :param change: Maps the current preferences to the ones to store.
        :param user_id: The authenticated user, or ``None`` in single-user mode.
        :returns: The saved preferences.
        """
        cache_key = (current_workspace_id(), RESERVED_USER_LOCAL if user_id is None else user_id)
        with self._breaker_lock:
            updated = change(self.get_circuit_breaker_preferences(user_id=user_id))
            try:
                self._write_value(
                    CIRCUIT_BREAKER_PREFERENCE_KEY,
                    None if updated.empty else updated.to_json(),
                    user_id=user_id,
                    operation="save_circuit_breaker_preferences",
                )
            except Exception:
                self._breaker_cache.pop(cache_key, None)
                raise
            self._breaker_cache[cache_key] = updated
        return updated


# custom-lint: disable-next=workspace-scoped-cache -- keyed by database URL; queries scope rows
_stores: dict[str, UserSettingsStore] = {}
_stores_lock = threading.Lock()


def cached_database_urls() -> set[str]:
    """Return a snapshot of cached database URLs for test cleanup."""
    with _stores_lock:
        return set(_stores)


def clear_store_cache(
    database_uri: str, *, predicate: Callable[[object], bool] | None = None
) -> None:
    """Forget the matching store, optionally checking it before removing it."""
    with _stores_lock:
        store = _stores.get(database_uri)
        if predicate is None or (store is not None and predicate(store)):
            _stores.pop(database_uri, None)


def open_user_settings_store(conversation_store: object) -> UserSettingsStore | None:
    """Return the settings store beside the session metadata, or ``None`` without SQL.

    :param conversation_store: The server's conversation store; settings live
        in the database at its ``storage_location``.
    """
    location = getattr(conversation_store, "storage_location", None)
    if not isinstance(location, str) or not location:
        return None
    with _stores_lock:
        store = _stores.get(location)
        if store is None:
            try:
                store = UserSettingsStore(location)
            except Exception:
                _logger.warning("User settings storage is unavailable", exc_info=True)
                return None
            _stores[location] = store
        return store


def session_owner_title_instructions(
    store: UserSettingsStore,
    conversation_store: Any,
    *,
    single_user: bool,
) -> Callable[[str], str | None]:
    """Build a resolver from a session id to its owner's title instructions.

    :param store: Where the owner's settings live.
    :param conversation_store: Answers ``get_session_owner`` for the session.
    :param single_user: Whether the server runs without authentication; then
        every session belongs to the local user.
    :returns: A callable that returns ``None`` when the owner is unknown or
        has saved no instructions.
    """

    def resolve(session_id: str) -> str | None:
        if single_user:
            return store.get_session_title_instructions(user_id=None)
        owner = conversation_store.get_session_owner(session_id, owner_only=True)
        if owner is None:
            return None
        return store.get_session_title_instructions(user_id=owner)

    return resolve


def session_owner_thinking_summaries(
    store: UserSettingsStore,
    conversation_store: Any,
    *,
    single_user: bool,
) -> Callable[[Conversation], bool]:
    """Build a resolver from a session to its owner's thinking-summaries setting.

    A sub-session without its own owner grant takes its root session's owner.

    :param store: Where the owner's settings live.
    :param conversation_store: Answers ``get_session_owner`` for the session.
    :param single_user: Whether the server runs without authentication; then
        every session belongs to the local user.
    :returns: A callable that returns ``False`` when the owner is unknown or
        has not turned the setting on.
    """

    def resolve(conv: Conversation) -> bool:
        if single_user:
            return store.get_thinking_summaries(user_id=None)
        owner = conversation_store.get_session_owner(conv.id, owner_only=True)
        if owner is None and conv.root_conversation_id != conv.id:
            owner = conversation_store.get_session_owner(
                conv.root_conversation_id, owner_only=True
            )
        if owner is None:
            return False
        return store.get_thinking_summaries(user_id=owner)

    return resolve
