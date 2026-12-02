"""A multi-user app with the burn-rate breaker on, for the owner-only route tests."""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from omnigent.db.account_authority import account_authority_scope
from omnigent.runtime import init as init_runtime
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.policies.session_fence import set_session_fence_check
from omnigent.server.accounts_config import AccountsConfig
from omnigent.server.accounts_store import SqlAlchemyAccountStore
from omnigent.server.app import create_app
from omnigent.server.auth import UnifiedAuthProvider
from omnigent.server.circuit_breaker import CircuitBreaker, set_circuit_breaker
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.oidc import mint_session_cookie
from omnigent.server.passwords import hash_password
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.user_settings_store import UserSettingsStore
from tests.server.helpers import create_test_session

ORIGIN = "https://omnigent.example.test"
PASSWORD = "correct-horse-battery-staple"


class FakeActions:
    """Records the warnings and cuts the breaker asks for instead of reaching a runner."""

    def __init__(self) -> None:
        self.warned: list[tuple[str, str]] = []
        self.interrupted: list[str] = []
        self.stopped: list[str] = []

    async def warn(self, session_id: str, message: str) -> bool:
        self.warned.append((session_id, message))
        return True

    async def interrupt(self, session_id: str) -> bool:
        self.interrupted.append(session_id)
        return True

    async def hard_stop(self, session_id: str) -> bool:
        self.stopped.append(session_id)
        return True


@dataclass
class BreakerApp:
    """The app, its breaker and stores, and the credentials of two users and a runner."""

    app: Any
    breaker: CircuitBreaker
    actions: FakeActions
    db_uri: str
    inbox: SqlAlchemyInboxItemStore
    conversations: SqlAlchemyConversationStore
    user_settings: UserSettingsStore
    alice: dict[str, str]
    bob: dict[str, str]
    runner: dict[str, str]

    def client(self, headers: dict[str, str]) -> httpx.AsyncClient:
        """A client of the app that sends ``headers`` (e.g. a user's cookie) on every call."""
        return httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url=ORIGIN, headers=headers
        )

    async def new_session(self, headers: dict[str, str], name: str = "burner") -> str:
        """Create a session owned by the user behind ``headers``; returns its id."""
        async with self.client(headers) as client:
            return (await create_test_session(client, name=name))["id"]

    def burn(self, session_id: str, usd: float) -> None:
        """Feed the breaker ``usd`` of spend on a session."""
        conv = self.conversations.get_conversation(session_id)
        assert conv is not None
        self.breaker.observe_usage(
            conv,
            usd=usd,
            input_tokens=0,
            output_tokens=0,
            cache_read_tokens=0,
            cache_write_tokens=0,
            model="m",
        )


@contextmanager
def build_breaker_app(tmp_path: Path, **breaker_config: Any) -> Iterator[BreakerApp]:
    """
    An accounts-mode app (users ``alice`` and ``bob``) with the breaker in enforce mode.

    :param tmp_path: Directory for the database and artifacts.
    :param breaker_config: Extra ``burn_rate_circuit_breaker`` keys, e.g.
        ``enforce_ceiling=False``.
    """
    db_uri = f"sqlite:///{tmp_path / 'breaker.db'}"
    cookie_secret = secrets.token_bytes(32)
    accounts_cfg = AccountsConfig(
        cookie_secret=cookie_secret,
        session_ttl_hours=8,
        base_url=ORIGIN,
        init_admin_password=None,
        invite_ttl_seconds=3600,
        magic_ttl_seconds=600,
    )
    auth_provider = UnifiedAuthProvider(source="accounts", accounts_config=accounts_cfg)
    account_store = SqlAlchemyAccountStore(db_uri)
    for name in ("alice", "bob"):
        account_store.create_user_with_password(
            name, password_hash=hash_password(PASSWORD), is_admin=name == "alice"
        )
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_store = SqlAlchemyAgentStore(db_uri)
    file_store = SqlAlchemyFileStore(db_uri)
    conversations = SqlAlchemyConversationStore(db_uri)
    agent_cache = AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache")
    init_runtime(
        conversation_store=conversations,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
    )
    inbox = SqlAlchemyInboxItemStore(db_uri)
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversations,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        permission_store=SqlAlchemyPermissionStore(db_uri),
        auth_provider=auth_provider,
        account_store=account_store,
        inbox_item_store=inbox,
        feature_flags=FeatureFlags(frozenset({Feature.BURN_RATE_CIRCUIT_BREAKER})),
        server_config={
            "burn_rate_circuit_breaker": {
                "mode": "enforce",
                "settle_seconds": 0.01,
                "escalation_grace_seconds": 0.02,
                **breaker_config,
            }
        },
    )
    breaker = app.state.circuit_breaker
    assert breaker is not None
    actions = FakeActions()
    breaker._actions = actions
    breaker._harness_resolver = lambda _conv: "claude-native"
    breaker._interval = 0

    def headers(user: str) -> dict[str, str]:
        _hash, generation = account_store.login_snapshot(user)
        cookie = mint_session_cookie(
            user, cookie_secret, 8, "accounts", account_generation=generation
        )
        return {"Origin": ORIGIN, "Cookie": f"{accounts_cfg.session_cookie_name}={cookie}"}

    _hash, generation = account_store.login_snapshot("alice")
    with account_authority_scope("alice", generation):
        runner_token = auth_provider.mint_runner_token("alice", ttl_seconds=600)
    assert runner_token is not None
    try:
        yield BreakerApp(
            app=app,
            breaker=breaker,
            actions=actions,
            db_uri=db_uri,
            inbox=inbox,
            conversations=conversations,
            user_settings=breaker._user_settings,
            alice=headers("alice"),
            bob=headers("bob"),
            runner={"Origin": ORIGIN, "Authorization": f"Bearer {runner_token}"},
        )
    finally:
        set_circuit_breaker(None)
        set_session_fence_check(None)
