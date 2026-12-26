"""Database package — SQLAlchemy models and Alembic migrations."""

from typing import TYPE_CHECKING

from omnigent.db.query_context import current_query_name, query_name_scope
from omnigent.db.workspace_context import (
    DEFAULT_WORKSPACE_ID,
    current_workspace_id,
    workspace_scope,
)

if TYPE_CHECKING:
    from omnigent.db.db_models import (
        ConversationBase,
        OmnigentBase,
        SqlAgent,
        SqlConversation,
        SqlConversationItem,
        SqlFile,
        SqlSessionPermission,
        SqlUser,
    )

__all__ = [
    "DEFAULT_WORKSPACE_ID",
    "ConversationBase",
    "OmnigentBase",
    "SqlAgent",
    "SqlConversation",
    "SqlConversationItem",
    "SqlFile",
    "SqlSessionPermission",
    "SqlUser",
    "current_query_name",
    "current_workspace_id",
    "query_name_scope",
    "workspace_scope",
]


def __getattr__(name: str) -> object:
    """Load the ORM models on first use: a runner imports this package but has no database."""
    if name not in __all__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    # Registers the beta_factory_* tables on OmnigentBase.metadata, so schema builds
    # from metadata (the CockroachDB bootstrap, the create_all fallback) include them.
    from omnigent.db import beta_factory_models as _beta_factory_models  # noqa: F401
    from omnigent.db import db_models

    return getattr(db_models, name)
