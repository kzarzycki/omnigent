"""Session subscription rows on SqlAlchemyConversationStore."""

from __future__ import annotations

import asyncio
import itertools
import threading
import time
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

import pytest
import sqlalchemy

from omnigent.db.db_models import SqlSessionSubscription
from omnigent.stores.conversation_store import (
    MAX_SUBSCRIPTIONS_PER_SESSION,
    SessionSubscription,
    SubscriptionCycleError,
    SubscriptionLimitError,
    sqlalchemy_store,
)
from omnigent.stores.conversation_store.sqlalchemy_store import (
    SqlAlchemyConversationStore,
)


def test_subscribe_is_idempotent_and_lists_both_directions(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher = conversation_store.create_conversation().id
    first = conversation_store.create_conversation().id
    second = conversation_store.create_conversation().id

    assert conversation_store.add_session_subscription(watcher, first) is True
    assert conversation_store.add_session_subscription(watcher, first) is False
    assert conversation_store.add_session_subscription(watcher, second) is True

    assert conversation_store.list_session_subscriptions(watcher) == sorted([first, second])
    assert conversation_store.list_session_subscribers(first) == [watcher]

    assert conversation_store.delete_session_subscription(watcher, first) is True
    assert conversation_store.delete_session_subscription(watcher, first) is False
    assert conversation_store.list_session_subscriptions(watcher) == [second]


def test_listings_page_by_continuation_key(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    target = conversation_store.create_conversation().id
    watchers = sorted(f"{index + 1:032x}" for index in range(5))
    for watcher in watchers:
        conversation_store.add_session_subscription(watcher, target)

    first = conversation_store.list_session_subscribers(target, limit=2)
    second = conversation_store.list_session_subscribers(target, after=first[-1], limit=2)
    third = conversation_store.list_session_subscribers(target, after=second[-1], limit=2)

    assert [first, second, third] == [watchers[:2], watchers[2:4], watchers[4:]]
    assert conversation_store.list_session_subscriptions(watchers[0], limit=1) == [target]
    assert conversation_store.has_session_subscription(watchers[0], target) is True
    assert conversation_store.has_session_subscription(target, watchers[0]) is False


def test_cleanup_removes_more_subscriptions_than_one_batch(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sqlalchemy_store, "_SESSION_SUBSCRIPTION_DELETE_BATCH", 2)
    session = conversation_store.create_conversation().id
    for index in range(5):
        conversation_store.add_session_subscription(f"{index + 1:032x}", session)
        conversation_store.add_session_subscription(session, f"{index + 101:032x}")

    # Archiving drops only what the session holds; its watchers keep theirs.
    assert conversation_store.delete_session_subscriptions_for(session) == 5
    assert conversation_store.list_session_subscriptions(session) == []
    assert len(conversation_store.list_session_subscribers(session)) == 5
    assert (
        conversation_store.delete_session_subscriptions_for(session, including_watchers=True) == 5
    )
    assert conversation_store.list_session_subscribers(session) == []


def test_a_delivery_is_recorded_once_per_subscriber_and_event(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    enqueue = conversation_store.enqueue_subscription_deliveries
    watcher, other, target = (conversation_store.create_conversation().id for _ in range(3))
    conversation_store.add_session_subscription(watcher, target)

    # A session that does not watch the target gets no row.
    assert enqueue([watcher, other], target, "p1", 1, due_at=100) == [watcher]
    conversation_store.add_session_subscription(other, target)
    assert enqueue([watcher], target, "p2", 1, due_at=100) == [watcher]
    # A replay of the older event is still a duplicate once a newer one landed.
    assert enqueue([watcher], target, "p1", 1, due_at=100) == []
    conversation_store.settle_subscription_delivery(watcher, target, "p1", settled_at=100)
    assert enqueue([watcher, other], target, "p1", 1, due_at=100) == [other]
    assert enqueue([], target, "p1", 1, due_at=100) == []


def test_a_subscription_that_closes_a_loop_is_refused(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    a, b, c, d = (conversation_store.create_conversation().id for _ in range(4))
    subscribe = conversation_store.add_session_subscription
    assert subscribe(a, b) and subscribe(b, c)

    for subscriber, target in ((c, a), (b, a), (c, b)):
        with pytest.raises(SubscriptionCycleError) as refused:
            subscribe(subscriber, target)
        assert refused.value.bounded is False
    # Fan-in without a loop is fine.
    assert subscribe(d, b) and subscribe(a, c) and subscribe(d, a)
    assert conversation_store.list_session_subscriptions(c) == []


def test_a_loop_search_past_its_bound_refuses(
    conversation_store: SqlAlchemyConversationStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sqlalchemy_store, "_SUBSCRIPTION_CYCLE_LIMIT", 3)
    chain = [f"{index + 1:032x}" for index in range(5)]
    for subscriber, target in itertools.pairwise(chain):
        conversation_store.add_session_subscription(subscriber, target)

    with pytest.raises(SubscriptionCycleError) as refused:
        conversation_store.add_session_subscription(f"{99:032x}", chain[0])
    assert refused.value.bounded is True
    # A short walk still decides.
    assert conversation_store.add_session_subscription(f"{99:032x}", chain[3]) is True


def test_a_subscription_past_the_cap_is_refused(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    subscriber = f"{0:032x}"
    targets = [f"{index + 1:032x}" for index in range(MAX_SUBSCRIPTIONS_PER_SESSION + 1)]
    for target in targets[:-1]:
        assert conversation_store.add_session_subscription(subscriber, target) is True

    with pytest.raises(SubscriptionLimitError):
        conversation_store.add_session_subscription(subscriber, targets[-1])
    # Repeating a held subscription is still a no-op, and a freed slot is reusable.
    assert conversation_store.add_session_subscription(subscriber, targets[0]) is False
    conversation_store.delete_session_subscription(subscriber, targets[0])
    assert conversation_store.add_session_subscription(subscriber, targets[-1]) is True


def test_due_deliveries_are_claimed_once_and_only_settled_ones_listed_for_the_prune(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher, target = (conversation_store.create_conversation().id for _ in range(2))
    conversation_store.add_session_subscription(watcher, target)
    conversation_store.enqueue_subscription_deliveries([watcher], target, "due", 1, due_at=10)
    conversation_store.enqueue_subscription_deliveries([watcher], target, "later", 0, due_at=50)

    claimed = conversation_store.claim_due_subscription_deliveries(
        now=20, lease_until=80, limit=10
    )
    assert [(d.event_key, d.attempts, d.outcome) for d in claimed] == [("due", 2, 1)]
    # Leased until 80: another sweep at 30 does not take it again.
    assert (
        conversation_store.claim_due_subscription_deliveries(now=30, lease_until=90, limit=10)
        == []
    )
    conversation_store.reschedule_subscription_delivery(watcher, target, "due", due_at=40)
    assert [
        d.event_key
        for d in conversation_store.claim_due_subscription_deliveries(
            now=60, lease_until=120, limit=10
        )
    ] == ["due", "later"]

    conversation_store.settle_subscription_delivery(watcher, target, "due", settled_at=70)
    old = conversation_store.list_settled_subscription_deliveries
    assert old(settled_before=70, limit=10) == []
    [settled] = old(settled_before=71, limit=10)
    assert (settled.event_key, settled.outcome) == ("due", 1)

    # A kept row is skipped until its new settle time ages out.
    conversation_store.touch_subscription_deliveries([settled], settled_at=500)
    assert old(settled_before=71, limit=10) == []
    assert [d.event_key for d in old(settled_before=501, limit=10)] == ["due"]

    assert conversation_store.delete_subscription_deliveries([settled]) == 1
    # Pending rows are never listed for the prune.
    assert old(settled_before=10**9, limit=10) == []


def test_quiet_seconds_is_set_on_subscribe_and_read_from_both_sides(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher, target, other = (conversation_store.create_conversation().id for _ in range(3))
    assert conversation_store.add_session_subscription(watcher, target, quiet_seconds=300)
    assert not conversation_store.add_session_subscription(watcher, target, quiet_seconds=60)
    conversation_store.add_session_subscription(other, target)

    assert conversation_store.get_session_subscriptions(watcher, [target, other]) == {
        target: SessionSubscription(watcher, target, 60)
    }
    assert sorted(
        conversation_store.list_session_subscriber_settings(target), key=lambda s: s.subscriber_id
    ) == sorted(
        [SessionSubscription(watcher, target, 60), SessionSubscription(other, target, None)],
        key=lambda s: s.subscriber_id,
    )


def test_a_superseding_row_settles_only_older_pending_rows_of_its_outcome_and_pair(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher, other, target = (conversation_store.create_conversation().id for _ in range(3))
    conversation_store.add_session_subscription(watcher, target)
    conversation_store.add_session_subscription(other, target)
    enqueue = conversation_store.enqueue_subscription_deliveries
    enqueue([watcher, other], target, "a" * 64, 4, due_at=100, attempts=0)
    enqueue([watcher], target, "p" * 64, 0, due_at=100)

    assert enqueue([watcher], target, "b" * 64, 4, due_at=200, attempts=0, supersede_at=50) == [
        watcher
    ]

    due = conversation_store.claim_due_subscription_deliveries(now=10**9, lease_until=0, limit=10)
    # The watcher's older held row is settled; its prompt and the other's row are not.
    assert sorted((d.subscriber_id, d.event_key, d.attempts) for d in due) == sorted(
        [(watcher, "b" * 64, 1), (watcher, "p" * 64, 2), (other, "a" * 64, 1)]
    )
    # A row of another outcome settles the held rows it names, and only those.
    enqueue([other], target, "f" * 64, 3, due_at=0, supersede_at=60, superseded_outcome=4)
    due = conversation_store.claim_due_subscription_deliveries(now=10**9, lease_until=0, limit=10)
    assert sorted((d.subscriber_id, d.event_key) for d in due) == sorted(
        [(watcher, "b" * 64), (watcher, "p" * 64), (other, "f" * 64)]
    )


def test_deleting_either_session_drops_its_subscriptions(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher = conversation_store.create_conversation().id
    target = conversation_store.create_conversation().id
    other = conversation_store.create_conversation().id
    conversation_store.add_session_subscription(watcher, target)
    conversation_store.add_session_subscription(other, watcher)
    conversation_store.add_session_subscription(other, target)

    assert asyncio.run(conversation_store.delete_conversation(watcher)) is True

    assert conversation_store.list_session_subscribers(target) == [other]
    assert conversation_store.list_session_subscriptions(other) == [target]
    assert conversation_store.delete_session_subscriptions_for(target) == 0
    assert conversation_store.list_session_subscriptions(other) == [target]
    assert (
        conversation_store.delete_session_subscriptions_for(target, including_watchers=True) == 1
    )
    assert conversation_store.list_session_subscriptions(other) == []


def test_removing_a_subscription_drops_only_the_notices_owed_to_its_subscriber(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher, target, other, fan = (conversation_store.create_conversation().id for _ in range(4))
    for subscriber, watched in ((watcher, target), (watcher, other), (fan, watcher)):
        conversation_store.add_session_subscription(subscriber, watched)
    enqueue = conversation_store.enqueue_subscription_deliveries
    for subscriber, watched in ((watcher, target), (watcher, other), (fan, watcher)):
        enqueue([subscriber], watched, "e" * 64, 1, due_at=0)

    def pending() -> set[tuple[str, str]]:
        due = conversation_store.claim_due_subscription_deliveries(
            now=10**9, lease_until=0, limit=10
        )
        return {(d.subscriber_id, d.target_id) for d in due}

    conversation_store.delete_session_subscription(watcher, target)
    assert pending() == {(watcher, other), (fan, watcher)}
    # Tearing a session down drops what it was owed, not what its subscribers are owed.
    conversation_store.delete_session_subscriptions_for(watcher)
    assert pending() == {(fan, watcher)}


def test_a_claimed_delivery_reads_its_subscription_only_while_the_claim_and_subscription_stand(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    watcher, target = (conversation_store.create_conversation().id for _ in range(2))
    conversation_store.add_session_subscription(watcher, target, quiet_seconds=30)
    conversation_store.enqueue_subscription_deliveries([watcher], target, "e", 1, due_at=10)
    claimed = conversation_store.get_claimed_delivery_subscription
    settle = conversation_store.settle_subscription_delivery

    assert claimed(watcher, target, "e", leased_until=10) == SessionSubscription(
        watcher, target, 30
    )
    assert claimed(watcher, target, "e") == SessionSubscription(watcher, target, 30)
    # Another claim moved the lease: the old claim neither reads nor settles the row.
    conversation_store.claim_due_subscription_deliveries(now=10, lease_until=20, limit=1)
    assert claimed(watcher, target, "e", leased_until=10) is None
    settle(watcher, target, "e", settled_at=15, leased_until=10)
    assert claimed(watcher, target, "e", leased_until=20) is not None
    # Without its subscription the row is not deliverable, though still pending.
    with conversation_store._session_immediate("drop subscription only") as session:
        session.execute(
            sqlalchemy.delete(SqlSessionSubscription).where(
                SqlSessionSubscription.subscriber_id == watcher
            )
        )
    assert claimed(watcher, target, "e", leased_until=20) is None
    settle(watcher, target, "e", settled_at=25, leased_until=20)
    assert (
        conversation_store.claim_due_subscription_deliveries(now=10**9, lease_until=0, limit=1)
        == []
    )


def test_a_concurrent_unsubscribe_cannot_leave_an_enqueued_notice_pending(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Postgres READ COMMITTED: an unsubscribe between the enqueue's read and its insert."""
    engine = conversation_store._engine
    if engine.dialect.name != "postgresql":
        pytest.skip("interleaves two Postgres connections")
    watcher, target = (conversation_store.create_conversation().id for _ in range(2))
    conversation_store.add_session_subscription(watcher, target)
    inserting = threading.Event()
    resume = threading.Event()
    enqueuer: list[int] = []

    def pause_before_the_insert(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if threading.get_ident() in enqueuer and statement.lstrip().startswith(
            "INSERT INTO session_subscription_deliveries"
        ):
            inserting.set()
            assert resume.wait(30)

    def enqueue() -> list[str]:
        enqueuer.append(threading.get_ident())
        return conversation_store.enqueue_subscription_deliveries(
            [watcher], target, "e" * 64, 1, due_at=0
        )

    def unsubscribe() -> bool:
        return conversation_store.delete_session_subscription(watcher, target)

    def unsubscribe_waits_or_ends(future: Future[bool]) -> None:
        with engine.connect() as probe:
            for _ in range(300):
                if future.done() or probe.scalar(
                    sqlalchemy.text(
                        "SELECT count(*) FROM pg_stat_activity "
                        "WHERE wait_event_type = 'Lock' "
                        "AND query LIKE 'DELETE FROM session_subscriptions%'"
                    )
                ):
                    return
                time.sleep(0.05)
        raise AssertionError("the unsubscribe neither ran nor waited")

    sqlalchemy.event.listen(engine, "before_cursor_execute", pause_before_the_insert)
    try:
        with ThreadPoolExecutor(2) as pool:
            enqueued = pool.submit(enqueue)
            assert inserting.wait(30)
            removed = pool.submit(unsubscribe)
            unsubscribe_waits_or_ends(removed)
            resume.set()
            assert removed.result(30) is True
            assert enqueued.result(30) == [watcher]
    finally:
        sqlalchemy.event.remove(engine, "before_cursor_execute", pause_before_the_insert)

    # The unsubscribe settled the row the enqueue committed first, so nothing is left to post.
    assert (
        conversation_store.claim_due_subscription_deliveries(now=10**9, lease_until=0, limit=1)
        == []
    )


def test_list_session_subscription_settings_pages_with_quiet_seconds(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Settings listing paginates in target-id order and preserves quiet_seconds."""
    watcher = conversation_store.create_conversation().id
    targets = sorted(conversation_store.create_conversation().id for _ in range(4))
    for index, target in enumerate(targets):
        conversation_store.add_session_subscription(
            watcher, target, quiet_seconds=30 * (index + 1) if index % 2 == 0 else None
        )

    page1 = conversation_store.list_session_subscription_settings(watcher, limit=2)
    page2 = conversation_store.list_session_subscription_settings(
        watcher, after=page1[-1].target_id, limit=2
    )
    assert [sub.target_id for sub in page1 + page2] == targets
    assert [sub.quiet_seconds for sub in page1 + page2] == [30, None, 90, None]
    assert all(isinstance(sub, SessionSubscription) for sub in page1 + page2)


def test_get_conversation_parent_ids_preserves_caller_spellings_and_omits_missing(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Batched parent lookup preserves dashed UUID spellings and skips nonexistent rows."""
    import uuid

    root = conversation_store.create_conversation()
    child = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id
    )
    dashed_child = str(uuid.UUID(child.id))
    missing = uuid.uuid4().hex

    parents = conversation_store.get_conversation_parent_ids([root.id, dashed_child, missing])
    assert parents == {root.id: None, dashed_child: root.id}
    assert missing not in parents


def test_list_spawn_tree_usage_paginates_and_includes_archived(
    conversation_store: SqlAlchemyConversationStore,
) -> None:
    """Cursor-paginated spawn-tree usage covers every node including archived descendants."""
    root = conversation_store.create_conversation()
    child_a = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id
    )
    child_b = conversation_store.create_conversation(
        kind="sub_agent", parent_conversation_id=root.id
    )
    conversation_store.set_session_usage(root.id, {"total_cost_usd": 1.0, "input_tokens": 100})
    conversation_store.set_session_usage(child_a.id, {"total_cost_usd": 2.0, "input_tokens": 200})
    conversation_store.set_session_usage(child_b.id, {"total_cost_usd": 3.0, "input_tokens": 300})
    conversation_store.update_conversation(child_b.id, archived=True)

    collected = []
    after: str | None = None
    while True:
        page = conversation_store.list_spawn_tree_usage(root.id, limit=2, after=after)
        collected.extend(page.data)
        if not page.has_more:
            break
        after = page.last_id

    by_id = {node.id: node for node in collected}
    assert set(by_id) == {root.id, child_a.id, child_b.id}
    assert by_id[root.id].parent_conversation_id is None
    assert by_id[child_a.id].parent_conversation_id == root.id
    assert by_id[child_b.id].session_usage["total_cost_usd"] == 3.0


def test_list_spawn_tree_usage_paginates_on_split_db(tmp_path: Any) -> None:
    """Split-DB pagination of ``list_spawn_tree_usage`` advances ``after`` without repeats."""
    store = SqlAlchemyConversationStore(
        f"sqlite:///{tmp_path / 'omnigent.db'}",
        f"sqlite:///{tmp_path / 'conversations.db'}",
    )
    root = store.create_conversation()
    child_a = store.create_conversation(kind="sub_agent", parent_conversation_id=root.id)
    child_b = store.create_conversation(kind="sub_agent", parent_conversation_id=child_a.id)
    store.set_session_usage(root.id, {"total_cost_usd": 1.25})
    store.set_session_usage(child_a.id, {"total_cost_usd": 2.5})
    store.set_session_usage(child_b.id, {"total_cost_usd": 3.75})
    store.update_conversation(child_b.id, archived=True)

    seen_ids: list[str] = []
    after: str | None = None
    pages = 0
    while True:
        page = store.list_spawn_tree_usage(root.id, limit=1, after=after)
        pages += 1
        assert pages <= 5, "split-DB cursor pagination did not advance"
        seen_ids.extend(node.id for node in page.data)
        if not page.has_more:
            break
        after = page.last_id

    assert len(seen_ids) == 3
    assert set(seen_ids) == {root.id, child_a.id, child_b.id}
    by_id = {node.id: node for node in store.list_spawn_tree_usage(root.id, limit=10).data}
    assert by_id[child_b.id].parent_conversation_id == child_a.id
    assert by_id[child_b.id].session_usage["total_cost_usd"] == 3.75

    # Deleted or nonexistent cursor raises StaleCursorError on split-DB pagination.
    from omnigent.errors import StaleCursorError

    with pytest.raises(StaleCursorError):
        store.list_spawn_tree_usage(root.id, limit=1, after="ffffffffffffffffffffffffffffffff")
