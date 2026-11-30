"""The burn-rate circuit breaker's Inbox alerts: one card per incident, kept up to date.

When a session hits ``warn``, ``interrupt`` or ``escalate_stop`` the breaker posts an alert to
the session owner's Inbox (the owner only; no admin copy in v1). Later steps of the same
incident (a warning that becomes an interrupt, an interrupt that escalates to a hard stop)
rewrite that card in place, so the owner sees one coherent incident instead of a pile.

The card is a normal Inbox item whose ``media`` holds one ``circuit_breaker`` block (see
:class:`omnigent.server.inbox_media.CircuitBreakerCard`) that the web app draws with the
Resume and Hard Stop controls. Its ``body_md`` is the same alert as text for clients that skip
the block. The server posts it, bypassing the agent-only ``POST /v1/inbox/items`` route, under a
``srv:`` key that keeps it outside the agent's per-session allowance.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.inbox_dedupe import canonical_link
from omnigent.server.inbox_media import (
    BreakerContributor,
    BreakerToolCall,
    CircuitBreakerBlock,
    CircuitBreakerCard,
)
from omnigent.stores.inbox_item_store import (
    SERVER_ITEM_KEY_PREFIX,
    DuplicateInboxItemError,
    InboxItemStore,
    InboxItemTooLargeError,
    NewInboxItem,
)

logger = logging.getLogger(__name__)

CARD_TOPIC = "circuit-breaker"
CARD_KIND = "info"
MAX_CONTRIBUTORS = 3
MAX_TOOL_CALLS = 5
_STAGE_LABEL = {
    "warning": "Warning",
    "interrupted": "Interrupted & fenced",
    "stopped": "Escalated — session stopped",
}
_ACTION_STAGE: dict[str, Literal["warning", "interrupted", "stopped"]] = {
    "warn": "warning",
    "interrupt": "interrupted",
    "escalate_stop": "stopped",
}


@dataclass(frozen=True)
class AlertToolCall:
    """A recent tool call on the alert; ``status`` is ``ok``, ``error`` or ``pending``."""

    tool: str
    args: str
    status: str


@dataclass(frozen=True)
class AlertContributor:
    """A session of the tripped tree and its burn in the window."""

    session_id: str
    usd: float
    weighted_tokens: float


@dataclass(frozen=True)
class BreakerAlert:
    """One breaker step on a root session, as the Inbox card shows it.

    :param root_conversation_id: The root session the breaker acted on (the trip id).
    :param owner: The session owner, or ``None`` for the local user.
    :param action: ``"warn"``, ``"interrupt"`` or ``"escalate_stop"``.
    :param incident_id: Names the incident; every step of one incident shares it.
    :param summary: Observed level against the limit, e.g. ``"$6.20 in 10m > $5.00"``.
    """

    root_conversation_id: str
    owner: str | None
    action: str
    incident_id: str
    scope: str
    signal: str
    mode: str
    value: float
    threshold: float
    window_seconds: float
    contributors: Sequence[AlertContributor] = ()
    tool_calls: Sequence[AlertToolCall] = ()
    harness: str | None = None

    @property
    def stage(self) -> Literal["warning", "interrupted", "stopped"]:
        """The escalation stage the action puts the card in."""
        return _ACTION_STAGE[self.action]

    @property
    def summary(self) -> str:
        """Observed against limit, e.g. ``"$6.20 in 10m > $5.00"``."""
        return describe_burn(
            self.signal, self.value, self.threshold, self.window_seconds, self.scope
        )


def _window_label(seconds: float) -> str:
    return f"{int(seconds // 60)}m" if seconds >= 60 else f"{int(seconds)}s"


def _amount(signal: str, value: float) -> str:
    if signal == "usd":
        return f"${value:,.2f}"
    if signal == "quota_velocity":
        return f"{value:g}%"
    if signal == "retry_loop":
        return f"{value:g}"
    return f"{value:,.0f}"


def describe_burn(
    signal: str, value: float, threshold: float, window_seconds: float, scope: str = "session"
) -> str:
    """
    The observed level against the limit, e.g. ``"$6.20 in 10m > $5.00"``.

    :param signal: The tripped signal, e.g. ``usd``, ``weighted_tokens`` or ``retry_loop``.
    :param value: Observed level.
    :param threshold: The limit it was compared with.
    :param window_seconds: The sliding window the value covers.
    :param scope: ``session`` (the spawn tree) or ``user`` (all of the owner's sessions).
    """
    window = _window_label(window_seconds)
    limit = _amount(signal, threshold)
    if signal == "usd":
        text = f"{_amount(signal, value)} in {window} > {limit}"
    elif signal == "quota_velocity":
        text = f"+{_amount(signal, value)} subscription quota in {window} > {limit}"
    elif signal == "retry_loop":
        text = f"{_amount(signal, value)} repeated or failing tool calls in {window} > {limit}"
    else:
        label = "weighted" if signal == "weighted_tokens" else "raw"
        text = f"{_amount(signal, value)} {label} tokens in {window} > {limit}"
    return text if scope == "session" else f"{text} (all your sessions)"


def incident_key(root_conversation_id: str, incident_id: str) -> str:
    """The Inbox dedupe key of one incident's card, e.g. ``"srv:cb1:<root>:1700000000"``."""
    return f"{SERVER_ITEM_KEY_PREFIX}cb1:{root_conversation_id}:{incident_id}"


class BreakerInboxNotifier:
    """Post and update the breaker's alert cards in the session owner's Inbox."""

    def __init__(
        self,
        inbox: InboxItemStore,
        conversation_store: object,
        *,
        single_user: bool,
        clock: object = time.time,
    ) -> None:
        """
        :param inbox: The Inbox item store.
        :param conversation_store: Resolves the root session's title, agent, model and host.
        :param single_user: Whether the server runs without authentication; every alert then
            goes to the reserved local user.
        :param clock: Epoch-seconds clock.
        """
        self._inbox = inbox
        self._conversations = conversation_store
        self._single_user = single_user
        self._clock = clock

    def _inbox_user(self, owner: str | None) -> str | None:
        if owner:
            return owner
        return RESERVED_USER_LOCAL if self._single_user else None

    def notify(self, alert: BreakerAlert) -> str | None:
        """
        Post the alert's card, or rewrite the incident's existing one in place.

        Blocking (database); call it off the event loop.

        :param alert: The breaker step.
        :returns: The card's Inbox item id, or ``None`` when nothing could be posted.
        """
        user = self._inbox_user(alert.owner)
        conv = self._conversations.get_conversation(alert.root_conversation_id)  # type: ignore[attr-defined]
        if user is None or conv is None or not conv.agent_id:
            logger.info(
                "no Inbox card for the circuit breaker on %s: no owner or agent",
                alert.root_conversation_id,
            )
            return None
        title, body, media = _content(alert, conv)
        link = {"type": "session", "ref": alert.root_conversation_id}
        if conv.title:
            link["label"] = conv.title[:200]
        links = [link]
        primary = canonical_link(link)
        key = incident_key(alert.root_conversation_id, alert.incident_id)
        try:
            existing = self._inbox.get_by_dedupe_key(user, key)
            if existing is None:
                try:
                    return self._inbox.create(
                        NewInboxItem(
                            user_id=user,
                            source_session_id=alert.root_conversation_id,
                            agent_id=conv.agent_id,
                            kind=CARD_KIND,
                            title=title,
                            body_md=body,
                            links=links,
                            actions=[],
                            media=media,
                            primary_link=primary,
                            topic=CARD_TOPIC,
                            dedupe_key=key,
                        )
                    ).id
                except DuplicateInboxItemError:
                    existing = self._inbox.get_by_dedupe_key(user, key)
                    if existing is None:
                        raise
            updated = self._inbox.replace_content(
                existing.id,
                user,
                title=title,
                body_md=body,
                links=links,
                actions=[],
                media=media,
                primary_link=primary,
                reopen=True,
            )
            return updated.id if updated is not None else None
        except InboxItemTooLargeError:
            logger.warning("circuit-breaker Inbox card for %s is too large", key)
        except Exception:
            logger.warning("could not post the circuit-breaker Inbox card", exc_info=True)
        return None

    def resolve(self, root_conversation_id: str, incident_id: str, owner: str | None) -> None:
        """
        Mark an incident's card done after the owner resumed or stopped the session.

        Blocking (database); call it off the event loop.
        """
        user = self._inbox_user(owner)
        if user is None:
            return
        try:
            item = self._inbox.get_by_dedupe_key(
                user, incident_key(root_conversation_id, incident_id)
            )
            if item is not None:
                self._inbox.update(
                    item.id,
                    user,
                    status="done",
                    resolution="already_done",
                    now=int(self._clock()),  # type: ignore[operator]
                )
        except Exception:
            logger.warning("could not resolve the circuit-breaker Inbox card", exc_info=True)


def _content(alert: BreakerAlert, conv: object) -> tuple[str, str, list[dict[str, object]]]:
    stage_label = _STAGE_LABEL[alert.stage]
    summary = alert.summary
    session_title = getattr(conv, "title", None)
    model = getattr(conv, "reported_model", None) or getattr(conv, "model_override", None)
    host = getattr(conv, "host_id", None)
    contributors = [
        BreakerContributor(
            session_id=c.session_id,
            usd=c.usd,
            weighted_tokens=c.weighted_tokens,
        )
        for c in alert.contributors[:MAX_CONTRIBUTORS]
        if c.session_id != alert.root_conversation_id or len(alert.contributors) > 1
    ]
    calls = [
        BreakerToolCall(tool=c.tool, args=c.args, status=_status(c.status))
        for c in alert.tool_calls[-MAX_TOOL_CALLS:]
    ]
    card = CircuitBreakerCard(
        trip_id=alert.root_conversation_id,
        stage=alert.stage,
        scope=alert.scope,  # type: ignore[arg-type]
        signal=alert.signal,
        mode=alert.mode,  # type: ignore[arg-type]
        summary=summary,
        value=alert.value,
        threshold=alert.threshold,
        window_seconds=alert.window_seconds,
        session_title=session_title,
        harness=alert.harness,
        model=model,
        host=host,
        contributors=contributors,
        tool_calls=calls,
    )
    title = f"Circuit breaker: {stage_label.lower() if alert.stage == 'warning' else stage_label}"
    title = f"{title} — {summary}"[:200]
    paragraphs = [f"**{stage_label}** — {summary}."]
    if alert.mode == "audit":
        paragraphs.append("_Audit mode: nothing was stopped._")
    if contributors:
        paragraphs.append(
            "Top contributors: " + ", ".join(_contributor_text(c) for c in contributors)
        )
    if calls:
        paragraphs.append(
            "Recent tool calls:\n"
            + "\n".join(f"- `{c.tool}` {c.args} — {c.status}".replace("  ", " ") for c in calls)
        )
    block = CircuitBreakerBlock(type="circuit_breaker", circuit_breaker=card).stored()
    return title, "\n\n".join(paragraphs), [block]


def _contributor_text(contributor: BreakerContributor) -> str:
    return f"{contributor.session_id[:8]} (${contributor.usd:,.2f})"


def _status(status: str) -> Literal["ok", "error", "pending"]:
    return status if status in ("ok", "error") else "pending"  # type: ignore[return-value]
