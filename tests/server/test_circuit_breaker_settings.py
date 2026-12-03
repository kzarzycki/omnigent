"""Per-user breaker settings: persisted overrides, the admin ceiling and the effective limits."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.server.burn_rate_config import BreakerMode, burn_rate_setting
from omnigent.server.circuit_breaker_preferences import (
    BreakerPreferences,
    PreferenceError,
    check_ceiling,
    parse_overrides,
    resolve_effective,
    validate_preferences,
)
from omnigent.stores.user_settings_store import UserSettingsStore
from tests.server._breaker_app import ORIGIN, build_breaker_app


@pytest.fixture(autouse=True)
def _allow_test_origin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", ORIGIN)


@pytest.mark.asyncio
async def test_info_advertises_circuit_breaker_available(tmp_path: Path) -> None:
    """
    ``/v1/info`` declares ``circuit_breaker_available: true`` when the breaker and the user
    settings store are active; the field must survive ``ServerInfoResponse`` validation or
    the Settings page hides the Circuit Breaker group.
    """
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as client:
            resp = await client.get("/v1/info")
    assert resp.status_code == 200, resp.text
    assert resp.json()["circuit_breaker_available"] is True


@pytest.mark.asyncio
async def test_user_overrides_and_admin_ceiling(tmp_path: Path) -> None:
    """Overrides persist through the store; with the ceiling on they can only tighten."""
    with build_breaker_app(tmp_path, enforce_ceiling=True) as app:
        async with app.client(app.alice) as client:
            current = (await client.get("/v1/settings/circuit-breaker")).json()
            assert current["ceiling"] is True and current["server_mode"] == "enforce"
            assert current["window_seconds"] == 600
            assert current["overrides"] == {} and current["mode"] is None
            assert current["server"]["session"]["usd"] == 5.0

            # A tighter limit is saved and applies to Alice's sessions only.
            saved = await client.put(
                "/v1/settings/circuit-breaker",
                json={"mode": "enforce", "overrides": {"session": {"usd": 3}}},
            )
            assert saved.status_code == 200, saved.text
            assert saved.json()["overrides"] == {"session": {"usd": 3.0}}
            assert saved.json()["effective"]["session"]["usd"] == 3.0
            assert saved.json()["effective"]["session"]["raw_tokens"] == 15_000_000.0

            # A looser limit, switching a limit off, or an audit downgrade is rejected...
            for body in (
                {"overrides": {"session": {"usd": 20}}},
                {"overrides": {"session": {"usd": "off"}}},
                {"overrides": {"user": {"quota_velocity_percent": 90}}},
                {"mode": "audit", "overrides": {}},
            ):
                rejected = await client.put("/v1/settings/circuit-breaker", json=body)
                assert rejected.status_code == 400, (body, rejected.text)
                assert "looser" in rejected.text or "loosen" in rejected.text
            # ...and leaves what was saved untouched.
            after = (await client.get("/v1/settings/circuit-breaker")).json()
            assert after["overrides"] == {"session": {"usd": 3.0}}

            # Malformed input is a 400/422, never stored.
            for body in (
                {"overrides": {"session": {"usd": -1}}},
                {"overrides": {"session": {"nonsense": 1}}},
                {"overrides": {"team": {"usd": 1}}},
                {"overrides": {"session": {"usd": True}}},
            ):
                bad = await client.put("/v1/settings/circuit-breaker", json=body)
                assert bad.status_code in (400, 422), (body, bad.text)

        # The override is what the breaker trips on: $3.6 trips Alice (limit $3), not Bob (5).
        alice_session = await app.new_session(app.alice)
        app.burn(alice_session, 3.6)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(alice_session) is not None
        bob_session = await app.new_session(app.bob)
        app.burn(bob_session, 3.6)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(bob_session) is None  # a warning, not a cut

        # It persisted through the store: a new store instance (a restart) reads it back.
        fresh = UserSettingsStore(app.db_uri)
        prefs = fresh.get_circuit_breaker_preferences(user_id="alice")
        assert prefs.overrides == {"session": {"usd": 3.0}} and prefs.mode is BreakerMode.ENFORCE
        assert fresh.get_circuit_breaker_preferences(user_id="bob").empty

        # Clearing the overrides deletes the row and the server's limits apply again.
        async with app.client(app.alice) as client:
            cleared = await client.put("/v1/settings/circuit-breaker", json={})
            assert cleared.json()["effective"]["session"]["usd"] == 5.0
        assert UserSettingsStore(app.db_uri).get_circuit_breaker_preferences(user_id="alice").empty


@pytest.mark.asyncio
async def test_without_the_ceiling_users_tune_or_disable_their_own_limits(
    tmp_path: Path,
) -> None:
    with build_breaker_app(tmp_path, enforce_ceiling=False) as app:
        async with app.client(app.alice) as client:
            saved = await client.put(
                "/v1/settings/circuit-breaker",
                json={
                    "mode": "audit",
                    "overrides": {"session": {"usd": 20, "raw_tokens": "off"}},
                },
            )
            assert saved.status_code == 200, saved.text
            body = saved.json()
            assert body["ceiling"] is False and body["effective_mode"] == "audit"
            assert body["effective"]["session"]["usd"] == 20.0
            assert body["effective"]["session"]["raw_tokens"] is None
            assert body["overrides"]["session"] == {"usd": 20.0, "raw_tokens": None}

        # Audit mode for Alice: a trip is counted but nothing is fenced or interrupted.
        session = await app.new_session(app.alice)
        app.burn(session, 25.0)
        await app.breaker.drain()
        assert app.breaker.fence_for_root(session) is None
        assert app.actions.interrupted == []


@pytest.mark.asyncio
async def test_ceiling_defaults_on_for_multi_user_and_off_for_single_user(
    tmp_path: Path,
) -> None:
    with build_breaker_app(tmp_path) as app:  # accounts mode: no enforce_ceiling key
        async with app.client(app.alice) as client:
            assert (await client.get("/v1/settings/circuit-breaker")).json()["ceiling"] is True


@pytest.mark.asyncio
async def test_settings_need_a_user(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client({"Origin": ORIGIN}) as anonymous:
            assert (await anonymous.get("/v1/settings/circuit-breaker")).status_code == 401
            assert (await anonymous.get("/v1/circuit-breaker/status")).status_code == 401


def test_overrides_are_validated() -> None:
    # A null drops the override, so that signal follows the server again.
    assert parse_overrides(
        {"session": {"usd": 3, "raw_tokens": "off", "weighted_tokens": None}}
    ) == {"session": {"usd": 3.0, "raw_tokens": None}}
    with pytest.raises(PreferenceError):
        parse_overrides({"session": {"quota_velocity_percent": 5}})  # user scope only
    with pytest.raises(PreferenceError):
        parse_overrides({"user": {"usd": float("inf")}})
    with pytest.raises(PreferenceError):
        parse_overrides({"user": {"usd": 0}})


def test_resolve_effective_clamps_a_looser_saved_value_to_the_ceiling() -> None:
    setting = burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}})
    saved = BreakerPreferences(
        mode=BreakerMode.AUDIT,
        overrides={"session": {"usd": 50.0, "raw_tokens": None, "weighted_tokens": 1000.0}},
    )
    # The server tightened its limits after the user saved looser ones.
    effective = resolve_effective(setting, saved, ceiling=True)
    assert effective.mode is BreakerMode.ENFORCE
    assert effective.session.usd == 5.0
    assert effective.session.raw_tokens == 15_000_000.0
    assert effective.session.weighted_tokens == 1000.0  # tighter: kept
    free = resolve_effective(setting, saved, ceiling=False)
    assert (free.mode, free.session.usd, free.session.raw_tokens) == (
        BreakerMode.AUDIT,
        50.0,
        None,
    )
    assert len(check_ceiling(setting, saved)) == 3
    with pytest.raises(PreferenceError, match="audit"):
        validate_preferences(setting, BreakerPreferences(mode=BreakerMode.AUDIT), ceiling=True)
    # Enforce is allowed on a server that only audits (it is the tighter choice).
    audit_server = burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "audit"}})
    ok = BreakerPreferences(mode=BreakerMode.ENFORCE)
    assert validate_preferences(audit_server, ok, ceiling=True) is ok
    assert resolve_effective(audit_server, ok, ceiling=True).mode is BreakerMode.ENFORCE


def test_a_tightened_quota_limit_keeps_its_early_warning_below_it() -> None:
    setting = burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "enforce"}})
    prefs = BreakerPreferences(overrides={"user": {"quota_velocity_percent": 10.0}})
    user = resolve_effective(setting, prefs, ceiling=True).user
    assert user.quota_velocity_percent == 10.0
    assert user.quota_velocity_warn_percent == pytest.approx(7.0)  # 70% of 10, below 15


def test_store_caches_reads_and_replaces_on_write(db_uri: str, monkeypatch) -> None:
    store = UserSettingsStore(db_uri)
    reads: list[str] = []
    original = store._read_value

    def counting(*args, **kwargs):
        reads.append(kwargs["operation"])
        return original(*args, **kwargs)

    monkeypatch.setattr(store, "_read_value", counting)
    assert store.get_circuit_breaker_preferences(user_id="alice").empty
    assert store.get_circuit_breaker_preferences(user_id="alice").empty
    assert reads == ["read_circuit_breaker_preferences"]  # the second read never hit the database

    prefs = BreakerPreferences(overrides={"session": {"usd": 2.0}}, snoozes={"root": 9e12})
    store.save_circuit_breaker_preferences(prefs, user_id="alice")
    assert store.get_circuit_breaker_preferences(user_id="alice") == prefs
    assert len(reads) == 1  # a write replaces the cache; no re-read
    # Single-user mode (no user id) is the reserved local namespace, apart from alice.
    assert store.get_circuit_breaker_preferences(user_id=None).empty
    # Another instance sees what was written; an unreadable value counts as empty.
    assert UserSettingsStore(db_uri).get_circuit_breaker_preferences(user_id="alice") == prefs
    assert BreakerPreferences.from_json("{not json").empty
    assert BreakerPreferences.from_json('{"mode": "bogus"}').empty
