"""No policy change returns while a native hook could still reuse an older ALLOW."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import _globals, get_caps
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies.builder import invalidate_default_policy_specs_cache
from omnigent.server.app import create_app
from omnigent.server.routes import session_policies
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

# The server conftest stubs the wait; these tests are about it.
_REAL_WAIT = session_policies._wait_out_allow_windows
_ASK_HANDLER = "omnigent.policies.builtins.safety.ask_on_os_tools"
_POLICY = {"name": "ask_os", "type": "python", "handler": _ASK_HANDLER}


@pytest.fixture()
def app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> FastAPI:
    """Policy-enabled app for the shared server client fixture."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    policy_store = SqlAlchemyPolicyStore(db_uri)
    monkeypatch.setattr(_globals, "_policy_store", policy_store)
    monkeypatch.setattr(session_policies, "_allow_windows", {})
    # Another test's default policy must not linger in this process's list.
    invalidate_default_policy_specs_cache()
    return create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        policy_store=policy_store,
    )


@pytest.fixture()
def waits(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    """Record each wait for the allow window instead of sleeping."""
    recorded: list[float] = []

    async def record(changed_at: float) -> None:
        recorded.append(changed_at)

    monkeypatch.setattr(session_policies, "_wait_out_allow_windows", record)
    return recorded


def _runner_answers(monkeypatch: pytest.MonkeyPatch, status: int | None) -> list[str]:
    """Make every runner answer a forward with *status* (``None``: unreachable)."""
    notified: list[str] = []

    async def forward(session_id: str, router: Any, event: Any, **kwargs: Any) -> Any:
        if event.get("type") != "policy_change":
            return None
        notified.append(session_id)
        return None if status is None else _RunnerForwardResult(status_code=status, body="")

    monkeypatch.setattr(sessions_routes, "_forward_session_change_to_runner", forward)
    return notified


async def _session(client: httpx.AsyncClient, db_uri: str, *, runner: bool = True) -> str:
    agent = await create_test_agent(client)
    response = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert response.status_code == 201, response.text
    session_id = response.json()["id"]
    if runner:
        SqlAlchemyConversationStore(db_uri).replace_runner_id(session_id, "runner_1")
    return session_id


async def _evaluate(client: httpx.AsyncClient, session_id: str) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={
            "event": {
                "type": "PHASE_TOOL_CALL",
                "target": "",
                # Not an OS tool: the ASK policy below lets it through without
                # parking, while the answer still shows the policy was evaluated.
                "data": {"name": "lookup", "arguments": {}},
                "context": {},
            }
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.parametrize(
    ("status", "runner", "waited"),
    [(204, True, 0), (503, True, 1), (None, True, 1), (None, False, 0)],
    ids=["confirmed", "runner-failed", "runner-unreachable", "no-runner"],
)
async def test_session_policy_change_waits_unless_the_runner_confirms(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
    status: int | None,
    runner: bool,
    waited: int,
) -> None:
    """Create waits the window out on any unconfirmed runner; delete never does."""
    notified = _runner_answers(monkeypatch, status)
    session_id = await _session(client, db_uri, runner=runner)

    created = await client.post(f"/v1/sessions/{session_id}/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert notified == [session_id]
    assert len(waits) == waited

    deleted = await client.delete(f"/v1/sessions/{session_id}/policies/{created.json()['id']}")

    assert deleted.status_code < 300, deleted.text
    assert len(waits) == waited


async def test_sub_agent_runner_that_does_not_confirm_holds_the_change(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
) -> None:
    """A parent's policy governs its sub-agents, so theirs must confirm too."""
    store = SqlAlchemyConversationStore(db_uri)
    root_id = await _session(client, db_uri)
    root = store.get_conversation(root_id)
    assert root is not None
    child = store.create_conversation(
        agent_id=root.agent_id, kind="sub_agent", parent_conversation_id=root_id
    )
    store.replace_runner_id(child.id, "runner_2")

    async def forward(session_id: str, router: Any, event: Any, **kwargs: Any) -> Any:
        return _RunnerForwardResult(204 if session_id == root_id else 503, "")

    monkeypatch.setattr(sessions_routes, "_forward_session_change_to_runner", forward)

    created = await client.post(f"/v1/sessions/{root_id}/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert len(waits) == 1
    assert "allow_cache_seconds" not in await _evaluate(client, child.id)


async def test_default_policy_change_notifies_granted_sessions_and_waits(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
) -> None:
    """A server-wide policy reaches the very next call of a session holding a window."""
    notified = _runner_answers(monkeypatch, 204)
    session_id = await _session(client, db_uri)
    assert (await _evaluate(client, session_id))["allow_cache_seconds"] > 0

    created = await client.post("/v1/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert notified == [session_id]
    assert len(waits) == 1
    assert "allow_cache_seconds" not in await _evaluate(client, session_id)


async def test_a_policy_written_elsewhere_is_not_answered_from_a_stale_list(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Another replica's write evicts nothing here, so a window needs a store read."""
    session_id = await _session(client, db_uri)
    assert (await _evaluate(client, session_id))["allow_cache_seconds"] > 0

    SqlAlchemyPolicyStore(db_uri).create(
        policy_id="0" * 32,
        session_id=session_id,
        name="ask_os",
        type="python",
        handler=_ASK_HANDLER,
    )
    _runner_answers(monkeypatch, 204)

    assert "allow_cache_seconds" not in await _evaluate(client, session_id)


@pytest.mark.parametrize(
    ("configured", "slept"), [(None, 16.0), (30.0, 31.0), (0.0, None), (900.0, 301.0)]
)
async def test_the_wait_covers_the_granted_window(
    monkeypatch: pytest.MonkeyPatch,
    configured: float | None,
    slept: float | None,
) -> None:
    """One window plus a second from the change; none when the cache is off."""
    caps = RuntimeCaps(
        execution_timeout=get_caps().execution_timeout,
        native_hook_allow_cache_seconds=None if configured is None else lambda: configured,
    )
    monkeypatch.setattr(session_policies, "get_caps", lambda: caps)
    monkeypatch.setattr(session_policies.time, "monotonic", lambda: 100.0)
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(session_policies.asyncio, "sleep", sleep)

    await _REAL_WAIT(100.0)

    assert sleeps == ([] if slept is None else [slept])
