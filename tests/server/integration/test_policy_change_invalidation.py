"""No policy change returns while a native hook could still reuse an older ALLOW."""

from __future__ import annotations

import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from omnigent.runtime import _globals, get_caps
from omnigent.runtime.agent_cache import AgentCache
from omnigent.runtime.caps import RuntimeCaps
from omnigent.runtime.policies import builder
from omnigent.runtime.policies.builder import invalidate_default_policy_specs_cache
from omnigent.server.app import create_app
from omnigent.server.routes import _host_launch, session_policies
from omnigent.server.routes import sessions as sessions_routes
from omnigent.server.routes._sessions.helpers import _RunnerForwardResult
from omnigent.spec.types import AgentSpec
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
from tests.server.helpers import create_test_agent

pytestmark = pytest.mark.asyncio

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
    # A long-running server; the restart case sets its own start.
    monkeypatch.setattr(session_policies, "_STARTED_AT", float("-inf"))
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


async def _evaluate(
    client: httpx.AsyncClient,
    session_id: str,
    *,
    phase: str = "PHASE_TOOL_CALL",
    data: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await client.post(
        f"/v1/sessions/{session_id}/policies/evaluate",
        json={
            "event": {
                "type": phase,
                "target": "lookup",
                # Not an OS tool: the ASK policy below lets it through without
                # parking, while the answer still shows the policy was evaluated.
                "data": data or {"name": "lookup", "arguments": {}},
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


def _seen_live(db_uri: str, runner_id: str = "runner_1") -> None:
    SqlAlchemyConversationStore(db_uri).touch_runner_liveness(
        [runner_id], int(time.time()), force=True
    )


async def test_default_policy_change_with_no_sessions_returns_without_waiting(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
) -> None:
    """Nothing can hold a window, so neither create nor update sleeps."""
    notified = _runner_answers(monkeypatch, 204)

    created = await client.post("/v1/policies", json=_POLICY)
    assert created.status_code < 300, created.text
    updated = await client.patch(f"/v1/policies/{created.json()['id']}", json={"name": "renamed"})

    assert updated.status_code < 300, updated.text
    assert notified == []
    assert waits == []


@pytest.mark.parametrize(
    ("status", "sharded", "waited"),
    [(204, False, 0), (503, False, 1), (None, False, 1), (204, True, 1)],
    ids=["confirmed", "runner-failed", "runner-unreachable", "sharded"],
)
async def test_default_policy_change_waits_unless_every_live_runner_confirms(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
    status: int | None,
    sharded: bool,
    waited: int,
) -> None:
    """A live runner is told even when this process granted it no window."""
    notified = _runner_answers(monkeypatch, status)
    session_id = await _session(client, db_uri)
    _seen_live(db_uri)
    monkeypatch.setattr(_host_launch, "_host_sharded", sharded)

    created = await client.post("/v1/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert notified == [session_id]
    assert len(waits) == waited


async def test_session_bound_since_the_runners_last_stamp_is_told(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
) -> None:
    """Liveness belongs to the runner, not to the one row that carries the stamp."""
    notified = _runner_answers(monkeypatch, 204)
    first = await _session(client, db_uri)
    _seen_live(db_uri)
    second = await _session(client, db_uri)

    created = await client.post("/v1/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert sorted(notified) == sorted([first, second])
    assert waits == []


@pytest.mark.parametrize(("just_started", "waited"), [(False, 0), (True, 1)])
async def test_unseen_runner_holds_the_change_only_just_after_a_restart(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    waits: list[float],
    just_started: bool,
    waited: int,
) -> None:
    """A runner not yet back may hold a window granted before the restart."""
    _runner_answers(monkeypatch, 204)
    await _session(client, db_uri)
    if just_started:
        monkeypatch.setattr(session_policies, "_STARTED_AT", time.monotonic())

    created = await client.post("/v1/policies", json=_POLICY)

    assert created.status_code < 300, created.text
    assert len(waits) == waited


@pytest.mark.parametrize("declared_on", ["root", "sub_agent"])
async def test_a_spec_with_tool_denials_is_never_granted_a_window(
    client: httpx.AsyncClient,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    declared_on: str,
) -> None:
    """A window granted on a prompt would let the denied tool run unasked."""
    session_id = await _session(client, db_uri)
    if declared_on == "root":
        monkeypatch.setattr(builder, "policy_denied_tools", lambda spec: ("Bash",))
    else:
        child = AgentSpec(spec_version=1, name="child")
        child.executor.config["disallowed_tools"] = ["Bash"]
        monkeypatch.setattr(builder, "_resolve_sub_agent_spec", lambda spec, conv: child)

    for phase, data in (
        ("PHASE_REQUEST", {"text": "hi"}),
        ("PHASE_TOOL_RESULT", {"result": "ok"}),
    ):
        answer = await _evaluate(client, session_id, phase=phase, data=data)
        assert answer["result"] == "POLICY_ACTION_ALLOW"
        assert "allow_cache_seconds" not in answer

    if declared_on == "root":
        # No window was cached, so the tool call reaches the server and is denied.
        call = await _evaluate(client, session_id, data={"name": "Bash", "arguments": {}})
        assert call["result"] == "POLICY_ACTION_DENY"


async def test_default_policy_change_notifies_granted_sessions(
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
    assert waits == []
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
