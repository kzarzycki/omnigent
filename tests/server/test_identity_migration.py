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
import re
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
    build_domain_mapping,
    remap_identities,
    user_id_columns,
)
from omnigent.server.passwords import hash_password
from omnigent.server.scheduled.fire import _owner_is_deleted
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore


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


def test_remap_repoints_comments_policies_tokens_hosts(db_uri: str) -> None:
    """Every user-id-bearing column is repointed, not just users/grants."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)

    # Seed one row per referencing table keyed on "alice".
    with Session(engine) as s:
        s.add(
            SqlComment(
                id="747618b4b2dd94383e50ddf180ceddc3",
                conversation_id="8af356d908005a65f872c246158c6293",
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
                id="12a6858438cb1aa1b9e00dc79bb04dd9",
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
                (0, "8af356d908005a65f872c246158c6293", "747618b4b2dd94383e50ddf180ceddc3"),
            ).created_by
            == "alice@example.com"
        )
        assert (
            s.get(SqlPolicy, (0, "12a6858438cb1aa1b9e00dc79bb04dd9")).created_by
            == "alice@example.com"
        )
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
            host_id="07d47e6d61e34c79a4fab73c1a1b8790",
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
            host_id="5a719585ea684939a0dc82fd321b8348",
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
    conversation_id = "8af356d908005a65f872c246158c6293"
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
                SqlWorkflowShare(
                    workflow_id="747618b4b2dd94383e50ddf180ceddc3", user_id="alice", level=1
                ),
                # No unique key on the column: plain moves.
                SqlProject(
                    id="12a6858438cb1aa1b9e00dc79bb04dd9", name="p", user_id="alice", created_at=1
                ),
                SqlAgent(
                    id="5a719585ea684939a0dc82fd321b8348",
                    created_at=1,
                    name="a",
                    bundle_location="b",
                    kind=encode_agent_kind("user"),
                    created_by="alice",
                ),
                SqlConversationItem(
                    id="07d47e6d61e34c79a4fab73c1a1b8790",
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
        assert (
            session.get(SqlProject, (0, "12a6858438cb1aa1b9e00dc79bb04dd9")).user_id
            == "alice@example.com"
        )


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
    workflow_ids = ("747618b4b2dd94383e50ddf180ceddc3", "12a6858438cb1aa1b9e00dc79bb04dd9")
    with Session(engine) as session:
        session.add_all(
            _hosts(
                ("alice", "laptop", "a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1a1"),
                ("alice@example.com", "laptop", "5a719585ea684939a0dc82fd321b8348"),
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
    assert hosts == [("alice@example.com", "5a719585ea684939a0dc82fd321b8348")]
    assert workflows == [("alice@example.com", workflow_ids[1])]


def test_remap_stays_inside_the_workspace(db_uri: str) -> None:
    """Another workspace's rows keep the old id."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(
            SqlProject(
                id="12a6858438cb1aa1b9e00dc79bb04dd9",
                name="mine",
                user_id="alice",
                created_at=1,
                workspace_id=1,
            )
        )
        session.commit()

    remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    with Session(engine) as session:
        assert session.execute(select(SqlProject.user_id)).scalars().all() == ["alice"]


def test_remap_skips_tables_missing_from_the_database(db_uri: str) -> None:
    """An older schema without hosts or inbox_items still remaps what it has."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with engine.begin() as connection:
        connection.execute(text("DROP TABLE hosts"))
        connection.execute(text("DROP TABLE inbox_items"))

    report = remap_identities(engine, {"alice": "alice@example.com"}, dry_run=False)

    assert report.committed and report.per_table["users"] == 1


def test_remap_is_one_transaction(db_uri: str) -> None:
    """A failure part-way through rolls back every earlier rewrite."""
    account_store = SqlAlchemyAccountStore(db_uri)
    account_store.create_user_with_password("alice", hash_password("password123"))
    engine = get_or_create_engine(db_uri)
    with Session(engine) as session:
        session.add(SqlPreference(user_id="alice", key="theme", value="x"))
        session.add(
            SqlProject(
                id="12a6858438cb1aa1b9e00dc79bb04dd9", name="p", user_id="alice", created_at=1
            )
        )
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
            scheduled_task_id="12a6858438cb1aa1b9e00dc79bb04dd9",
            name="daily",
            prompt="hi",
            rrule="FREQ=DAILY;BYHOUR=9;BYMINUTE=0",
            timezone="UTC",
            agent_id="5a719585ea684939a0dc82fd321b8348",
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
        ["debug", "migrate-accounts-to-oidc", db_uri, "--domain", "example.com", "--commit"],
    )

    assert result.exit_code == 0, result.output
    assert "COMMITTED" in result.output
    assert account_store.get_user("alice") is None
    assert account_store.get_user("alice@example.com") is not None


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
