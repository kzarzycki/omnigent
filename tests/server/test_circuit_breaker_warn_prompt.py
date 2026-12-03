"""Calibrated breaker defaults and the token-efficiency warning, with its configurable prompt.

The in-band warning always keeps its ``[Burn-rate circuit breaker warning]`` header, the metric
summary and the fence notice. Only the closing guidance sentence is configurable, resolved
user preference, then admin setting, then the built-in token-efficiency default.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.server.burn_rate_config import (
    MAX_WARN_PROMPT_CHARS,
    BreakerMode,
    BurnRateSetting,
    burn_rate_setting,
    clean_warn_prompt,
)
from omnigent.server.circuit_breaker import DEFAULT_WARN_GUIDANCE, _Trip, _warn_message
from omnigent.server.circuit_breaker_admin import (
    AdminOverride,
    AdminOverrideError,
    apply_override,
    parse_override,
)
from omnigent.server.circuit_breaker_preferences import BreakerPreferences, resolve_effective
from tests.server._breaker_app import ORIGIN, build_breaker_app

USER_PATH = "/v1/settings/circuit-breaker"
ADMIN_PATH = "/v1/admin/circuit-breaker"


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_WS_ALLOWED_ORIGINS", ORIGIN)
    monkeypatch.setenv("OMNIGENT_LOCAL_SINGLE_USER", "0")


def _trip() -> _Trip:
    return _Trip(
        scope="session",
        signal="usd",
        value=3.6,
        threshold=5.0,
        warn=True,
        root_conversation_id="root",
        user_id="alice",
        harness="claude-native",
        window_seconds=600.0,
    )


# -- calibrated defaults -----------------------------------------------------------------


def test_calibrated_defaults_for_both_scopes() -> None:
    for setting in (BurnRateSetting(), burn_rate_setting({"burn_rate_circuit_breaker": {}})):
        session, user = setting.session, setting.user
        assert (session.usd, session.weighted_tokens, session.raw_tokens) == (
            5.0,
            1_500_000.0,
            15_000_000.0,
        )
        assert session.quota_velocity_percent is None
        assert (user.usd, user.weighted_tokens, user.raw_tokens) == (
            25.0,
            5_000_000.0,
            50_000_000.0,
        )
        assert user.quota_velocity_percent == 25.0
        assert setting.warn_ratio == 0.7


def test_yaml_can_still_override_the_calibrated_defaults() -> None:
    setting = burn_rate_setting(
        {"burn_rate_circuit_breaker": {"mode": "audit", "session": {"usd": 2}, "user": {"usd": 9}}}
    )
    assert (setting.session.usd, setting.user.usd) == (2.0, 9.0)
    assert setting.session.weighted_tokens == 1_500_000.0


# -- the warning text --------------------------------------------------------------------


def test_default_warning_focuses_on_token_efficiency() -> None:
    message = _warn_message(_trip())
    assert message.startswith("[Burn-rate circuit breaker warning] ")
    assert "this session tree burned 3.6 USD in 10m (limit 5)" in message
    assert "interrupted and fenced" in message
    assert message.endswith(DEFAULT_WARN_GUIDANCE)
    assert "token efficiency" in message
    assert "targeted" in message and "redundant" in message and "batch" in message
    # No longer nudges the model to stop.
    assert "pause" not in message and "Change strategy now" not in message


def test_a_custom_prompt_replaces_only_the_guidance_sentence() -> None:
    message = _warn_message(_trip(), "  Prefer grep over reading whole files.  ")
    assert message.startswith("[Burn-rate circuit breaker warning] this session tree burned")
    assert "(limit 5). If burn reaches the limit" in message
    assert message.endswith("interrupted and fenced. Prefer grep over reading whole files.")
    assert DEFAULT_WARN_GUIDANCE not in message


@pytest.mark.parametrize("blank", [None, "", "   \n"])
def test_a_blank_prompt_keeps_the_default(blank: str | None) -> None:
    assert _warn_message(_trip(), blank) == _warn_message(_trip())


def test_clean_warn_prompt() -> None:
    assert clean_warn_prompt(None) is None
    assert clean_warn_prompt("  \t ") is None
    assert clean_warn_prompt("  be brief ") == "be brief"
    assert clean_warn_prompt("x" * MAX_WARN_PROMPT_CHARS) == "x" * MAX_WARN_PROMPT_CHARS
    with pytest.raises(ValueError, match="at most"):
        clean_warn_prompt("x" * (MAX_WARN_PROMPT_CHARS + 1))
    with pytest.raises(ValueError, match="text"):
        clean_warn_prompt(5)


def test_yaml_warn_prompt(caplog: pytest.LogCaptureFixture) -> None:
    config = {"burn_rate_circuit_breaker": {"mode": "audit", "warn_prompt": " Be terse. "}}
    assert burn_rate_setting(config).warn_prompt == "Be terse."
    assert burn_rate_setting({"burn_rate_circuit_breaker": {"mode": "audit"}}).warn_prompt is None
    bad = {"burn_rate_circuit_breaker": {"mode": "audit", "warn_prompt": ["x"]}}
    assert burn_rate_setting(bad).warn_prompt is None
    assert "warn_prompt" in caplog.text


# -- precedence: user > admin > built-in default ------------------------------------------


def test_preferences_round_trip_and_emptiness() -> None:
    prefs = BreakerPreferences(warn_prompt="Be terse.")
    assert not prefs.empty
    assert BreakerPreferences.from_json(prefs.to_json()) == prefs
    assert BreakerPreferences().empty
    assert BreakerPreferences.from_json(BreakerPreferences().to_json()).warn_prompt is None
    # A stored blank or oversized prompt is unreadable: no preferences, never a crash.
    assert BreakerPreferences.from_json('{"warn_prompt": "' + "x" * 2000 + '"}').empty


def test_resolve_effective_prefers_user_then_admin_then_default() -> None:
    server = BurnRateSetting(mode=BreakerMode.ENFORCE, warn_prompt="admin text")
    plain = BurnRateSetting(mode=BreakerMode.ENFORCE)
    mine = BreakerPreferences(warn_prompt="user text")
    nothing = BreakerPreferences()

    assert resolve_effective(server, mine, ceiling=True).warn_prompt == "user text"
    assert resolve_effective(server, nothing, ceiling=True).warn_prompt == "admin text"
    assert resolve_effective(plain, mine, ceiling=True).warn_prompt == "user text"
    # None means the built-in default.
    assert resolve_effective(plain, nothing, ceiling=True).warn_prompt is None
    # The prompt is guidance, not a limit: the ceiling does not constrain it.
    assert resolve_effective(server, mine, ceiling=False).warn_prompt == "user text"


def test_admin_override_validates_layers_and_round_trips() -> None:
    base = BurnRateSetting(mode=BreakerMode.AUDIT, warn_prompt="yaml text")
    override = parse_override({"mode": "enforce", "warn_prompt": "  admin text "})
    assert override.warn_prompt == "admin text"
    assert apply_override(base, override).warn_prompt == "admin text"
    assert AdminOverride.from_json(override.to_json()) == override

    # Absent or blank: the YAML's prompt keeps applying.
    for body in ({"mode": "enforce"}, {"mode": "enforce", "warn_prompt": "  "}):
        assert apply_override(base, parse_override(body)).warn_prompt == "yaml text"
    assert apply_override(BurnRateSetting(), parse_override({"mode": "audit"})).warn_prompt is None

    with pytest.raises(AdminOverrideError, match="at most"):
        parse_override({"mode": "audit", "warn_prompt": "x" * (MAX_WARN_PROMPT_CHARS + 1)})
    with pytest.raises(AdminOverrideError, match="text"):
        parse_override({"mode": "audit", "warn_prompt": 3})


# -- the settings routes -----------------------------------------------------------------


@pytest.mark.asyncio
async def test_user_warn_prompt_persists_and_clears(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as client:
            start = (await client.get(USER_PATH)).json()
            assert start["warn_prompt"] is None and start["server_warn_prompt"] is None
            assert start["effective_warn_prompt"] == start["default_warn_prompt"]
            assert "token efficiency" in start["default_warn_prompt"]

            saved = await client.put(USER_PATH, json={"warn_prompt": "  Read less.  "})
            assert saved.status_code == 200, saved.text
            assert saved.json()["warn_prompt"] == "Read less."
            assert saved.json()["effective_warn_prompt"] == "Read less."
            assert (await client.get(USER_PATH)).json()["warn_prompt"] == "Read less."
            assert (
                app.user_settings.get_circuit_breaker_preferences(user_id="alice").warn_prompt
                == "Read less."
            )

            # Another user is unaffected.
        async with app.client(app.bob) as other:
            assert (await other.get(USER_PATH)).json()["warn_prompt"] is None

        async with app.client(app.alice) as client:
            # Saving without it, or blank, clears back to the default.
            for body in ({}, {"warn_prompt": None}, {"warn_prompt": "   "}):
                await client.put(USER_PATH, json={"warn_prompt": "Read less."})
                cleared = await client.put(USER_PATH, json=body)
                assert cleared.status_code == 200, cleared.text
                assert cleared.json()["warn_prompt"] is None
                assert cleared.json()["effective_warn_prompt"] == start["default_warn_prompt"]
            assert (
                app.user_settings.get_circuit_breaker_preferences(user_id="alice").warn_prompt
                is None
            )

            too_long = await client.put(
                USER_PATH, json={"warn_prompt": "x" * (MAX_WARN_PROMPT_CHARS + 1)}
            )
            assert too_long.status_code == 400, too_long.text


@pytest.mark.asyncio
async def test_admin_warn_prompt_is_the_users_fallback(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        async with app.client(app.alice) as admin, app.client(app.bob) as user:
            assert (await admin.get(ADMIN_PATH)).json()["effective"]["warn_prompt"] is None

            saved = await admin.put(
                ADMIN_PATH, json={"mode": "enforce", "warn_prompt": " Admin guidance. "}
            )
            assert saved.status_code == 200, saved.text
            body = saved.json()
            assert body["effective"]["warn_prompt"] == "Admin guidance."
            assert body["defaults"]["warn_prompt"] is None  # what Reset returns to
            assert "token efficiency" in body["default_warn_prompt"]

            mine = (await user.get(USER_PATH)).json()
            assert mine["warn_prompt"] is None
            assert mine["server_warn_prompt"] == "Admin guidance."
            assert mine["effective_warn_prompt"] == "Admin guidance."

            # A user's own prompt wins over the admin's.
            await user.put(USER_PATH, json={"warn_prompt": "Bob guidance."})
            assert (await user.get(USER_PATH)).json()["effective_warn_prompt"] == "Bob guidance."

            # Blank in a later save, and Reset, both return to the default.
            blank = await admin.put(ADMIN_PATH, json={"mode": "enforce", "warn_prompt": ""})
            assert blank.json()["effective"]["warn_prompt"] is None
            await admin.put(ADMIN_PATH, json={"mode": "enforce", "warn_prompt": "Again."})
            reset = await admin.delete(ADMIN_PATH)
            assert reset.json()["effective"]["warn_prompt"] is None

            too_long = await admin.put(
                ADMIN_PATH,
                json={"mode": "enforce", "warn_prompt": "x" * (MAX_WARN_PROMPT_CHARS + 1)},
            )
            assert too_long.status_code == 400, too_long.text


# -- delivery in the warning the model receives ------------------------------------------


@pytest.mark.asyncio
async def test_warning_delivers_the_resolved_prompt(tmp_path: Path) -> None:
    with build_breaker_app(tmp_path) as app:
        sessions = {
            "default": await app.new_session(app.alice),
            "admin": await app.new_session(app.alice),
            "user": await app.new_session(app.bob),
        }

        async def warning_for(session_id: str) -> str:
            app.actions.warned.clear()
            app.burn(session_id, 3.6)  # 72% of the $5 session limit: over the 70% warn level
            await app.breaker.drain()
            [(target, message)] = app.actions.warned
            assert target == session_id
            return message

        default = await warning_for(sessions["default"])
        assert default.startswith("[Burn-rate circuit breaker warning]")
        assert DEFAULT_WARN_GUIDANCE in default

        async with app.client(app.alice) as admin, app.client(app.bob) as bob:
            await admin.put(ADMIN_PATH, json={"mode": "enforce", "warn_prompt": "Admin says hi."})
            via_admin = await warning_for(sessions["admin"])
            assert via_admin.endswith("interrupted and fenced. Admin says hi.")
            assert "3.6 USD" in via_admin and DEFAULT_WARN_GUIDANCE not in via_admin

            await bob.put(USER_PATH, json={"warn_prompt": "Bob says hi."})
            via_user = await warning_for(sessions["user"])
            assert via_user.endswith("interrupted and fenced. Bob says hi.")

            # Clearing the user's prompt falls back to the admin's.
            await bob.put(USER_PATH, json={})
            fallback = await warning_for(await app.new_session(app.bob))
            assert fallback.endswith("Admin says hi.")
