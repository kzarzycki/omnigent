"""Owner notifications for waiting question cards: urgency, digests, quiet hours."""

from __future__ import annotations

import asyncio
import json
import logging
import sys
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from omnigent.server import open_questions, owner_notify
from omnigent.server.owner_notify import OwnerNotifier

_ZONE = ZoneInfo("Europe/Berlin")
_WEB = "https://ui.example"


def _at(hour: int, minute: int = 0, *, day: int = 10) -> datetime:
    return datetime(2026, 6, day, hour, minute, tzinfo=_ZONE)


class _Harness:
    def __init__(self, tmp_path: Path, start: datetime) -> None:
        self.now = start
        self.sent: list[tuple[str, str]] = []
        self.fail: Exception | bool = False
        self.gone: set[str] = set()
        self.state_path = tmp_path / "owner_notify.json"
        self.notifier = self.build()

    def build(self) -> OwnerNotifier:
        return OwnerNotifier(
            self._send,
            web_url=f"{_WEB}/",
            state_path=self.state_path,
            timezone=_ZONE,
            clock=lambda: self.now,
            session_exists=lambda session_id: session_id not in self.gone,
        )

    def _send(self, title: str, body: str) -> bool:
        if isinstance(self.fail, Exception):
            raise self.fail
        if self.fail:
            return False
        self.sent.append((title, body))
        return True

    def post(self, question_id: str, session_id: str = "conv_a", urgency: str = "normal") -> None:
        self.notifier.card_posted(session_id, question_id, urgency)

    async def flush_at(self, moment: datetime) -> list[tuple[str, str]]:
        """Flush at *moment* and return what that flush sent."""
        self.now = moment
        before = len(self.sent)
        await self.notifier.flush()
        return self.sent[before:]


class _Counter:
    def __init__(self) -> None:
        self.total = 0

    def add(self, amount: int) -> None:
        self.total += amount


@pytest.fixture
def failures(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    counter = _Counter()
    monkeypatch.setattr(owner_notify, "_failures", counter)
    return counter


@pytest.fixture(autouse=True)
def _unconfigure() -> Any:
    yield
    owner_notify.configure(None)
    open_questions.reset_for_tests()


@pytest.mark.parametrize("hour", [14, 2])
async def test_urgent_card_pushes_at_once_even_in_quiet_hours(tmp_path: Path, hour: int) -> None:
    harness = _Harness(tmp_path, _at(hour))
    harness.post("q1", "conv/a", urgency="urgent")

    assert await harness.flush_at(_at(hour)) == [
        ("1 urgent question waiting", f"{_WEB}/c/conv%2Fa")
    ]
    assert await harness.flush_at(_at(hour + 1)) == []


async def test_normal_cards_bundle_and_unchanged_queue_is_not_repushed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(10))
    harness.post("q1", "conv_a")
    harness.now = _at(10, 10)
    harness.post("q2", "conv_b")

    assert await harness.flush_at(_at(10, 29)) == []
    assert await harness.flush_at(_at(10, 30)) == [("2 questions waiting", _WEB)]
    assert await harness.flush_at(_at(11, 0)) == []
    assert await harness.flush_at(_at(13, 0)) == []

    harness.post("q3", "conv_a")
    assert await harness.flush_at(_at(13, 30)) == [("3 questions waiting", _WEB)]


async def test_digests_are_at_least_thirty_minutes_apart(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(10))
    harness.post("q1")
    harness.now = _at(10, 1)
    harness.post("q2")
    assert len(await harness.flush_at(_at(10, 30))) == 1

    harness.now = _at(10, 30)
    harness.post("q3")
    assert await harness.flush_at(_at(10, 59)) == []
    assert len(await harness.flush_at(_at(11, 0))) == 1


async def test_cards_answered_before_the_digest_send_nothing(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(10))
    harness.post("q1")
    harness.post("q2")
    harness.notifier.card_closed("q1")
    harness.notifier.card_closed("q2")

    assert await harness.flush_at(_at(11)) == []


async def test_cards_of_a_deleted_session_send_nothing(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(10))
    harness.post("q1")
    harness.gone.add("conv_a")

    assert await harness.flush_at(_at(11)) == []


@pytest.mark.parametrize(
    "arrived",
    [_at(21, 45), _at(23), _at(3, day=11), _at(7, 50, day=11)],
    ids=["runs-into-quiet", "evening", "night", "just-before-end"],
)
async def test_quiet_hours_hold_normal_cards_until_eight(
    tmp_path: Path, arrived: datetime
) -> None:
    harness = _Harness(tmp_path, arrived)
    harness.post("q1")

    assert await harness.flush_at(_at(7, 59, day=11)) == []
    assert await harness.flush_at(_at(8, day=11)) == [("1 question waiting", f"{_WEB}/c/conv_a")]


async def test_quiet_hours_use_the_configured_zone(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(21))
    harness.post("q1")
    # 20:30 UTC is 22:30 in Berlin.
    assert await harness.flush_at(datetime(2026, 6, 10, 20, 30, tzinfo=ZoneInfo("UTC"))) == []


async def test_restart_keeps_waiting_cards_and_what_was_pushed(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(23))
    harness.post("q1")
    harness.notifier = harness.build()
    assert len(await harness.flush_at(_at(8, day=11))) == 1

    harness.notifier = harness.build()
    assert await harness.flush_at(_at(12, day=11)) == []


async def test_unreadable_state_starts_empty(tmp_path: Path) -> None:
    (tmp_path / "owner_notify.json").write_text("{not json", encoding="utf-8")
    harness = _Harness(tmp_path, _at(10))

    assert await harness.flush_at(_at(11)) == []


@pytest.mark.parametrize(
    "failure",
    [RuntimeError("ntfys://user:s3cret@host/topic"), True],  # pragma: allowlist secret
)
async def test_failed_push_is_counted_sanitized_and_retried(
    tmp_path: Path,
    failures: _Counter,
    caplog: pytest.LogCaptureFixture,
    failure: Exception | bool,
) -> None:
    harness = _Harness(tmp_path, _at(10))
    harness.fail = failure
    harness.post("q1")
    with caplog.at_level(logging.DEBUG):
        assert await harness.flush_at(_at(10, 30)) == []

    assert failures.total == 1
    assert "owner notification push failed" in caplog.text
    assert "s3cret" not in caplog.text
    assert "ntfys" not in caplog.text

    harness.fail = False
    assert await harness.flush_at(_at(10, 45)) == []
    assert len(await harness.flush_at(_at(11))) == 1


async def test_failed_urgent_push_is_retried_in_five_minutes(
    tmp_path: Path, failures: _Counter
) -> None:
    harness = _Harness(tmp_path, _at(2))
    harness.fail = True
    harness.post("q1", urgency="urgent")
    await harness.flush_at(_at(2))
    harness.fail = False

    assert await harness.flush_at(_at(2, 4)) == []
    assert len(await harness.flush_at(_at(2, 5))) == 1
    assert failures.total == 1


async def test_run_loop_pushes_an_urgent_card_without_waiting_for_a_tick(tmp_path: Path) -> None:
    harness = _Harness(tmp_path, _at(10))
    task = asyncio.create_task(harness.notifier.run_loop())
    try:
        await asyncio.sleep(0)
        harness.post("q1", urgency="urgent")
        async with asyncio.timeout(5):
            while not harness.sent:
                await asyncio.sleep(0.01)
    finally:
        task.cancel()


@pytest.mark.parametrize(
    ("ask", "pushed_at_once"),
    [(None, False), ({"kind": "approval"}, False), ({"urgency": "urgent"}, True)],
)
async def test_card_hook_reads_urgency_and_defaults_to_normal(
    tmp_path: Path, ask: dict[str, str] | None, pushed_at_once: bool
) -> None:
    harness = _Harness(tmp_path, _at(10))
    owner_notify.configure(harness.notifier)

    owner_notify.card_posted("conv_a", "q1", ask)

    assert bool(await harness.flush_at(_at(10))) is pushed_at_once
    assert bool(await harness.flush_at(_at(10, 30))) is not pushed_at_once


def test_card_hooks_are_a_no_op_when_unconfigured_and_never_raise(
    tmp_path: Path, failures: _Counter, monkeypatch: pytest.MonkeyPatch
) -> None:
    owner_notify.card_posted("conv_a", "q1", None)
    owner_notify.card_closed("q1")

    harness = _Harness(tmp_path, _at(10))

    def broken(*_args: object) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(harness.notifier, "card_posted", broken)
    owner_notify.configure(harness.notifier)
    owner_notify.card_posted("conv_a", "q1", None)

    assert failures.total == 1


def _from_config(section: object, tmp_path: Path) -> OwnerNotifier | None:
    config = {} if section is None else {"owner_notify": section}
    return owner_notify.notifier_from_config(
        config, data_dir=tmp_path, session_exists=lambda _session_id: True
    )


@pytest.mark.parametrize("section", [None, {}, {"web_url": _WEB}])
def test_unconfigured_notifier_is_a_silent_no_op(
    tmp_path: Path, section: object, caplog: pytest.LogCaptureFixture
) -> None:
    assert _from_config(section, tmp_path) is None
    assert caplog.text == ""


@pytest.mark.parametrize(
    "section",
    [
        "yes",
        {"apprise_config": "a.conf"},
        {"apprise_config": "a.conf", "web_url": "ui.example"},
        {"apprise_config": "a.conf", "web_url": _WEB, "timezone": "Mars/Olympus"},
        {"apprise_config": "a.conf", "web_url": _WEB, "quiet_hours": "late"},
    ],
)
def test_broken_config_turns_notifications_off(
    tmp_path: Path,
    section: object,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.delenv("OMNIGENT_ACCOUNTS_BASE_URL", raising=False)

    assert _from_config(section, tmp_path) is None
    assert "owner notifications are off" in caplog.text


def test_config_falls_back_to_the_accounts_base_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_ACCOUNTS_BASE_URL", _WEB)

    assert _from_config({"apprise_config": str(tmp_path / "a.conf")}, tmp_path) is not None


def test_quiet_hours_parse() -> None:
    assert owner_notify.parse_quiet_hours(owner_notify.DEFAULT_QUIET_HOURS) == (time(22), time(8))
    assert owner_notify.parse_quiet_hours("") is None
    assert owner_notify.parse_quiet_hours("08:00-08:00") is None


def test_digest_due_is_thirty_minutes_without_quiet_hours(tmp_path: Path) -> None:
    notifier = OwnerNotifier(
        lambda _title, _body: True,
        web_url=_WEB,
        state_path=tmp_path / "state.json",
        quiet_hours=None,
        clock=lambda: _at(23),
    )
    notifier.card_posted("conv_a", "q1", "normal")

    state = json.loads((tmp_path / "state.json").read_text(encoding="utf-8"))
    assert datetime.fromisoformat(state["cards"]["q1"]["due"]) == _at(23) + timedelta(minutes=30)


class _FakeApprise:
    """Stands in for the ``apprise`` module: records what would be sent."""

    def __init__(self) -> None:
        self.configs: list[str] = []
        self.notified: list[tuple[str, str]] = []
        fake = self

        class AppriseConfig:
            def add_config(self, content: str) -> None:
                fake.configs.append(content)

        class Apprise:
            def add(self, _config: AppriseConfig) -> None:
                pass

            def notify(self, *, title: str, body: str) -> bool:
                fake.notified.append((title, body))
                return True

        self.AppriseConfig = AppriseConfig
        self.Apprise = Apprise


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")
def test_apprise_transport_needs_a_private_config_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _FakeApprise()
    monkeypatch.setitem(sys.modules, "apprise", fake)
    config = tmp_path / "apprise.conf"
    config.write_text("ntfys://ntfy.example/topic\n", encoding="utf-8")
    send = owner_notify.apprise_transport(config)

    config.chmod(0o644)
    with pytest.raises(PermissionError):
        send("title", "body")

    config.chmod(0o600)
    assert send("title", "body") is True
    assert fake.configs == ["ntfys://ntfy.example/topic\n"]
    assert fake.notified == [("title", "body")]


def test_real_apprise_reads_the_config_file_content(tmp_path: Path) -> None:
    apprise = pytest.importorskip("apprise")
    config = apprise.AppriseConfig()
    config.add_config("ntfys://ntfy.example/topic\n")
    services = apprise.Apprise()
    services.add(config)

    assert len(list(services)) == 1
