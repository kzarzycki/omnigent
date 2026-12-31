"""Provider-agnostic identity remap for the accounts → OIDC switch.

When a deployment moves from the ``accounts`` provider to ``oidc``, the
identity *key* changes: accounts keys a user by their chosen username
(``"alice"``, ``getpass.getuser()`` → ``"dhruv.gupta"``), while OIDC
keys them by the IdP-returned email (``"alice@example.com"``). Every
row that references a user id — permission grants, conversation
ownership-by-grant, comments, policies, invite/magic tokens, host
ownership — is keyed on the *old* string. A naive provider switch would
make the same human a brand-new principal: not admin, and unable to see
any of their own sessions.

This module rewrites those identity strings in one transaction so the
team keeps its admin and its data across the switch. It operates purely
on the relational tables (it does not import the accounts or OIDC
providers), so it works regardless of which provider originally wrote
the rows, and the same code migrates a Postgres or a SQLite deployment.

User-id-bearing columns rewritten: ``users.id`` (the principal row — PK),
``session_permissions.user_id`` (merges by max level), and
every other ``user_id`` / ``created_by`` column in the schema plus
``memories.actor_id`` for user-owned memories. The latter set is read from the
SQLAlchemy models (:func:`user_id_columns`), so a table that gains such a
column is covered without editing this module. User ids also sit in
``conversation_labels``: the per-user label keys (pin, mute, family pin) and the
``omnigent.turn_actor`` and ``sandbox_profile:user_id`` values, which
:func:`_remap_labels` rewrites. Only the leading ``workspace_id`` scopes the
rewrite; none of these columns has a foreign key to ``users``, so nothing
else would catch a missed one.

A row whose new key already exists (PK, unique constraint or unique index
containing the column) is dropped in favour of the existing row, the way
``hosts`` always merged.

Spaces are not moved: their ownership, shelves and authorship live in the space store
under the old username's registration, outside these tables. A user who holds space data
(owned spaces or a shelf) is refused before anything of
theirs changes, so the remap never strands it; the operator deletes or hands off those
spaces first. Comments and actions the user wrote on other people's spaces keep their
text but are no longer theirs to edit after a remap.

Ordering within a mapping is load-bearing: the new ``users`` row is
created first, children are repointed next, and the old ``users`` row is
deleted last, so no row ever points at a missing principal.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import cast

from sqlalchemy import (
    Column,
    ColumnElement,
    Engine,
    UniqueConstraint,
    and_,
    delete,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy.engine import CursorResult
from sqlalchemy.orm import Session, aliased
from sqlalchemy.sql.expression import FromClause

from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlConversationLabel,
    SqlHost,
    SqlMemory,
    SqlSessionPermission,
    SqlUser,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_memory_actor_type
from omnigent.db.query_context import query_name_scope
from omnigent.server.auth import _RESERVED_USERS, level_rank
from omnigent.stores.conversation_store import (
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    TURN_ACTOR_LABEL_KEY,
    family_pinned_label_key,
    muted_label_key,
    pinned_label_key,
)
from omnigent.stores.sandbox_profile_store import PROFILE_LABEL_PREFIX
from omnigent.stores.space_store import NotFound, SpaceStore

# Columns that hold a user id, by name. ``session_permissions`` has its own
# merge rule and ``users`` is the principal row, so both are handled apart.
_USER_ID_COLUMN_NAMES = frozenset({"user_id", "created_by", "owner_id", "requested_by"})
_HANDLED_SEPARATELY = frozenset({SqlUser.__tablename__, SqlSessionPermission.__tablename__})
_MEMORY_ACTOR_ID_COLUMN = cast(Column, SqlMemory.__table__.c.actor_id)

# ``conversation_labels`` holds user ids too: in the key of the per-user labels
# (built by these helpers, so a hashed long id maps as the server maps it) and in
# the value of ``_USER_ID_VALUE_LABEL_KEYS``.
_USER_SCOPED_LABEL_KEYS = (pinned_label_key, muted_label_key, family_pinned_label_key)
# Label keys whose value is a user id: the turn actor, who started and stopped a
# Factory session, and a sandbox profile's owner.
_USER_ID_VALUE_LABEL_KEYS = (
    TURN_ACTOR_LABEL_KEY,
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    PROFILE_LABEL_PREFIX + "user_id",
)
_LABEL_DELETE_CHUNK = 500


def user_id_columns() -> list[Column]:
    """Every column the remap rewrites with a plain ``old -> new`` update.

    Read from the models: any ``user_id`` / ``created_by`` column, plus the
    user-owned ``memories.actor_id``. ``users`` and ``session_permissions``
    are excluded because the remap rewrites them with their own logic.

    :returns: Columns in table-name order, e.g. ``[agents.created_by, ...]``.
    """
    columns = [
        column
        for metadata in (OmnigentBase.metadata, ConversationBase.metadata)
        for table in metadata.tables.values()
        if table.name not in _HANDLED_SEPARATELY
        for column in table.columns
        if column.name in _USER_ID_COLUMN_NAMES
    ]
    columns.append(_MEMORY_ACTOR_ID_COLUMN)
    return sorted(columns, key=lambda column: (column.table.name, column.name))


def _owned_by(source: FromClause, column: Column, user_id: str) -> list[ColumnElement[bool]]:
    """WHERE terms for ``column``'s rows owned by ``user_id`` in this workspace.

    :param source: The table or an alias of it.
    """
    terms = [source.c[column.name] == user_id, source.c.workspace_id == current_workspace_id()]
    if column is _MEMORY_ACTOR_ID_COLUMN:
        terms.append(source.c.actor_type == encode_memory_actor_type("user"))
    return terms


def _unique_keys(column: Column) -> list[list[Column]]:
    """Unique keys (PK, unique constraints, unique indexes) containing ``column``."""
    table = column.table
    keys = [list(table.primary_key.columns)]
    keys += [
        list(constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    ]
    keys += [list(index.columns) for index in table.indexes if index.unique]
    return [key for key in keys if column in key]


def _drop_colliding_rows(session: Session, column: Column, old_id: str, new_id: str) -> int:
    """Delete ``old_id`` rows whose key would collide once moved to ``new_id``.

    The existing ``new_id`` row wins. Rows are matched by an old/new self-join
    on the rest of each unique key, then deleted by primary key, which is
    portable (no same-table subquery in a DELETE).

    :returns: Number of rows deleted, e.g. ``2``.
    """
    table = column.table
    primary_key = list(table.primary_key.columns)
    doomed: set[tuple[object, ...]] = set()
    for key in _unique_keys(column):
        old_row, new_row = table.alias("old_row"), table.alias("new_row")
        same_key = [
            new_row.c[other.name] == old_row.c[other.name] for other in key if other is not column
        ]
        found = session.execute(
            select(*[old_row.c[pk.name] for pk in primary_key])
            .join(new_row, and_(*same_key, *_owned_by(new_row, column, new_id)))
            .where(*_owned_by(old_row, column, old_id))
        ).all()
        doomed.update(tuple(row) for row in found)
    for pk_values in doomed:
        session.execute(
            delete(table).where(
                *[pk == value for pk, value in zip(primary_key, pk_values, strict=True)]
            )
        )
    return len(doomed)


def _remap_labels(session: Session, old_id: str, new_id: str) -> int:
    """Move ``old_id``'s labels to ``new_id``: per-user keys and turn-actor values.

    A per-user key the new id already holds on the same conversation wins; the
    old row is dropped.

    :returns: Number of label rows deleted or changed, e.g. ``3``.
    """
    labels = SqlConversationLabel
    in_workspace = labels.workspace_id == current_workspace_id()
    changed = 0
    for key_for in _USER_SCOPED_LABEL_KEYS:
        old_key, new_key = key_for(old_id), key_for(new_id)
        kept = set(
            session.execute(
                select(labels.conversation_id).where(in_workspace, labels.key == new_key)
            ).scalars()
        )
        doomed = [
            conversation_id
            for conversation_id in session.execute(
                select(labels.conversation_id).where(in_workspace, labels.key == old_key)
            ).scalars()
            if conversation_id in kept
        ]
        for start in range(0, len(doomed), _LABEL_DELETE_CHUNK):
            changed += cast(
                CursorResult[tuple[object]],
                session.execute(
                    delete(labels).where(
                        in_workspace,
                        labels.key == old_key,
                        labels.conversation_id.in_(doomed[start : start + _LABEL_DELETE_CHUNK]),
                    )
                ),
            ).rowcount
        changed += cast(
            CursorResult[tuple[object]],
            session.execute(
                update(labels).where(in_workspace, labels.key == old_key).values(key=new_key)
            ),
        ).rowcount
    changed += cast(
        CursorResult[tuple[object]],
        session.execute(
            update(labels)
            .where(in_workspace, labels.key.in_(_USER_ID_VALUE_LABEL_KEYS), labels.value == old_id)
            .values(value=new_id)
        ),
    ).rowcount
    return changed


def _carry_account_generation(
    session: Session,
    columns: list[Column],
    old_id: str,
    old_generation: str | None,
    new_generation: str | None,
) -> None:
    """Re-stamp ``old_id``'s rows from ``old_generation`` to ``new_generation``.

    Rows that carry ``account_generation`` (scheduled tasks, hosts, device
    grants, tokens) are valid only while it equals their owner's. The new user
    can hold a different one on a ``--force`` merge, so the rows that were live
    for ``old_id`` follow it. Rows already stale for ``old_id`` stay stale, so a
    revoked grant is not revived.
    """
    if old_generation == new_generation:
        return
    for column in columns:
        table = column.table
        if column.name == "user_id" and "account_generation" in table.c:
            session.execute(
                update(table)
                .where(
                    *_owned_by(table, column, old_id),
                    table.c.account_generation.is_not_distinct_from(old_generation),
                )
                .values(account_generation=new_generation)
            )


def _lock_host_collisions_and_check_tombstones(
    session: Session,
    old_id: str,
    new_id: str,
) -> bool:
    """Lock same-name host collisions and detect cleanup tombstones."""
    old_host = aliased(SqlHost)
    new_host = aliased(SqlHost)
    collisions = session.execute(
        select(old_host, new_host)
        .join(
            new_host,
            and_(
                new_host.workspace_id == old_host.workspace_id,
                new_host.user_id == new_id,
                new_host.name == old_host.name,
            ),
        )
        .where(
            old_host.workspace_id == current_workspace_id(),
            old_host.user_id == old_id,
        )
        .with_for_update()
    ).all()
    return any(
        old_row.deleted_at is not None or new_row.deleted_at is not None
        for old_row, new_row in collisions
    )


@dataclass
class RemapReport:
    """What an identity remap did (or would do, for a dry run).

    :param mapping: The resolved ``old -> new`` identity map applied,
        e.g. ``{"alice": "alice@example.com"}``.
    :param per_table: Count of rows changed per table, e.g.
        ``{"users": 2, "session_permissions": 5, "comments": 1}``.
        Only tables that changed appear.
    :param skipped_missing: Old ids that had no ``users`` row (nothing
        to migrate), e.g. ``["ghost"]``.
    :param refused: ``old -> new`` pairs skipped because ``new`` already
        existed as a distinct user and ``force`` was not set, e.g.
        ``["alice -> bob@example.com"]``.
    :param refused_spaces: ``old -> new`` pairs skipped because ``old`` holds space
        data the remap cannot move, e.g. ``["alice -> alice@example.com"]``.
    :param committed: ``True`` if the transaction was committed,
        ``False`` for a dry run (changes rolled back).
    """

    mapping: dict[str, str]
    per_table: dict[str, int] = field(default_factory=dict)
    skipped_missing: list[str] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    refused_spaces: list[str] = field(default_factory=list)
    committed: bool = False

    def _bump(self, table: str, n: int = 1) -> None:
        """Increment the per-table counter (internal helper).

        :param table: Table name key, e.g. ``"users"``.
        :param n: Amount to add (default 1).
        """
        if n:
            self.per_table[table] = self.per_table.get(table, 0) + n


def build_domain_mapping(engine: Engine, domain: str) -> dict[str, str]:
    """Build an ``old -> new`` map appending ``@domain`` to bare usernames.

    Reads every ``users`` row and maps each bare username (no ``@``) to
    ``username@domain``. Rows whose id already contains ``@`` (already
    an email) and the reserved sentinels (``"local"``, ``"__public__"``)
    are skipped — they need no remap.

    :param engine: SQLAlchemy engine bound to the target database.
    :param domain: Email domain to append, e.g. ``"example.com"``
        (a leading ``@`` is tolerated and stripped).
    :returns: The mapping, e.g. ``{"alice": "alice@example.com"}``.
    """
    domain = domain.lstrip("@").strip().lower()
    mapping: dict[str, str] = {}
    with (
        query_name_scope("omnigent.identity_migration.build_domain_mapping"),
        Session(engine) as session,
    ):
        ids = (
            session.execute(
                select(SqlUser.id).where(SqlUser.workspace_id == current_workspace_id())
            )
            .scalars()
            .all()
        )
    for uid in ids:
        if "@" in uid or uid in _RESERVED_USERS:
            continue
        mapping[uid] = f"{uid}@{domain}"
    return mapping


def _holds_space_data(user: SqlUser, space_store: SpaceStore | None, *, prune: bool) -> bool:
    """Whether *user* has space data a remap would strand.

    Their own spaces and shelf are in *space_store*, owned under their username's
    registration. The shelf counts only while it pins, shows or keeps hidden a space that still
    exists: unpinning, hiding and deleting a space leave its documents and IDs behind, and those
    strand nothing. Each check reads at most a few pages; more session documents than that count
    as holding data.
    """
    if space_store is None:
        return False
    from omnigent.db.account_authority import account_registration
    from omnigent.spaces.access import workspace_registration
    from omnigent.spaces.documents import ImmutableDocumentStore
    from omnigent.spaces.service import _STATE_STORE_LIMITS, SHELF_ROOT, SPACE_FOLDERS_MARKER
    from omnigent.stores.space_store import NotFound as SpaceNotFound

    registration = workspace_registration(account_registration(user.created_at))
    if space_store.owns_any(user.id, owner_registration=registration):
        return True
    files = space_store.user_files(user.id, owner_registration=registration)
    # What they keep for other people's spaces (drafts, viewer records, space sessions)
    # lives here too; a marker written before the first such folder says so in one read.
    # Their folders for their own spaces are counted with those spaces above.
    try:
        files.read_json(SPACE_FOLDERS_MARKER)
        return True
    except SpaceNotFound:
        pass
    shelf = ImmutableDocumentStore(
        space_store.user_files(user.id, owner_registration=registration),
        SHELF_ROOT,
        limits=_STATE_STORE_LIMITS,
    )
    try:

        def any_live(ids: list) -> bool:
            # Pins and session lists keep the IDs of spaces deleted since; only a space
            # still there would be stranded.
            wanted = [i for i in ids if isinstance(i, str)]
            return bool(wanted) and bool(space_store.get_many(wanted))

        pins = shelf.get("pins", "all")
        items = pins.value.get("items") if pins is not None else None
        if isinstance(items, list) and any_live(
            [item.get("id") for item in items if isinstance(item, dict)]
        ):
            return True
        # A session's document keeps the spaces hidden from it, so a live shown or hidden space
        # is data. A document naming no space still there is dead history: a run that prunes
        # removes it, and both kinds of run scan the same bounded pages, so a dry run predicts
        # the real one. Documents beyond the pages read count as holding data.
        cursor = None
        pruned = 0
        for _ in range(_SHELF_PAGES):
            page = shelf.list("sessions", limit=_SHELF_SESSIONS_PER_PAGE, cursor=cursor)
            for document in page.items:
                listed = [
                    space_id
                    for key in ("spaces", "hidden")
                    if isinstance(document.value.get(key), list)
                    for space_id in document.value[key]
                    if isinstance(space_id, str)
                ]
                if any_live(listed):
                    return True
                if prune and pruned < _SHELF_PRUNE_DOCUMENTS:
                    digest = hashlib.sha256(
                        f"{document.id}\n{document.version}".encode()
                    ).hexdigest()
                    shelf.delete(
                        "sessions",
                        document.id,
                        document.version,
                        "sessions-prune-" + digest[:32],
                        user.id,
                    )
                    pruned += 1
            cursor = page.next_cursor
            if cursor is None:
                return False
    except NotFound:
        return False
    return True


# A shelf's session documents a check reads: pages, and documents per page. A run removes at most
# _SHELF_PRUNE_DOCUMENTS dead ones; the rest are read past and refuse the remap until a later run.
_SHELF_PAGES = 10
_SHELF_SESSIONS_PER_PAGE = 50
_SHELF_PRUNE_DOCUMENTS = 500


def remap_identities(
    engine: Engine,
    mapping: dict[str, str],
    *,
    dry_run: bool = True,
    force: bool = False,
    space_store: SpaceStore | None = None,
) -> RemapReport:
    """Rewrite user-identity strings across the database in one transaction.

    For each ``old -> new`` pair (``old == new`` is skipped):

    1. If no ``users`` row exists for ``old``, record it in
       ``skipped_missing`` and move on (there is no principal to move).
    2. Ensure the ``new`` ``users`` row exists. If ``new`` is absent, a
       row is created carrying ``old``'s ``is_admin`` / ``password_hash``
       / timestamps / ``account_generation`` / ``deleted_at``. If ``new``
       already exists as a *distinct* user, the pair is **refused** unless
       ``force`` is set (avoids silently merging two people / privilege
       levels); with ``force`` the rows merge, ``is_admin`` becomes
       ``old OR new`` and ``old``'s live rows take ``new``'s
       ``account_generation``.
    3. Repoint every user-id-bearing child column from ``old`` to ``new``
       (see :func:`user_id_columns`; grants merge by max level on a
       conversation collision, other rows keep the existing ``new`` row).
       Per-user ``conversation_labels`` keys (pinned, muted, family-pinned)
       move to ``new``'s key and ``omnigent.turn_actor`` values are
       rewritten; a key ``new`` already holds on a conversation wins.
    4. Delete the ``old`` ``users`` row.

    :param engine: SQLAlchemy engine bound to the target database.
    :param mapping: ``old -> new`` identity map, e.g.
        ``{"alice": "alice@example.com"}``.
    :param dry_run: When ``True`` (default), all changes are rolled back
        and the report reflects what *would* happen. ``False`` commits.
    :param force: Allow merging onto an existing distinct ``new`` user.
    :param space_store: The server's space store, to refuse users who own spaces or
        have a shelf (see the module docstring). ``None`` skips that check.
    :returns: A :class:`RemapReport` describing the outcome.
    """
    report = RemapReport(mapping=dict(mapping))
    existing_tables = set(inspect(engine).get_table_names())
    has_hosts = SqlHost.__tablename__ in existing_tables
    columns = [column for column in user_id_columns() if column.table.name in existing_tables]

    with (
        query_name_scope("omnigent.identity_migration.remap_identities"),
        Session(engine) as session,
    ):
        if engine.dialect.name == "sqlite":
            session.execute(text("BEGIN IMMEDIATE"))
        for old_id, new_id in mapping.items():
            if old_id == new_id:
                continue

            old_user = session.get(SqlUser, (current_workspace_id(), old_id))
            if old_user is None:
                report.skipped_missing.append(old_id)
                continue

            if _holds_space_data(old_user, space_store, prune=not dry_run):
                report.refused_spaces.append(f"{old_id} -> {new_id}")
                continue

            new_user = session.get(SqlUser, (current_workspace_id(), new_id))
            if new_user is not None:
                if not force:
                    report.refused.append(f"{old_id} -> {new_id}")
                    continue

            if has_hosts and _lock_host_collisions_and_check_tombstones(session, old_id, new_id):
                report.refused.append(f"{old_id} -> {new_id}")
                continue

            if new_user is not None:
                # Merge: the surviving (new) row gains admin if either had it.
                new_user.is_admin = new_user.is_admin or old_user.is_admin
                report._bump("users")  # merged
            else:
                session.add(
                    SqlUser(
                        id=new_id,
                        is_admin=old_user.is_admin,
                        password_hash=old_user.password_hash,
                        created_at=old_user.created_at,
                        last_login_at=old_user.last_login_at,
                        account_generation=old_user.account_generation,
                        deleted_at=old_user.deleted_at,
                    )
                )
                session.flush()  # new row must exist before children repoint
                report._bump("users")  # created

            # ── session_permissions: per-row so a (new, conv) collision
            # merges to the higher level instead of violating the PK.
            old_grants = (
                session.execute(
                    select(SqlSessionPermission).where(
                        SqlSessionPermission.workspace_id == current_workspace_id(),
                        SqlSessionPermission.user_id == old_id,
                    )
                )
                .scalars()
                .all()
            )
            for grant in old_grants:
                existing = session.get(
                    SqlSessionPermission, (current_workspace_id(), new_id, grant.conversation_id)
                )
                if existing is not None:
                    if level_rank(grant.level) > level_rank(existing.level):
                        existing.level = grant.level
                    session.delete(grant)
                else:
                    grant.user_id = new_id
                report._bump("session_permissions")
            session.flush()

            _carry_account_generation(
                session,
                columns,
                old_id,
                old_user.account_generation,
                (new_user or old_user).account_generation,
            )

            # ── Every other user-id column, derived from the models. Rows
            # whose new key already exists are dropped first (the existing
            # row wins), then the rest move with one bulk UPDATE.
            for column in columns:
                table = column.table
                report._bump(table.name, _drop_colliding_rows(session, column, old_id, new_id))
                result = cast(
                    CursorResult[tuple[object]],
                    session.execute(
                        update(table)
                        .where(*_owned_by(table, column, old_id))
                        .values({column.name: new_id})
                    ),
                )
                report._bump(table.name, result.rowcount or 0)
            if SqlConversationLabel.__tablename__ in existing_tables:
                report._bump(
                    SqlConversationLabel.__tablename__, _remap_labels(session, old_id, new_id)
                )
            session.flush()

            # ── Finally remove the old principal; children are repointed.
            session.delete(old_user)
            report._bump("users_deleted")
            session.flush()

        if dry_run:
            session.rollback()
            report.committed = False
        else:
            session.commit()
            report.committed = True

    return report
