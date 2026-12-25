"""Accepting a model upgrade moves saved models and types ``/model`` into idle terminals.

The server's answer route drives the real runner app; only the tmux keystrokes are recorded.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from omnigent.errors import OmnigentError
from omnigent.harnesses.claude_native import bridge
from omnigent.server import idle_queue, model_upgrade
from omnigent.server.model_upgrade import PENDING_LABEL
from omnigent.server.routes._sessions import helpers
from tests.runner.conftest import _build_app_for_spec, _runner_client
from tests.runner.native_helpers import _harness_spec
from tests.server._model_upgrade_app import AGENT, UpgradeApp, catalog

pytestmark = pytest.mark.asyncio


@pytest.fixture
def typed(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The slash commands typed into Claude terminals, in order."""
    commands: list[str] = []

    def record(_bridge_dir: Path, *, command: str, **_kwargs: Any) -> None:
        commands.append(command)

    monkeypatch.setattr(bridge, "wait_for_input_ready", lambda *_a, **_k: None)
    monkeypatch.setattr(bridge, "inject_slash_command", record)
    for family in ("OPUS", "SONNET", "HAIKU", "FABLE"):
        monkeypatch.delenv(f"ANTHROPIC_DEFAULT_{family}_MODEL", raising=False)
    return commands


@pytest.fixture
async def upgrade(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, typed: list[str]
) -> AsyncIterator[UpgradeApp]:
    app = UpgradeApp(tmp_path, monkeypatch)
    runner_app, _ = await _build_app_for_spec(_harness_spec("claude-native"))
    async with _runner_client(runner_app) as runner:
        app.runner = runner
        monkeypatch.setattr(model_upgrade, "_active", app.upgrades)
        yield app
        await app.upgrades.drain()


async def _start(upgrade: UpgradeApp, *session_ids: str) -> None:
    assert upgrade.runner is not None
    for session_id in session_ids:
        response = await upgrade.runner.post(
            "/v1/sessions", json={"session_id": session_id, "agent_id": AGENT}
        )
        assert response.status_code == 201, response.text


async def _accept(upgrade: UpgradeApp) -> dict[str, Any]:
    await upgrade.release()
    [card] = upgrade.cards()
    response = await upgrade.answer(card.id, "upgrade")
    assert response.status_code == 200, response.text
    assert upgrade.cards()[0].status == "done"
    return response.json()


def _waiting(upgrade: UpgradeApp, session_id: str) -> bool:
    conv = upgrade.sessions.get_conversation(session_id)
    assert conv is not None
    return PENDING_LABEL in conv.labels


async def test_upgrade_moves_the_default_and_idle_sessions(
    upgrade: UpgradeApp, typed: list[str]
) -> None:
    upgrade.save_default("claude-opus-5")
    pinned = upgrade.session(
        "Pinned", override="claude-opus-4-8", reported="claude-opus-4-8", status="idle"
    )
    alias = upgrade.session("Alias", override="opus", reported="claude-opus-5", status="idle")
    other = upgrade.session("Sonnet", override="claude-sonnet-5", status="idle")
    await _start(upgrade, pinned, alias, other)

    result = await _accept(upgrade)

    assert result == {"decision": "upgrade", "defaults_updated": True, "sessions_updated": 2}
    assert upgrade.default() == "opus"
    # The stale concrete pin is gone, so the next launch follows the family too.
    assert upgrade.override(pinned) == upgrade.override(alias) == "opus"
    assert upgrade.override(other) == "claude-sonnet-5"
    # Only /model was typed: no restart, no /clear, so each conversation continues.
    assert typed == ["/model opus", "/model opus"]
    assert not _waiting(upgrade, pinned) and not _waiting(upgrade, alias)

    # Accepting is an answer too: the version is not offered again.
    upgrade.session("Later", override="claude-opus-4-8")
    await upgrade.release()
    assert len(upgrade.cards()) == 1


async def test_a_busy_session_switches_when_its_turn_ends(
    upgrade: UpgradeApp, typed: list[str]
) -> None:
    busy = upgrade.session("Busy", override="claude-opus-5", status="running")
    await _start(upgrade, busy)
    await _accept(upgrade)
    assert typed == [] and _waiting(upgrade, busy)

    helpers._publish_status(busy, "idle", turn_completed=True)
    await upgrade.upgrades.drain()
    assert typed == ["/model opus"]
    assert not _waiting(upgrade, busy)


async def test_a_waiting_switch_survives_a_server_restart(
    upgrade: UpgradeApp, typed: list[str]
) -> None:
    busy = upgrade.session("Busy", override="claude-opus-5", status="running")
    await _start(upgrade, busy)
    await _accept(upgrade)

    restarted = upgrade.restart()
    helpers._session_status_cache[busy] = "idle"
    await restarted.resume()
    await restarted.drain()
    assert typed == ["/model opus"]


async def test_another_pick_made_meanwhile_wins(upgrade: UpgradeApp, typed: list[str]) -> None:
    busy = upgrade.session("Busy", override="claude-opus-5", status="running")
    await _start(upgrade, busy)
    await _accept(upgrade)
    upgrade.sessions.update_conversation(busy, model_override="sonnet")

    helpers._publish_status(busy, "idle", turn_completed=True)
    await upgrade.upgrades.drain()
    assert typed == []
    assert upgrade.override(busy) == "sonnet" and not _waiting(upgrade, busy)


async def test_a_sleeping_session_starts_on_the_alias_next_time(
    upgrade: UpgradeApp, typed: list[str]
) -> None:
    asleep = upgrade.session("Asleep", override="claude-opus-5")
    upgrade.runner = None
    assert (await _accept(upgrade))["sessions_updated"] == 1
    assert upgrade.override(asleep) == "opus"
    assert typed == [] and not _waiting(upgrade, asleep)


async def test_a_refused_switch_is_tried_again_at_the_next_turn_end(
    upgrade: UpgradeApp, monkeypatch: pytest.MonkeyPatch, typed: list[str]
) -> None:
    session = upgrade.session("Dialog open", override="claude-opus-5", status="idle")
    await _start(upgrade, session)
    record = bridge.inject_slash_command

    def refuse(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("a dialog is open")

    monkeypatch.setattr(bridge, "inject_slash_command", refuse)
    await _accept(upgrade)
    assert _waiting(upgrade, session)

    monkeypatch.setattr(bridge, "inject_slash_command", record)
    helpers._publish_status(session, "idle", turn_completed=True)
    await upgrade.upgrades.drain()
    assert typed == ["/model opus"] and not _waiting(upgrade, session)


async def test_the_long_context_variant_is_kept(upgrade: UpgradeApp, typed: list[str]) -> None:
    long = upgrade.session("Long", override="claude-opus-5[1m]", status="idle")
    await _start(upgrade, long)
    await _accept(upgrade)
    assert upgrade.override(long) == "opus[1m]"
    assert typed == ["/model opus[1m]"]


async def test_a_long_context_session_is_not_moved_to_a_smaller_window(
    upgrade: UpgradeApp,
) -> None:
    upgrade.session("Long", override="claude-opus-5[1m]", status="idle")
    await upgrade.release([row for row in catalog() if row["id"] != "opus[1m]"])
    assert upgrade.cards() == []


async def test_answering_after_a_restart_reads_the_host_again(
    upgrade: UpgradeApp, typed: list[str]
) -> None:
    session = upgrade.session("Pinned", override="claude-opus-5", status="idle")
    await _start(upgrade, session)
    await upgrade.release()
    [card] = upgrade.cards()
    restarted = upgrade.restart()

    upgrade.rows = []  # no connected machine offers it: the card stays open
    with pytest.raises(OmnigentError, match=r"No connected machine offers Opus 5\.1"):
        await restarted.answer(card.user_id, card.id, "upgrade")
    assert upgrade.cards()[0].status == "unread"

    upgrade.rows = catalog()
    result = await restarted.answer(card.user_id, card.id, "upgrade")
    await restarted.drain()
    assert result.sessions_updated == 1
    assert typed == ["/model opus"]


async def test_quiet_terminal_is_not_typed_into(upgrade: UpgradeApp, typed: list[str]) -> None:
    """A native pane that only went quiet may still be mid-turn."""
    session = upgrade.session("Quiet", override="claude-opus-5", status="running")
    await _start(upgrade, session)
    await _accept(upgrade)
    helpers._publish_status(session, "idle")
    await upgrade.upgrades.drain()
    assert typed == [] and _waiting(upgrade, session)
    idle_queue._quiet.pop(session, None)
