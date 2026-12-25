"""Ask a user once before moving their defaults and sessions to a newer Claude model.

A long-lived session can stay on an old model version for weeks: its override may hold a
concrete id, and a running pane resolved its alias when it started. When a host's model
catalog offers a newer version of a family the host's owner still uses, the server posts one
Inbox card for that ``(family, version)``. The card's dedupe key is the memory: whatever the
owner answers, the same version is never offered again.

*Upgrade* saves the family alias on the defaults and sessions, then sends ``/model <alias>`` to
each live terminal once its turn is over. *Keep current version* changes nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Callable, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from omnigent.db.db_models import current_workspace_id
from omnigent.entities import InboxItem
from omnigent.entities.conversation import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.models.claude_model_vocabulary import (
    CLAUDE_MODEL_ALIASES,
    LONG_CONTEXT_MARKER,
    claude_family_version,
)
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.inbox_dedupe import canonical_link
from omnigent.server.inbox_media import (
    ModelUpgradeBlock,
    ModelUpgradeCard,
    ModelUpgradeSession,
)
from omnigent.server.preference_requests import PreferencePolicy
from omnigent.server.session_defaults import read_session_defaults, replace_default_model
from omnigent.stores.conversation_store import ConversationNotFoundError, ConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.stores.inbox_item_store import (
    SERVER_ITEM_KEY_PREFIX,
    DuplicateInboxItemError,
    InboxItemStore,
    NewInboxItem,
)
from omnigent.stores.preference_store import PreferenceStore

_logger = logging.getLogger(__name__)

CARD_TOPIC = "model-upgrade"
HARNESS = "claude-native"
# Set on a session whose terminal still has to be sent ``/model``; the value is the model to
# send. It lives on the session, so a restart keeps it.
PENDING_LABEL = "omnigent.model_upgrade.pending"
MAX_LISTED_SESSIONS = 20
_PAGE_SIZE = 200
_SWEEP_INTERVAL_S = 3 * 3600.0
_SWEEP_FIRST_DELAY_S = 60.0
_SWITCH_CONCURRENCY = 4
# A terminal that keeps refusing (a dialog is open) is tried at this many turn ends.
_MAX_SWITCH_ATTEMPTS = 5
# Past the time a quiet terminal needs before its turn counts as over.
_QUIET_RECHECK_S = 61.0
_OPEN_STATUSES = frozenset({"unread", "read"})
_PENDING_VALUES = tuple(
    alias + marker for alias in CLAUDE_MODEL_ALIASES for marker in ("", LONG_CONTEXT_MARKER)
)

Decision = Literal["upgrade", "keep"]
Version = tuple[int, ...]


def _long_context(model: str | None) -> bool:
    return bool(model) and str(model).lower().endswith(LONG_CONTEXT_MARKER)


def family_targets(rows: Sequence[Mapping[str, Any]]) -> dict[str, Version]:
    """
    The version each family alias of a host's catalog resolves to.

    :param rows: Picker rows, e.g. ``[{"id": "opus", "model": "<a concrete opus id>"}]``.
    :returns: Family to version, e.g. ``{"opus": (5, 1)}``; a family whose alias row names
        no concrete version is left out.
    """
    targets: dict[str, Version] = {}
    for row in rows:
        family = row.get("id")
        if family not in CLAUDE_MODEL_ALIASES:
            continue
        resolved = claude_family_version(str(row.get("model") or ""))
        if resolved is not None and resolved[0] == family:
            targets[str(family)] = resolved[1]
    return targets


def _older(model: str | None, family: str, version: Version) -> bool:
    resolved = claude_family_version(model) if model else None
    return resolved is not None and resolved[0] == family and resolved[1] < version


def session_alias(
    conv: Conversation, rows: Sequence[Mapping[str, Any]], family: str, version: Version
) -> str | None:
    """
    The alias that moves *conv* to *version*, or ``None`` when it needs no move or has none.

    A session on the 1M-context variant only moves to an alias that keeps it, since a smaller
    window would compact the conversation.

    :param conv: The session.
    :param rows: Its host's picker rows.
    :param family: Family alias, e.g. ``"opus"``.
    :param version: The version offered, e.g. ``(5, 1)``.
    """
    picked, reported = conv.model_override, conv.reported_model
    if picked and picked.lower().partition("[")[0] in CLAUDE_MODEL_ALIASES:
        # The pick already follows a family; only that family's own terminal can be behind.
        if picked.lower().partition("[")[0] != family or not _older(reported, family, version):
            return None
    elif not (
        _older(picked, family, version) or (not picked and _older(reported, family, version))
    ):
        return None
    long_context = _long_context(picked) or _long_context(reported)
    if not picked:
        # With no pick the terminal runs the login's default, whose row may be the 1M variant.
        long_context = long_context or any(
            row.get("isDefault")
            and _long_context(str(row.get("model") or ""))
            and (claude_family_version(str(row.get("model") or "")) or ("",))[0] == family
            for row in rows
        )
    by_id = {row.get("id"): str(row.get("model") or "") for row in rows}
    candidates = [family + LONG_CONTEXT_MARKER] if long_context else []
    if not long_context or _long_context(by_id.get(family)):
        candidates.append(family)
    for alias in candidates:
        resolved = claude_family_version(by_id.get(alias, ""))
        if resolved is not None and resolved == (family, version):
            return alias
    return None


def version_label(family: str, version: Version) -> str:
    """Name a family version for people, e.g. ``"Opus 5.1"``."""
    return f"{family.capitalize()} {'.'.join(map(str, version))}"


def card_key(family: str, version: Version) -> str:
    """The Inbox dedupe key of one ``(family, version)`` offer, e.g. ``"srv:mu1:opus:5.1"``."""
    return f"{SERVER_ITEM_KEY_PREFIX}mu1:{family}:{'.'.join(map(str, version))}"


@dataclass(frozen=True)
class SessionMove:
    """One session an upgrade moves, and the alias it moves to."""

    session: Conversation
    alias: str


@dataclass
class Affected:
    """What one upgrade would move for a user."""

    default_model: str | None = None
    moves: list[SessionMove] = field(default_factory=list)


@dataclass(frozen=True)
class UpgradeResult:
    """
    What answering a card did.

    :param decision: The answer that was applied.
    :param defaults_updated: Whether the new-session default now follows the family alias.
    :param sessions_updated: Sessions whose saved model now follows the family alias.
    """

    decision: Decision
    defaults_updated: bool = False
    sessions_updated: int = 0


class ModelUpgrades:
    """Post upgrade cards, apply the owner's answer, and switch live terminals when idle."""

    def __init__(
        self,
        *,
        inbox: InboxItemStore,
        conversation_store: ConversationStore,
        host_store: HostStore,
        host_registry: Any,
        runner_router: Any,
        preference_store: PreferenceStore | None,
        preference_policy: PreferencePolicy | None,
        single_user: bool,
        enabled: Callable[[], bool] = lambda: True,
    ) -> None:
        """
        :param inbox: Holds the cards.
        :param conversation_store: Sessions and their saved models.
        :param host_store: Names each host's owner.
        :param host_registry: The connected hosts, asked for their catalogs.
        :param runner_router: Reaches a session's runner.
        :param preference_store: Holds users' saved defaults, if configured.
        :param preference_policy: Gate for the preference store, if configured.
        :param single_user: Whether the server runs without authentication.
        :param enabled: Whether the deployment's Inbox serves items.
        """
        self._inbox = inbox
        self._conversations = conversation_store
        self._hosts = host_store
        self._registry = host_registry
        self._runner_router = runner_router
        self._preferences = preference_store
        self._preference_policy = preference_policy
        self._single_user = single_user
        self._enabled = enabled
        # Each host's last catalog, by (workspace, host), with the user who owns the host.
        self._catalogs: dict[tuple[int, str], tuple[str, list[dict[str, Any]]]] = {}
        # Keeps two hosts' catalogs, or a catalog and an answer, from racing over one card.
        self._lock = asyncio.Lock()
        self._pending: set[str] = set()
        self._attempts: dict[str, int] = {}
        self._switch_locks: dict[str, asyncio.Lock] = {}
        self._switch_slots = asyncio.Semaphore(_SWITCH_CONCURRENCY)
        self._tasks: set[asyncio.Task[Any]] = set()

    # ── Detection ───────────────────────────────────────

    async def observe(self, host_id: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """
        Compare a host's fresh catalog with what its owner uses, and offer what is newer.

        :param host_id: The host that answered.
        :param rows: Its Claude picker rows.
        """
        if not self._enabled():
            return
        async with self._lock:
            remembered = await self._remember(host_id, rows)
            if remembered is not None:
                await asyncio.to_thread(self._offer, *remembered)

    async def _remember(
        self, host_id: str, rows: Sequence[Mapping[str, Any]]
    ) -> tuple[str, dict[str, Version]] | None:
        """Keep a host's catalog; returns its owner and versions, if it names any."""
        from omnigent.server.model_block_list import current_model_block_list

        offered = [
            dict(row)
            for row in current_model_block_list().filter_model_options(
                [row for row in rows if isinstance(row, Mapping)]
            )
        ]
        targets = family_targets(offered)
        host = await asyncio.to_thread(self._hosts.get_host, host_id) if targets else None
        if host is None:
            return None
        user = RESERVED_USER_LOCAL if self._single_user else host.user_id
        if not user:
            return None
        self._catalogs[(current_workspace_id(), host_id)] = (user, offered)
        return user, targets

    async def _read_missing_catalogs(self) -> None:
        """Ask the connected hosts not heard from yet, as after a server restart."""
        from omnigent.server.routes._sessions.helpers import _host_model_options_via_registry

        for host_id in self._registry.online_host_ids():
            if (current_workspace_id(), host_id) not in self._catalogs:
                rows = await _host_model_options_via_registry(host_id, HARNESS)
                if rows:
                    await self._remember(host_id, rows)

    def _offer(self, user: str, targets: Mapping[str, Version]) -> None:
        for family, version in targets.items():
            if any(
                version < other.get(family, ())
                for other in (family_targets(rows) for _, rows in self._user_catalogs(user))
            ):
                continue  # another machine already offers a newer one
            existing = self._inbox.get_by_dedupe_key(user, card_key(family, version))
            if existing is not None and existing.status not in _OPEN_STATUSES:
                continue  # answered: never asked again
            affected = self._affected(user, family, version)
            if affected.moves or affected.default_model:
                self._post(user, family, version, affected, existing)

    def _user_catalogs(self, user: str) -> list[tuple[str, list[dict[str, Any]]]]:
        workspace = current_workspace_id()
        return [
            (host_id, rows)
            for (at, host_id), (owner, rows) in self._catalogs.items()
            if at == workspace and owner == user
        ]

    def _affected(self, user: str, family: str, version: Version) -> Affected:
        moves: list[SessionMove] = []
        for host_id, rows in self._user_catalogs(user):
            if family_targets(rows).get(family) == version:
                for conv in self._sessions(user, host_id):
                    alias = session_alias(conv, rows, family, version)
                    if alias is not None:
                        moves.append(SessionMove(conv, alias))
        return Affected(self._outdated_default(user, family, version), moves)

    def _outdated_default(self, user: str, family: str, version: Version) -> str | None:
        defaults = read_session_defaults(
            user_id=user,
            preference_store=self._preferences,
            preference_policy=self._preference_policy,
        )
        # Only Claude harnesses take a family alias as their model.
        if defaults.harness is not None and canonicalize_harness(defaults.harness) not in (
            HARNESS,
            "claude-sdk",
        ):
            return None
        return defaults.model if _older(defaults.model, family, version) else None

    def _sessions(self, user: str, host_id: str) -> list[Conversation]:
        from omnigent.server.routes._sessions.helpers import (
            _is_claude_native_subagent,
            _native_coding_agent_for_session,
        )
        from omnigent.server.routes.sandbox_inference import configured_snapshot

        found: list[Conversation] = []
        after: str | None = None
        while True:
            page = self._conversations.list_conversations(
                limit=_PAGE_SIZE,
                after=after,
                kind=None,
                host_id=host_id,
                owned_by=None if self._single_user else user,
                has_agent_id=True,
            )
            for conv in page.data:
                # Skip what cannot run an older Claude version before resolving its harness.
                if not (conv.model_override or conv.reported_model):
                    continue
                # A Task agent shares its parent's terminal; an inference profile pins its own.
                if _is_claude_native_subagent(conv) or configured_snapshot(
                    conv.inference_snapshot
                ):
                    continue
                agent = _native_coding_agent_for_session(conv)
                if agent is not None and agent.harness == HARNESS:
                    found.append(conv)
            if not page.has_more or page.last_id is None:
                return found
            after = page.last_id

    # ── The card ────────────────────────────────────────

    def _post(
        self,
        user: str,
        family: str,
        version: Version,
        affected: Affected,
        existing: InboxItem | None,
    ) -> None:
        title, body, media = _content(family, version, affected)
        if existing is not None:
            if existing.media != media or existing.body_md != body:
                self._inbox.replace_content(
                    existing.id,
                    user,
                    title=title,
                    body_md=body,
                    links=existing.links,
                    actions=[],
                    media=media,
                    primary_link=existing.primary_link,
                    reopen=False,
                )
            return
        source = affected.moves[0].session if affected.moves else self._any_session(user)
        if source is None or not source.agent_id:
            return  # an Inbox item needs a session; the next catalog tries again
        link = {"type": "session", "ref": source.id}
        if source.title:
            link["label"] = source.title[:200]
        links = [link] if affected.moves else []
        try:
            self._inbox.create(
                NewInboxItem(
                    user_id=user,
                    source_session_id=source.id,
                    agent_id=source.agent_id,
                    kind="info",
                    title=title,
                    body_md=body,
                    links=links,
                    actions=[],
                    media=media,
                    primary_link=canonical_link(link) if links else None,
                    topic=CARD_TOPIC,
                    dedupe_key=card_key(family, version),
                )
            )
        except DuplicateInboxItemError:
            return
        self._retire_older_cards(user, family, version)

    def _any_session(self, user: str) -> Conversation | None:
        page = self._conversations.list_conversations(
            limit=1, owned_by=None if self._single_user else user, has_agent_id=True
        )
        return page.data[0] if page.data else None

    def _retire_older_cards(self, user: str, family: str, version: Version) -> None:
        """Close unanswered offers of versions the new one replaces, so one card is open."""
        after: tuple[int, str] | None = None
        while True:
            items, after = self._inbox.list_for_user(
                user, statuses=_OPEN_STATUSES, after=after, limit=100
            )
            for item in items:
                card = upgrade_card(item)
                if card is not None and card.family == family and tuple(card.version) < version:
                    self._inbox.update(
                        item.id,
                        user,
                        status="dismissed",
                        resolution="not_relevant",
                        now=int(time.time()),
                    )
            if after is None:
                return

    # ── The answer ──────────────────────────────────────

    async def answer(self, user_id: str | None, item_id: str, decision: Decision) -> UpgradeResult:
        """
        Apply the owner's answer to a card.

        :param user_id: The signed-in owner, or ``None`` in single-user mode.
        :param item_id: The card's Inbox item id.
        :param decision: ``"upgrade"`` or ``"keep"``.
        :raises OmnigentError: ``not_found`` when the caller has no such card, ``conflict``
            when it was already answered or no connected host offers the version.
        """
        from omnigent.server.routes._sessions.orchestration import _publish_routed_model

        user = user_id or RESERVED_USER_LOCAL
        async with self._lock:
            item = await asyncio.to_thread(self._inbox.get, item_id, user)
            card = upgrade_card(item) if item is not None else None
            if item is None or card is None:
                raise OmnigentError("Model upgrade not found", code=ErrorCode.NOT_FOUND)
            if item.status not in _OPEN_STATUSES:
                raise OmnigentError(
                    "This model upgrade was already answered", code=ErrorCode.CONFLICT
                )
            if decision == "keep":
                await asyncio.to_thread(self._close, item.id, user, "dismissed", "not_now")
                return UpgradeResult(decision="keep")
            version = tuple(card.version)
            await self._read_missing_catalogs()
            if not any(
                family_targets(rows).get(card.family) == version
                for _, rows in self._user_catalogs(user)
            ):
                raise OmnigentError(
                    f"No connected machine offers {card.label} right now. "
                    "Connect one that does and try again.",
                    code=ErrorCode.CONFLICT,
                )
            defaults_updated, moved = await asyncio.to_thread(
                self._apply, user, card.family, version
            )
            await asyncio.to_thread(self._close, item.id, user, "done", "already_done")
        for move in moved:
            _publish_routed_model(move.session.id, move.alias)
            self._pending.add(move.session.id)
            self._spawn(self._switch_if_idle(move.session.id))
        return UpgradeResult(
            decision="upgrade", defaults_updated=defaults_updated, sessions_updated=len(moved)
        )

    def _close(self, item_id: str, user: str, status: str, resolution: str) -> None:
        self._inbox.update(
            item_id, user, status=status, resolution=resolution, now=int(time.time())
        )

    def _apply(self, user: str, family: str, version: Version) -> tuple[bool, list[SessionMove]]:
        affected = self._affected(user, family, version)
        defaults_updated = False
        if affected.default_model is not None:
            defaults_updated = replace_default_model(
                user_id=user,
                preference_store=self._preferences,
                preference_policy=self._preference_policy,
                current=affected.default_model,
                model=family
                + (LONG_CONTEXT_MARKER if _long_context(affected.default_model) else ""),
            )
        moved: list[SessionMove] = []
        for move in affected.moves:
            updated = self._conversations.update_conversation_with_changes(
                move.session.id,
                model_override=move.alias,
                label_updates={PENDING_LABEL: move.alias},
            )
            if updated is not None:
                moved.append(move)
        return defaults_updated, moved

    # ── Switching live terminals ────────────────────────

    def note_status(self, session_id: str, status: str) -> None:
        """Send a waiting ``/model`` once the session's turn is over."""
        if session_id in self._pending and status in ("idle", "waiting", "failed"):
            self._spawn(self._switch_if_idle(session_id))

    async def _switch_if_idle(self, session_id: str) -> None:
        lock = self._switch_locks.setdefault(session_id, asyncio.Lock())
        async with lock, self._switch_slots:
            if session_id in self._pending:
                await self._switch(session_id)

    async def _switch(self, session_id: str) -> None:
        from omnigent.runtime import get_runner_client as in_process_runner
        from omnigent.server import idle_queue
        from omnigent.server.routes._sessions.helpers import (
            _TUI_INJECT_FORWARD_TIMEOUT_S,
            _forward_session_change_to_runner,
            _get_runner_client,
        )

        conv = await asyncio.to_thread(self._conversations.get_conversation, session_id)
        alias = conv.labels.get(PENDING_LABEL) if conv is not None else None
        if conv is None or conv.archived or alias is None or conv.model_override != alias:
            await self._settle(session_id)  # gone, or the owner picked another model since
            return
        if await idle_queue.is_busy(session_id, conv):
            # A terminal that only went quiet sends no later edge; a running one does.
            asyncio.get_running_loop().call_later(
                _QUIET_RECHECK_S, self.note_status, session_id, "idle"
            )
            return
        if (
            await _get_runner_client(session_id, self._runner_router) is None
            and in_process_runner() is None
        ):
            await self._settle(session_id)  # asleep: the next launch starts on the alias
            return
        result = await _forward_session_change_to_runner(
            session_id,
            self._runner_router,
            {"type": "model_change", "model": alias},
            timeout_s=_TUI_INJECT_FORWARD_TIMEOUT_S,
        )
        attempts = self._attempts[session_id] = self._attempts.get(session_id, 0) + 1
        if result is not None and (result.status_code < 300 or _unsupported(result.body)):
            await self._settle(session_id)
        elif attempts >= _MAX_SWITCH_ATTEMPTS:
            _logger.warning(
                "model upgrade: %s did not take /model %s; its next launch will",
                session_id,
                alias,
                extra={"session_id": session_id},
            )
            await self._settle(session_id)

    async def _settle(self, session_id: str) -> None:
        self._pending.discard(session_id)
        self._attempts.pop(session_id, None)
        self._switch_locks.pop(session_id, None)
        try:
            await asyncio.to_thread(self._conversations.delete_label, session_id, PENDING_LABEL)
        except ConversationNotFoundError:
            return

    # ── Lifecycle ───────────────────────────────────────

    def _spawn(self, work: Coroutine[Any, Any, None]) -> None:
        try:
            task = asyncio.get_running_loop().create_task(self._guarded(work))
        except RuntimeError:
            work.close()
            return
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _guarded(self, work: Coroutine[Any, Any, None]) -> None:
        try:
            await work
        except Exception:
            _logger.warning("model upgrade work failed", exc_info=True)

    def observe_soon(self, host_id: str, rows: Sequence[Mapping[str, Any]]) -> None:
        """Run :meth:`observe` without holding up the request that read the catalog."""
        self._spawn(self.observe(host_id, rows))

    async def resume(self) -> None:
        """Pick up the switches a restart left waiting."""
        for value in _PENDING_VALUES:
            for session_id in await asyncio.to_thread(
                self._conversations.list_conversation_ids_by_label,
                PENDING_LABEL,
                value,
                limit=2**31 - 1,
            ):
                self._pending.add(session_id)
                self._spawn(self._switch_if_idle(session_id))

    async def sweep(self) -> None:
        """Read every connected host's catalog, which :func:`observe_catalog` then sees."""
        from omnigent.server.routes._sessions.helpers import _host_model_options_via_registry

        for host_id in self._registry.online_host_ids():
            await _host_model_options_via_registry(host_id, HARNESS)

    async def run_loop(self) -> None:
        """Resume waiting switches, then sweep the hosts for new versions on a schedule."""
        await self._guarded(self.resume())
        await asyncio.sleep(_SWEEP_FIRST_DELAY_S)
        while True:
            await self._guarded(self.sweep())
            await asyncio.sleep(_SWEEP_INTERVAL_S)

    async def drain(self) -> None:
        """Wait for the background work started so far."""
        while tasks := list(self._tasks):
            await asyncio.gather(*tasks, return_exceptions=True)
            # Dropped here too: gathering finished tasks returns without yielding, so their
            # own done callbacks may never run and this would spin.
            self._tasks.difference_update(tasks)

    def cancel_tasks(self) -> None:
        """Request cancellation of the background work."""
        for task in list(self._tasks):
            task.cancel()


def _unsupported(body: str) -> bool:
    """Whether a runner said this terminal can never take the model."""
    try:
        payload = json.loads(body)
    except ValueError:
        return False
    return isinstance(payload, dict) and payload.get("error") == "claude_native_model_unsupported"


def upgrade_card(item: InboxItem) -> ModelUpgradeCard | None:
    """The upgrade an Inbox item offers, or ``None`` when it is another kind of item."""
    if item.topic != CARD_TOPIC or not item.dedupe_key.startswith(SERVER_ITEM_KEY_PREFIX):
        return None
    for block in item.media:
        if block.get("type") == "model_upgrade":
            return ModelUpgradeBlock.model_validate(block).model_upgrade
    return None


def _content(
    family: str, version: Version, affected: Affected
) -> tuple[str, str, list[dict[str, Any]]]:
    label = version_label(family, version)
    count = len(affected.moves)
    listed = [
        ModelUpgradeSession(
            session_id=move.session.id,
            title=move.session.title[:120] if move.session.title else None,
            # The terminal's own report is what runs; the pick is what a restart would run.
            model=(
                move.session.reported_model
                if _older(move.session.reported_model, family, version)
                else move.session.model_override
            ),
        )
        for move in affected.moves[:MAX_LISTED_SESSIONS]
    ]
    paragraphs = [f"**{label}** is available."]
    if affected.default_model:
        paragraphs.append(f"New sessions start on `{affected.default_model}` by default.")
    if count:
        noun = "session runs" if count == 1 else "sessions run"
        paragraphs.append(f"{count} open {noun} an older {family.capitalize()}:")
        lines = [f"- {s.title or 'Untitled session'} (`{s.model}`)" for s in listed]
        if count > len(listed):
            lines.append(f"- and {count - len(listed)} more")
        paragraphs.append("\n".join(lines))
    block = ModelUpgradeBlock(
        type="model_upgrade",
        model_upgrade=ModelUpgradeCard(
            family=family,
            version=list(version),
            label=label,
            default_model=affected.default_model,
            sessions=listed,
            session_count=count,
        ),
    )
    return f"{label} is available", "\n\n".join(paragraphs), [block.stored()]


_active: ModelUpgrades | None = None


def configure(service: ModelUpgrades | None) -> None:
    """Install the server's upgrade service, or ``None`` to turn it off."""
    global _active
    _active = service


def observe_catalog(host_id: str, harness: str, result: Mapping[str, Any]) -> None:
    """Look for newer versions in a host's model-options answer, in the background."""
    models = result.get("models")
    if (
        _active is not None
        and harness == HARNESS
        and result.get("status") == "ok"
        and isinstance(models, list)
    ):
        _active.observe_soon(host_id, models)


def note_status(session_id: str, status: str) -> None:
    """Tell the upgrade service about a session status edge."""
    if _active is not None:
        _active.note_status(session_id, status)
