"""Acceptance tests for per-session launch_env persistence, validation, redaction, and inheritance.

Covers:
- Alembic migration adds nullable compressed ``omnigent_conversation_metadata.launch_env``.
- Session create and project session create store ``launch_env`` and return names only.
- Forbidden variable names, malformed names, count caps, value length caps, and NUL bytes
  are rejected at the API boundary with HTTP 422 naming the variable without echoing values.
- Session responses and session listings never expose ``launch_env`` values.
- Resumed (reloaded + session-init envelope) and forked sessions preserve ``launch_env``.
"""

from __future__ import annotations

import io
import json
import tarfile
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
import yaml
from fastapi import FastAPI
from sqlalchemy.engine import Engine

from omnigent.db.utils import clear_engine_cache, get_or_create_engine
from omnigent.launch_env import MAX_LAUNCH_ENV_ENTRIES, MAX_LAUNCH_ENV_VALUE_LEN
from omnigent.runner.session_init_protocol import build_runner_session_init_payload
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.app import create_app
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore


def _build_bundle(name: str) -> bytes:
    """Build a minimal valid agent tar.gz bundle for session creation tests."""
    spec = {
        "spec_version": 1,
        "name": name,
        "executor": {"type": "claude_sdk", "model": "claude-sonnet-4-6"},
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        raw = yaml.safe_dump(spec).encode("utf-8")
        info = tarfile.TarInfo(name="config.yaml")
        info.size = len(raw)
        tar.addfile(info, io.BytesIO(raw))
    return buf.getvalue()


async def create_test_agent(client: httpx.AsyncClient, *, name: str) -> dict[str, Any]:
    """Create a session-accessible agent via multipart ``POST /v1/sessions`` and return it."""
    resp = await client.post(
        "/v1/sessions",
        data={"metadata": "{}"},
        files={"bundle": ("agent.tar.gz", _build_bundle(name), "application/gzip")},
    )
    assert resp.status_code == 201, resp.text
    session_id = resp.json()["session_id"]
    agent_resp = await client.get(f"/v1/sessions/{session_id}/agent")
    assert agent_resp.status_code == 200, agent_resp.text
    return agent_resp.json()


@pytest.fixture
def db_engine(tmp_path: Path) -> Iterator[Engine]:
    """Fresh SQLite database with the full Alembic chain applied."""
    engine = get_or_create_engine(f"sqlite:///{tmp_path / 'launch_env.db'}")
    try:
        yield engine
    finally:
        clear_engine_cache()


@pytest.fixture
def session_app(
    runtime_init: None,
    db_uri: str,
    tmp_path: Path,
) -> tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyProjectStore]:
    """App backed by real SQLite stores (conversation + project + agent)."""
    artifact_store = LocalArtifactStore(str(tmp_path / "artifacts"))
    conv_store = SqlAlchemyConversationStore(db_uri)
    project_store = SqlAlchemyProjectStore(db_uri)
    app = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=conv_store,
        artifact_store=artifact_store,
        agent_cache=AgentCache(artifact_store=artifact_store, cache_dir=tmp_path / "cache"),
        project_store=project_store,
    )
    return app, conv_store, project_store


@pytest.fixture
async def client(
    session_app: tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyProjectStore],
) -> AsyncIterator[httpx.AsyncClient]:
    """HTTP client wired to ``session_app``."""
    app, _, _ = session_app
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://test-server",
    ) as async_client:
        yield async_client


def test_launch_env_migration_column_present_and_nullable(db_engine: Engine) -> None:
    """Migration creates ``omnigent_conversation_metadata.launch_env`` as nullable binary."""
    columns = sa.inspect(db_engine).get_columns("omnigent_conversation_metadata")
    matches = [col for col in columns if col["name"] == "launch_env"]
    assert len(matches) == 1
    assert matches[0]["nullable"] is True
    assert isinstance(matches[0]["type"], sa.LargeBinary)


@pytest.mark.asyncio
async def test_session_create_stores_launch_env_and_redacts_values(
    client: httpx.AsyncClient,
    session_app: tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyProjectStore],
) -> None:
    """Create stores launch_env; session GET and list responses show names only, never values."""
    _, conv_store, _ = session_app
    agent = await create_test_agent(client, name="launch-env-agent")
    secret_val = "s3cr3t-launch-token-value"
    payload = {
        "agent_id": agent["id"],
        "launch_env": {
            "Z_CUSTOM_FLAG": "enabled",
            "AGY_CLI_AUTO_COMPACT_OVERRIDE": "120000",
            "API_SECRET_TOKEN": secret_val,
        },
    }

    created = await client.post("/v1/sessions", json=payload)
    assert created.status_code == 201, created.text
    created_body = created.json()
    session_id = created_body["id"]

    # Values never appear in create response; names are sorted.
    assert created_body["launch_env_names"] == [
        "AGY_CLI_AUTO_COMPACT_OVERRIDE",
        "API_SECRET_TOKEN",
        "Z_CUSTOM_FLAG",
    ]
    assert "launch_env" not in created_body
    assert secret_val not in created.text

    # Stored in DB intact for runner session-init.
    stored = conv_store.get_conversation(session_id)
    assert stored is not None
    assert stored.launch_env == payload["launch_env"]

    # GET /v1/sessions/{id} shows names only, never values.
    fetched = await client.get(f"/v1/sessions/{session_id}")
    assert fetched.status_code == 200, fetched.text
    assert fetched.json()["launch_env_names"] == [
        "AGY_CLI_AUTO_COMPACT_OVERRIDE",
        "API_SECRET_TOKEN",
        "Z_CUSTOM_FLAG",
    ]
    assert "launch_env" not in fetched.json()
    assert secret_val not in fetched.text

    # GET /v1/sessions listing never leaks values.
    listed = await client.get("/v1/sessions")
    assert listed.status_code == 200, listed.text
    assert secret_val not in listed.text

    # A session created without launch_env leaves launch_env_names None.
    plain = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert plain.status_code == 201, plain.text
    assert plain.json()["launch_env_names"] is None
    plain_stored = conv_store.get_conversation(plain.json()["id"])
    assert plain_stored is not None
    assert plain_stored.launch_env is None

    # Multipart bundled session create also persists launch_env and redacts values.
    multipart_secret = "multipart-launch-secret"
    multipart_resp = await client.post(
        "/v1/sessions",
        data={"metadata": json.dumps({"launch_env": {"MULTIPART_FLAG": multipart_secret}})},
        files={"bundle": ("agent.tar.gz", _build_bundle("multipart-agent"), "application/gzip")},
    )
    assert multipart_resp.status_code == 201, multipart_resp.text
    assert multipart_secret not in multipart_resp.text
    mp_stored = conv_store.get_conversation(multipart_resp.json()["session_id"])
    assert mp_stored is not None
    assert mp_stored.launch_env == {"MULTIPART_FLAG": multipart_secret}


@pytest.mark.asyncio
async def test_project_session_create_persists_launch_env(
    client: httpx.AsyncClient,
    session_app: tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyProjectStore],
) -> None:
    """Project-opted session create accepts and stores launch_env."""
    _, conv_store, project_store = session_app
    agent = await create_test_agent(client, name="proj-launch-env-agent")
    project = project_store.create(
        uuid.uuid4().hex,
        "Launch Env Project",
        None,
        {"agent_id": agent["id"]},
    )

    resp = await client.post(
        "/v1/sessions",
        json={
            "project_id": project.id,
            "launch_env": {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "150000"},
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.json()
    assert body["launch_env_names"] == ["AGY_CLI_AUTO_COMPACT_OVERRIDE"]
    assert "150000" not in resp.text

    stored = conv_store.get_conversation(body["id"])
    assert stored is not None
    assert stored.launch_env == {"AGY_CLI_AUTO_COMPACT_OVERRIDE": "150000"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "forbidden_name",
    [
        "OMNIGENT",
        "OMNIGENT_RUNNER_TOKEN",
        "OMNIGENT_SESSION_LAUNCH_ENV",
        "HARNESS_CLAUDE_SDK_GATEWAY",
        "HARNESS_CLAUDE_SDK_MODEL",
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "DYLD_INSERT_LIBRARIES",
        "DYLD_LIBRARY_PATH",
        "PATH",
        "HOME",
        "lowercase_name",
        "1STARTS_WITH_DIGIT",
        "HAS-DASH",
    ],
)
async def test_session_create_rejects_forbidden_or_invalid_launch_env_with_422(
    client: httpx.AsyncClient,
    forbidden_name: str,
) -> None:
    """Forbidden and malformed variable names fail with HTTP 422 naming the variable."""
    agent = await create_test_agent(client, name=f"validate-{forbidden_name.lower()[:12]}")
    secret_val = "never-echo-this-secret"
    resp = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "launch_env": {forbidden_name: secret_val}},
    )
    assert resp.status_code == 422, resp.text
    assert forbidden_name in resp.text
    assert secret_val not in resp.text


@pytest.mark.asyncio
async def test_session_create_enforces_launch_env_count_value_length_and_nul_caps(
    client: httpx.AsyncClient,
) -> None:
    """Count cap, value length cap, and NUL bytes return HTTP 422 without leaking values."""
    agent = await create_test_agent(client, name="caps-launch-env-agent")

    too_many = {f"VAR_{index}": "ok" for index in range(MAX_LAUNCH_ENV_ENTRIES + 1)}
    resp_count = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "launch_env": too_many},
    )
    assert resp_count.status_code == 422, resp_count.text

    oversized_value = "X" * (MAX_LAUNCH_ENV_VALUE_LEN + 1)
    resp_len = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "launch_env": {"TOO_LONG_VAR": oversized_value}},
    )
    assert resp_len.status_code == 422, resp_len.text
    assert "TOO_LONG_VAR" in resp_len.text
    assert oversized_value not in resp_len.text

    nul_secret = "secret_prefix\x00secret_suffix"
    resp_nul = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "launch_env": {"NUL_VAR": nul_secret}},
    )
    assert resp_nul.status_code == 422, resp_nul.text
    assert "NUL_VAR" in resp_nul.text
    assert "secret_prefix" not in resp_nul.text
    assert "secret_suffix" not in resp_nul.text


@pytest.mark.asyncio
async def test_resumed_and_forked_sessions_keep_same_launch_env(
    client: httpx.AsyncClient,
    session_app: tuple[FastAPI, SqlAlchemyConversationStore, SqlAlchemyProjectStore],
) -> None:
    """Reloading a session for resume and forking a session preserve launch_env."""
    _, conv_store, _ = session_app
    agent = await create_test_agent(client, name="inherit-launch-env-agent")
    expected_env = {
        "AGY_CLI_AUTO_COMPACT_OVERRIDE": "180000",
        "CUSTOM_PROXY_FLAG": "secret-proxy-token",
    }

    created = await client.post(
        "/v1/sessions",
        json={"agent_id": agent["id"], "launch_env": expected_env},
    )
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    # Resume path: reload session from persistent store and build runner session-init envelope.
    reloaded = conv_store.get_conversation(source_id)
    assert reloaded is not None
    assert reloaded.launch_env == expected_env
    resume_payload = build_runner_session_init_payload(reloaded, server_version="1.0.0")
    assert resume_payload["session_init"]["snapshot"]["launch_env"] == expected_env  # type: ignore[index]

    # Fork path: fork inherits launch_env intact and still redacts values in HTTP response.
    forked = await client.post(f"/v1/sessions/{source_id}/fork", json={})
    assert forked.status_code == 201, forked.text
    fork_body = forked.json()
    assert fork_body["launch_env_names"] == sorted(expected_env)
    assert "secret-proxy-token" not in forked.text

    fork_stored = conv_store.get_conversation(fork_body["id"])
    assert fork_stored is not None
    assert fork_stored.launch_env == expected_env
    fork_init_payload = build_runner_session_init_payload(fork_stored, server_version="1.0.0")
    assert fork_init_payload["session_init"]["snapshot"]["launch_env"] == expected_env  # type: ignore[index]


@pytest.mark.asyncio
async def test_fork_route_redacts_launch_env_validation_errors(
    client: httpx.AsyncClient,
) -> None:
    """FastAPI RequestValidationError handler redacts launch_env values on fork 422s."""
    agent = await create_test_agent(client, name="fork-redact-launch-env-agent")
    created = await client.post("/v1/sessions", json={"agent_id": agent["id"]})
    assert created.status_code == 201, created.text
    source_id = created.json()["id"]

    path_secret = "fork-secret-path-never-echo"
    resp_forbidden = await client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"launch_env": {"PATH": path_secret}},
    )
    assert resp_forbidden.status_code == 422, resp_forbidden.text
    assert "PATH" in resp_forbidden.text
    assert path_secret not in resp_forbidden.text

    non_string_secret = "fork-secret-non-string-never-echo"
    resp_non_string = await client.post(
        f"/v1/sessions/{source_id}/fork",
        json={"launch_env": {"NON_STRING_VAR": [non_string_secret]}},
    )
    assert resp_non_string.status_code == 422, resp_non_string.text
    assert "NON_STRING_VAR" in resp_non_string.text
    assert non_string_secret not in resp_non_string.text
