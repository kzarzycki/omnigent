"""Real conversation-store variants shared by paging scenarios."""

from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


class FullRowsStore(SqlAlchemyConversationStore):
    """Decline optional direct tree reads through the subclass opt-in contract."""

    def list_spawn_tree_usage_page(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> None:
        del root_conversation_id, limit, after
