"""One Inbox card per newer Claude version, asked once and changing nothing until answered."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.models.claude_model_vocabulary import claude_family_version
from omnigent.server import model_upgrade
from omnigent.server.routes._host_model_options import request_host_model_options
from tests.server._model_upgrade_app import HOST, OTHER, OWNER, UpgradeApp, catalog

pytestmark = pytest.mark.asyncio


@pytest.fixture
def upgrade(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> UpgradeApp:
    return UpgradeApp(tmp_path, monkeypatch)


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-4-8", ("opus", (4, 8))),
        ("databricks-claude-opus-4-8[1m]", ("opus", (4, 8))),
        ("claude-haiku-4-5-20251001", ("haiku", (4, 5))),
        ("claude-sonnet-4-0", ("sonnet", (4,))),
        ("claude-3-5-sonnet-20241022", ("sonnet", (3, 5))),
        ("us.anthropic.claude-opus-4-8-v1:0", ("opus", (4, 8))),
        ("opus", None),
        ("gpt-5-4", None),
    ],
)
async def test_family_version(model: str, expected: tuple[str, tuple[int, ...]] | None) -> None:
    assert claude_family_version(model) == expected


async def test_newer_version_posts_one_card_listing_the_default_and_sessions(
    upgrade: UpgradeApp,
) -> None:
    upgrade.save_default("claude-opus-5")
    pinned = upgrade.session("Pinned", override="claude-opus-4-8", reported="claude-opus-4-8")
    running = upgrade.session("Running", override="opus", reported="claude-opus-5")
    upgrade.session("Current", override="opus", reported="claude-opus-5-1")
    upgrade.session("Another family", override="sonnet", reported="claude-sonnet-5")
    upgrade.session("Switched away", override="sonnet", reported="claude-opus-5")
    upgrade.session("Theirs", override="claude-opus-4-8", owner=OTHER)
    upgrade.session(
        "Another harness",
        reported="claude-opus-5",
        labels={"omnigent.wrapper": "codex-native-ui"},
    )
    # A Task agent runs inside its parent's terminal, so only the parent is listed.
    upgrade.session(
        "Task agent",
        reported="claude-opus-5",
        labels={"omnigent.wrapper": "claude-code-native-ui-subagent"},
        parent=running,
    )
    archived = upgrade.session("Archived", override="claude-opus-4-8")
    upgrade.sessions.update_conversation(archived, archived=True)

    await upgrade.release()
    await upgrade.release()  # the next refresh finds the same version

    [card] = upgrade.cards()
    assert card.title == "Opus 5.1 is available"
    assert card.status == "unread"
    [block] = card.media
    offer = block["model_upgrade"]
    assert (offer["family"], offer["version"], offer["label"]) == ("opus", [5, 1], "Opus 5.1")
    assert offer["default_model"] == "claude-opus-5"
    assert {(s["session_id"], s["title"], s["model"]) for s in offer["sessions"]} == {
        (pinned, "Pinned", "claude-opus-4-8"),
        (running, "Running", "claude-opus-5"),
    }
    assert "Pinned" in card.body_md and "`claude-opus-5` by default" in card.body_md
    assert upgrade.cards(OTHER) == []
    # Asking changes nothing.
    assert upgrade.override(pinned) == "claude-opus-4-8"
    assert upgrade.default() == "claude-opus-5"


async def test_nothing_outdated_posts_nothing(upgrade: UpgradeApp) -> None:
    upgrade.save_default("opus")
    upgrade.session("Current", override="opus", reported="claude-opus-5-1")
    upgrade.session("Never started", override="opus")
    upgrade.session("Ahead", override="claude-opus-6")
    await upgrade.release()
    assert upgrade.cards() == []


@pytest.mark.parametrize("how", ["keep", "dismiss"])
async def test_declining_changes_nothing_and_is_not_asked_again(
    upgrade: UpgradeApp, how: str
) -> None:
    upgrade.save_default("claude-opus-5")
    session = upgrade.session("Pinned", override="claude-opus-4-8")
    await upgrade.release()
    [card] = upgrade.cards()

    if how == "keep":
        response = await upgrade.answer(card.id, "keep")
        assert response.status_code == 200, response.text
        assert response.json() == {
            "decision": "keep",
            "defaults_updated": False,
            "sessions_updated": 0,
        }
    else:  # the Inbox's own Dismiss menu
        upgrade.inbox.update(card.id, OWNER, status="dismissed", resolution="not_now", now=1)

    upgrade.restart()
    upgrade.session("A later session", override="claude-opus-4-8")
    await upgrade.release()

    assert [item.status for item in upgrade.cards()] == ["dismissed"]
    assert upgrade.override(session) == "claude-opus-4-8"
    assert upgrade.default() == "claude-opus-5"

    # A release after that one is a new question.
    await upgrade.release(catalog("claude-opus-5-2"))
    newest, declined = sorted(upgrade.cards(), key=lambda item: item.title, reverse=True)
    assert (newest.title, newest.status) == ("Opus 5.2 is available", "unread")
    assert declined.status == "dismissed"


async def test_a_newer_release_replaces_an_unanswered_card(upgrade: UpgradeApp) -> None:
    upgrade.session("Pinned", override="claude-opus-4-8")
    await upgrade.release()
    await upgrade.release(catalog("claude-opus-5-2"))
    assert {item.title: item.status for item in upgrade.cards()} == {
        "Opus 5.1 is available": "dismissed",
        "Opus 5.2 is available": "unread",
    }


async def test_an_open_card_follows_what_is_affected(upgrade: UpgradeApp) -> None:
    upgrade.session("First", override="claude-opus-4-8")
    await upgrade.release()
    [card] = upgrade.cards()
    upgrade.inbox.update(card.id, OWNER, status="read", now=1)
    upgrade.session("Second", override="claude-opus-4-8")
    await upgrade.release()
    [updated] = upgrade.cards()
    assert updated.id == card.id
    assert updated.media[0]["model_upgrade"]["session_count"] == 2
    assert updated.status == "read"  # more detail is not a new question


async def test_only_the_signed_in_owner_can_answer_and_only_once(upgrade: UpgradeApp) -> None:
    session = upgrade.session("Pinned", override="claude-opus-4-8")
    await upgrade.release()
    [card] = upgrade.cards()

    theirs = await upgrade.answer(card.id, "upgrade", **{"X-Forwarded-Email": OTHER})
    assert theirs.status_code == 404
    agent = await upgrade.answer(
        card.id, "upgrade", **{"X-Omnigent-Runner-Tunnel-Token": "runner-token"}
    )
    assert agent.status_code == 403
    assert upgrade.override(session) == "claude-opus-4-8"

    assert (await upgrade.answer(card.id, "keep")).status_code == 200
    assert (await upgrade.answer(card.id, "upgrade")).status_code == 409
    assert upgrade.override(session) == "claude-opus-4-8"


async def test_drain_returns_when_its_tasks_already_finished(upgrade: UpgradeApp) -> None:
    """Shutdown drains; finished tasks whose callbacks have not run must not hold it up."""
    done = asyncio.ensure_future(asyncio.sleep(0))
    await done
    upgrade.upgrades._tasks.add(done)
    await upgrade.upgrades.drain()
    assert not upgrade.upgrades._tasks


async def test_every_catalog_read_looks_for_a_newer_version(
    upgrade: UpgradeApp, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The picker's own read of a host's catalog is what notices the release."""
    upgrade.session("Pinned", override="claude-opus-4-8")
    pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
    connection = SimpleNamespace(host_id=HOST, pending_model_options=pending)

    def reply(_connection: Any, _frame: str) -> None:
        [future] = pending.values()
        future.set_result({"status": "ok", "models": catalog()})

    monkeypatch.setattr(model_upgrade, "_active", upgrade.upgrades)
    await request_host_model_options(
        host_registry=SimpleNamespace(send_text=reply),  # type: ignore[arg-type]
        host_conn=connection,  # type: ignore[arg-type]
        harness="claude-native",
        timeout_s=1,
    )
    await upgrade.upgrades.drain()
    assert [card.title for card in upgrade.cards()] == ["Opus 5.1 is available"]
