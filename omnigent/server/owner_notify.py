"""Push a notification to the owner when a question card waits for them.

Off unless the server config names an Apprise config file::

    owner_notify:
      apprise_config: /path/to/apprise.conf   # mode 0600; holds the URLs and tokens
      web_url: https://omnigent.example       # else OMNIGENT_ACCOUNTS_BASE_URL
      timezone: Europe/Berlin                 # else the server's local zone
      quiet_hours: "22:00-08:00"              # the default

An ``urgent`` card is pushed at once. Other cards are bundled into at most one
digest per 30 minutes, held through quiet hours, and pushed only when a card
arrived that no earlier push covered. A push carries a count and a web UI link,
never anything a card says.

The waiting cards are kept in a small file in the data directory, so a restart
overnight still sends the morning digest.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import stat
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime, time, timedelta, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

from opentelemetry import metrics as otel_metrics

_logger = logging.getLogger(__name__)

CONFIG_KEY = "owner_notify"
STATE_FILE = "owner_notify.json"
DEFAULT_QUIET_HOURS = "22:00-08:00"
DIGEST_INTERVAL = timedelta(minutes=30)
URGENT_RETRY = timedelta(minutes=5)
_TICK_S = 30.0

# Sends one push of (title, body); returns whether it was delivered.
Transport = Callable[[str, str], bool]

_failures = otel_metrics.get_meter("omnigent").create_counter(
    "owner_notify_failures_total",
    description="Owner notification pushes that could not be delivered.",
)


def apprise_transport(config_path: Path) -> Transport:
    """
    Send through the services listed in an Apprise config file.

    The file is read on every send, so editing it needs no restart. Apprise's
    own logger is silenced: its messages can name the service URLs.

    :param config_path: Apprise config, text or YAML, readable by its owner only.
    :returns: A transport that raises when the file or Apprise cannot be used.
    """

    def send(title: str, body: str) -> bool:
        if stat.S_IMODE(config_path.stat().st_mode) & 0o077:
            raise PermissionError("the Apprise config file must have mode 0600")
        import apprise

        logging.getLogger("apprise").disabled = True
        config = apprise.AppriseConfig()
        config.add_config(config_path.read_text(encoding="utf-8"))
        services = apprise.Apprise()
        services.add(config)
        return bool(services.notify(title=title, body=body))

    return send


@dataclass
class _Card:
    session_id: str
    urgent: bool
    due: str  # ISO 8601: when this card makes a push due.
    pushed: bool = False


class OwnerNotifier:
    """Decide when waiting question cards are pushed to their owner."""

    def __init__(
        self,
        transport: Transport,
        *,
        web_url: str,
        state_path: Path,
        timezone: tzinfo | None = None,
        quiet_hours: tuple[time, time] | None = (time(22), time(8)),
        clock: Callable[[], datetime] | None = None,
        session_exists: Callable[[str], bool] = lambda _session_id: True,
    ) -> None:
        """
        :param transport: Delivers one push.
        :param web_url: Base URL of the web UI that pushes link to.
        :param state_path: File that keeps the waiting cards across restarts.
        :param timezone: Zone of the quiet hours; ``None`` is the server's local zone.
        :param quiet_hours: Start and end of the quiet window, or ``None`` for none.
        :param clock: Returns the current aware time (injected in tests).
        :param session_exists: Whether a session still exists; a deleted session's
            cards are dropped.
        """
        self._transport = transport
        self._web_url = web_url.rstrip("/")
        self._state_path = state_path
        self._timezone = timezone
        self._quiet_hours = quiet_hours
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._session_exists = session_exists
        self._cards: dict[str, _Card] = {}
        self._last_digest: datetime | None = None
        self._wake = asyncio.Event()
        self._load()

    def card_posted(self, session_id: str, question_id: str, urgency: str) -> None:
        """Note a new card; an urgent one wakes the loop to push it now."""
        now = self._clock()
        urgent = urgency == "urgent"
        due = now if urgent else self._digest_due(now)
        self._cards[question_id] = _Card(session_id, urgent, due.isoformat())
        self._save()
        if urgent:
            self._wake.set()

    def card_closed(self, question_id: str) -> None:
        """Forget a card that no longer waits."""
        if self._cards.pop(question_id, None) is not None:
            self._save()

    async def flush(self) -> None:
        """Send whatever is due now."""
        if not self._cards:
            return
        await self._drop_deleted_sessions()
        now = self._clock()
        await self._flush_urgent(now)
        await self._flush_digest(now)

    async def run_loop(self) -> None:
        """Flush on a short tick, and as soon as an urgent card arrives."""
        while True:
            try:
                await self.flush()
            except Exception as exc:  # noqa: BLE001 - the loop must survive any failure
                _logger.warning("owner notification flush failed (%s)", type(exc).__name__)
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), _TICK_S)
            self._wake.clear()

    async def _flush_urgent(self, now: datetime) -> None:
        due = self._unpushed(urgent=True, now=now)
        if not due:
            return
        if await self._push("urgent question", due):
            self._mark_pushed(due)
        else:
            for question_id in due:
                if card := self._cards.get(question_id):
                    card.due = (now + URGENT_RETRY).isoformat()
        self._save()

    async def _flush_digest(self, now: datetime) -> None:
        if self._is_quiet(now):
            return
        if self._last_digest is not None and now - self._last_digest < DIGEST_INTERVAL:
            return
        if not self._unpushed(urgent=False, now=now):
            return
        # One digest covers every waiting card, due or not.
        new = [qid for qid, card in self._cards.items() if not card.pushed and not card.urgent]
        self._last_digest = now
        if await self._push("question", list(self._cards)):
            self._mark_pushed(new)
        self._save()

    def _unpushed(self, *, urgent: bool, now: datetime) -> list[str]:
        return [
            question_id
            for question_id, card in self._cards.items()
            if card.urgent is urgent
            and not card.pushed
            and datetime.fromisoformat(card.due) <= now
        ]

    def _mark_pushed(self, question_ids: list[str]) -> None:
        for question_id in question_ids:
            if card := self._cards.get(question_id):
                card.pushed = True

    async def _push(self, noun: str, question_ids: list[str]) -> bool:
        count = len(question_ids)
        title = f"{count} {noun}{'' if count == 1 else 's'} waiting"
        sessions = {self._cards[question_id].session_id for question_id in question_ids}
        link = self._web_url
        if len(sessions) == 1:
            link = f"{link}/c/{quote(sessions.pop(), safe='')}"
        error = "not delivered"
        try:
            if await asyncio.to_thread(self._transport, title, link):
                return True
        except Exception as exc:  # noqa: BLE001 - Apprise plugins raise anything
            # The type only: a message or traceback can carry a URL or token.
            error = type(exc).__name__
        _failures.add(1)
        _logger.warning("owner notification push failed (%s)", error)
        return False

    async def _drop_deleted_sessions(self) -> None:
        sessions = {card.session_id for card in self._cards.values()}
        gone = await asyncio.to_thread(
            lambda: {sid for sid in sessions if not self._session_exists(sid)}
        )
        for question_id, card in list(self._cards.items()):
            if card.session_id in gone:
                self.card_closed(question_id)

    def _is_quiet(self, moment: datetime) -> bool:
        if self._quiet_hours is None:
            return False
        start, end = self._quiet_hours
        local = moment.astimezone(self._timezone).time()
        if start <= end:
            return start <= local < end
        return local >= start or local < end

    def _digest_due(self, arrived: datetime) -> datetime:
        due = arrived + DIGEST_INTERVAL
        if self._quiet_hours is None or not (self._is_quiet(arrived) or self._is_quiet(due)):
            return due
        # Held for the end of the quiet window the card arrived in or ran into.
        end = self._quiet_hours[1]
        local = arrived.astimezone(self._timezone)
        day = local.date() if local.time() < end else local.date() + timedelta(days=1)
        wall = datetime.combine(day, end)
        # A naive ``astimezone()`` reads the server's local zone, DST included.
        return wall.replace(tzinfo=self._timezone) if self._timezone else wall.astimezone()

    def _load(self) -> None:
        try:
            state = json.loads(self._state_path.read_text(encoding="utf-8"))
            self._cards = {qid: _Card(**card) for qid, card in state["cards"].items()}
            if state["last_digest"]:
                self._last_digest = datetime.fromisoformat(state["last_digest"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            _logger.warning("owner notification state unreadable; starting empty")

    def _save(self) -> None:
        state = {
            "cards": {qid: asdict(card) for qid, card in self._cards.items()},
            "last_digest": self._last_digest and self._last_digest.isoformat(),
        }
        temporary = self._state_path.with_suffix(".tmp")
        try:
            temporary.write_text(json.dumps(state), encoding="utf-8")
            os.replace(temporary, self._state_path)
        except OSError:
            _logger.warning("owner notification state not saved", exc_info=True)


def parse_quiet_hours(value: str) -> tuple[time, time] | None:
    """
    Parse ``"HH:MM-HH:MM"``; an empty string or equal ends mean no quiet hours.

    :raises ValueError: On any other shape.
    """
    if not value.strip():
        return None
    start_text, separator, end_text = value.partition("-")
    if not separator:
        raise ValueError("quiet_hours must look like 22:00-08:00")
    start = time.fromisoformat(start_text.strip())
    end = time.fromisoformat(end_text.strip())
    return None if start == end else (start, end)


def notifier_from_config(
    server_config: Mapping[str, Any],
    *,
    data_dir: Path,
    session_exists: Callable[[str], bool],
) -> OwnerNotifier | None:
    """
    Build the notifier the server config asks for.

    A broken section is logged and leaves notifications off: it must not stop
    the server.

    :param server_config: The resolved server config mapping.
    :param data_dir: Where the state file goes.
    :param session_exists: Whether a session still exists.
    :returns: The notifier, or ``None`` when unconfigured or misconfigured.
    """
    section = server_config.get(CONFIG_KEY)
    if not section:
        return None
    try:
        if not isinstance(section, Mapping):
            raise ValueError("owner_notify must be a mapping")
        config_path = str(section.get("apprise_config") or "").strip()
        if not config_path:
            return None
        web_url = str(
            section.get("web_url") or os.environ.get("OMNIGENT_ACCOUNTS_BASE_URL") or ""
        ).strip()
        if not web_url.startswith(("http://", "https://")):
            raise ValueError("owner_notify.web_url must be an http(s) URL")
        zone = str(section.get("timezone") or "").strip()
        quiet_hours = section.get("quiet_hours", DEFAULT_QUIET_HOURS)
        data_dir.mkdir(parents=True, exist_ok=True)
        return OwnerNotifier(
            apprise_transport(Path(config_path).expanduser()),
            web_url=web_url,
            state_path=data_dir / STATE_FILE,
            timezone=ZoneInfo(zone) if zone else None,
            quiet_hours=parse_quiet_hours(str(quiet_hours or "")),
            session_exists=session_exists,
        )
    except (ValueError, KeyError, OSError) as exc:
        _logger.warning("owner notifications are off: %s", exc)
        return None


_notifier: OwnerNotifier | None = None


def configure(notifier: OwnerNotifier | None) -> None:
    """Set the process's notifier, or ``None`` to turn notifications off."""
    global _notifier
    _notifier = notifier


def card_posted(session_id: str, question_id: str, ask: Mapping[str, str] | None) -> None:
    """
    Tell the notifier about a stored question card. Never raises.

    :param session_id: Session that asks.
    :param question_id: The card's id.
    :param ask: The card's ``ask`` metadata; without it the card is ``normal``.
    """
    if _notifier is None:
        return
    try:
        _notifier.card_posted(session_id, question_id, (ask or {}).get("urgency", "normal"))
    except Exception as exc:  # noqa: BLE001 - must not block card creation
        _failures.add(1)
        _logger.warning("owner notification not queued (%s)", type(exc).__name__)


def card_closed(question_id: str) -> None:
    """Tell the notifier a card was answered or dismissed. Never raises."""
    if _notifier is None:
        return
    try:
        _notifier.card_closed(question_id)
    except Exception as exc:  # noqa: BLE001 - must not fail a delivered answer
        _logger.warning("owner notification state not updated (%s)", type(exc).__name__)
