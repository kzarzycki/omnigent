"""Admin controls of the server-wide breaker: auth, persistence, live apply, reset."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from omnigent.runtime.policies.session_fence import set_session_fence_check
from omnigent.server.burn_rate_config import MAX_WINDOW_SECONDS, BreakerMode, BurnRateSetting
from omnigent.server.circuit_breaker import get_circuit_breaker, set_circuit_breaker
from omnigent.server.circuit_breaker_admin import (
    AdminOverride,
    AdminOverrideError,
    apply_override,
    parse_override,
)
from omnigent.server.feature_flags import Feature, FeatureFlags
from tests.server._breaker_app import ORIGIN, build_breaker_app

PATH = "/v1/admin/circuit-breaker"


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", ORIGIN)
    # The suite marks every server single-user, where the one user is the admin; these
    # tests are about an accounts server with an admin and an ordinary user.
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")


def test_override_layers_over_the_yaml_setting() -> None:
    """A saved limit replaces the YAML's, a null switches a signal off, the rest follows."""
    base = BurnRateSetting(mode=BreakerMode.AUDIT)
    override = parse_override(
        {
            "mode": "enforce",
            "window_seconds": 120,
            "session": {"usd": 2, "raw_tokens": None},
            "user": {"quota_velocity_percent": 10},
        }
    )
    setting = apply_override(base, override)
    assert setting.mode is BreakerMode.ENFORCE
    assert setting.window_seconds == 120.0
    assert (setting.session.usd, setting.session.raw_tokens) == (2.0, None)
    assert setting.session.weighted_tokens == base.session.weighted_tokens
    assert setting.user.quota_velocity_percent == 10.0
    # The YAML's warning level belonged to the YAML's limit.
    assert setting.user.quota_velocity_warn_percent is None
    assert setting.user.usd == base.user.usd
    assert apply_override(base, None) is base
    assert AdminOverride.from_json(override.to_json()) == override


@pytest.mark.parametrize(
    "body",
    [
        {"mode": "loud"},
        {"mode": "audit", "window_seconds": 59},
        {"mode": "audit", "window_seconds": MAX_WINDOW_SECONDS + 1},
        {"mode": "audit", "window_seconds": True},
        {"mode": "audit", "session": {"usd": 0}},
        {"mode": "audit", "session": {"usd": -1}},
        {"mode": "audit", "session": {"usd": True}},
        {"mode": "audit", "session": {"quota_velocity_percent": 5}},
        {"mode": "audit", "user": {"nonsense": 5}},
        {"mode": "audit", "enforce_ceiling": "yes"},
        {"mode": "audit", "team": {}},
    ],
)
def test_invalid_overrides_are_refused(body: dict[str, Any]) -> None:
    with pytest.raises(AdminOverrideError):
        parse_override(body)


def test_an_unreadable_stored_override_is_ignored() -> None:
    assert AdminOverride.from_json("not json") is None
    assert AdminOverride.from_json('{"mode": "loud"}') is None
    assert AdminOverride.from_json(None) is None


@pytest.mark.asyncio
async def test_only_an_admin_manages_the_breaker(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.bob) as client:
            assert (await client.get(PATH)).status_code == 403
            assert (await client.put(PATH, json={"mode": "off"})).status_code == 403
            assert (await client.delete(PATH)).status_code == 403
        assert app.breaker.setting.mode is BreakerMode.ENFORCE
        async with app.client(app.alice) as client:
            got = await client.get(PATH)
            assert got.status_code == 200, got.text


@pytest.mark.asyncio
async def test_get_reports_effective_defaults_and_override_flag(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as client:
            body = (await client.get(PATH)).json()
    assert body["overridden"] is False
    assert body["effective"] == body["defaults"]
    assert body["effective"]["mode"] == "enforce"
    assert body["effective"]["window_seconds"] == 600.0
    assert body["effective"]["session"] == {
        "usd": 5.0,
        "weighted_tokens": 1_500_000.0,
        "raw_tokens": 15_000_000.0,
    }
    assert body["effective"]["user"] == {
        "usd": 25.0,
        "weighted_tokens": 5_000_000.0,
        "raw_tokens": 50_000_000.0,
        "quota_velocity_percent": 25.0,
    }
    assert body["effective"]["warn_prompt"] is None
    assert "token efficiency" in body["default_warn_prompt"]
    assert (body["min_window_seconds"], body["max_window_seconds"]) == (60.0, 3600.0)


@pytest.mark.asyncio
async def test_put_applies_live_persists_and_delete_resets(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        breaker = app.breaker
        async with app.client(app.alice) as admin, app.client(app.bob) as user:
            saved = await admin.put(
                PATH,
                json={
                    "mode": "audit",
                    "window_seconds": 300,
                    "enforce_ceiling": False,
                    "session": {"usd": 2, "raw_tokens": None},
                    "user": {"usd": 7},
                },
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["overridden"] is True
            assert saved.json()["effective"]["mode"] == "audit"
            assert saved.json()["defaults"]["mode"] == "enforce"

            # The running breaker, and the user routes, follow at once.
            assert get_circuit_breaker() is breaker
            assert breaker.setting.window_seconds == 300.0
            assert breaker.ceiling is False
            settings = (await user.get("/v1/settings/circuit-breaker")).json()
            assert settings["server_mode"] == "audit"
            assert settings["server"]["session"] == {
                "usd": 2.0,
                "weighted_tokens": 1_500_000.0,
                "raw_tokens": None,
            }
            assert settings["ceiling"] is False
            status = (await user.get("/v1/circuit-breaker/status")).json()
            assert status["mode"] == "audit"
            assert status["thresholds"]["session"]["usd"] == 2.0

            # It is stored, so a new server reads it back.
            stored = AdminOverride.from_json(
                app.user_settings.get_circuit_breaker_admin_override()
            )
            assert stored is not None and stored.mode is BreakerMode.AUDIT

            reset = await admin.delete(PATH)
            assert reset.status_code == 200, reset.text
            assert reset.json()["overridden"] is False
            assert reset.json()["effective"] == reset.json()["defaults"]
            assert breaker.setting.mode is BreakerMode.ENFORCE
            assert breaker.setting.session.usd == 5.0
            assert app.user_settings.get_circuit_breaker_admin_override() is None
            assert (await user.get("/v1/circuit-breaker/status")).json()["mode"] == "enforce"


@pytest.mark.asyncio
async def test_off_removes_the_breaker_and_on_builds_it_again(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as admin:
            off = await admin.put(PATH, json={"mode": "off"})
            assert off.status_code == 200, off.text
            assert get_circuit_breaker() is None
            assert app.app.state.circuit_breaker is None
            assert (await admin.get("/v1/circuit-breaker/status")).status_code == 404
            assert (await admin.get("/v1/info")).json()["circuit_breaker_available"] is False
            # The admin routes still work while the breaker is off.
            assert (await admin.get(PATH)).json()["effective"]["mode"] == "off"

            on = await admin.put(PATH, json={"mode": "enforce", "session": {"usd": 1}})
            assert on.status_code == 200, on.text
            assert get_circuit_breaker() is not None
            assert app.app.state.circuit_breaker is get_circuit_breaker()
            status = (await admin.get("/v1/circuit-breaker/status")).json()
            assert status["mode"] == "enforce"
            assert status["thresholds"]["session"]["usd"] == 1.0
            assert (await admin.get("/v1/info")).json()["circuit_breaker_available"] is True
            await admin.delete(PATH)


@pytest.mark.asyncio
async def test_a_changed_limit_is_used_by_the_next_evaluation(tmp_path: Path) -> None:
    """Lowering the session limit makes the same spend trip, without a restart."""
    with build_breaker_app(tmp_path) as app:
        session_id = await app.new_session(app.alice)
        app.burn(session_id, 3.0)
        assert app.actions.interrupted == []
        async with app.client(app.alice) as admin:
            await admin.put(PATH, json={"mode": "enforce", "session": {"usd": 2}})
        app.burn(session_id, 0.5)
        fence = app.breaker.fence_for_root(session_id)
        assert fence is not None and fence.signal == "usd" and fence.threshold == 2.0


@pytest.mark.asyncio
async def test_invalid_bodies_are_rejected_and_nothing_is_stored(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as admin:
            for body in (
                {"mode": "loud"},
                {"mode": "audit", "window_seconds": 59},
                {"mode": "audit", "window_seconds": MAX_WINDOW_SECONDS + 1},
                {"mode": "audit", "session": {"usd": 0}},
                {"mode": "audit", "session": {"usd": "off"}},
                {"mode": "audit", "session": {"quota_velocity_percent": 5}},
                {"mode": "audit", "user": {"nope": 5}},
                {"mode": "audit", "extra": 1},
                {},
            ):
                resp = await admin.put(PATH, json=body)
                assert resp.status_code in (400, 422), (body, resp.text)
            assert app.user_settings.get_circuit_breaker_admin_override() is None
            assert app.breaker.setting.mode is BreakerMode.ENFORCE


@contextmanager
def _single_user_app(tmp_path: Path, *, feature: bool = True) -> Iterator[Any]:
    from omnigent.runtime import init as init_runtime
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    db_uri = f"sqlite:///{tmp_path / 'single.db'}"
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
    app = create_app(
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversations,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        feature_flags=FeatureFlags(
            frozenset({Feature.BURN_RATE_CIRCUIT_BREAKER}) if feature else frozenset()
        ),
        server_config={"burn_rate_circuit_breaker": {"mode": "audit"}},
    )
    try:
        yield app
    finally:
        set_circuit_breaker(None)
        set_session_fence_check(None)


@pytest.mark.asyncio
async def test_single_user_mode_may_manage_the_breaker(tmp_path: Path) -> None:
    with _single_user_app(tmp_path) as app:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get(PATH)).json()["effective"]["mode"] == "audit"
            put = await client.put(PATH, json={"mode": "enforce", "session": {"usd": 4}})
            assert put.status_code == 200, put.text
            assert get_circuit_breaker().setting.mode is BreakerMode.ENFORCE  # type: ignore[union-attr]


@pytest.mark.asyncio
async def test_override_survives_a_restart(tmp_path: Path) -> None:
    with _single_user_app(tmp_path) as app:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            await client.put(PATH, json={"mode": "enforce", "window_seconds": 120})
    with _single_user_app(tmp_path) as reloaded:
        breaker = get_circuit_breaker()
        assert breaker is not None
        assert (breaker.setting.mode, breaker.setting.window_seconds) == (
            BreakerMode.ENFORCE,
            120.0,
        )
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=reloaded), base_url="http://test"
        ) as client:
            body = (await client.get(PATH)).json()
            assert body["overridden"] is True
            assert body["defaults"]["mode"] == "audit"


@pytest.mark.asyncio
async def test_routes_answer_404_when_the_feature_is_off(tmp_path: Path) -> None:
    with _single_user_app(tmp_path, feature=False) as app:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as client:
            assert (await client.get(PATH)).status_code == 404
            assert (await client.put(PATH, json={"mode": "audit"})).status_code == 404
            assert (await client.delete(PATH)).status_code == 404
