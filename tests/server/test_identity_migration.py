"""Tests for the accounts → OIDC identity remap.

Covers :func:`omnigent.server.identity_migration.remap_identities` and
``build_domain_mapping`` against a real SQLite database, plus the
``omnigent debug migrate-accounts-to-oidc`` CLI wrapper via Click's
``CliRunner``.

The load-bearing properties: every user-id-bearing column is repointed,
``is_admin`` survives the move, dry runs mutate nothing, grant
collisions merge to the higher level, and an existing distinct NEW id
is refused without ``--force``.
"""

from __future__ import annotations

import asyncio
import inspect
import re
import shutil
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from omnigent.cli import cli
from omnigent.db.account_authority import account_authority_scope, account_checks_scope
from omnigent.db.db_models import (
    ConversationBase,
    OmnigentBase,
    SqlAccountToken,
    SqlAgent,
    SqlComment,
    SqlConversationItem,
    SqlConversationLabel,
    SqlDeviceGrant,
    SqlHost,
    SqlMemory,
    SqlPolicy,
    SqlPreference,
    SqlProject,
    SqlScheduledTask,
    SqlUser,
    SqlUserDailyCost,
    SqlWorkflow,
    SqlWorkflowShare,
)
from omnigent.db.enum_codecs import (
    encode_account_token_kind,
    encode_agent_kind,
    encode_comment_status,
    encode_host_status,
    encode_item_status,
    encode_item_type,
    encode_memory_actor_type,
    encode_policy_scope,
    encode_policy_type,
)
from omnigent.db.utils import get_or_create_engine
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.device_grant_store import DeviceGrantStore
from omnigent.server.identity_migration import (
    _USER_ID_VALUE_LABEL_KEYS,
    _USER_SCOPED_LABEL_KEYS,
    build_domain_mapping,
    remap_identities,
    user_id_columns,
)
from omnigent.server.passwords import hash_password
from omnigent.server.scheduled.fire import _owner_is_deleted
from omnigent.stores import conversation_store, sandbox_profile_store
from omnigent.stores.conversation_store import (
    FACTORY_STARTED_BY_LABEL_KEY,
    FACTORY_STOPPED_BY_LABEL_KEY,
    TURN_ACTOR_LABEL_KEY,
    family_pinned_label_key,
    muted_label_key,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
from tests.spaces.grant_store import SpaceGrantStore

# Row IDs the tests share; what each one names varies by table.
_ID_A = "747618b4b2dd94383e50ddf180ceddc3"  # pragma: allowlist secret
_ID_B = "12a6858438cb1aa1b9e00dc79bb04dd9"  # pragma: allowlist secret
_ID_C = "8af356d908005a65f872c246158c6293"  # pragma: allowlist secret
_ID_D = "5a719585ea684939a0dc82fd321b8348"  # pragma: allowlist secret
_ID_E = "07d47e6d61e34c79a4fab73c1a1b8790"  # pragma: allowlist secret


def _conversation(db_uri: str) -> str:
    """Create a conversation and return its id (FK target for grants)."""
    return SqlAlchemyConversationStore(db_uri).create_conversation().id


# ── build_domain_mapping ──────────────────────────────────────────


def test_build_domain_mapping_skips_emails_and_reserved(db_uri: str) -> None:
    """Bare usernames map to ``user@domain``; emails / reserved are skipped.

    A user already keyed by email needs no remap, and the ``local`` /
    ``__public__`` sentinels must never be rewritten.
    """
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    account_store.create_user_with_password("carol@already.com", hash_password("password123"))
    # The "local" sentinel row is created by migrations; ensure it exists.
    SqlAlchemyPermissionStore(db_uri).ensure_user("local", is_admin=True)

    engine = get_or_create_engine(db_uri)
    mapping = build_domain_mapping(engine, "example.com")

    assert mapping == {"alice": "alice@example.com", "bob": "bob@example.com"}


def test_build_domain_mapping_strips_leading_at(db_uri: str) -> None:
    """A ``--domain @example.com`` value is tolerated (leading @ stripped)."""
    SqlAlchemyAccountStore(db_uri).create_user_with_password("alice", hash_password("password123"))
    mapping = build_domain_mapping(get_or_create_engine(db_uri), "@example.com")
    assert mapping == {"alice": "alice@example.com"}


# ── remap_identities: the core move ───────────────────────────────


def test_remap_moves_user_grant_and_admin(db_uri: str) -> None:
    """A committed remap moves the user row + grant and preserves is_admin."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
    )

    assert report.committed is True
    # Old principal is gone; new one exists and kept admin.
    assert account_store.get_user("alice") is None
    new_user = account_store.get_user("alice@example.com")
    assert new_user is not None
    assert new_user.is_admin is True
    # The grant moved to the new id at the same level.
    moved = perm_store.get("alice@example.com", conv_id)
    assert moved is not None and moved.level == 3
    assert perm_store.get("alice", conv_id) is None


def _space_service(db_uri: str, store, user: str):  # type: ignore[no-untyped-def]
    """*user*'s space service, with the viewer the space routes would resolve."""
    from omnigent.spaces.access import PermissionStoreSpaceAccess
    from omnigent.spaces.service import SpaceService, SpaceViewer

    permissions = SpaceGrantStore(db_uri)
    registration = permissions.account_registrations([user]).get(user)
    access = PermissionStoreSpaceAccess(store, permissions)
    return SpaceService(store, access, SpaceViewer(user, registration))


def test_remap_refuses_a_user_with_spaces_and_leaves_them_reachable(db_uri: str, tmp_path) -> None:
    """Spaces live outside these tables, so a user holding them is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    accounts.create_user_with_password("carol", hash_password("password123"))
    board = _space_service(db_uri, store, "alice").create("Synthetic board")
    _space_service(db_uri, store, "alice").pin(board["id"], {"pinned": True})
    permissions.grant_for_space("bob", board["id"], 2)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com", "carol": "carol@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    # Carol has no space data, so her remap goes ahead in the same run.
    assert account_store_ids(db_uri) >= {"alice", "carol@example.com"}
    assert accounts.get_user("carol") is None
    # Alice keeps her space, her pin and her collaborator.
    alice = _space_service(db_uri, store, "alice")
    assert [item["id"] for item in alice.list_owned()["items"]] == [board["id"]]
    assert [item["id"] for item in alice.shelf()["pinned"]] == [board["id"]]
    assert [item["id"] for item in _space_service(db_uri, store, "bob").shared()["items"]] == [
        board["id"]
    ]


def test_remap_refuses_a_user_whose_only_shelf_entry_is_a_hidden_space(
    db_uri: str, tmp_path
) -> None:
    """A space someone shares, shown beside a session and then hidden, is still the user's
    shelf history: the user is refused, not stranded."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    permissions = SpaceGrantStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    accounts.create_user_with_password("bob", hash_password("password123"))
    board = _space_service(db_uri, store, "bob").create("Synthetic board")
    permissions.grant_for_space("alice", board["id"], 1)
    alice = _space_service(db_uri, store, "alice")
    alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.link_session(board["id"], "a" * 32, {"linked": False})

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]


@pytest.mark.parametrize("left", ["pinned", "shown_beside_a_session"])
def test_remap_goes_ahead_once_a_user_deleted_a_space_still_on_their_shelf(
    db_uri: str, tmp_path, left: str
) -> None:
    """Deleting the space is enough: the shelf keeping its ID strands nothing."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    if left == "pinned":
        alice.pin(board["id"], {"pinned": True})
    else:
        alice.link_session(board["id"], "a" * 32, {"linked": True})
    alice.delete(board["id"])

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == []


def test_remap_goes_ahead_once_a_user_deleted_their_spaces_and_cleared_the_shelf(
    db_uri: str, tmp_path
) -> None:
    """Following the refusal's advice works: unpinned, hidden and deleted, nothing of the
    user's is left to strand, even though the shelf keeps its emptied documents."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    alice.pin(board["id"], {"pinned": True})

    def remap() -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=False,
            space_store=store,
        )
        return report.refused_spaces

    assert remap() == ["alice -> alice@example.com"]
    alice.pin(board["id"], {"pinned": False})
    alice.delete(board["id"])

    assert remap() == []
    assert accounts.get_user("alice@example.com") is not None


@pytest.mark.parametrize("sessions", [49, 50, 51, 201, 260])
def test_remap_goes_ahead_after_spaces_were_shown_and_hidden_beside_many_sessions(
    db_uri: str, tmp_path, sessions: int
) -> None:
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    alice = _space_service(db_uri, store, "alice")
    board = alice.create("Synthetic board")
    for n in range(sessions):
        session_id = f"s{n:03d}" + "0" * 28
        alice.link_session(board["id"], session_id, {"linked": True})
        alice.link_session(board["id"], session_id, {"linked": False})
    alice.delete(board["id"])

    def remap(dry_run: bool) -> list[str]:
        report = remap_identities(
            get_or_create_engine(db_uri),
            {"alice": "alice@example.com"},
            dry_run=dry_run,
            space_store=store,
        )
        return report.refused_spaces

    def session_documents() -> int:
        total, cursor = 0, None
        while True:
            page = alice._shelf.list("sessions", limit=50, cursor=cursor)
            total += len(page.items)
            cursor = page.next_cursor
            if cursor is None:
                return total

    # A dry run predicts the real run, and writes nothing: the documents are still there after it.
    assert session_documents() == sessions
    assert remap(dry_run=True) == []
    assert session_documents() == sessions
    assert remap(dry_run=False) == []
    assert session_documents() == 0
    assert accounts.get_user("alice@example.com") is not None


def account_store_ids(db_uri: str) -> set[str]:
    """Every user ID in the default workspace."""
    with Session(get_or_create_engine(db_uri)) as session:
        return set(session.execute(select(SqlUser.id)).scalars())


def test_remap_repoints_comments_policies_tokens_hosts(db_uri: str) -> None:
    """Every user-id-bearing column is repointed, not just users/grants."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)

    # Seed one row per referencing table keyed on "alice".
    with Session(engine) as s:
        s.add(
            SqlComment(
                id=_ID_A,
                conversation_id=_ID_C,
                path="a.py",
                start_index=0,
                end_index=1,
                body="hi",
                status=encode_comment_status("draft"),
                created_at=1,
                # created_at scaled to epoch-µs, matching the store's invariant.
                updated_at=1_000_000,
                created_by="alice",
            )
        )
        s.add(
            SqlPolicy(
                id=_ID_B,
                name="p",
                session_id=None,
                scope=encode_policy_scope("default"),
                created_at=1,
                type=encode_policy_type("python"),
                handler="x.y",
                created_by="alice",
            )
        )
        s.add(
            SqlAccountToken(
                id="tok_1",
                kind=encode_account_token_kind("invite"),
                user_id=None,
                created_by="alice",
                created_at=1,
                expires_at=10_000_000_000,
            )
        )
        s.add(
            SqlHost(
                user_id="alice",
                name="laptop",
                host_id="a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1",
                status=encode_host_status("offline"),
                created_at=1,
                updated_at=1,
            )
        )
        s.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    with Session(engine) as s:
        assert (
            s.get(
                SqlComment,
                (0, _ID_C, _ID_A),
            ).created_by
            == "alice@example.com"
        )
        assert s.get(SqlPolicy, (0, _ID_B)).created_by == "alice@example.com"
        assert s.get(SqlAccountToken, (0, "tok_1")).created_by == "alice@example.com"
        host_owners = s.execute(select(SqlHost.user_id)).scalars().all()
        assert host_owners == ["alice@example.com"]


def test_remap_refuses_host_name_collision_with_tombstone(db_uri: str) -> None:
    account_store = SqlAlchemyAccountStore(db_uri)
    for user_id in (
        "alice",
        "alice@example.com",
        "bob",
        "bob@example.com",
    ):
        account_store.create_user_with_password(user_id, hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    hosts = [
        SqlHost(
            user_id="alice",
            name="old-tombstone",
            host_id=_ID_E,
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-tombstone-sandbox",
            deleted_at=1,
        ),
        SqlHost(
            user_id="alice@example.com",
            name="old-tombstone",
            host_id=_ID_D,
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-live-sandbox",
        ),
        SqlHost(
            user_id="bob",
            name="new-tombstone",
            host_id="dfe6c207feec41cbaf6b91fafbf7a334",
            status=encode_host_status("online"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="old-live-sandbox",
        ),
        SqlHost(
            user_id="bob@example.com",
            name="new-tombstone",
            host_id="a017ff8f65044b01a68be30a7b4f75cc",
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
            sandbox_provider="modal",
            sandbox_id="new-tombstone-sandbox",
            deleted_at=1,
        ),
    ]
    expected_hosts = {
        host.host_id: (host.user_id, host.sandbox_id, host.deleted_at) for host in hosts
    }
    with Session(engine) as session:
        session.add_all(hosts)
        session.commit()

    report = remap_identities(
        engine,
        {
            "alice": "alice@example.com",
            "bob": "bob@example.com",
        },
        dry_run=False,
        force=True,
    )

    assert report.refused == [
        "alice -> alice@example.com",
        "bob -> bob@example.com",
    ]
    for user_id in ("alice", "alice@example.com", "bob", "bob@example.com"):
        assert account_store.get_user(user_id) is not None
    with Session(engine) as session:
        persisted = {
            host.host_id: (host.user_id, host.sandbox_id, host.deleted_at)
            for host in session.execute(select(SqlHost)).scalars()
        }
    assert persisted == expected_hosts


def test_dry_run_mutates_nothing_but_reports(db_uri: str) -> None:
    """A dry run reports would-change counts but leaves the DB untouched."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=True,
    )

    assert report.committed is False
    # Report still reflects what *would* change.
    assert report.per_table.get("session_permissions") == 1
    assert report.per_table.get("users") == 1
    # But nothing actually moved.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert perm_store.get("alice", conv_id) is not None


def test_grant_collision_merges_to_higher_level(db_uri: str) -> None:
    """When NEW already has a grant on the same conversation, levels merge to max."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=3)  # old has manage
    perm_store.grant("alice@example.com", conv_id, level=1)  # new has read

    # NEW exists distinctly → needs force to merge.
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=True,
    )

    assert report.committed is True
    merged = perm_store.get("alice@example.com", conv_id)
    assert merged is not None and merged.level == 3  # max(3, 1)
    assert perm_store.get("alice", conv_id) is None


def test_grant_collision_keeps_owner_over_comment(db_uri: str) -> None:
    """COMMENT (5) is numerically above OWNER (4) but ranks below it."""
    account_store = SqlAlchemyAccountStore(db_uri)
    perm_store = SqlAlchemyPermissionStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))
    conv_id = _conversation(db_uri)
    perm_store.grant("alice", conv_id, level=5)  # old has comment
    perm_store.grant("alice@example.com", conv_id, level=4)  # new owns it

    remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=True,
    )

    merged = perm_store.get("alice@example.com", conv_id)
    assert merged is not None and merged.level == 4


def test_refuses_existing_new_without_force(db_uri: str) -> None:
    """Mapping onto an existing distinct NEW id is refused unless --force."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("alice@example.com", hash_password("password123"))

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        force=False,
    )

    assert report.refused == ["alice -> alice@example.com"]
    # Both rows untouched.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is not None


def test_skipped_missing_old_user(db_uri: str) -> None:
    """An old id with no users row is recorded in skipped_missing."""
    report = remap_identities(
        get_or_create_engine(db_uri),
        {"ghost": "ghost@example.com"},
        dry_run=False,
    )
    assert report.skipped_missing == ["ghost"]
    assert report.per_table == {}


# ── every user-id column is covered ───────────────────────────────

# Columns that look like user ids by name but hold something else, with why.
_NOT_USER_IDS = {
    ("device_grants", "user_code"),  # the code the user types, not an identity
    ("memories", "actor_type"),  # an enum; actor_id is the remapped column
    ("policies", "factory_params"),  # opaque factory arguments
    ("projects", "owner_team"),  # a team, not a user
    ("scheduled_tasks", "owner_team"),  # a team, not a user
}


def test_every_user_looking_column_is_remapped() -> None:
    """A model that gains a user-id column the remap misses fails here.

    Any column named like a user reference must be rewritten (derived from
    the models), handled by hand (``users.id``, ``session_permissions``), or
    listed in ``_NOT_USER_IDS`` with the reason it is not an identity.
    """
    covered = {(column.table.name, column.name) for column in user_id_columns()}
    covered.add(("session_permissions", "user_id"))
    looks_like_user = re.compile(r"user|owner|actor|_by$|creator|approver|author|requester")
    missed = (
        {
            (table.name, column.name)
            for metadata in (OmnigentBase.metadata, ConversationBase.metadata)
            for table in metadata.tables.values()
            for column in table.columns
            if looks_like_user.search(column.name)
        }
        - covered
        - _NOT_USER_IDS
        - {("users", "id")}
    )
    assert not missed, f"remap_identities does not rewrite {sorted(missed)}"


def test_remap_rewrites_every_derived_column_and_merges_collisions(db_uri: str) -> None:
    """Rows on the old id move to the new id; key collisions keep the new row."""
    account_store = SqlAlchemyAccountStore(db_uri)
    for user_id in ("alice", "alice@example.com"):
        account_store.create_user_with_password(user_id, hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    conversation_id = _ID_C
    with Session(engine) as session:
        session.add_all(
            [
                # Collisions: the new id already has the same key.
                SqlPreference(user_id="alice", key="theme", value="old"),
                SqlPreference(user_id="alice@example.com", key="theme", value="new"),
                SqlPreference(user_id="alice", key="lang", value="en"),
                SqlUserDailyCost(user_id="alice", day_utc="2026-01-01", cost_usd=1, updated_at=1),
                SqlUserDailyCost(
                    user_id="alice@example.com", day_utc="2026-01-01", cost_usd=2, updated_at=1
                ),
                SqlUserDailyCost(user_id="alice", day_utc="2026-01-02", cost_usd=3, updated_at=1),
                SqlMemory(
                    actor_type=encode_memory_actor_type("user"),
                    actor_id="alice",
                    path="/a",
                    content="c",
                    created_at=1,
                    updated_at=1,
                ),
                SqlWorkflowShare(workflow_id=_ID_A, user_id="alice", level=1),
                # No unique key on the column: plain moves.
                SqlProject(id=_ID_B, name="p", user_id="alice", created_at=1),
                SqlAgent(
                    id=_ID_D,
                    created_at=1,
                    name="a",
                    bundle_location="b",
                    kind=encode_agent_kind("user"),
                    created_by="alice",
                ),
                SqlConversationItem(
                    id=_ID_E,
                    conversation_id=conversation_id,
                    response_id="resp",
                    created_at=1,
                    status=encode_item_status("completed"),
                    position=0,
                    type=encode_item_type("message"),
                    data="{}",
                    search_text="",
                    created_by="alice",
                ),
            ]
        )
        session.commit()

    report = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False, force=True)

    assert report.per_table["user_daily_cost"] == 2  # one dropped, one moved
    assert report.per_table["preferences"] == 2
    with Session(engine) as session:
        for column in user_id_columns():
            stale = session.execute(
                select(func.count()).select_from(column.table).where(column == "alice")
            ).scalar_one()
            assert stale == 0, f"{column.table.name}.{column.name} still holds the old id"
        theme = session.get(SqlPreference, (0, "alice@example.com", "theme"))
        assert theme is not None and theme.value == "new"  # existing row wins
        assert session.get(SqlPreference, (0, "alice@example.com", "lang")) is not None
        assert session.get(SqlUserDailyCost, (0, "alice@example.com", "2026-01-02")) is not None
        assert session.get(SqlProject, (0, _ID_B)).user_id == "alice@example.com"


def _hosts(*rows: tuple[str, str, str]) -> list[SqlHost]:
    """Build hosts from ``(user_id, name, host_id)`` triples."""
    return [
        SqlHost(
            user_id=user_id,
            name=name,
            host_id=host_id,
            status=encode_host_status("offline"),
            created_at=1,
            updated_at=1,
        )
        for user_id, name, host_id in rows
    ]


def test_unique_constraint_and_index_collisions_keep_the_existing_row(db_uri: str) -> None:
    """hosts (user+name constraint) and workflows (user+name index) merge, not crash."""
    account_store = SqlAlchemyAccountStore(db_uri)
    for user_id in ("alice", "alice@example.com"):
        account_store.create_user_with_password(user_id, hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    workflow_ids = (_ID_A, _ID_B)
    with Session(engine) as session:
        session.add_all(
            _hosts(
                ("alice", "laptop", "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"),
                ("alice@example.com", "laptop", _ID_D),
            )
        )
        session.add_all(
            SqlWorkflow(
                id=workflow_id,
                user_id=user_id,
                name="nightly",
                description=b"",
                plan=b"",
                created_at=1,
                updated_at=1,
            )
            for workflow_id, user_id in zip(
                workflow_ids, ("alice", "alice@example.com"), strict=True
            )
        )
        session.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False, force=True)

    with Session(engine) as session:
        hosts = session.execute(select(SqlHost.user_id, SqlHost.host_id)).all()
        workflows = session.execute(select(SqlWorkflow.user_id, SqlWorkflow.id)).all()
    assert hosts == [("alice@example.com", _ID_D)]
    assert workflows == [("alice@example.com", workflow_ids[1])]


def test_remap_stays_inside_the_workspace(db_uri: str) -> None:
    """Another workspace's rows keep the old id."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(
            SqlProject(
                id=_ID_B,
                name="mine",
                user_id="alice",
                created_at=1,
                workspace_id=1,
            )
        )
        session.add_all(
            SqlConversationLabel(
                workspace_id=1,
                conversation_id=_ID_B,
                key=key,
                value=value,
                updated_at=1,
            )
            for key, value in {
                pinned_label_key("alice"): "1",
                TURN_ACTOR_LABEL_KEY: "alice",
            }.items()
        )
        session.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    with Session(engine) as session:
        assert session.execute(select(SqlProject.user_id)).scalars().all() == ["alice"]
        assert dict(
            session.execute(select(SqlConversationLabel.key, SqlConversationLabel.value)).all()
        ) == {pinned_label_key("alice"): "1", TURN_ACTOR_LABEL_KEY: "alice"}


def test_remap_skips_tables_missing_from_the_database(db_uri: str) -> None:
    """An older schema without hosts, inbox_items or conversation_labels still remaps the rest."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE hosts"))
        connection.execute(text("DROP TABLE inbox_items"))
        connection.execute(text("DROP TABLE conversation_labels"))

    report = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    assert report.committed and report.per_table["users"] == 1


def test_remap_is_one_transaction(db_uri: str) -> None:
    """A failure part-way through rolls back every earlier rewrite."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(SqlPreference(user_id="alice", key="theme", value="x"))
        session.add(SqlProject(id=_ID_B, name="p", user_id="alice", created_at=1))
        session.commit()
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TRIGGER fail_projects BEFORE UPDATE ON projects "
                "BEGIN SELECT RAISE(ABORT, 'boom'); END"
            )
        )

    with pytest.raises(Exception, match="boom"):
        remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    with Session(engine) as session:
        assert session.execute(select(SqlPreference.user_id)).scalars().all() == ["alice"]


@pytest.mark.parametrize("merge", [False, True], ids=["move", "force-merge"])
def test_migrated_rows_keep_working_after_the_switch(db_uri: str, merge: bool) -> None:
    """Tasks, hosts, grants and tokens follow the new user's account generation."""
    accounts = SqlAlchemyAccountStore(db_uri)
    alice = accounts.create_user_with_password("alice", hash_password("password123"))
    perms = SqlAlchemyPermissionStore(db_uri)
    if merge:
        perms.ensure_user("alice@example.com")  # an OIDC user has no generation
    tasks = SqlAlchemyScheduledTaskStore(db_uri)
    hosts = HostStore(db_uri)
    grants = DeviceGrantStore(db_uri)
    with account_authority_scope("alice", alice.account_generation):
        task = tasks.create(
            scheduled_task_id=_ID_B,
            name="daily",
            prompt="hi",
            rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            timezone="UTC",
            agent_id=_ID_D,
            user_id="alice",
        )
        host = hosts.upsert_on_connect(
            host_id="a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1", name="laptop", user_id="alice"
        )
        grant = grants.create_redeemed_grant(
            "grant_1",
            user_id="alice",
            client_id="slack",
            refresh_token_hash="r" * 64,
            created_at=1_700_000_000,
        )
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(
            SqlAccountToken(
                id="tok_1",
                kind=encode_account_token_kind("invite"),
                user_id="alice",
                account_generation=alice.account_generation,
                created_by="alice",
                created_at=1,
                expires_at=10_000_000_000,
            )
        )
        session.add(
            SqlAccountToken(
                id="tok_stale",
                kind=encode_account_token_kind("invite"),
                user_id="alice",
                account_generation="revoked-generation",
                created_by="alice",
                created_at=1,
                expires_at=10_000_000_000,
            )
        )
        session.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False, force=merge)

    new_generation = None if merge else alice.account_generation
    with Session(engine) as session:
        assert session.get(SqlUser, (0, "alice@example.com")).account_generation == new_generation
        for model, key in (
            (SqlScheduledTask, task.id),
            (SqlHost, host.host_id),
            (SqlDeviceGrant, grant.id),
            (SqlAccountToken, "tok_1"),
        ):
            assert session.get(model, (0, key)).account_generation == new_generation
        # A row revoked before the move stays revoked.
        stale = session.get(SqlAccountToken, (0, "tok_stale"))
        assert (stale.user_id, stale.account_generation) == (
            "alice@example.com",
            "revoked-generation",
        )
    with account_checks_scope(False):
        assert not asyncio.run(
            _owner_is_deleted(SimpleNamespace(permission_store=perms), tasks.get(task.id))
        )
        tasks.update(task.id, state="paused")
        grants.authorize_access(grant.id)
        hosts.bind_sandbox(host.host_id, provider="modal", sandbox_id="sb-1")


def test_a_soft_deleted_user_stays_deleted_under_the_new_id(db_uri: str) -> None:
    """The created user carries ``deleted_at`` instead of coming back to life."""
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.get(SqlUser, (0, "alice")).deleted_at = 5
        session.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    with Session(engine) as session:
        assert session.get(SqlUser, (0, "alice@example.com")).deleted_at == 5


# ── CLI wrapper ───────────────────────────────────────────────────


def test_cli_dry_run_by_default(db_uri: str) -> None:
    """``migrate-to-oidc`` without --commit is a dry run that changes nothing."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com"],
    )

    assert result.exit_code == 0, result.output
    assert "DRY RUN" in result.output
    assert "alice  ->  alice@example.com" in result.output
    # Surfaces the IdP-email-mismatch reminder so the operator verifies
    # the targets match what their IdP returns before committing.
    assert "must match the email your IdP returns" in result.output
    # No --commit → unchanged.
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None


def test_cli_commit_applies(db_uri: str) -> None:
    """``--commit`` applies the remap."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"), is_admin=True)

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "COMMITTED" in result.output
    assert account_store.get_user("alice") is None
    assert account_store.get_user("alice@example.com") is not None


def test_cli_reports_a_user_refused_for_their_spaces(db_uri: str, tmp_path) -> None:
    """``--space-dir`` names the server's spaces, and a refused user is reported."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(tmp_path / "spaces"),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None


@pytest.mark.parametrize("kind", ["missing", "file"])
def test_cli_refuses_a_space_dir_that_is_not_a_directory(db_uri: str, tmp_path, kind: str) -> None:
    """A mistyped ``--space-dir`` fails before anything changes, instead of skipping the
    space check and cutting a space owner off from their spaces."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")
    wrong = tmp_path / "spacez"
    if kind == "file":
        wrong.write_text("not a directory")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(wrong),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "--space-dir" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]
    assert not wrong.is_dir()


def test_cli_dry_run_writes_nothing_in_the_space_dir(db_uri: str, tmp_path) -> None:
    """The space check only reads: a dry run leaves the directory byte for byte as it was,
    stale index entries included."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    root = tmp_path / "spaces"
    store = LocalSpaceStore(str(root))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("bob", hash_password("password123"))
    service = _space_service(db_uri, store, "bob")
    # A marker whose space is gone: an ordinary owner page would repair it away.
    gone = service.create("Synthetic gone")
    shutil.rmtree(root / "spaces" / gone["id"])

    def snapshot() -> dict[str, bytes]:
        return {
            str(path.relative_to(root)): path.read_bytes() if path.is_file() else b"<dir>"
            for path in sorted(root.rglob("*"))
        }

    before = snapshot()
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--space-dir",
            str(root),
        ],
    )

    assert result.exit_code == 0, result.output
    assert snapshot() == before


def test_cli_finds_the_spaces_where_the_servers_config_keeps_them(db_uri: str, tmp_path) -> None:
    """``--config`` checks the space location the server itself uses, so a space owner
    on a server whose spaces live outside the default directory is refused."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text("space_location: custom-spaces\n")
    store = LocalSpaceStore(str(config.parent / "custom-spaces"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "REFUSED (has spaces" in result.output
    assert account_store.get_user("alice") is not None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


def test_a_retired_gadget_location_setting_warns_and_is_ignored(
    tmp_path, caplog: pytest.LogCaptureFixture
) -> None:
    """A pre-rename ``gadget_location`` setting warns and changes nothing: spaces stay
    where ``space_location`` (or the default) says, never at the old value."""
    from omnigent.cli import _default_space_location, _load_config, _space_location

    config = tmp_path / "config.yaml"
    config.write_text("gadget_location: old-gadgets\n")
    cfg = _load_config(str(config))

    with caplog.at_level("WARNING", logger="omnigent.cli"):
        default = _space_location(cfg, str(config))
        moved = _space_location(
            {"gadget_location": "old-gadgets", "space_location": "new-spaces"}, None
        )

    assert default == _default_space_location()
    assert moved == "new-spaces"
    assert (
        "gadget_location has been retired; use space_location (the old value is ignored)"
        in caplog.text
    )


@pytest.mark.parametrize("config_text", ["port: 8000\n", "space_location: missing\n"])
def test_cli_stops_when_the_config_does_not_name_an_existing_space_directory(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, config_text: str
) -> None:
    """A config without space_location leaves the location to the server's data
    directory, which this process can't see, and a named one must exist: either way the
    command changes nothing rather than skip the check."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    # The server's data directory differs from the migration's.
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "migration-data"))
    store = LocalSpaceStore(str(tmp_path / "server-data" / "spaces"))
    config = tmp_path / "server" / "config.yaml"
    config.parent.mkdir()
    config.write_text(config_text)
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    space = _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--config",
            str(config),
            "--commit",
        ],
    )

    assert result.exit_code != 0
    assert "space" in result.output
    assert account_store.get_user("alice") is not None
    assert account_store.get_user("alice@example.com") is None
    assert _space_service(db_uri, store, "alice").get(space["id"])["id"] == space["id"]


@pytest.mark.parametrize("has_default_dir", [False, True], ids=["no_default", "default"])
def test_cli_without_a_space_option_works_as_before_spaces(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch, has_default_dir: bool
) -> None:
    """The command's form from before spaces still runs: it checks this machine's default
    space directory when there is one, and otherwise warns that spaces went unchecked."""
    from omnigent.stores.space_store.local import LocalSpaceStore

    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    account_store.create_user_with_password("bob", hash_password("password123"))
    if has_default_dir:
        store = LocalSpaceStore(str(tmp_path / "data" / "spaces"))
        _space_service(db_uri, store, "alice").create("Synthetic board")

    result = CliRunner().invoke(
        cli,
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com", "--commit"],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("bob@example.com") is not None
    if has_default_dir:
        # Alice owns a space there, so she is refused rather than cut off from it.
        assert "REFUSED (has spaces" in result.output
        assert account_store.get_user("alice") is not None
        assert "WARNING" not in result.output
    else:
        assert "space owners were not checked" in result.output
        assert account_store.get_user("alice@example.com") is not None


def test_cli_refuses_no_spaces_with_a_space_location(db_uri: str, tmp_path) -> None:
    """--no-spaces can't be combined with a location: one of them would be ignored."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--no-spaces",
            "--space-dir",
            str(tmp_path),
        ],
    )
    assert result.exit_code != 0
    assert "--no-spaces" in result.output


def test_cli_requires_a_mapping(db_uri: str) -> None:
    """With neither --domain nor --map, the command errors (nothing to do)."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri])
    assert result.exit_code != 0
    assert "nothing to migrate" in result.output


def test_cli_map_overrides_domain(db_uri: str) -> None:
    """An explicit --map pair wins over the --domain-derived mapping."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))

    result = CliRunner().invoke(
        cli,
        [
            "debug",
            "migrate-accounts-to-oidc",
            db_uri,
            "--domain",
            "example.com",
            "--map",
            "alice=alice@corp.com",
            "--no-spaces",
            "--commit",
        ],
    )

    assert result.exit_code == 0, result.output
    assert account_store.get_user("alice@corp.com") is not None
    assert account_store.get_user("alice@example.com") is None


@pytest.mark.parametrize("bad", ["aliceonly", "=new", "old="])
def test_cli_rejects_malformed_map(db_uri: str, bad: str) -> None:
    """``--map`` without a valid OLD=NEW shape is rejected."""
    result = CliRunner().invoke(cli, ["debug", "migrate-accounts-to-oidc", db_uri, "--map", bad])
    assert result.exit_code != 0


def test_remap_refuses_a_user_with_records_in_another_users_space(
    db_uri: str, tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """What they keep for other people's spaces (viewer-collection records, drafts, space
    sessions) is in their own files, under the old name; a marker their first such folder
    wrote says so in one read, without listing every space they worked on."""
    from omnigent.spaces.service import _mark_space_folders
    from omnigent.stores.space_store.local import LocalSpaceFiles, LocalSpaceStore

    store = LocalSpaceStore(str(tmp_path / "spaces"))
    accounts = SqlAlchemyAccountStore(db_uri)
    accounts.create_user_with_password("alice", hash_password("password123"))
    registration = _space_service(db_uri, store, "alice").viewer.registration
    _mark_space_folders(store.user_files("alice", owner_registration=registration))
    listed: list[str] = []
    real = LocalSpaceFiles.list_page

    def list_page(self, path, **kwargs):  # type: ignore[no-untyped-def]
        listed.append(path)
        return real(self, path, **kwargs)

    monkeypatch.setattr(LocalSpaceFiles, "list_page", list_page)

    report = remap_identities(
        get_or_create_engine(db_uri),
        {"alice": "alice@example.com"},
        dry_run=False,
        space_store=store,
    )

    assert report.refused_spaces == ["alice -> alice@example.com"]
    assert not [path for path in listed if path.startswith("spaces")]


# ── conversation_labels ───────────────────────────────────────────


PROFILE_USER_ID_LABEL_KEY = sandbox_profile_store.PROFILE_LABEL_PREFIX + "user_id"


def _add_labels(engine, conversation_id: str, labels: dict[str, str]) -> None:  # type: ignore[no-untyped-def]
    with Session(engine) as session:
        session.add_all(
            SqlConversationLabel(
                conversation_id=conversation_id, key=key, value=value, updated_at=1
            )
            for key, value in labels.items()
        )
        session.commit()


def _labels(engine, conversation_id: str) -> dict[str, str]:  # type: ignore[no-untyped-def]
    with Session(engine) as session:
        rows = session.execute(
            select(SqlConversationLabel.key, SqlConversationLabel.value).where(
                SqlConversationLabel.conversation_id == conversation_id
            )
        ).all()
    return dict(rows)


def _user_engine(db_uri: str, user_id: str = "alice"):  # type: ignore[no-untyped-def]
    SqlAlchemyAccountStore(db_uri).create_user_with_password(user_id, hash_password("password123"))
    return get_or_create_engine(db_uri)


def test_remap_moves_user_scoped_labels(db_uri: str) -> None:
    """Pins, mutes, family pins, the actors and the profile owner follow the user."""
    engine = _user_engine(db_uri)
    conversation_id = _conversation(db_uri)
    _add_labels(
        engine,
        conversation_id,
        {
            pinned_label_key("alice"): "1700000000000",
            muted_label_key("alice"): "1",
            family_pinned_label_key("alice"): "1700000000001",
            pinned_label_key("bob"): "1700000000002",
            TURN_ACTOR_LABEL_KEY: "alice",
            FACTORY_STARTED_BY_LABEL_KEY: "alice",
            FACTORY_STOPPED_BY_LABEL_KEY: "alice",
            PROFILE_USER_ID_LABEL_KEY: "alice",
            "omnigent.archived_at": "5",
        },
    )
    other_conversation = _conversation(db_uri)
    _add_labels(
        engine,
        other_conversation,
        {TURN_ACTOR_LABEL_KEY: "bob", PROFILE_USER_ID_LABEL_KEY: "bob"},
    )

    report = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    assert report.per_table["conversation_labels"] == 7
    assert _labels(engine, conversation_id) == {
        pinned_label_key("alice@example.com"): "1700000000000",
        muted_label_key("alice@example.com"): "1",
        family_pinned_label_key("alice@example.com"): "1700000000001",
        pinned_label_key("bob"): "1700000000002",
        TURN_ACTOR_LABEL_KEY: "alice@example.com",
        FACTORY_STARTED_BY_LABEL_KEY: "alice@example.com",
        FACTORY_STOPPED_BY_LABEL_KEY: "alice@example.com",
        PROFILE_USER_ID_LABEL_KEY: "alice@example.com",
        "omnigent.archived_at": "5",
    }
    assert _labels(engine, other_conversation) == {
        TURN_ACTOR_LABEL_KEY: "bob",
        PROFILE_USER_ID_LABEL_KEY: "bob",
    }


def test_remap_label_collision_keeps_the_existing_row(db_uri: str) -> None:
    """A per-user label the new id already holds on the conversation wins."""
    engine = _user_engine(db_uri)
    SqlAlchemyAccountStore(db_uri).create_user_with_password(
        "alice@example.com", hash_password("password123")
    )
    both, only_old = _conversation(db_uri), _conversation(db_uri)
    for key_for in _USER_SCOPED_LABEL_KEYS:
        _add_labels(engine, both, {key_for("alice"): "old", key_for("alice@example.com"): "new"})
        _add_labels(engine, only_old, {key_for("alice"): "old"})

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False, force=True)

    assert _labels(engine, both) == {
        key_for("alice@example.com"): "new" for key_for in _USER_SCOPED_LABEL_KEYS
    }
    assert _labels(engine, only_old) == {
        key_for("alice@example.com"): "old" for key_for in _USER_SCOPED_LABEL_KEYS
    }


def test_remap_moves_labels_of_a_long_id(db_uri: str) -> None:
    """An id too long for the key column is stored hashed; its labels still move."""
    long_id = "a" * 200
    engine = _user_engine(db_uri, long_id)
    assert pinned_label_key(long_id).startswith("omnigent.pinned.h:")
    conversation_id = _conversation(db_uri)
    _add_labels(engine, conversation_id, {pinned_label_key(long_id): "1"})

    remap_identities(engine, {long_id: "alice@example.com"}, dry_run=False)

    assert _labels(engine, conversation_id) == {pinned_label_key("alice@example.com"): "1"}


def test_dry_run_leaves_labels_alone(db_uri: str) -> None:
    engine = _user_engine(db_uri)
    conversation_id = _conversation(db_uri)
    labels = {pinned_label_key("alice"): "1", TURN_ACTOR_LABEL_KEY: "alice"}
    _add_labels(engine, conversation_id, labels)

    report = remap_identities(engine, {"alice": "alice@example.com"})

    assert report.per_table["conversation_labels"] == 2
    assert _labels(engine, conversation_id) == labels


# Label keys that hold no user id, with what they hold instead.
_LABELS_WITHOUT_A_USER_ID = {
    "FORK_SOURCE_LABEL_KEY": "a conversation id",
    "SEED_ORIGIN_HOST_LABEL_KEY": "a host id",
    "SEED_ORIGIN_CWD_LABEL_KEY": "a path",
    "FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY": "a native session id",
    "FORK_CARRY_HISTORY_LABEL_KEY": "a flag",
    "CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY": "a flag",
    "CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY": "a mode name",
    "PROJECT_LABEL_KEY": "a project id",
    "SIDE_CHAT_LABEL_KEY": "a flag",
    "SIDE_CHAT_SOURCE_LABEL_KEY": "a conversation id",
    "ARCHIVED_AT_LABEL_KEY": "a timestamp",
    "AUTO_ARCHIVED_AT_LABEL_KEY": "a timestamp",
    "SCHEDULED_TASK_ORIGIN_LABEL_KEY": "a task id",
    "SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY": "a digest",
    "SCHEDULED_TASK_RUN_LABEL_KEY": "a run id",
    "SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY": "a run id",
    "SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX": "a run id",
    "SCHEDULED_TASK_ACTIVITY_LABEL_KEY": "a run id",
    "KEEP_LABEL_KEY": "a reason",
    "FINDING_LABEL_PREFIX": "a reason",
    "SCHEDULED_TASK_SOURCE_LABEL_KEY": "a task id",
    "SCHEDULED_TASK_LAUNCH_LABEL_KEY": "a task id",
    "SCHEDULED_TASK_OUTCOME_LABEL_KEY": "a run id and outcome report",
    "CREATED_BY_SESSION_LABEL_KEY": "a session id",
    "LOOP_TIMER_LABEL_KEY": "a loop timer id",
    "LOOP_TIMER_LABEL_PREFIX": "a loop timer key prefix",
    "LOOP_TIMER_SUPERSEDED_LABEL_KEY": "a loop timer id",
    "PROJECT_CLEANUP_COMPLETED_LABEL_KEY": "a project id and cleanup fingerprint",
    "PROJECT_CLEANUP_MEMBER_LABEL_KEY": "a cleanup marker",
    "PROJECT_IDENTITY_LABEL_KEY": "a project identity id",
    "PROJECT_IDENTITY_PENDING_LABEL_KEY": "a project identity id",
    "ROLE_APPROVAL_REQUIRED_LABEL_KEY": "a flag",
    "SERVER_OWNED_LABEL_PREFIX": "a prefix for server-owned labels",
    "_SANDBOX_REPO_LABEL_KEY": "a repository",
    "_SANDBOX_REQUESTED_HOST_ID_LABEL_KEY": "a host id",
    "CLOSED_LABEL_KEY": "a flag",
    "INTENTIONALLY_STOPPED_LABEL_KEY": "a flag",
    "LATEST_ACTIVITY_ERROR_LABEL_KEY": "an error message",
    "LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY": "a response id",
    "AUTO_COMPACT_WINDOW_LABEL_KEY": "a token count",
    "BUFFERED_ITEM_LABEL_PREFIX": "an item id",
    "CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY": "a device id",
    "RETIRED_PROJECT_LABEL_KEY": "an empty string",
    "ROLE_LAUNCH_WITHDRAWN_LABEL_KEY": "a flag",
    "RUN_INTERRUPTED_AT_LABEL_KEY": "a timestamp",
    "SCHEDULED_TASK_POLICIES_LABEL_KEY": "a task id",
    "SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY": "a response id",
    "STARTUP_FAILURE_LABEL_PREFIX": "an error message",
    "STUCK_LABEL_KEY": "a stuck tool call",
    "STUCK_NOTIFIED_LABEL_KEY": "a notice receipt",
}
# Per-user key prefixes; remap_identities moves them through _USER_SCOPED_LABEL_KEYS.
_LABELS_WITH_A_USER_ID_IN_THE_KEY = {
    "PINNED_LABEL_KEY",
    "MUTED_LABEL_KEY",
    "FAMILY_PIN_LABEL_PREFIX",
}
# Sandbox profile labels that hold no user id (the one that does is in _USER_ID_VALUE_LABEL_KEYS).
_PROFILE_LABELS_WITHOUT_A_USER_ID = {
    sandbox_profile_store.PROFILE_LABEL_PREFIX + field
    for field in ("provider", "id", "revision", "name", "description:0", "description:1")
}


def test_every_user_scoped_label_is_remapped() -> None:
    """A label key the stores gain must be remapped or listed as holding no user id.

    Covers the key constants and per-user key helpers (any ``*_label_key(user_id)``)
    of the conversation store, and the sandbox profile label keys.
    """
    constants = {
        name
        for name, value in vars(conversation_store).items()
        if name.endswith(("_LABEL_KEY", "_LABEL_PREFIX"))
        and value not in _USER_ID_VALUE_LABEL_KEYS
    }
    unknown = constants - _LABELS_WITHOUT_A_USER_ID.keys() - _LABELS_WITH_A_USER_ID_IN_THE_KEY
    assert not unknown, (
        f"{sorted(unknown)}: does the label hold a user id? If so remap it in "
        "identity_migration._remap_labels, else add it to _LABELS_WITHOUT_A_USER_ID"
    )
    per_user_helpers = {
        name
        for name, function in vars(conversation_store).items()
        if name.endswith("_label_key")
        and callable(function)
        and "user_id" in inspect.signature(function).parameters
    }
    assert per_user_helpers == {key_for.__name__ for key_for in _USER_SCOPED_LABEL_KEYS}
    profile_keys = set(sandbox_profile_store.PROFILE_LABEL_KEYS)
    assert profile_keys - _PROFILE_LABELS_WITHOUT_A_USER_ID == {
        key for key in _USER_ID_VALUE_LABEL_KEYS if key in profile_keys
    }
