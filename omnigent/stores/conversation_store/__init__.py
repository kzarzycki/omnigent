"""Conversation store — manages conversations and their items."""

import asyncio
import collections
import hashlib
import logging
import math
import os
import threading
import time
from abc import ABC, abstractmethod
from collections.abc import Callable, Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Final, Literal, Protocol, TypedDict

from omnigent.chrome_browser_desktop_binding import (
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY as CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
)
from omnigent.chrome_browser_desktop_binding import SERVER_OWNED_LABEL_PREFIX
from omnigent.entities import (
    Agent,
    Conversation,
    ConversationItem,
    NewConversationItem,
    PagedList,
    Project,
    SessionPermission,
)
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.session_import import IMPORT_PROVENANCE_LABEL_KEYS
from omnigent.session_recovery import SessionRecovery
from omnigent.stores.conversation_store.activity_error import (
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
)
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY

_logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DailyCostDelta:
    """One cost increment for a user's daily rollup (see :meth:`ConversationStore.add_daily_cost`).

    :param user_id: The user the cost is attributed to, e.g. ``"alice@example.com"``.
    :param day_utc: UTC day as ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
    :param delta_usd: USD amount to add; must be positive.
    """

    user_id: str
    day_utc: str
    delta_usd: float


class StartupAttemptSuperseded(Exception):
    """The failed launch no longer owns the session's startup."""


class ConcurrentLabelInsert(Exception):
    """A concurrent writer created the label after the input transaction read its absence."""


@dataclass(frozen=True)
class LabelChange:
    """Transform a label in the same transaction as an input save or claim."""

    key: str
    apply: Callable[[str | None], str | None]


@dataclass(frozen=True)
class ConversationPlacement:
    """Where a session sits, without its metadata or session state.

    :param id: The session's canonical id, e.g. ``"conv_abc123"``.
    :param root_conversation_id: Its top-level session; its own id for a root.
    :param parent_conversation_id: The session that spawned it, or ``None``.
    :param archived: Whether it is archived.
    :param side_chat: Whether it is a side chat, which the sidebar lists under its source.
    """

    id: str
    root_conversation_id: str
    parent_conversation_id: str | None
    archived: bool
    side_chat: bool = False


@dataclass(frozen=True)
class DeliveryClaim:
    """Validate a pinned receipt and optionally complete it with its destination input."""

    conversation_id: str
    label_key: str
    expected: str
    completed: str
    complete: bool = True


@dataclass(frozen=True)
class BoundedSessionOwner:
    """Owner resolution and the reusable prefix of a bounded grant scan."""

    user_id: str | None
    complete: bool
    grants: tuple[SessionPermission, ...] | None = None
    cursor_viewer: str | None = None
    cursor_granted: bool | None = None


@dataclass(frozen=True)
class SessionListCursor:
    """A cursor's owner anchor and ordering values from one conversation read."""

    id: str
    root_conversation_id: str
    created_at: float
    updated_at: float
    tiebreaker: str | int


# Pending inputs share the item store, but are not harness transcript history yet.
PENDING_INPUT_RESPONSE_ID = "pending_input"
STARTUP_LABEL = "omnigent.startup"
# The move claim a startup was withdrawn or failed under. A move settles while
# it still holds the session, so a message held for it can be saved after; this
# tells that message the startup is settled, while a later move's claim, held
# before that move marks its own startup pending, isn't taken for it.
STARTUP_SETTLED_BY_LABEL = "omnigent.startup.settled_by"
# A withdrawn launch no longer accepts queued inputs.
STARTUP_WITHDRAWN = "withdrawn"
STARTUP_FAILURE_LABEL_PREFIX = "omnigent.startup.failure."
# Failure detail uses four bounded chunks and the claim that settled them.
STARTUP_FAILURE_LABEL_KEYS = tuple(f"{STARTUP_FAILURE_LABEL_PREFIX}{index}" for index in range(4))
STARTUP_FAILURE_SETTLED_BY_LABEL = f"{STARTUP_FAILURE_LABEL_PREFIX}settled_by"
STARTUP_FAILURE_DETAIL_LABEL_KEYS = (
    *STARTUP_FAILURE_LABEL_KEYS,
    STARTUP_FAILURE_SETTLED_BY_LABEL,
)
MAX_PENDING_INPUTS = 100
# Open ``sys_ask_user_question`` cards one session may ask at once; ancestor
# copies of its sub-agents' cards do not count.
MAX_OPEN_QUESTIONS = 10
# Recorded card answers a session keeps for ``sys_read_answer``; the oldest goes first.
MAX_QUESTION_ANSWERS = 256
# Scheduled-task proposals a session keeps; settled ones go first, oldest first.
MAX_SCHEDULED_TASK_PROPOSALS = 64
# Items one find-in-chat request scans, newest first; a longer chat pages by cursor.
FIND_WINDOW_ITEMS = 2000
MAX_STORED_PENDING_INPUTS = 2 * MAX_PENDING_INPUTS
# Most sub-agents of one spawn tree read in a single bounded read; a bigger
# tree is read in pages or not at all, depending on the reader.
SPAWN_TREE_READ_CAP = 2000

if TYPE_CHECKING:
    from omnigent.db.account_authority import AccountAuthority
    from omnigent.session_import.errors import LocalImportError
    from omnigent.stores.host_store import Host

# Label set on a fork of a session that had a working directory, or a
# runner-bound native session whose working-directory metadata was lost.
# Its value is the source session id. Presence marks the (unbound) clone
# as needing a host + working directory before it can run, so the
# online-dot reports it offline until bound and the UI opens the directory
# picker instead of silently dropping the first message. Forks of
# chat-only sources get no label and resume in-process like a brand-new
# chat session. Canonical home is the store layer; the server route and
# the SQLAlchemy store both import it.
FORK_SOURCE_LABEL_KEY = "omnigent.fork.source_id"
PROJECT_CLEANUP_MEMBER_LABEL_KEY = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.member.v1"
PROJECT_CLEANUP_COMPLETED_LABEL_KEY = SERVER_OWNED_LABEL_PREFIX + "project_cleanup.completed.v2"


def project_cleanup_certificate(project_id: str, fingerprint: str) -> str:
    """Cleanup's completion certificate, naming the project whose cleanup wrote it.

    A resume is refused only while the session is still filed in that project, so a
    later move to another project needs no write to retire it.
    """
    return f"{project_id}:{fingerprint}"


def project_cleanup_certificate_project(value: str | None) -> str | None:
    """The project a completion certificate names, or ``None`` for any other value."""
    project_id, separator, fingerprint = (value or "").partition(":")
    return project_id if separator and project_id and fingerprint else None


# Where a session's history last ran before a server-driven move rebound it:
# the previous host id and workspace, stamped just before the rebind. The
# claude-native resume seed writes them into each seeded transcript record's
# ``omnigentSeeded`` marker. Overwritten on every move (a session moved twice
# names the intermediate host, not the first), absent on a never-moved session.
SEED_ORIGIN_HOST_LABEL_KEY = "omnigent.seed_origin.host"
SEED_ORIGIN_CWD_LABEL_KEY = "omnigent.seed_origin.cwd"

# One-shot fork directive: the SOURCE session's runtime-native session id
# (e.g. the source claude-native Claude Code session uuid), stamped on the
# clone at fork time when the source had one. A native harness launching
# the (still-unbound) clone uses it to locate the source's local transcript
# and clone it into the clone's OWN project dir under a freshly assigned
# uuid (rewriting sessionId/cwd), then launch plain ``--resume <our_uuid>``
# (see ``omnigent.harnesses.claude_native.main._clone_claude_transcript`` and the
# fork-resume branch in ``omnigent.runner.app``), so the clone opens with
# the prior history instead of a blank session. Once the clone captures its
# OWN native session id (``external_session_id`` set on first launch), this
# directive is inert — the launch path only consults it while
# ``external_session_id`` is still NULL. Cleared/ignored thereafter.
FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY = "omnigent.fork.source_external_session_id"

# Fork directive: set when the fork binds a NATIVE target harness
# (claude-native / codex-native) whose history should carry over. A native
# CLI ignores the Omnigent transcript, so the runner rebuilds the target's
# on-disk transcript before launch. Two rebuild paths share this directive:
# when the source was a SAME-FAMILY native session its captured
# ``external_session_id`` is also stamped (see
# FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY) and the runner clones that
# transcript; otherwise (an SDK or cross-family source) the runner builds
# the native transcript from the fork's copied Omnigent items
# (``_ensure_local_claude_resume_transcript`` /
# ``_ensure_local_codex_resume_rollout`` — the converters consume Omnigent's
# normalized item shape, so the source harness doesn't matter). Set by the
# route whenever the target is native. Inert once the clone captures its
# own native session id (the launch path consults it only while
# ``external_session_id`` is NULL).
FORK_CARRY_HISTORY_LABEL_KEY = "omnigent.fork.carry_history"

# Opt-in DANGEROUS launch directive for a codex-native session: when set to
# ``"1"`` the runner launches Codex with
# ``--dangerously-bypass-approvals-and-sandbox`` and puts the app-server
# threads into the matching no-approval / no-sandbox stance (see
# ``omnigent.runner.app._codex_native_launch_config`` and
# ``codex_native_app_server.build_codex_remote_args``). Stored as a plain
# conversation label (cheap thread metadata, like the fork directives above)
# so it survives reload without a schema migration. The web UI gates turning
# this on behind a typed confirmation + a persistent red warning banner; any
# value other than ``"1"`` (incl. absent) leaves the session in Codex's
# normal approval/sandbox stance.
CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY = "omnigent.codex_native.bypass_sandbox"

# Retired project label: web clients and 0.27–0.28 runners still send "". In 0.29.0, remove
# the web and runner sends, the store's family clears and the server delete together.
RETIRED_PROJECT_LABEL_KEY = "omni_project"

# Codex collaboration mode of a codex-native session (``"plan"`` / ``"default"``),
# persisted by the in-session Plan toggle or seeded by the New Session screen.
CODEX_NATIVE_COLLABORATION_MODE_LABEL_KEY = "omnigent.codex_native.collaboration_mode"


def pending_input_is_waiting(status: str, startup_state: str | None) -> bool:
    """Whether a saved input appears in the session's waiting queue."""
    return status != "failed" and not (startup_state == "cancelled" and status == "incomplete")


class DailyCostState(TypedDict):
    """Daily cost state record returned by list_daily_cost_states.

    :param cost_usd: Cumulative spend for this user on this day.
    :param ask_approved_usd: Highest soft-limit checkpoint the user approved.
    :param day_utc: The UTC day as "YYYY-MM-DD".
    :param user_id: The user this record belongs to.
    """

    cost_usd: float
    ask_approved_usd: float
    day_utc: str
    user_id: str


# Reserved label-key PREFIX that records whether a session is "pinned" in the
# sidebar. Pins are PER-USER: the stored key is ``omnigent.pinned.<user_id>``
# (see :func:`pinned_label_key`), so pinning a session shared with others does
# not pin it for them, and either party can pin/unpin independently — matching
# the prior per-user localStorage behaviour. The value is the epoch-ms pin time
# (any non-empty value means pinned; the row is deleted on unpin), which lets
# the sidebar order the Pinned section by pin recency (stable under a new
# message bumping ``updated_at``) and keeps the Cmd+1..0 hotkey slots consistent
# across a user's devices. Server-side persistence lets a pin follow the user
# across devices.
#
# The bare ``omnigent.pinned`` (no user suffix) is the CANONICAL key the web
# client reads/writes; the server rewrites it to the caller's per-user key on
# write and collapses the caller's per-user key back to it on read (see
# ``_build_session_list_item``), so the per-user dimension never crosses the
# API boundary — a viewer never sees another user's pin key. The web client
# mirrors the canonical key as ``PINNED_LABEL_KEY``.
PINNED_LABEL_KEY = "omnigent.pinned"

# A viewer's mute (dimmed row, no notifications). Stored per-user and presented
# under this bare key exactly like ``PINNED_LABEL_KEY``; deleted on unmute.
MUTED_LABEL_KEY = "omnigent.muted"

# Marks a top-level fork created as a side chat. A side chat surfaces only as a
# Workspace-rail tab, so a conversation carrying this label is hidden from the
# left sidebar (the ``GET /v1/sessions`` list filters it out). The fork
# keeps its own transcript and may share its parent's runner.
SIDE_CHAT_LABEL_KEY = "omnigent.side_chat"

# Server-owned routing ancestry; it does not require a workspace or own a runner.
SIDE_CHAT_SOURCE_LABEL_KEY = "omnigent.side_chat.source_id"

# The parent response a side chat was forked from: the fork's ``up_to_response_id``
# when it has one, else the last response in the parent's transcript at fork time.
# Lets the parent's transcript show a link under that response. Absent on side chats
# created before it existed and on parents without a response yet.
SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY = "omnigent.side_chat.source_response_id"

# Most items a continuation fork (a rewind's destination) copies. Reading the history is
# bounded by this, so a longer one is refused rather than materialized or cut short.
FORK_CONTINUATION_MAX_ITEMS = 10_000

# Items a generic side chat copies from its parent get ids starting with the side
# chat's own first 12 id characters, so any device can hide exactly that history.
# A side chat's own items get random ids, which match by chance once in 16**12.
SIDE_CHAT_COPY_ID_PREFIX_LEN = 12

# Server-owned: the user id whose turn is running; dispatched items take their
# ``created_by`` from it. The value is a user id, so an identity remap rewrites it.
TURN_ACTOR_LABEL_KEY = "omnigent.turn_actor"

# Single-user / no-auth sentinel for the per-user pin key suffix, mirroring the
# reserved ``"local"`` identity used elsewhere (see ``RESERVED_USER_LOCAL``).
_PINNED_LABEL_LOCAL_USER = "local"


def _scoped_pin_key(prefix: str, user_id: str | None) -> str:
    suffix = user_id if user_id is not None else _PINNED_LABEL_LOCAL_USER
    if len(suffix) > 128 - len(prefix):
        suffix = "h:" + hashlib.sha256(suffix.encode("utf-8")).hexdigest()
    return prefix + suffix


def pinned_label_key(user_id: str | None) -> str:
    """
    The per-user pinned-label key for ``user_id``.

    Deterministic in ``user_id`` (the write path and the ``pinned=True`` filter
    derive the key the same way, so they always match). Normal ids are used
    verbatim for DB readability; an id too long to fit the ``String(128)`` key
    column is replaced with a fixed-width ``sha256`` suffix so it can never
    overflow or collide via silent truncation.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :returns: ``"omnigent.pinned.<suffix>"`` (suffix = the id, or its hash when
        the id is too long).
    """
    return _scoped_pin_key(PINNED_LABEL_KEY + ".", user_id)


def muted_label_key(user_id: str | None) -> str:
    """
    The per-user muted-label key for ``user_id``, derived like :func:`pinned_label_key`.

    :param user_id: Authenticated user id, e.g. ``"alice@example.com"``, or
        ``None`` in single-user / no-auth mode (→ the ``local`` sentinel).
    :returns: ``"omnigent.muted.<suffix>"``.
    """
    return _scoped_pin_key(MUTED_LABEL_KEY + ".", user_id)


def muted_labels(user_id: str | None) -> dict[str, str]:
    """
    The label that mutes a new session for ``user_id``, valued as the web client writes it.

    :param user_id: The user to mute it for, as in :func:`muted_label_key`.
    :returns: ``{"omnigent.muted.<suffix>": "1"}``.
    """
    return {muted_label_key(user_id): "1"}


# Epoch-SECONDS time a session was archived, written on archive and deleted on
# unarchive. A label rather than a ``conversations`` column, so ageing out old
# archived sessions needs no schema migration; readers fall back to
# ``updated_at`` when it is absent. Seconds, not the pin key's epoch-ms, to
# match that fallback's unit.
ARCHIVED_AT_LABEL_KEY = "omnigent.archived_at"
# When the server archived a helper session by itself. It outlives an unarchive, so a
# session someone brought back is never archived automatically again.
AUTO_ARCHIVED_AT_LABEL_KEY = "omnigent.auto_archived_at"
# A role restart can withdraw a create even when a concurrent attach already failed.
ROLE_LAUNCH_WITHDRAWN_LABEL_KEY = "omnigent.sandbox.role_launch_withdrawn"


def project_cleanup_launch_withdrawn(conversation_id: str) -> str:
    """Cleanup's withdrawal under the same key, naming the session it archived.

    Every unarchive deletes the key, and a fork's copy names its source, so neither
    an owner's later archive nor a continuation reads as cleanup's. Readers of "1"
    ignore this value.
    """
    return f"project_cleanup:{conversation_id}"


# Server-owned origin, retained when a schedule's run history is deleted.
SCHEDULED_TASK_ORIGIN_LABEL_KEY = "omnigent.scheduled_task_origin"
SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY = "omnigent.scheduled_task_worktree_source_sha256"
# Server-owned: the automation run this session serves, set before each run's
# prompt is sent. Journal entries the session records are attributed to it.
SCHEDULED_TASK_RUN_LABEL_KEY = "omnigent.scheduled_task_run"
SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY = "omnigent.scheduled_task_initial_run"
SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX = "omnigent.pending_scheduled_run."
# Server-owned: the session's current loop, shared by all editors.
LOOP_TIMER_LABEL_PREFIX = "omnigent.loop_timer."
LOOP_TIMER_LABEL_KEY = LOOP_TIMER_LABEL_PREFIX + "current"
# Server-owned: set once another session supersedes this one (/clear, /rewind). No loop
# arms or fires here afterwards, so one armed as its viewers moved on can't tick unseen.
LOOP_TIMER_SUPERSEDED_LABEL_KEY = LOOP_TIMER_LABEL_PREFIX + "superseded"


class LoopSessionSupersededError(Exception):
    """The source no longer accepts a new loop."""


# The run whose agent has appended real activity; copied history never sets it.
SCHEDULED_TASK_ACTIVITY_LABEL_KEY = "omnigent.scheduled_task_activity"
# Why a session is worth reading. An ``archive_when_done`` run that has it is archived
# only once its findings are stored.
KEEP_LABEL_KEY = "omnigent.keep"
# A finding the session reported or closed that is not stored on its Inbox card yet: the
# finding's key follows, or nothing for an unnamed one. Deleted once stored.
FINDING_LABEL_PREFIX = "omnigent.finding."
# Server-owned: a stored user message the runner answered ``buffered`` and has not yet
# consumed in a turn; the item id follows. Deleted once consumed or dropped.
BUFFERED_ITEM_LABEL_PREFIX = "omnigent.buffered_item."
# The outcome the agent reported for a run, which its end saves as failed.
SCHEDULED_TASK_OUTCOME_LABEL_KEY = "omnigent.scheduled_task_outcome"

# Server-owned: marks the copy an automation starts each run from (its source
# session). The value is the task id; runs never inherit it.
SCHEDULED_TASK_SOURCE_LABEL_KEY = "omnigent.scheduled_task_source"
# Server-owned: the automation whose run's session tree launched this independent or
# sibling session, directly or through other launches. Forks drop it.
SCHEDULED_TASK_LAUNCH_LABEL_KEY = "omnigent.scheduled_task_launch"

# Server-owned: the automation that keeps policies on the session, by task id, so
# a run brings them up to date even once the automation has none, and a session
# launched from it is given them. SCHEDULED_TASK_POLICIES_CLEARED once they are gone.
SCHEDULED_TASK_POLICIES_LABEL_KEY = "omnigent.scheduled_task_policies"
SCHEDULED_TASK_POLICIES_CLEARED = "none"
# Server-owned: epoch seconds when a host or runner disconnect interrupted this
# session's turn, ``""`` once the run continues. It survives the runner's passive
# reconnect so the Inbox can ask the user to resume a turn that never did.
RUN_INTERRUPTED_AT_LABEL_KEY = "omnigent.run_interrupted_at"

# Server-owned monitoring state. Readers must use stuck_tool_call_labels_are_valid;
# labels describe a stuck call only while the stored session is running.
STUCK_LABEL_KEY = "omnigent.stuck"
# A receipt or pending destination for one item, never for a later call.
STUCK_NOTIFIED_LABEL_KEY = "omnigent.stuck.notified"


def stuck_tool_call_labels_are_valid(conversation: Conversation) -> bool:
    """Only a stored running, unarchived session can have an active stuck-call label."""
    return conversation.live_status == "running" and not conversation.archived


def failed_unbound_startup(conversation: Conversation) -> bool:
    """A failed initial launch that never attached a host, excluding failed moves."""
    return (
        conversation.host_id is None
        and conversation.labels.get(STARTUP_LABEL) == "failed"
        and STARTUP_SETTLED_BY_LABEL not in conversation.labels
    )


def failed_managed_launch_reason(conv: Conversation) -> str | None:
    """Read a hostless launch's durable failure; an empty string means legacy detail is absent."""
    if (
        conv.host_id is not None
        or conv.runner_id is not None
        or conv.labels.get(STARTUP_LABEL) != "failed"
    ):
        return None
    if conv.labels.get(STARTUP_FAILURE_SETTLED_BY_LABEL, "") != conv.labels.get(
        STARTUP_SETTLED_BY_LABEL, ""
    ):
        # An older replica settled a later launch without replacing these detail labels.
        return ""
    return "".join(conv.labels.get(key, "") for key in STARTUP_FAILURE_LABEL_KEYS)


# Compare-and-swap rounds swap_label tries before giving up on a contended label.
_LABEL_SWAP_ATTEMPTS = 5

# Creation provenance only; this does not confer parentage or permissions.
CREATED_BY_SESSION_LABEL_KEY = "omnigent.created_by_session_id"
# Durable marker set when a user intentionally stops a session so post-restart
# coordinator auto-revival skips it until the user resumes or messages it again.
INTENTIONALLY_STOPPED_LABEL_KEY = "omnigent.intentionally_stopped"
# Server-owned: the project identity a session was started as. Forks don't copy it.
PROJECT_IDENTITY_LABEL_KEY = "omnigent.project_identity_id"
# Server-owned: creation has reserved the role but can still roll back.
PROJECT_IDENTITY_PENDING_LABEL_KEY = "omnigent.project_identity_pending"
FACTORY_STARTED_BY_LABEL_KEY = "omnigent.factory.started_by"
FACTORY_STOPPED_BY_LABEL_KEY = "omnigent.factory.stopped_by"
# Server-owned approval provenance, inherited independently of identity binding.
ROLE_APPROVAL_REQUIRED_LABEL_KEY = "omnigent.role_approval_required"
# The same identity provenance keys are reserved on client, spec and policy writes.
PROJECT_IDENTITY_LABEL_KEYS = frozenset(
    {
        PROJECT_IDENTITY_LABEL_KEY,
        PROJECT_IDENTITY_PENDING_LABEL_KEY,
        ROLE_APPROVAL_REQUIRED_LABEL_KEY,
    }
)
# Server-owned: the token count a Factory role session auto-compacts at, e.g. "250000".
AUTO_COMPACT_WINDOW_LABEL_KEY = "omnigent.auto_compact_window"
FAMILY_PIN_LABEL_PREFIX = "omnigent.family_pinned."
MAX_SESSION_FAMILY_MEMBERS = 100


def family_pinned_label_key(user_id: str | None) -> str:
    """Derive the caller's family pin key within the label column's length limit."""
    return _scoped_pin_key(FAMILY_PIN_LABEL_PREFIX, user_id)


def is_agent_created(labels: Mapping[str, str] | None) -> bool:
    """Whether an agent created a session; role sessions count as made by people."""
    labels = labels or {}
    return CREATED_BY_SESSION_LABEL_KEY in labels and PROJECT_IDENTITY_LABEL_KEY not in labels


def family_head_key(
    member_id: str, family_id: str, *, archived: bool, created_at: float, labels: Mapping[str, str]
) -> tuple[bool, bool, bool, float, str]:
    """Order family members so the first heads it: active, then not agent-created, then founder."""
    return (archived, is_agent_created(labels), member_id != family_id, created_at, member_id)


class _FamilyMemberLike(Protocol):
    @property
    def id(self) -> str: ...
    @property
    def archived(self) -> bool: ...
    @property
    def created_at(self) -> float: ...
    @property
    def labels(self) -> Mapping[str, str] | None: ...


def family_representative[T: _FamilyMemberLike](members: Sequence[T], family_id: str) -> T | None:
    """The member that lists for, moves and pins its family."""
    return min(
        members,
        key=lambda member: family_head_key(
            member.id,
            family_id,
            archived=member.archived,
            created_at=member.created_at,
            labels=member.labels or {},
        ),
        default=None,
    )


# Smallest and largest auto-compaction token counts a session may carry.
AUTO_COMPACT_WINDOW_MIN = 1_000
AUTO_COMPACT_WINDOW_MAX = 1_000_000
# The terminal-ensure request key that carries the server's resolved window to the runner.
AUTO_COMPACT_WINDOW_REQUEST_KEY = "auto_compact_window"


def auto_compact_window_label_value(raw: object) -> int | None:
    """*raw* as an auto-compaction token count, or ``None`` when out of range or not a number."""
    if not isinstance(raw, str) or not raw.isdecimal():
        return None
    value = int(raw)
    return value if AUTO_COMPACT_WINDOW_MIN <= value <= AUTO_COMPACT_WINDOW_MAX else None


def auto_compact_window_for_launch(
    labels: Mapping[str, Any] | None,
    *,
    requested_window: int | None,
    requested_off: bool,
) -> int | None:
    """The window a launch uses, from the session's trusted labels and the server's request.

    Only a session whose labels carry the identity binding can take the request's window
    or be switched off by it, and then the stored label applies otherwise. Any other session
    launches with no window.
    """
    if labels is None or PROJECT_IDENTITY_LABEL_KEY not in labels:
        return None
    if requested_off:
        return None
    if requested_window is not None:
        return requested_window
    return auto_compact_window_label_value(labels.get(AUTO_COMPACT_WINDOW_LABEL_KEY))


def auto_compact_window_from_labels(labels: Mapping[str, Any] | None) -> int | None:
    """A role session's auto-compaction token count, or ``None``.

    Only a session carrying the identity binding in the same label map has a window,
    so a window label copied onto an ordinary session is ignored.
    """
    if labels is None or PROJECT_IDENTITY_LABEL_KEY not in labels:
        return None
    return auto_compact_window_label_value(labels.get(AUTO_COMPACT_WINDOW_LABEL_KEY))


# Labels that must NOT cross into a new session context — deliberately
# dropped both when forking (not copied to the clone) and on an in-place
# agent switch (deleted from the switched session). Two distinct reasons
# put a key here:
#
#   * Runtime state bound to ONE running instance — the native bridge-id
#     labels would route the new context's terminal + web injection to the
#     SOURCE's claude/codex bridge (whose active-session marker isn't the
#     clone → "session no longer active"); the context-size metrics would
#     display the source's last usage. The bridge-id literals mirror the
#     harness modules' ``*_BRIDGE_ID_LABEL_KEY`` constants; a store test
#     cross-checks them so a rename in those modules fails loudly here.
#
#   * Per-context safety opt-in — the DANGEROUS codex full-bypass directive
#     (:data:`CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY`). Letting it ride into a
#     fork (a new session + workspace) or survive an agent switch would
#     silently re-arm ``--dangerously-bypass-approvals-and-sandbox`` with no
#     typed re-confirmation and no banner, violating the "impossible to
#     enable accidentally" contract (#657). Dropping it forces each session
#     that runs bypass to make its own explicit opt-in.
_INSTANCE_SCOPED_LABEL_KEYS = frozenset(
    {
        "omnigent.claude_native.bridge_id",
        "omnigent.codex_native.bridge_id",
        "omnigent.antigravity_native.bridge_id",
        "omnigent.last_context_tokens",
        "omnigent.last_context_window",
        INTENTIONALLY_STOPPED_LABEL_KEY,
        STARTUP_LABEL,
        STARTUP_SETTLED_BY_LABEL,
        CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    }
)
_INSTANCE_SCOPED_LABEL_PREFIXES = (STARTUP_FAILURE_LABEL_PREFIX,)

# Source identity belongs only to the original imported session, and a fork is
# born unarchived so it must not inherit its parent's archive time. The sandbox
# repository records what THIS session's sandbox was built from and a relaunch
# re-clones from it, so a fork that asked for an empty sandbox would otherwise
# have the source's repo re-cloned into it on the first relaunch; the fork's own
# managed launch re-stamps whatever repository it resolves. Unlike runtime
# instance labels, these survive an in-place agent switch but never a fork.
#
# Recorded one label PER repo (``omnigent.sandbox.repo.<index>``), a
# dynamic-suffix family like the per-user pins, so a fork drops the whole family
# by prefix in ``fork_conversation`` (this bare base key still covers any legacy
# single-label session). The literal mirrors the server's
# ``MANAGED_REPO_LABEL_KEY``; a store test cross-checks it so a rename there
# fails loudly here.
_SANDBOX_REPO_LABEL_KEY = "omnigent.sandbox.repo"
# The host id a managed create asked for: a fork launches its own sandbox, so the
# source's id would route the fork to the wrong host. Mirrors the server's
# ``REQUESTED_HOST_ID_LABEL_KEY`` (cross-checked by a store test).
_SANDBOX_REQUESTED_HOST_ID_LABEL_KEY = "omnigent.sandbox.requested_host_id"
_FORK_ONLY_DROPPED_LABEL_KEYS = IMPORT_PROVENANCE_LABEL_KEYS | {
    # A fork's history origin is its source's current binding, not the move stamp
    # the source carries.
    SEED_ORIGIN_HOST_LABEL_KEY,
    SEED_ORIGIN_CWD_LABEL_KEY,
    # The launch choice belongs to the source session, not its fork.
    "omnigent.claude_native.launch_permission_mode",
    # Pending inputs do not move to forks, so their outstanding caps cannot move either,
    # and neither does the closure of the source's queue during a continuation.
    "omnigent.factory_forwarded_caps",
    "omnigent.factory_inputs_closed",
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
    SCHEDULED_TASK_ACTIVITY_LABEL_KEY,
    # What the source session found is not the fork's finding.
    KEEP_LABEL_KEY,
    ARCHIVED_AT_LABEL_KEY,
    AUTO_ARCHIVED_AT_LABEL_KEY,
    ROLE_LAUNCH_WITHDRAWN_LABEL_KEY,
    # A fork is a new session; its owner binds it to a device separately.
    CHROME_BROWSER_DESKTOP_DEVICE_LABEL_KEY,
    # A fork of an automation's copy isn't what the automation runs from.
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
    # Nor is a fork of a session a run launched; the automation doesn't share it.
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    # Nor does the automation keep policies on a fork, or on what a fork launches.
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    # Closing seals only that child (a stopped side chat, a closed sub-agent);
    # forking it is how the user continues it as a session of its own.
    CLOSED_LABEL_KEY,
    STUCK_LABEL_KEY,
    STUCK_NOTIFIED_LABEL_KEY,
    SIDE_CHAT_LABEL_KEY,
    SIDE_CHAT_SOURCE_LABEL_KEY,
    SIDE_CHAT_SOURCE_RESPONSE_LABEL_KEY,
    _SANDBOX_REPO_LABEL_KEY,
    _SANDBOX_REQUESTED_HOST_ID_LABEL_KEY,
    # The human who started the source's current turn; a fork's own turns stamp their actor.
    "omnigent.turn_actor",
    # A truncated fork's newest item differs; its next append recomputes it.
    LATEST_ACTIVITY_ERROR_LABEL_KEY,
    LATEST_ACTIVITY_ERROR_RESPONSE_LABEL_KEY,
    # The fork's run was never interrupted.
    RUN_INTERRUPTED_AT_LABEL_KEY,
}


@dataclass(frozen=True)
class CreatedSession:
    """
    Result of atomic session and agent creation.

    :param conversation: Newly created session/conversation row.
    :param agent: Newly created session-scoped agent row with
        ``session_id`` pointing at ``conversation.id``.
    """

    conversation: Conversation
    agent: Agent


@dataclass(frozen=True)
class DeletedConversation:
    """Database session id, project and labels captured before committed deletion."""

    id: str
    project_id: str | None
    labels: dict[str, str]


@dataclass(frozen=True)
class SessionTodosUpdate:
    """An accepted native task snapshot and the state it atomically replaced."""

    id: str
    previous: list[dict[str, Any]]


@dataclass(frozen=True)
class ConversationUpdateResult:
    """Result of updating a conversation and its requested model settings.

    :param conversation: The conversation after the update has been persisted.
    :param reasoning_effort_changed: Whether a requested reasoning-effort
        value changed from the value on the locked AP row.
    :param model_override_changed: Whether a requested model override changed
        from the value on the locked AP row.
    """

    conversation: Conversation
    reasoning_effort_changed: bool
    model_override_changed: bool


@dataclass(frozen=True)
class SessionConnectivity:
    """
    The minimal session fields the sidebar's online-dot needs.

    Returned by :meth:`ConversationStore.get_session_connectivity` so
    the ``/health`` batch path can decide reachability without an N+1
    fan-out of :meth:`get_conversation` (each of which also fetches
    labels). One row per existing conversation.

    :param runner_id: Runner the session is pinned to, or ``None``
        when no runner has claimed it yet (in-process executor),
        e.g. ``"runner_token_abc123"``.
    :param host_id: Host the session is bound to, or ``None`` for
        CLI-launched / runner-only sessions, e.g. ``"host_abc123"``.
    :param needs_workspace: ``True`` when this is an unbound fork of a
        session that had a working directory (the
        ``omnigent.fork.source_id`` label is set). Forces the online
        dot off while ``runner_id``/``host_id`` are still ``None`` so
        the UI prompts for a host + directory before the clone can run,
        rather than treating it as an in-process session.
    :param imported: ``True`` when this session was imported from a local
        harness transcript (the ``omnigent.import.source`` label is set).
        Like ``needs_workspace``, forces the online dot off while unbound:
        an imported transcript has no live executor anywhere, so it must
        launch a runner on a host before it can run — reporting it offline
        routes the first message into the resume picker.
    :param runner_last_seen: Epoch seconds the bound runner's tunnel was
        last observed alive, written by the replica holding the tunnel.
        ``None`` when never observed (or cleared on graceful disconnect).
        Lets a replica that does NOT hold the tunnel derive
        ``runner_online`` from freshness (see
        :func:`runner_seen_is_fresh`) instead of its own empty registry.
    """

    runner_id: str | None
    host_id: str | None
    needs_workspace: bool
    imported: bool = False
    runner_last_seen: int | None = None


@dataclass(frozen=True)
class SpawnTreeUsage:
    """
    One spawn-tree member's place in the tree and its own recorded usage.

    Returned by :meth:`ConversationStore.list_spawn_tree_usage` for cost
    roll-ups that need neither labels nor content.

    :param id: Conversation id.
    :param parent_conversation_id: Parent id, or ``None`` for the root.
    :param session_usage: This conversation's own ``session_usage`` document.
    """

    id: str
    parent_conversation_id: str | None
    session_usage: dict[str, Any]


@dataclass(frozen=True)
class ConversationWithAgent:
    """
    A conversation and the agent row it is bound to.

    :param conversation: The conversation, or ``None`` when it does not exist.
    :param agent: Its bound agent from the same read. ``None`` when it was not
        read or is missing; ask the agent store.
    :param from_database: Whether the row was read just now, not from a cache.
    """

    conversation: Conversation | None
    agent: Agent | None = None
    from_database: bool = False


@dataclass(frozen=True)
class PolicyTreeRead:
    """
    A spawn tree's usage and the two full rows a policy decision reads.

    :param usage_rows: Every member's place in the tree and own usage, in id order.
    :param conversation: The evaluated session's row.
    :param root: The tree root's row, or ``None`` when it no longer exists.
    :param state_document: The evaluated session's stored state JSON, for
        :meth:`ConversationStore.set_session_state`; ``None`` when it has none.
    """

    usage_rows: list[SpawnTreeUsage]
    conversation: Conversation
    root: Conversation | None
    state_document: str | None


@dataclass(frozen=True)
class SessionActivity:
    """
    When a session last changed and what it is doing now.

    Returned by :meth:`ConversationStore.get_session_activity` for callers
    that list sessions alongside other records (an automation's runs) and
    need only these fields, not labels or content.

    :param updated_at: Epoch seconds of the session's last update.
    :param live_status: The persisted live status (``"idle"``, ``"running"``,
        ``"waiting"``, ``"failed"``), or ``None`` when none is recorded.
    :param total_cost_usd: Recorded cost for this session, excluding descendants;
        ``None`` when unpriced.
    :param pending_elicitation_count: Current unresolved session approvals/questions;
        ``None`` when not reported.
    :param runner_id: Bound runner, or ``None`` for an in-process session.
    :param archived: Whether the session is archived; ``None`` when the store
        doesn't report it.
    :param current_run_id: The scheduled run the session is attributed to now,
        e.g. ``"run_abc"``; ``None`` when unset or not reported.
    :param blocked_on: Why the agent is parked on a terminal prompt, e.g.
        ``"permission prompt"``; ``None`` when it isn't or the store doesn't report it.
    :param runner_last_seen: Epoch seconds the bound runner was last seen live, for
        :func:`runner_seen_is_fresh`; ``None`` when never seen or not reported.
    """

    updated_at: int
    live_status: str | None
    total_cost_usd: float | None = None
    pending_elicitation_count: int | None = None
    runner_id: str | None = None
    archived: bool | None = None
    current_run_id: str | None = None
    blocked_on: str | None = None
    runner_last_seen: int | None = None


@dataclass(frozen=True)
class ConversationLineage:
    """
    Lightweight hierarchy projection of a conversation row.

    Returned by :meth:`ConversationStore.get_conversation_lineage` for callers
    that walk sub-agent ancestry without reading labels, metadata rows, or
    compressed snapshot blobs.

    :param id: Conversation id.
    :param kind: ``"sub_agent"`` when ``parent_conversation_id`` is set, else
        ``"default"``.
    :param parent_conversation_id: Direct parent id, or ``None`` for a
        top-level session.
    :param root_conversation_id: Root id of the spawn tree.
    :param archived: Whether the conversation is archived.
    """

    id: str
    kind: str
    parent_conversation_id: str | None
    root_conversation_id: str | None
    archived: bool = False


# Freshness window for ``omnigent_conversation_metadata.runner_last_seen``. The tunnel
# replica refreshes live runners every ~30s (the tunnel ping interval),
# so 3 missed refreshes = offline — the same budget the tunnel's own
# keepalive uses and the same shape as ``host_store.HOST_LIVENESS_TTL_S``.
# Level-triggered on purpose: if the runner, its host, or the server
# replica holding the tunnel dies without a graceful disconnect, the
# stale value self-corrects after this window.
RUNNER_LIVENESS_TTL_S = 90

# Minimum seconds between redundant ``touch_runner_liveness`` DB writes per
# runner. 45s (> 30s tunnel ping interval, half of 90s RUNNER_LIVENESS_TTL_S)
# skips every second steady-state ping while keeping worst-case stamp age <= 60s.
RUNNER_LIVENESS_WRITE_INTERVAL_ENV = "OMNIGENT_RUNNER_LIVENESS_WRITE_INTERVAL_S"
DEFAULT_RUNNER_LIVENESS_WRITE_INTERVAL_S = 45
_MAX_RUNNER_LIVENESS_DEBOUNCE_ENTRIES = 10_000


def runner_liveness_write_interval_s() -> int:
    """Read the per-runner liveness DB write debounce window in seconds (<= 0 disables)."""
    raw = os.environ.get(RUNNER_LIVENESS_WRITE_INTERVAL_ENV)
    if raw is None:
        return DEFAULT_RUNNER_LIVENESS_WRITE_INTERVAL_S
    try:
        return max(int(raw), 0)
    except ValueError:
        return DEFAULT_RUNNER_LIVENESS_WRITE_INTERVAL_S


def _liveness_stamp_is_due(last: int | None, now: int, interval_s: int) -> bool:
    return last is None or now < last or now - last >= interval_s


class RunnerLivenessDebouncer:
    """Thread-safe per-(workspace, runner_id) debounce shared by store and live-state."""

    def __init__(self, *, interval_s: int | None = None) -> None:
        self._interval_override = interval_s
        self._lock = threading.Lock()
        self._written: collections.OrderedDict[tuple[int, str], int] = collections.OrderedDict()
        self._in_flight: dict[tuple[int, str], int] = {}
        self._generation = 0

    @property
    def interval_s(self) -> int:
        if self._interval_override is not None:
            return self._interval_override
        return runner_liveness_write_interval_s()

    def claim_async(
        self, workspace_id: int, runner_ids: Sequence[str], now: int, *, force: bool = False
    ) -> list[str]:
        """Return runner ids due for an async write and mark them in-flight."""
        unique_ids = list(dict.fromkeys(runner_ids))
        interval = self.interval_s
        with self._lock:
            if force or interval <= 0:
                due_ids = unique_ids
            else:
                due_ids = [
                    rid
                    for rid in unique_ids
                    if _liveness_stamp_is_due(
                        self._written.get((workspace_id, rid)), now, interval
                    )
                    and _liveness_stamp_is_due(
                        self._in_flight.get((workspace_id, rid)), now, interval
                    )
                ]
            for rid in due_ids:
                self._in_flight[(workspace_id, rid)] = now
            return due_ids

    def filter_for_write(
        self, workspace_id: int, runner_ids: Sequence[str], now: int, *, force: bool = False
    ) -> tuple[list[str], int]:
        """Return ``(due_ids, generation)`` for a synchronous DB write."""
        unique_ids = list(dict.fromkeys(runner_ids))
        interval = self.interval_s
        with self._lock:
            gen = self._generation
            if force or interval <= 0:
                return unique_ids, gen
            due_ids = [
                rid
                for rid in unique_ids
                if _liveness_stamp_is_due(self._written.get((workspace_id, rid)), now, interval)
            ]
            return due_ids, gen

    def mark_written(
        self,
        workspace_id: int,
        runner_ids: Sequence[str],
        now: int,
        *,
        expected_generation: int | None = None,
    ) -> None:
        """Record completed DB writes unless an invalidation raced with the write."""
        with self._lock:
            for rid in runner_ids:
                key = (workspace_id, rid)
                in_flight = self._in_flight.get(key)
                if in_flight is not None and in_flight <= now:
                    self._in_flight.pop(key, None)
            if expected_generation is not None and self._generation != expected_generation:
                return
            for rid in runner_ids:
                key = (workspace_id, rid)
                self._written[key] = now
                self._written.move_to_end(key)
            while len(self._written) > _MAX_RUNNER_LIVENESS_DEBOUNCE_ENTRIES:
                self._written.popitem(last=False)

    def complete_async(self, workspace_id: int, runner_ids: Sequence[str], now: int) -> None:
        """Promote in-flight entries to written for stores without built-in debouncing."""
        with self._lock:
            for rid in runner_ids:
                key = (workspace_id, rid)
                if self._in_flight.get(key) != now:
                    continue
                self._in_flight.pop(key, None)
                self._written[key] = now
                self._written.move_to_end(key)
            while len(self._written) > _MAX_RUNNER_LIVENESS_DEBOUNCE_ENTRIES:
                self._written.popitem(last=False)

    def release_in_flight(self, workspace_id: int, runner_ids: Sequence[str], now: int) -> None:
        """Release in-flight claims after a failed async write so retries proceed."""
        with self._lock:
            for rid in runner_ids:
                key = (workspace_id, rid)
                if self._in_flight.get(key) == now:
                    self._in_flight.pop(key, None)

    def invalidate(self, workspace_id: int, runner_id: str | None) -> None:
        """Clear both written and in-flight entries for *runner_id*."""
        if not runner_id:
            return
        key = (workspace_id, runner_id)
        with self._lock:
            self._generation += 1
            self._written.pop(key, None)
            self._in_flight.pop(key, None)

    def clear(self) -> None:
        """Drop all tracked debounce state (for tests / reconfigure)."""
        with self._lock:
            self._generation += 1
            self._written.clear()
            self._in_flight.clear()


def runner_seen_is_fresh(last_seen: int | None, now: int | None = None) -> bool:
    """
    Return whether a ``runner_last_seen`` stamp is within the liveness TTL.

    :param last_seen: Epoch seconds from ``SessionConnectivity``, or
        ``None`` when the runner was never observed / was cleared.
    :param now: Epoch seconds to measure against; defaults to the
        current time. Pass an explicit value to classify many rows
        against one consistent clock.
    :returns: ``True`` when the stamp exists and is fresh.
    """
    if last_seen is None:
        return False
    ref = now if now is not None else int(time.time())
    return last_seen >= ref - RUNNER_LIVENESS_TTL_S


class ConversationNotFoundError(Exception):
    """
    Raised when a required conversation row is missing.

    Store methods use this when absence is not a benign
    no-op and the route layer must return a typed 404.
    """


class ConversationHostChangedError(ValueError):
    """A host pin lost admission to a newer binding."""


class CleanupArchivedLaunchError(OmnigentError):
    """Project cleanup archived the session after its launch read it, so no runner binds."""

    def __init__(self, conversation_id: str) -> None:
        super().__init__(
            f"Project cleanup archived session {conversation_id!r}, so its runner can't start",
            code=ErrorCode.CONFLICT,
        )


class ConversationAlreadyExistsError(Exception):
    """Raised when a caller-supplied conversation id is already in use."""


class OpenQuestionLimitError(Exception):
    """The session already stores the most open questions it may hold."""


class NameAlreadyExistsError(Exception):
    """
    Raised by ``create_conversation`` when the requested
    ``(parent_conversation_id, title)`` pair already exists.

    Phase 4: the conversations table has a partial unique index
    that enforces sub-agent name uniqueness within a parent.
    SqlAlchemy's ``IntegrityError`` is translated to this exception
    so callers (the ``sys_session_send`` and ``sys_session_send``
    builtins) can surface a clean ``name_already_exists`` tool
    error to the LLM.
    """


def _is_addable_usage_increment(value: Any) -> bool:
    """
    Return whether *value* is a safe additive ``session_usage`` increment.

    Every production caller (the relay ``_accumulate_session_usage`` path)
    only ever adds a finite, non-negative count or cost. A negative or
    non-finite increment is therefore corruption — applied additively it
    would drive a cumulative counter backwards or poison it with ``NaN`` /
    ``inf``, and the relay cost-budget gate reads these very totals — so
    :func:`apply_session_usage_delta` drops it rather than merging it.

    :param value: A flat or ``by_model`` sub-key increment from a delta.
    :returns: ``True`` when *value* is a finite, non-negative, non-bool
        number; ``False`` otherwise.
    """
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    # Ints are always finite; math.isfinite raises OverflowError on a huge int.
    if isinstance(value, int):
        return value >= 0
    return math.isfinite(value) and value >= 0


def _add_usage_increment(bucket: dict[str, Any], key: str, value: Any) -> None:
    """
    Add one usage increment to *bucket*, keeping the previous total when unsafe.

    A non-addable increment is dropped, and so is one whose sum would be
    non-finite (e.g. two near-max costs overflowing to ``inf``). The stored
    total is then unchanged, so no single event can lower or poison it.

    :param bucket: Flat ``session_usage`` dict or one ``by_model`` bucket (mutated in place).
    :param key: Usage key being incremented, e.g. ``"total_cost_usd"``.
    :param value: The increment from the delta.
    """
    if not _is_addable_usage_increment(value):
        _logger.warning("dropped invalid session usage increment for %s", key)
        return
    total = bucket.get(key, 0) + value
    if not _is_addable_usage_increment(total):
        _logger.warning("dropped session usage increment for %s: total is not finite", key)
        return
    bucket[key] = total


def apply_session_usage_delta(current: dict[str, Any], delta: dict[str, Any]) -> None:
    """
    Apply a usage *delta* to *current* in place (add semantics, nested-aware).

    Flat numeric keys are summed; ``"by_model"`` sub-dicts are merged by
    model id, summing each model's sub-keys independently. Used by
    :meth:`ConversationStore.increment_session_usage` implementations to
    keep the merge logic in one place.

    Negative and non-finite increments are dropped (see
    :func:`_is_addable_usage_increment`), and so is any increment whose sum
    would be non-finite (see :func:`_add_usage_increment`). Totals therefore
    never decrease and never become ``NaN`` or ``inf``, which keeps the relay
    cost-budget gate reading a usable total.

    :param current: Existing ``session_usage`` dict (mutated in place).
    :param delta: Increments to apply (same layout as ``session_usage``).
    """
    for key, value in delta.items():
        if key == "by_model":
            by_model = current.setdefault("by_model", {})
            for model_id, model_delta in value.items():
                bucket = by_model.setdefault(model_id, {})
                for sub_key, sub_value in model_delta.items():
                    _add_usage_increment(bucket, sub_key, sub_value)
        else:
            _add_usage_increment(current, key, value)


# Most sessions one session may watch. It bounds a subscribe's checks and the
# rows a listing of one session's subscriptions can examine.
MAX_SUBSCRIPTIONS_PER_SESSION = 1000


class SubscriptionLimitError(Exception):
    """The subscriber already watches :data:`MAX_SUBSCRIPTIONS_PER_SESSION` sessions."""


class SubscriptionCycleError(Exception):
    """A new subscription would let sessions wake each other in a loop.

    :param bounded: The search hit its bound before it could rule a loop out.
    """

    def __init__(self, bounded: bool = False) -> None:
        super().__init__("bounded" if bounded else "cycle")
        self.bounded = bounded


MAX_SUPERSEDED_REDIRECT_HOPS = 8


class SupersessionCycleError(Exception):
    """A session supersession chain contains a cycle or exceeds max hop depth.

    :param chain: Session IDs traversed in order.
    :param bounded: ``True`` when the chain exceeded ``max_hops`` without looping.
    """

    def __init__(self, chain: tuple[str, ...], *, bounded: bool = False) -> None:
        kind = "exceeded max hop depth" if bounded else "cycle detected"
        super().__init__(f"Session supersession {kind}: {' -> '.join(chain)}")
        self.chain = chain
        self.bounded = bounded


class SessionSupersededError(Exception):
    """Raised when binding or rebinding targets a session that is already superseded."""

    def __init__(self, session_id: str, superseded_by: str) -> None:
        super().__init__(
            f"Session {session_id!r} has already been superseded by {superseded_by!r} "
            "and cannot be bound as an active role holder."
        )
        self.session_id = session_id
        self.superseded_by = superseded_by


class SessionAliasConflictError(Exception):
    """Raised when a role alias rebind conflicts with concurrent alias or subscription changes."""


class ExpectedAliasHolderUnset:
    """Sentinel indicating ``rebind_session_role_alias`` should not check an expected holder."""

    def __repr__(self) -> str:
        return "UNSET_EXPECTED_ALIAS_HOLDER"


UNSET_EXPECTED_ALIAS_HOLDER: Final[ExpectedAliasHolderUnset] = ExpectedAliasHolderUnset()


@dataclass(frozen=True)
class SessionRoleAlias:
    """One owner-scoped named session role alias (e.g. ``role:coordinator``)."""

    alias: str
    owner_id: str
    session_id: str
    previous_session_id: str | None = None
    created_at: int = 0
    updated_at: int = 0


@dataclass(frozen=True)
class SessionSupersession:
    """One ``old_session_id -> new_session_id`` supersession link."""

    old_session_id: str
    new_session_id: str
    alias: str | None = None
    superseded_at: int = 0


@dataclass(frozen=True)
class SessionRebindResult:
    """Outcome of an atomic role-alias rebind operation."""

    alias: str
    owner_id: str
    old_session_id: str | None
    new_session_id: str
    transferred_subscriptions: tuple[str, ...] = ()
    deduplicated_subscriptions: tuple[str, ...] = ()
    skipped_self_subscriptions: tuple[str, ...] = ()
    superseded: bool = False
    updated_at: int = 0


@dataclass(frozen=True)
class ResolvedSupersededTarget:
    """Result of following ``session_supersessions`` from an addressed session."""

    original_session_id: str
    resolved_session_id: str
    redirected: bool = False
    hops: int = 0


@dataclass(frozen=True)
class ProfileHostBinding:
    """Prior binding state checked before a profiled host launch."""

    session_id: str
    host_id: str | None
    workspace: str | None
    git_branch: str | None
    runner_id: str | None
    profile_snapshot: bytes | None
    profile_host_id: str | None


@dataclass(frozen=True)
class SessionItemStats:
    """
    Per-session item aggregates for the telemetry report.

    :param items: Every item the session holds.
    :param turns: User messages (one per turn).
    :param compactions: Compaction items.
    :param inherited_items: Items older than the session itself, i.e. copied
        from a fork's source.
    :param tool_calls: Calls by tool name (function calls and native tools).
    """

    items: int = 0
    turns: int = 0
    compactions: int = 0
    inherited_items: int = 0
    tool_calls: dict[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class SessionSubscription:
    """One subscription row.

    :param quiet_seconds: How long a settled-looking turn end is held before it
        is posted; ``None`` posts every notice at once.
    """

    subscriber_id: str
    target_id: str
    quiet_seconds: int | None = None


@dataclass(frozen=True)
class SubscriptionDelivery:
    """One subscription outbox row, as the retry sweep and the prune see it."""

    workspace_id: int
    subscriber_id: str
    target_id: str
    event_key: str
    attempts: int
    outcome: int


@dataclass(frozen=True)
class UsageSnapshot:
    """One persisted per-turn token, cost, and context snapshot for a session."""

    id: str
    conversation_id: str
    recorded_at_ms: int
    turn_index: int
    response_id: str | None
    model: str | None
    input_tokens: int
    output_tokens: int
    cache_read_input_tokens: int
    cache_creation_input_tokens: int
    reasoning_output_tokens: int
    cost_usd: float | None
    context_tokens: int | None
    context_window: int | None
    cumulative_cost_usd: float | None
    source: str


@dataclass(frozen=True)
class WaitTransition:
    """One persisted structured wait or idle interval for a session."""

    id: str
    conversation_id: str
    started_at_ms: int
    ended_at_ms: int | None
    wait_kind: str
    target_id: str | None
    wake_trigger: str | None
    detail: str | None


@dataclass(frozen=True)
class ProjectTextRefreshPage:
    """One bounded page of a project's text-refresh candidates.

    :param candidates: Matching session ids in id order, from the examined rows.
    :param examined: Project metadata rows read to produce the page, at most its budget.
    :param next_after: Cursor for the next page, or ``None`` when the project is exhausted.
    """

    candidates: list[str]
    examined: int
    next_after: str | None


ProjectFence = bool | Callable[[str | None], bool]


class ProjectFenceOptions(TypedDict, total=False):
    fence_project: ProjectFence


class RunnerBindingOptions(TypedDict, total=False):
    launch_binding: Conversation


HISTORY_ORIGINS: frozenset[str] = frozenset({"human", "assistant", "session", "system"})
HISTORY_ROLES: frozenset[str] = frozenset({"user", "assistant"})


@dataclass(frozen=True, slots=True)
class HistorySearchHit:
    """Compact match returned by :meth:`ConversationStore.search_history_items`."""

    conversation_id: str
    item_id: str
    created_at: int
    type: str
    role: str | None
    origin: str | None
    snippet: str
    sender_session_id: str | None = None


class ConversationStore(ABC):
    """
    Abstract base for conversation persistence.

    Manages conversations and their items: creation, lookup,
    paginated listing, appending items, full-text search,
    updates, and deletion.
    """

    def sessions_with_pending_inputs(self, session_ids: list[str]) -> list[str]:
        """Find undelivered saved inputs among at most 200 sessions in the current workspace."""
        # Callers skip sessions this omits, so the default reads each session's queue.
        return [
            session_id
            for session_id in session_ids
            if any(
                item.status in ("in_progress", "incomplete")
                for item in self.list_pending_inputs(session_id)
            )
        ]

    def list_pending_inputs_page(
        self,
        conversation_id: str,  # noqa: ARG002
        *,
        after: int | None = None,  # noqa: ARG002
        limit: int = MAX_PENDING_INPUTS,  # noqa: ARG002
    ) -> tuple[list[ConversationItem], int | None]:
        """
        Page the conversation's startup inputs in submission order.

        :param after: The cursor a previous page returned, or ``None`` to start.
        :param limit: Most inputs to return.
        :returns: The inputs and the cursor for the next page, ``None`` at the end.
        """
        return [], None

    def list_pending_inputs(self, conversation_id: str) -> list[ConversationItem]:
        """Return startup inputs in submission order, including failed and cancelled leftovers."""
        items: list[ConversationItem] = []
        after: int | None = None
        while True:
            page, after = self.list_pending_inputs_page(conversation_id, after=after)
            items.extend(page)
            if after is None:
                return items

    def list_pending_inputs_by_status(
        self,
        conversation_id: str,
        *,
        statuses: tuple[str, ...] = ("completed", "in_progress", "incomplete"),
        limit: int = MAX_PENDING_INPUTS,
    ) -> list[ConversationItem]:
        """Read a bounded prefix of selected startup statuses in submission order."""
        raise NotImplementedError

    def pending_input_snapshot(
        self, conversation_id: str, startup_state: str | None
    ) -> tuple[list[ConversationItem], dict[str, tuple[list[str], list[str]]]]:
        """Read waiting inputs and recent failures with bounded transcript neighbors."""
        raise NotImplementedError

    def retry_pending_inputs(self, conversation_id: str) -> int:
        """Re-admit the oldest failed inputs atomically, up to the waiting capacity."""
        raise NotImplementedError

    def transition_pending_input(
        self,
        conversation_id: str,
        item_id: str,
        *,
        expected: str,
        status: str | None,
        expired_since: int | None = None,
        created_at: int | None = None,
        label_change: LabelChange | None = None,
    ) -> bool:
        """
        Compare-and-set delivery state; None discards a canceled, unsent input.

        A winning transition applies ``label_change`` under the conversation lock; an
        exception from the transform rolls back the transition.

        With ``expired_since``, a discard also counts the input in the automatic
        expiry ledger in the same write, so a failed count leaves the input in place.
        Pass the input's ``created_at`` when the caller already loaded it, so the
        write can address the row by its full primary key; omitting it gives the
        same result.
        """
        raise NotImplementedError

    def replace_automatic_expiry(
        self, conversation_id: str, *, expected: str | None, value: str | None
    ) -> bool:
        """Compare and replace the private catch-up ledger without exposing it to clients."""
        raise NotImplementedError

    def get_automatic_expiry(self, conversation_id: str) -> str | None:
        """Read the private catch-up ledger, or nothing for an unsupported store."""
        del conversation_id
        return None

    def settle_pending_inputs(self, conversation_id: str, *, cancel: bool = False) -> list[str]:
        """Atomically settle saved inputs and the startup label under the conversation lock.

        Cancelling a failed launch preserves its failure and marks unsent inputs
        failed. Other cancellations delete unsent inputs and cancel submitted ones.
        Serialize with input claims, appends, and other settlement calls.
        Return the submitted input IDs that remain after settlement.
        """
        raise NotImplementedError

    supports_session_recovery = False
    #: Whether :meth:`replace_label_if` is atomic across concurrent writers. The default
    #: reads then writes, so only stores that override it atomically set this.
    atomic_label_cas = False

    def admit_session_recovery(self, conversation_id: str, expected: SessionRecovery) -> bool:
        """Order turn admission against new input and the current host/runner binding."""
        del conversation_id, expected
        return False

    def get_session_recovery(self, conversation_id: str) -> SessionRecovery | None:
        """Read private recovery intent; unsupported stores do not opt in."""
        del conversation_id
        return None

    def get_session_recoveries(
        self, conversation_ids: Sequence[str]
    ) -> dict[str, SessionRecovery]:
        """Bulk-read private recovery intent for *conversation_ids*."""
        out: dict[str, SessionRecovery] = {}
        for conversation_id in dict.fromkeys(conversation_ids):
            recovery = self.get_session_recovery(conversation_id)
            if recovery is not None:
                out[conversation_id] = recovery
        return out

    def get_session_interruption_time(self, conversation_id: str) -> int | None:
        """Original disconnect-error timestamp, or None when unavailable."""
        del conversation_id
        return None

    def replace_session_recovery(
        self,
        conversation_id: str,
        expected: SessionRecovery | None,
        recovery: SessionRecovery | None,
        *,
        expected_conversation: Conversation | None = None,
    ) -> bool:
        """Compare and replace recovery intent under the conversation input lock."""
        del conversation_id, expected, recovery, expected_conversation
        return False

    def list_host_conversation_ids(
        self,
        host_id: str,  # noqa: ARG002
        *,
        after: str | None = None,  # noqa: ARG002
        limit: int = 32,  # noqa: ARG002
        include_archived: bool = True,  # noqa: ARG002
    ) -> list[str]:
        """Page the sessions assigned to a host, including not-yet-launched sessions."""
        return []

    def list_conversation_ids_by_label(
        self,
        key: str,  # noqa: ARG002
        value: str,  # noqa: ARG002
        *,
        include_archived: bool = False,  # noqa: ARG002
        limit: int = 200,  # noqa: ARG002
        owned_by: str | None = None,  # noqa: ARG002
    ) -> list[str]:
        """Return conversation ids carrying label ``key == value``.

        With *owned_by*, only sessions that user holds an owner-level grant on,
        most recently updated first, filtered before *limit* applies.
        """
        return []

    def list_host_recovery_conversation_ids(
        self,
        host_id: str,
        *,
        after: str | None = None,
        limit: int = 256,
        active_only: bool = False,
        include_queued: bool = False,
    ) -> list[str]:
        """Page sessions on *host_id* that hold durable recovery state.

        :param active_only: Leave out recoveries that stopped or failed.
        :param include_queued: Also page sessions with a saved input, which wait for the
            host without ever having been interrupted.
        """
        del active_only, include_queued
        return self.list_host_conversation_ids(host_id, after=after, limit=limit)

    def list_unarchived_host_running_sessions(
        self,
        host_ids: Sequence[str],  # noqa: ARG002
        *,
        extra_session_ids: Collection[str] = (),  # noqa: ARG002
    ) -> list[tuple[str, str, str, str | None]]:
        """Return non-archived sessions running on ``host_ids``.

        :param host_ids: Host IDs to inspect.
        :param extra_session_ids: Additional session IDs currently marked running
            in this replica's in-memory status cache.
        :returns: ``(session_id, root_session_id, host_id, db_live_status)`` tuples.
        """
        return []

    def list_host_startup_work_page(
        self,
        host_id: str,
        *,
        after: str | None = None,
        limit: int = 500,  # noqa: ARG002
    ) -> tuple[list[str], str | None]:
        """
        Page a host's sessions, keeping those whose startup may still need its replica.

        A page examines up to *limit* of the sessions assigned to the host, in id order
        after *after*, and returns those among them, in the same order, that may have
        startup work: a saved input waiting to be delivered or for its receipt, a startup
        label other than ``failed``, a move's claim as the runner, or dropped automatic
        updates not yet reported. Startup recovery leaves every other session as it is.

        This default can't tell those sessions apart, so it returns every session, one
        :meth:`list_host_conversation_ids` page at a time, and ignores *limit*.

        :param host_id: The host whose sessions to page.
        :param after: The cursor a previous page returned, or ``None`` to start.
        :param limit: Most sessions one page examines.
        :returns: The page's sessions with possible startup work, and the cursor for the
            next page: the last session this page examined, or ``None`` after the host's
            last session. A page can return no sessions and still a cursor.
        """
        ids = self.list_host_conversation_ids(host_id, after=after)
        # 32 is that listing's default page size.
        return ids, ids[-1] if len(ids) == 32 else None

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        """
        Initialize the conversation store.

        :param storage_location: Backend-specific storage URI for the
            Omnigent operational DB, e.g. ``"sqlite:///conversations.db"``.
        :param conversation_storage_location: Optional URI for the Agent Platform DB.
            When ``None`` (default), the AP tables live in the same DB as
            the Omnigent tables.
        """
        self.storage_location = storage_location
        self.conversation_storage_location = conversation_storage_location
        # The app supplies a query-free opt-in while the stuck-call checker is installed.
        self.stuck_tool_call_cleanup_enabled: Callable[[], bool] | None = None
        self.saved_message_delivery_enabled: Callable[[], bool] | None = None
        # Maps a launch's session to its Factory project, reading rows through the bind's own
        # session.
        self.runner_binding_project: (
            Callable[[Conversation, Callable[[str], Project | None]], str | None] | None
        ) = None
        self._delete_hooks: list[Callable[[Sequence[DeletedConversation]], None]] = []

    def has_stored_conversation(self, conversation_id: str) -> bool:
        """Whether a database id emitted to delete hooks exists again.

        Stores with a separate public id form override this read at the storage boundary.
        """
        return self.get_conversation(conversation_id) is not None

    def on_delete(
        self, callback: Callable[[Sequence[DeletedConversation]], None]
    ) -> Callable[[], None]:
        """Register a best-effort hook after committed subtree deletion."""
        if not hasattr(self, "_delete_hooks"):
            self._delete_hooks = []
        self._delete_hooks.append(callback)

        def unregister() -> None:
            if callback in self._delete_hooks:
                self._delete_hooks.remove(callback)

        return unregister

    def _notify_deleted(self, conversations: Sequence[DeletedConversation]) -> None:
        from omnigent.db.utils import _shared_read_sessions

        token = _shared_read_sessions.set(None)
        try:
            for callback in tuple(getattr(self, "_delete_hooks", ())):
                try:
                    callback(conversations)
                except Exception:
                    _logger.exception("A session deletion hook failed")
        finally:
            _shared_read_sessions.reset(token)

    def create_background_task[T](
        self, coroutine: Coroutine[Any, Any, T], *, name: str | None = None
    ) -> asyncio.Task[T]:
        """
        Start work that may outlive the request that started it.

        When called from a request, call before it ends. A store whose calls
        depend on per-request state can override it so the task keeps that
        state after the request ends. An override that keeps request state
        for the task must take it before returning and release it when the
        task ends, also when the task is cancelled before it starts.
        Overrides must also support callers without request state.

        :param coroutine: The work to run.
        :param name: Task name, e.g. ``"continue-conv_abc123"``.
        :returns: The started task.
        """
        return asyncio.create_task(coroutine, name=name)

    @abstractmethod
    def create_conversation(
        self,
        kind: str = "default",
        title: str | None = None,
        parent_conversation_id: str | None = None,
        agent_id: str | None = None,
        runner_id: str | None = None,
        sub_agent_name: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        conversation_id: str | None = None,
        project_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        cost_control_mode_override: str | None = None,
        subagent_routing_override: str | None = None,
        harness_override: str | None = None,
        side_chat_parent_id: str | None = None,
        initial_subscription: tuple[str, int | None] | None = None,
        *,
        fence_project: ProjectFence = False,
    ) -> Conversation:
        """
        Create a new conversation. Generates a unique
        conversation_id.

        ``root_conversation_id`` is set automatically: for
        top-level conversations (no ``parent_conversation_id``)
        it equals the new ``id``; for child conversations it is
        inherited from the parent's ``root_conversation_id``
        (which itself ultimately resolves to the top-level
        conversation in the spawn tree).

        :param kind: Conversation type. ``"default"`` for
            user-initiated, ``"sub_agent"`` for sub-agent
            execution conversations.
        :param title: Optional title. Phase 4 named sub-agents
            store ``"<type>:<name>"`` so the partial unique index
            can enforce ``(parent_conversation_id, title)``
            uniqueness within a parent.
        :param parent_conversation_id: Phase 4 — for child
            sub-agent conversations, the owning parent's id.
            ``None`` for top-level conversations.
        :param agent_id: Agent to bind at creation time, e.g.
            ``"ag_abc123"``. ``None`` only for legacy rows or
            callers that cannot bind a conversation.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Used when
            creating child sub-agent conversations so they inherit
            the parent session's current runner affinity.
        :param sub_agent_name: For sub-agent sessions, the
            sub-agent type name within the parent's spec tree,
            e.g. ``"summarizer"``. ``None`` for top-level.
        :param host_id: Host that should launch the runner for
            this session, e.g. ``"host_a1b2c3d4..."``. ``None``
            for CLI-initiated sessions.
        :param workspace: Absolute path on disk where the runner
            should start, e.g. ``"/Users/corey/universe/src/foo"``.
            Required when ``host_id`` is set (a DB check constraint
            enforces this); optional otherwise. The caller passes
            the canonicalized realpath returned by ``host.stat``;
            this method does no path expansion. When a git worktree
            was created, this is the worktree directory path.
        :param git_branch: Git branch checked out in the session's
            worktree, e.g. ``"feature/login"``. Set only when the
            session was created with a server-created worktree;
            ``None`` otherwise. See designs/SESSION_GIT_WORKTREE.md.
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL; a list (including ``[]``) is persisted
            so the runner applies it when it auto-launches the
            terminal.
        :param conversation_id: Optional caller-supplied identifier.
            ``None`` generates a new random id. Reserved for flows that
            require database-enforced idempotency.
        :param labels: Initial conversation labels to persist with the
            conversation.
        :param reasoning_effort: Optional per-session reasoning effort.
        :param model_override: Optional per-session model override.
        :param cost_control_mode_override: Optional per-session cost-control mode.
        :param subagent_routing_override: Optional per-session sub-agent routing mode.
        :param harness_override: Optional per-session harness override.
        :param side_chat_parent_id: The session whose Workspace rail lists this
            conversation as a side chat, e.g. ``"conv_abc123"``; ``None`` for
            anything else.
        :returns: The newly created :class:`Conversation`.
        :raises NameAlreadyExistsError: If
            ``parent_conversation_id`` is not ``None`` and a
            sibling with the same ``title`` already exists
            (Phase 4 partial unique index violation).
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but the parent
            row does not exist (root id can't be inherited).
        :raises ConversationAlreadyExistsError: If a caller-supplied
            ``conversation_id`` is already in use.
        """
        ...

    @abstractmethod
    def get_conversation(
        self, conversation_id: str, *, label_keys: tuple[str, ...] | None = None
    ) -> Conversation | None:
        """
        Return the conversation, or ``None`` if it does not exist.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param label_keys: Exact label keys to load; ``None`` loads all labels.
        :returns: The :class:`Conversation` if found, otherwise
            ``None``.
        """
        ...

    def get_conversation_with_agent(self, conversation_id: str) -> ConversationWithAgent:
        """
        Return the conversation, with its bound agent when one read gets both.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        """
        return ConversationWithAgent(self.get_conversation(conversation_id))

    def get_conversation_parent_id(self, conversation_id: str) -> tuple[bool, str | None]:
        """Return ``(exists, parent_conversation_id)`` without loading metadata or labels."""
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return False, None
        return True, conv.parent_conversation_id

    def get_conversation_parent_ids(
        self, conversation_ids: Sequence[str]
    ) -> dict[str, str | None]:
        """Return ``conversation_id -> parent_conversation_id`` for existing conversations.

        Missing ids are omitted from the returned mapping.
        """
        result: dict[str, str | None] = {}
        for cid in dict.fromkeys(conversation_ids):
            exists, parent_id = self.get_conversation_parent_id(cid)
            if exists:
                result[cid] = parent_id
        return result

    @abstractmethod
    def get_session_list_cursor(self, conversation_id: str) -> SessionListCursor | None:
        """Read a list cursor's root and ordering values without loading metadata."""
        ...

    def get_conversation_placement(self, conversation_id: str) -> ConversationPlacement | None:
        """Return where the session sits, or ``None`` if it does not exist.

        Stores that can should read only these fields; this default reads the
        whole conversation.

        :param conversation_id: Unique conversation identifier, e.g. ``"conv_abc123"``.
        """
        conversation = self.get_conversation(conversation_id, label_keys=())
        if conversation is None:
            return None
        return ConversationPlacement(
            id=conversation.id,
            root_conversation_id=conversation.root_conversation_id,
            parent_conversation_id=conversation.parent_conversation_id,
            archived=conversation.archived,
            side_chat=conversation.side_chat_parent_id is not None,
        )

    def get_parent_launch_context(self, parent: Conversation) -> tuple[Conversation, Agent | None]:
        """Refresh the authorized parent's inference snapshot with its agent when available."""
        return parent, None

    @abstractmethod
    def find_conversation_by_external_session_id(
        self,
        external_session_id: str,
    ) -> Conversation | None:
        """Find an existing conversation wrapping one external (harness) session id.

        Both an imported transcript and a natively-run session record the
        external id, so import dedup resolves against either through this one
        lookup. When several rows share the id, the earliest-created wins.

        :param external_session_id: Source harness session id.
        :returns: The matching conversation, or ``None``.
        """
        ...

    def existing_external_session_ids(self, external_session_ids: list[str]) -> set[str]:
        """
        Return which of these external (harness) session ids a conversation still records.

        A bounded probe per id, so a caller can check a remembered id set against
        persistence before trusting it. A backend that does not override this
        raises ``NotImplementedError``, and the caller then trusts nothing.

        :param external_session_ids: Source harness session ids, e.g. ``["ses_abc"]``.
        :returns: The subset that some conversation records.
        """
        raise NotImplementedError

    @abstractmethod
    def get_runner_ids(self, conversation_ids: list[str]) -> dict[str, str | None]:
        """
        Return ``conversation_id -> runner_id`` for a batch of sessions.

        Bulk variant for the sidebar runner-online dot path. Missing
        ids are omitted; ids without a bound runner map to ``None``.
        """
        ...

    @abstractmethod
    def get_runner_liveness(self, conversation_id: str) -> tuple[str | None, int | None] | None:
        """Return the bound runner ID and heartbeat from the metadata database.

        Reads neither conversation data nor labels, so an unrelated
        conversation backend outage cannot hide a healthy runner.

        :param conversation_id: Session/conversation ID to look up.
        :returns: ``(runner_id, runner_last_seen)``, or ``None`` if the
            metadata row is missing. Either field may be ``None``.
        """
        ...

    @abstractmethod
    def get_session_connectivity(
        self, conversation_ids: list[str]
    ) -> dict[str, SessionConnectivity]:
        """
        Return connectivity fields for a batch of sessions in one query.

        Powers the sidebar's online-dot batch check (``GET /health``)
        without the N+1 fan-out of calling :meth:`get_conversation`
        per id (each of which also issues a second labels query). One
        ``SELECT`` over the conversations table plus one over the
        connectivity-label rows (the fork-source marker). Missing ids
        are omitted from the result.

        :param conversation_ids: Session/conversation IDs to look up,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated.
        :returns: Mapping ``conversation_id -> SessionConnectivity``.
            Ids with no conversation row are absent (callers treat a
            missing id as reachable, mirroring the single-row path).
        """
        ...

    @abstractmethod
    def get_session_activity(self, conversation_ids: list[str]) -> dict[str, SessionActivity]:
        """
        Return each session's last update time, live status and cost in one batch.

        Reads activity, usage and the current scheduled run label per id, so the
        cost is bounded by the id count. Missing ids are omitted from the result.

        :param conversation_ids: Conversation ids, e.g. ``["conv_abc123"]``.
            Duplicates are tolerated; empty input returns ``{}`` without a query.
        :returns: Mapping ``conversation_id -> SessionActivity``.
        """
        ...

    @abstractmethod
    def get_conversations(
        self,
        conversation_ids: list[str],
        *,
        include_detail_blobs: bool = True,
        label_keys: tuple[str, ...] | None = None,
    ) -> dict[str, Conversation]:
        """
        Fetch a batch of conversations by id in a single round-trip.

        Bulk variant of :meth:`get_conversation` for callers that hold
        a known id set and would otherwise fan out one read per id —
        e.g. the ``WS /v1/sessions/updates`` stream rescanning its
        watch-set every interval. Labels are batched too, so the whole
        call is a small constant number of queries regardless of the id
        count.

        :param conversation_ids: Conversation ids to fetch,
            e.g. ``["conv_abc123", "conv_def456"]``. Duplicates are
            tolerated. Empty input returns an empty map without
            touching the database.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: Mapping ``{conversation_id: Conversation}``. Ids that
            don't resolve to a row are omitted (the caller decides
            whether a missing id is an error), so the result may be
            smaller than the input.
        """
        ...

    def get_conversation_lineage(
        self, conversation_ids: list[str]
    ) -> dict[str, ConversationLineage]:
        """
        Fetch lightweight ancestry fields for a batch of conversations.

        Reads only ``id``, ``parent_conversation_id``, ``root_conversation_id``,
        and ``archived`` from the conversations table, skipping label rows and
        ``omnigent_conversation_metadata`` (including compressed snapshot
        blobs). Missing ids are omitted from the result.

        :param conversation_ids: Conversation ids to inspect. Duplicates are
            tolerated; empty input returns ``{}`` without touching the
            database.
        :returns: Mapping ``{conversation_id: ConversationLineage}`` keyed by
            the caller's id spelling.
        """
        return {
            session_id: ConversationLineage(
                id=conv.id,
                kind=conv.kind,
                parent_conversation_id=conv.parent_conversation_id,
                root_conversation_id=conv.root_conversation_id,
                archived=conv.archived,
            )
            for session_id, conv in self.get_conversations(conversation_ids).items()
        }

    @abstractmethod
    def list_child_conversation_ids_by_parent(
        self,
        parent_conversation_ids: list[str],
    ) -> dict[str, list[str]]:
        """
        Return direct sub-agent child ids grouped by parent conversation.

        Batched counterpart to calling :meth:`list_conversations` with
        ``kind="sub_agent"`` and one ``parent_conversation_id`` at a
        time. Callers use this when they only need child identity (for
        example, rolling live child status into parent session rows) and
        should not pay for full child entities or one query per parent.

        :param parent_conversation_ids: Parent conversation ids to
            inspect, e.g. ``["conv_parent1", "conv_parent2"]``.
            Duplicates are tolerated.
        :returns: Mapping from every unique input parent id to the
            matching direct child ids. Parents with no direct sub-agent
            children, or ids that do not exist, map to an empty list.
        """
        ...

    @abstractmethod
    def list_child_conversation_ids_page(
        self,
        parent_conversation_id: str,
        *,
        after: tuple[int, str] | None = None,
        limit: int = 128,
    ) -> list[tuple[str, int]]:
        """Return one parent's children as (ID, creation time) in descending key order.

        Pass the last row's (creation time, ID) as *after* to continue via
        the workspace/parent/creation-time/ID index.
        """
        ...

    def find_sub_agent_children_by_label_page(
        self,
        parent_conversation_id: str,
        label_values: Mapping[str, Collection[str]],
        *,
        after: str | None = None,
        include_archived: bool = False,
    ) -> PagedList[Conversation]:
        """
        Examine the next window of a parent's sub-agent children for a label value.

        Walks the children in ``list_conversations(kind="sub_agent",
        parent_conversation_id=...)`` order. Archived children are left out unless
        ``include_archived`` is true; the store's usual visibility rules apply. Each call
        covers the next stretch of children and returns the ones that match; a caller that needs
        every match, or the first one, pages until ``has_more`` is false.

        What a call bounds depends on the store. This default is one listing
        page: it bounds the children returned, as the listing always has, not
        the rows the listing reads to produce them. A store that matches labels
        without hydrating every child overrides it; the SQL store's window bounds
        the rows examined.

        :param parent_conversation_id: Parent conversation id, e.g. ``"conv_parent987"``.
        :param label_values: Accepted values per label key, e.g.
            ``{"omnigent.codex_native.subagent_thread_id": ["019e8720"]}``. A child
            matches when any one of its labels has an accepted value. Keys with
            no values are ignored, and with no values at all nothing is read.
        :param after: ``last_id`` of the previous page, or ``None`` for the first.
        :param include_archived: Also match archived children for idempotent starts.
        :returns: The window's matching children, newest first. ``data`` may be
            empty while ``has_more`` is true. ``last_id`` is the last child
            examined, not the last match: pass it back as *after*.
        :raises omnigent.errors.StaleCursorError: If *after* names a vanished
            conversation.
        """
        wanted = {key: frozenset(values) for key, values in label_values.items() if values}
        if not wanted:
            return PagedList()
        page = self.list_conversations(
            kind="sub_agent",
            parent_conversation_id=parent_conversation_id,
            limit=100,
            after=after,
            include_archived=include_archived,
        )
        data = [
            child
            for child in page.data
            if any(child.labels.get(key) in values for key, values in wanted.items())
        ]
        return PagedList(
            data=data,
            first_id=data[0].id if data else None,
            last_id=page.last_id,
            has_more=page.has_more,
        )

    def project_text_refresh_page(
        self,
        project_id: str,
        *,
        identity_id: str | None,
        after: str | None,
        examined_budget: int,
    ) -> ProjectTextRefreshPage:
        """Examine up to *examined_budget* of a project's rows, in id order, after *after*.

        Runner, agent, archive and persona checks apply to those rows only, so the rows read
        are bounded by the budget whatever the matches. Each read runs on the database that
        holds its table.
        """
        raise NotImplementedError

    def list_project_conversation_ids_page(
        self,
        project_id: str,
        *,
        after: str | None = None,
        include_after: bool = False,
        limit: int = 128,
    ) -> list[str]:
        """Return workspace-scoped project member IDs in ascending key order.

        The last ID is a value cursor, so continuation survives its removal.
        Include it when resuming a partially consumed member.
        Includes archived, child and side-chat members without hydrating them.
        """
        raise NotImplementedError

    @abstractmethod
    def retire_idle_run_sandbox(
        self,
        host_id: str,
        *,
        expected_host: Any,
        conversation_id: str | None,
        offline_before: int,
        within_budget: Callable[[], bool] | None = None,
    ) -> Any | None:
        """
        Tombstone a managed sandbox host that is offline, and unbind its run's session.

        Retires only when the host, read under its row lock, is not live and its heartbeat is
        at or before *offline_before*. Refuses while the session or a satellite has a pending
        elicitation or pending input, or a satellite has its own satellite. Honors each
        database's lock order when the conversation database is separate.

        :param host_id: The run's sandbox host.
        :param expected_host: The host snapshot the caller read.
        :param conversation_id: The run's session, or ``None``.
        :param offline_before: Epoch seconds; a heartbeat at or after this keeps the host.
        :param within_budget: Checked immediately before commit; false writes nothing.
        :returns: The tombstone, or ``None``.
        """

    @abstractmethod
    def list_side_chat_ids(
        self,
        parent_id: str,
        *,
        after: str | None = None,
        limit: int = 100,
    ) -> list[str]:
        """Return the ids of *parent_id*'s side chats in id order.

        Reads at most *limit* index entries. There is no per-row access check:
        only the owner of the parent's root can start side chats there, and
        the routes list them to that owner alone.

        :param parent_id: Session whose rail lists the side chats, e.g. ``"conv_abc123"``.
        :param after: Cursor: the previous page's last id.
        :param limit: Maximum ids to return.
        :returns: Side-chat ids, e.g. ``["conv_side1"]``.
        """
        ...

    @abstractmethod
    def get_item(
        self, conversation_id: str, item_id: str, *, reject_ambiguous: bool = False
    ) -> ConversationItem | None:
        """
        Fetch one persisted item by id, or ``None`` when absent.

        Lets the native mirror path recognise a forwarder retry before it
        touches the pending-input queue.

        :param conversation_id: The conversation to look in, e.g. ``"conv_abc123"``.
        :param item_id: The item id, e.g. a source-derived ``stable_id``.
        :param reject_ambiguous: Read at most two candidates in primary-key order,
            returning ``None`` unless exactly one matches.
        :returns: The item, or ``None``.
        """
        ...

    def factory_delivery_saved(
        self, conversation_id: str, item_id: str, *, candidate: NewConversationItem | None = None
    ) -> bool:
        """Server-only receipt evidence for a Factory input that no longer has an item."""
        del conversation_id, item_id, candidate
        return False

    def transcript_boundary_after_item(self, conversation_id: str, item_id: str) -> int | None:
        """The exclusive transcript position after an observed item, or None if absent."""
        del conversation_id, item_id
        return None

    @abstractmethod
    def list_items(
        self,
        conversation_id: str,
        limit: int = 100,
        after: str | None = None,
        before: str | None = None,
        order: str = "asc",
        type: str | None = None,
        *,
        before_position: int | None = None,
        origin: str | None = None,
        exclude_origins: Sequence[str] | None = None,
        role: str | None = None,
        query: str | None = None,
        since: int | None = None,
        until: int | None = None,
    ) -> PagedList[ConversationItem]:
        """
        Return items in a conversation with cursor-based pagination.

        ``order`` controls the sort direction on ``position``
        (``"asc"`` = chronological, ``"desc"`` = reverse).

        Both ``after`` and ``before`` can be used together to
        select a window. Used by the agent loop
        (``after=last_seen``) to poll for steering items.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param limit: Maximum number of items to return.
        :param after: Cursor item ID; only return items after
            this item in sort order, e.g. ``"msg_xyz789"``.
        :param before: Cursor item ID; only return items before
            this item in sort order.
        :param order: Sort direction, ``"asc"`` or ``"desc"``.
        :param type: Optional item type filter. When provided, only items
            with this type are returned, e.g. ``"compaction"``. ``None``
            means return all types.
        :param before_position: Exclusive transcript position bound captured by a turn event.
        :param origin: Optional message origin filter (``"human"``, ``"assistant"``,
            ``"session"``, ``"system"``).
        :param exclude_origins: Optional message origins to exclude.
        :param role: Optional message role filter (``"user"`` or ``"assistant"``).
        :param query: Optional case-insensitive text substring filter across item content.
        :param since: Optional inclusive lower Unix timestamp bound on ``created_at``.
        :param until: Optional inclusive upper Unix timestamp bound on ``created_at``.
        :returns: A :class:`PagedList` of
            :class:`ConversationItem` objects.
        :raises omnigent.errors.StaleCursorError: If the ``after``/``before``
            item no longer exists in this conversation (e.g. deleted
            between two page fetches) — its position is unknowable, and an
            empty page would be indistinguishable from a completed
            enumeration.
        """
        ...

    @abstractmethod
    def list_latest_message_items_for_conversations(
        self,
        conversation_ids: list[str],
        per_conversation_limit: int = 10,
    ) -> dict[str, list[ConversationItem]]:
        """
        Return newest message items for multiple conversations.

        This is the batched counterpart to calling
        ``list_items(conversation_id, type="message", order="desc")`` once
        per conversation. It preserves newest-first order within each
        conversation and returns at most ``per_conversation_limit`` items per
        conversation.

        :param conversation_ids: Conversation ids to fetch messages for,
            e.g. ``["conv_child1", "conv_child2"]``. Duplicates are tolerated.
        :param per_conversation_limit: Maximum number of message items to
            return per conversation, e.g. ``10``.
        :returns: Mapping ``{conversation_id: [ConversationItem, ...]}``.
            Input ids with no matching messages map to an empty list.
        """
        ...

    @abstractmethod
    def append(
        self,
        conversation_id: str,
        items: list[NewConversationItem],
        *,
        delivery_claim: DeliveryClaim | None = None,
        label_change: LabelChange | None = None,
        startup_failure_claim: str | None = None,
    ) -> list[ConversationItem]:
        """
        Append items to a conversation. Assigns a globally unique
        ID and timestamp to each item.

        An item carrying ``stable_id`` appends idempotently: its id is the
        stable id, and when an item with that id already exists the stored
        item is returned in its place — flagged ``deduplicated`` — instead
        of inserting a duplicate. The existence check rides the append's
        own transaction, so idempotency costs no extra query.

        For a single stable pending input, ``label_change`` is applied in the same
        transaction as the initial insert. A duplicate leaves the label untouched.

        Implementations should fold the inserted items into the
        ``LATEST_ACTIVITY_ERROR_LABEL_KEY`` label with
        :func:`~omnigent.stores.conversation_store.activity_error.fold_activity_error`
        in the same write. The label is maintained on append only.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param items: List of :class:`NewConversationItem` objects
            to persist.
        :param startup_failure_claim: Append a failure note only if this launch
            is still failed under the conversation lock. An empty string identifies
            a claimless launch. Return no items if recovery has superseded it.
        :param delivery_claim: Validate this receipt in the input save transaction,
            completing it only when complete is True. A lost claim raises CONFLICT
            without saving anything. None preserves the ordinary append behavior.
        :returns: The persisted :class:`ConversationItem` list
            with store-assigned IDs and timestamps.
        """
        ...

    @abstractmethod
    def list_conversations(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        kind: str | None = "default",
        parent_conversation_id: str | None = None,
        root_conversation_id: str | None = None,
        agent_id: str | None = None,
        agent_name: str | None = None,
        has_agent_id: bool | None = None,
        order: str = "desc",
        sort_by: str = "created_at",
        search_query: str | None = None,
        search_scope: str = "all",
        accessible_by: str | None = None,
        owned_by: str | None = None,
        shared_only: bool = False,
        include_archived: bool = False,
        archived_only: bool = False,
        project: str | None = None,
        project_ids: Sequence[str] | None = None,
        pinned: bool = False,
        pinned_owner: str | None = None,
        title: str | None = None,
        root_conversation_ids: Sequence[str] | None = None,
        host_id: str | None = None,
        updated_after: int | None = None,
        exclude_side_chats: bool = False,
        include_detail_blobs: bool = True,
        refresh_cache: bool = False,
        cursor_positions: Mapping[str, SessionListCursor] | None = None,
        cursor_grants: Mapping[str, BoundedSessionOwner] | None = None,
    ) -> PagedList[Conversation]:
        """
        List conversations with cursor-based pagination.

        ``order`` controls the sort direction on the column
        selected by ``sort_by`` (``"desc"`` = newest-first,
        ``"asc"`` = oldest-first).

        :param limit: Maximum number of conversations to return.
        :param after: Cursor conversation ID; return conversations
            appearing after this one in sort order,
            e.g. ``"conv_abc123"``.
        :param before: Cursor conversation ID; return conversations
            appearing before this one in sort order.
        :param cursor_positions: Already-read cursor projections from this request.
            None keeps the raw-cursor order; any mapping, even empty, validates cursors
            before prefetching.
        :param cursor_grants: Bounded grant snapshots already read for cursor sessions.
        :param kind: Filter to conversations of this kind. Exact
            match. ``"default"`` returns only user-initiated.
            ``"sub_agent"`` returns only sub-agent conversations.
            ``None`` disables the filter and returns all.
        :param parent_conversation_id: Phase 4 — when set, only
            return conversations whose
            ``parent_conversation_id == parent_conversation_id``
            (named sub-agents under the given parent). When
            ``None`` (default), the filter is disabled and all
            parent pointers are accepted. Powers the
            ``sys_session_list`` builtin and the ambient-hint
            injection.
        :param root_conversation_ids: When set, only return conversations
            whose ``root_conversation_id`` is one of these, so several spawn
            trees load in one read. Combines with ``root_conversation_id``
            (both must match).
        :param root_conversation_id: When set, only return
            conversations whose
            ``root_conversation_id == root_conversation_id``
            (every conversation in the same spawn tree). Powers
            the tree-scoped guard for ``sys_session_get_history`` /
            ``sys_session_close`` so any agent in a tree can
            address any other by ``conversation_id``. ``None``
            disables the filter.
        :param agent_id: When set, only return conversations
            that have at least one task whose ``agent_id``
            matches. Implementation joins through the ``tasks``
            table on the existing indexed FK. Ordering still
            follows ``sort_by`` + ``order`` on the
            *conversation* columns (``created_at`` /
            ``updated_at``); the agent_id filter does NOT
            re-sort by task timestamps. This matters for
            ``--continue``: "most recent" means the
            conversation whose own ``updated_at`` is newest
            (bumped on every item append), which lines up
            with what users expect from "the conversation I
            most recently *did anything in*". Powers the
            Omnigent mode ``--continue`` flag (resume the
            most-recent conversation for the agent that
            *this YAML* registers as) — see
            ``designs/RUN_OMNIGENT_SESSION_RESUMPTION.md``. ``None``
            disables the filter.
        :param agent_name: When set, only return conversations
            whose bound ``conversations.agent_id`` points at an
            agent row with this name. This is intentionally name-
            based so session-scoped agents created by multipart
            ``POST /v1/sessions`` remain resumable without sharing
            a template ``agent_id``. ``None`` disables the filter.
        :param has_agent_id: When ``True``, only return
            conversations whose ``agent_id`` column is not
            ``None`` — i.e. sessions created via
            ``POST /v1/sessions``. When ``None`` (default), the
            filter is disabled. Powers the ``GET /v1/sessions``
            list endpoint.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :param sort_by: Column to sort on, ``"created_at"`` or
            ``"updated_at"``, or ``"id"`` for index order, which bounds the
            rows a ``root_conversation_id`` read examines. A store without
            an ``id`` order may fall back to ``"created_at"``.
        :param search_query: Case-insensitive substring filter on
            the conversation title OR conversation item content
            (``search_text``). ``None`` or empty string disables
            the filter. A conversation matches if its title
            contains the query OR any of its items' search text
            does. Powers the sidebar's session search on
            ``GET /v1/sessions?search_query=...``.
        :param search_scope: Which ``search_query`` matches to return:
            ``"all"`` (title or content, the default), ``"title"``
            (title matches only), or ``"content"`` (content matches
            whose title does not match). ``"title"`` and ``"content"``
            never overlap, so a search UI can list them as two groups.
            Ignored when ``search_query`` is empty.
        :param accessible_by: When set, filter to sessions the
            user has a direct grant on in ``session_permissions``.
            Public (``"__public__"``) grants are deliberately NOT
            included — a public-only session does not appear in the
            user's own list. ``None`` disables the filter (returns
            all sessions).
        :param owned_by: When set, filter to sessions the user
            *owns* (an ``owner``-level grant), a stricter form of
            ``accessible_by`` that excludes sessions merely shared
            with them. Powers the per-project folder fetch, since
            projects only ever hold the owner's own sessions.
            ``None`` disables the filter.
        :param include_archived: When ``False`` (default), archived
            conversations are excluded. When ``True``, archived and
            non-archived conversations are both returned (the caller
            groups them). Powers the sidebar's "Show archived" toggle.
        :param project: Filter by the owner's project name through ``project_id``.
            ``""`` returns sessions with no project id (unfiled); ``None``
            disables the filter. Pass ``owned_by`` for owner-scoped resolution.
        :param pinned: When ``True``, only return sessions ``pinned_owner`` has
            pinned (their per-user ``omnigent.pinned.<user>`` label — the
            sidebar's Pinned section). ``False`` (default) disables the filter.
        :param pinned_owner: The user whose pins ``pinned=True`` filters to
            (their per-user key). ``None`` → the single-user ``local`` sentinel.
            Ignored unless ``pinned`` is ``True``.
        :param title: When set, only return conversations whose
            ``title`` matches exactly. ``None`` disables the filter.
            Powers the ``(agent, title)`` child-session lookup in
            ``sys_session_send`` so the server can resolve the target
            in a single indexed query instead of fetching all children.
        :returns: A :class:`PagedList` of :class:`Conversation`
            objects.
        :raises omnigent.errors.StaleCursorError: If the ``after``/``before``
            conversation no longer exists (e.g. deleted between two page
            fetches) — its sort position is unknowable, and an empty page
            would be indistinguishable from a completed enumeration. Also
            raised when ``accessible_by``/``owned_by`` is set and that user
            has no grant on the cursor conversation, so a cursor can't
            reveal where an ungranted session sorts.
        """
        ...

    @abstractmethod
    def search(
        self,
        query: str,
        conversation_id: str | None = None,
        limit: int = 20,
        *,
        accessible_by: str,
    ) -> list[ConversationItem]:
        """
        Full-text search over conversation items.

        Returns items whose search_text matches the query,
        optionally scoped to a single conversation. Results are
        ranked by relevance.

        :param query: The search query string,
            e.g. ``"deployment error"``.
        :param conversation_id: Optional conversation to scope
            the search to, e.g. ``"conv_abc123"``.
        :param limit: Maximum number of results to return.
        :param accessible_by: Authenticated user whose session permissions
            restrict matches before the result limit.
        :returns: A list of matching :class:`ConversationItem`
            objects ranked by relevance.
        """
        ...

    @abstractmethod
    def find_item_matches(
        self,
        conversation_id: str,
        query: str,
        *,
        before: int | None = None,
        window: int = FIND_WINDOW_ITEMS,
    ) -> tuple[list[tuple[str, str]], int | None]:
        """
        Locate the matches for *query* among one window of a conversation's items.

        The same case-insensitive substring rule as session search, so the
        chat's find bar agrees with the sidebar's snippet. Each call scans at
        most *window* items, newest first, ending just before *before*.

        :param conversation_id: The conversation to look in, e.g. ``"conv_abc123"``.
        :param query: The text to find, e.g. ``"deploy"``.
        :param before: Position cursor: scan items before it, or from the
            newest item when ``None``, e.g. ``4000``.
        :param window: Maximum number of items to scan.
        :returns: ``(matches, next_before)``: ``(item_id, response_id)`` pairs
            in chat order, and the cursor for the next older window, or ``None``
            once the window reached the conversation's first item.
        """
        ...

    def list_conversations_by_project_id(
        self,
        project_id: str,  # noqa: ARG002
        *,
        include_archived: bool = False,  # noqa: ARG002
        limit: int | None = 500,  # noqa: ARG002
        deadline: float | None = None,  # noqa: ARG002
    ) -> list[Conversation]:
        """Return conversations assigned to *project_id*, newest-updated first."""
        return []

    def search_history_items(
        self,
        conversation_ids: Sequence[str],  # noqa: ARG002
        *,
        query: str | None = None,  # noqa: ARG002
        origin: str | None = None,  # noqa: ARG002
        exclude_origins: Sequence[str] | None = None,  # noqa: ARG002
        role: str | None = None,  # noqa: ARG002
        since: int | None = None,  # noqa: ARG002
        until: int | None = None,  # noqa: ARG002
        limit: int = 20,  # noqa: ARG002
        order: str = "desc",  # noqa: ARG002
        timeout_s: float = 5.0,  # noqa: ARG002
    ) -> tuple[list[HistorySearchHit], bool, bool]:
        """Search history items across already-authorized *conversation_ids*.

        :returns: ``(hits, has_more, timed_out)``.
        """
        return [], False, False

    @abstractmethod
    def update_conversation(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        reported_model: str | None = None,
    ) -> Conversation | None:
        """
        Update mutable fields on a conversation.

        For ``reasoning_effort``, ``model_override``,
        ``cost_control_mode_override``, ``subagent_routing_override``,
        and ``harness_override``,
        ``None`` means "leave unchanged". To explicitly clear them
        back to ``None``, pass
        the matching ``_unset_*`` flag. ``reported_model`` (the model
        the harness last reported, verbatim) has no ``_unset`` variant:
        reports only ever move forward.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param title: New title for the conversation, or ``None``
            to leave unchanged.
        :param reasoning_effort: Per-session reasoning effort hint,
            e.g. ``"high"``. ``None`` leaves unchanged.
        :param _unset_reasoning_effort: When ``True``, set
            ``reasoning_effort`` to ``None`` regardless of the
            ``reasoning_effort`` param value.
        :param model_override: Per-session LLM model override,
            e.g. ``"claude-opus-4-7"``. ``None`` leaves unchanged.
        :param _unset_model_override: When ``True``, set
            ``model_override`` to ``None`` regardless of the
            ``model_override`` param value.
        :param cost_control_mode_override: Per-session cost-control
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_cost_control_mode_override: When ``True``, set
            ``cost_control_mode_override`` to ``None`` regardless of
            the ``cost_control_mode_override`` param value.
        :param subagent_routing_override: Per-session subagent-routing
            switch, ``"on"`` or ``"off"``. ``None`` leaves unchanged.
        :param _unset_subagent_routing_override: When ``True``, set
            ``subagent_routing_override`` to ``None`` regardless of the
            ``subagent_routing_override`` param value. Unset reads as
            Default (the switch is two-state; nothing is inherited).
        :param harness_override: Per-session brain-harness override,
            e.g. ``"pi"``. ``None`` leaves unchanged. No ``_unset``
            variant — the override is set once at session create and
            immutable thereafter (the harness process is spawned on
            the first turn).
        :param share_workspace_files: Whether view-level collaborators may
            browse the workspace. ``True`` stores the share, ``False``
            clears it (back to the default, where browsing needs comment
            access), ``None`` leaves it unchanged.
        :param terminal_launch_args: Per-session native-terminal
            pass-through args, e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            unchanged; a list (including ``[]``) replaces the stored
            value wholesale (resume is last-write-wins, never an
            append).
        :param archived: New archived state. ``True`` archives
            (hides from the default listing), ``False`` unarchives,
            ``None`` leaves unchanged.
        :returns: The updated :class:`Conversation`, or ``None``
            if the conversation does not exist.
        """
        ...

    def archive_conversation_if_runner(
        self,
        conversation_id: str,
        *,
        expected_runner: Conversation,
        expected_identity: tuple[str, str] | None = None,
        stopped_by: str | None = None,
        withdraw_startup: bool = False,
    ) -> Conversation | None:
        """Archive only while the observed runner/host binding still matches.

        The comparison and archive commit share the runner-binding lock. Return
        None on a changed or missing session; callers must not schedule teardown
        then. A matching already archived session is an idempotent success
        except when a role restart requests withdrawal of its pending launch.
        Withdrawal must commit with the archive and leave a prior archive alone.
        Stores supporting conditional role Stop must implement this operation,
        including the ordinary archive labels.
        """
        raise NotImplementedError

    def rebind_session_agent(
        self,
        conversation_id: str,
        agent_id: str | None,
        *,
        model_override: str | None = None,
        unset_model_override: bool = False,
        harness_override: str | None = None,
        unset_harness_override: bool = False,
        clear_external_session_id: bool = False,
        restore_external_session_id: str | None = None,
        restore_external_session_id_set: bool = False,
        terminal_launch_args: list[str] | None = None,
        set_labels: dict[str, str] | None = None,
        delete_labels: tuple[str, ...] = (),
    ) -> Conversation | None:
        """Rebind a session's agent and clear or restore harness-specific state.

        Used when moving a session across agents/harnesses (and rolling back on
        failed launch). Preserves session id, family/parent links, project, and
        subscriptions.

        :param conversation_id: Target session id.
        :param agent_id: New ``agent_id`` to bind (or ``None`` to restore NULL).
        :param model_override: New ``model_override`` when set.
        :param unset_model_override: Clear ``model_override`` to ``None``.
        :param harness_override: New ``harness_override`` when set.
        :param unset_harness_override: Clear ``harness_override`` to ``None``.
        :param clear_external_session_id: Clear ``external_session_id`` to ``None``.
        :param restore_external_session_id: Restore ``external_session_id`` on rollback.
        :param restore_external_session_id_set: Whether ``restore_external_session_id`` applies.
        :param terminal_launch_args: Replace stored ``terminal_launch_args`` when not ``None``.
        :param set_labels: Labels to upsert alongside the agent change.
        :param delete_labels: Label keys to remove alongside the agent change.
        :returns: Updated :class:`Conversation`, or ``None`` if not found.
        """
        raise NotImplementedError

    @abstractmethod
    def update_conversation_with_changes(
        self,
        conversation_id: str,
        title: str | None = None,
        reasoning_effort: str | None = None,
        _unset_reasoning_effort: bool = False,
        model_override: str | None = None,
        _unset_model_override: bool = False,
        cost_control_mode_override: str | None = None,
        _unset_cost_control_mode_override: bool = False,
        subagent_routing_override: str | None = None,
        _unset_subagent_routing_override: bool = False,
        harness_override: str | None = None,
        _unset_harness_override: bool = False,
        share_workspace_files: bool | None = None,
        terminal_launch_args: list[str] | None = None,
        archived: bool | None = None,
        reported_model: str | None = None,
        label_updates: dict[str, str] | None = None,
    ) -> ConversationUpdateResult | None:
        """Update a conversation and report requested model-setting changes.

        ``label_updates`` merges labels atomically with model and effort
        settings; omitted labels remain unchanged.

        The returned change flags describe only the explicitly requested
        ``reasoning_effort`` and ``model_override`` updates. A request that
        writes the value already stored, including an explicit clear of an
        already-``None`` value, reports ``False``.
        """
        ...

    @abstractmethod
    def restore_session_settings_if_matches(
        self,
        conversation_id: str,
        *,
        previous: Conversation,
        attempted: Conversation,
        restore_effort: bool = True,
        restore_model: bool = False,
    ) -> None:
        """Restore a refused effort update without overwriting a newer selection.

        Each setting is compared and restored atomically. When ``restore_model``
        is true, also undo the model selection from a combined PATCH that was
        aborted before forwarding its model change. Preserve other overrides.

        :param conversation_id: Conversation whose settings were refused.
        :param previous: Snapshot before persisting the requested settings.
        :param attempted: Snapshot returned by that persistence operation.
        :param restore_effort: Whether the refused effort needs rollback; false when
            a newer write already replaced it.
        :param restore_model: Whether the unforwarded model change also needs rollback.
        """
        ...

    @abstractmethod
    def clear_model_override_if_matches(
        self,
        conversation_id: str,
        expected_model_override: str,
    ) -> bool:
        """Clear a model selection only while the stored settings still match.

        :param conversation_id: Conversation to update.
        :param expected_model_override: Model selection that must still be stored.
        :returns: ``True`` when cleared; ``False`` when missing, mismatched,
            or any session override changed concurrently. Other settings and
            metadata remain unchanged.
        """
        ...

    @abstractmethod
    def rename_conversation_if_title_matches(
        self,
        conversation_id: str,
        expected_title: str,
        title: str,
    ) -> Conversation | None:
        """Rename a conversation only while its current title matches.

        :param conversation_id: Conversation to update.
        :param expected_title: Title that must still be stored.
        :param title: Replacement title.
        :returns: The updated conversation, or ``None`` when the row is
            missing or its title changed before this call.
        """
        ...

    @abstractmethod
    def set_task_summary(
        self,
        conversation_id: str,
        task_summary: str,
    ) -> Conversation | None:
        """Set a human-readable task summary on a sub-agent conversation.

        :param conversation_id: Conversation to update.
        :param task_summary: Short task-derived label, e.g.
            ``"Investigate auth token refresh"``.
        :returns: The updated conversation, or ``None`` when the row
            does not exist.
        """
        ...

    @abstractmethod
    def set_labels(
        self,
        conversation_id: str,
        updates: dict[str, str],
        updated_at: int | None = None,
        *,
        require_conversation: bool = False,
    ) -> None:
        """
        Upsert guardrails labels on a conversation.

        Atomic batched UPSERT: either every key in *updates*
        lands, or none of them do (matches POLICIES.md §6.3).
        Overwrites existing rows for the same keys;
        non-mentioned keys are left untouched. The caller is
        responsible for schema validation (``values`` /
        ``monotonic``) — the store persists whatever it's
        given (see POLICIES.md §9.2 + §13 where that
        validation lives in ``PolicyEngine.apply_label_writes``).

        Callers that need "insert only if missing" semantics
        (initial-value seeding — POLICIES.md §10) should check
        ``conversation.labels`` first and filter the updates
        to keys not already present.

        With pending startup, an explicit empty STARTUP_SETTLED_BY_LABEL
        clears the previous claim. Omitting it preserves the current owner.
        A superseded launch raises StartupAttemptSuperseded when writing
        failed state. Deferred details are ignored unless the same attempt
        is still failed.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``. If the conversation does
            not exist, behavior is implementation-defined
            (typically raises via the FK constraint).
        :param updates: Mapping from label key to new value.
            Both keys and values must already be strings
            (string coercion happens upstream at spec load).
            Example: ``{"integrity": "0", "sensitivity": "confidential"}``.
            Empty dict is a no-op.
        :param updated_at: Unix epoch seconds to stamp on the
            affected rows. ``None`` (default) → the store
            records the current time. The caller-supplied form
            is there for the policy engine to pass its
            evaluation timestamp (POLICIES.md §6.3), keeping
            audit trails aligned with the enforcement site
            rather than wall-clock drift between evaluate()
            and the actual DB write.
        :param require_conversation: Raise :class:`ConversationNotFoundError`, writing
            nothing, when the conversation is gone, as of the write itself, so a write
            racing a delete leaves no label behind.
        """
        ...

    def settle_launch_failure(self, conversation_id: str, labels: dict[str, str]) -> bool:
        """Atomically record a launch failure and fail its in-progress inputs.

        Raise StartupAttemptSuperseded if the launch lost ownership. Return
        whether any input changed, so only its owner reports undelivered input.
        """
        raise NotImplementedError

    def restore_startup_failure(
        self, conversation_id: str, labels: dict[str, str], *, expected_runner_id: str
    ) -> bool:
        """Restore saved startup labels only while the move still holds its claim.

        Replace the startup state, settlement identity and failure details together.
        Return false without writing if another runner has taken the session.
        """
        raise NotImplementedError

    @abstractmethod
    def set_labels_if_match(
        self,
        conversation_id: str,
        expected: dict[str, str | None],
        updates: dict[str, str],
        *,
        terminal_launch_args: list[str] | None = None,
        expected_terminal_launch_args: list[str] | None = None,
    ) -> bool:
        """Atomically upsert labels only while selected current values match.

        A ``None`` expected value means the label must be absent. Returns
        ``False`` when any expected value changed. When launch args are supplied,
        compare and commit those in the metadata database first. A later label
        conflict or failure can leave the args committed without updated labels.
        """
        ...

    @abstractmethod
    def delete_label(
        self,
        conversation_id: str,
        key: str,
    ) -> None:
        """
        Delete a single label key from a conversation.

        No-op if the label does not exist. Counterpart to
        :meth:`set_labels` for clearing one key.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param key: The label key to remove, e.g. ``"category"``.
        """
        ...

    def get_labels(self, conversation_id: str, keys: tuple[str, ...]) -> dict[str, str]:
        """
        Read only the named labels of a conversation.

        For callers that check a few fixed keys: the read is bounded by *keys*
        however many labels the conversation carries. This default loads the
        conversation; SQL stores override it to select just those rows.

        :param conversation_id: The conversation to read, e.g. ``"conv_abc123"``.
        :param keys: The exact label keys wanted, e.g.
            ``("omnigent.scheduled_task_run",)``.
        :returns: The labels among *keys* that are set, e.g.
            ``{"omnigent.scheduled_task_run": "run_abc"}``; empty for a missing
            conversation.
        """
        conversation = self.get_conversation(conversation_id)
        if conversation is None:
            return {}
        return {key: conversation.labels[key] for key in keys if key in conversation.labels}

    def replace_label_if(
        self,
        conversation_id: str,
        key: str,
        *,
        expected: str | None,
        value: str | None,
    ) -> bool:
        """
        Change one label only while it still holds *expected*.

        Lets a writer undo its own label without clobbering a later writer's.
        This default reads then writes, which is enough for stores without
        concurrent writers; SQL stores override it with one conditional write.

        :param conversation_id: The conversation to update.
        :param key: The label key, e.g. ``"omnigent.scheduled_task_run"``.
        :param expected: The value the label must still hold, or ``None`` for
            a label that must still be absent.
        :param value: The new value, or ``None`` to delete the label.
        :returns: Whether the label held *expected* and was changed.
        :raises ValueError: If *expected* and *value* are both ``None``.
        """
        if expected is None and value is None:
            raise ValueError("replace_label_if needs an expected value or a new value")
        conversation = self.get_conversation(conversation_id)
        if conversation is None or conversation.labels.get(key) != expected:
            return False
        if value is None:
            self.delete_label(conversation_id, key)
        else:
            self.set_labels(conversation_id, {key: value})
        return True

    def arm_loop(self, conversation_id: str, timer_id: str) -> str | None:
        """Record a loop and return the previous timer ID. Concurrent stores must serialize
        this change with supersession and stop on the same source.
        """
        if self.get_labels(conversation_id, (LOOP_TIMER_SUPERSEDED_LABEL_KEY,)):
            raise LoopSessionSupersededError
        return self.swap_label(conversation_id, LOOP_TIMER_LABEL_KEY, timer_id)

    def swap_label(self, conversation_id: str, key: str, value: str) -> str | None:
        """
        Set one label and return the value it replaced.

        Built on :meth:`replace_label_if`, so the returned value is the one the
        write actually replaced even while other writers change the label.

        :param conversation_id: The conversation to update.
        :param key: The label key, e.g. ``"omnigent.scheduled_task_run"``.
        :param value: The new value.
        :returns: The label's previous value, or ``None`` if it had none.
        :raises RuntimeError: If other writers kept changing the label.
        """
        for _ in range(_LABEL_SWAP_ATTEMPTS):
            previous = self.get_labels(conversation_id, (key,)).get(key)
            if self.replace_label_if(conversation_id, key, expected=previous, value=value):
                return previous
        raise RuntimeError(f"label {key!r} on {conversation_id!r} kept changing")

    def update_scheduled_run_label(
        self,
        conversation_id: str,
        run_id: str,
        *,
        action: Literal["begin", "commit", "rollback"],
    ) -> None:
        """Begin or settle a continued run's tentative session attribution.

        A rollback removes this attempt from the pending chain even if another
        attempt replaced it. A commit retains it as a valid predecessor once
        sending may have begun. Each operation must be atomic across replicas.
        """
        raise NotImplementedError

    def clear_scheduled_run_label(
        self, conversation_id: str, run_id: str, *, pending_run_finished: bool = False
    ) -> bool:
        """End a human's inherited attribution without clearing a newer dispatch.

        A pending dispatch is retained unless its run is terminal or its stamp
        has exceeded the scheduler's stale-run window.
        """
        raise NotImplementedError

    @abstractmethod
    def set_session_state(
        self,
        conversation_id: str,
        state: dict[str, Any],
        *,
        stored_document: str | None = None,
    ) -> None:
        """
        Persist the full session-state snapshot for a conversation.

        Replaces policy-visible state while preserving the internal Plan key
        in the existing conversation metadata JSON. Called by
        :meth:`PolicyEngine.apply_state_updates` after applying
        structured :class:`StateUpdate` operations to the hot
        cache.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param state: The complete session-state dict to persist.
            Serialized as JSON. Empty dict is stored as ``"{}"``.
        :param stored_document: The stored JSON *state* was derived from, from
            :attr:`PolicyTreeRead.state_document`. A hint that saves a read
            when the row still holds it; it never changes what is stored.
        """
        ...

    @abstractmethod
    def set_session_usage(
        self,
        conversation_id: str,
        usage: dict[str, Any],
        *,
        daily_cost: DailyCostDelta | None = None,
    ) -> None:
        """
        Persist the cumulative LLM token usage for a conversation.

        Overwrites the existing ``session_usage`` JSON column with
        the serialized *usage* dict. Called by
        :meth:`PolicyEngine.record_usage` after incrementing the
        in-memory counters.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param usage: The complete usage dict to persist, e.g.
            ``{"input_tokens": 1500, "output_tokens": 350,
            "total_tokens": 1850}``. May carry a nested ``"by_model"``
            sub-dict (per-model token/cost buckets), hence ``Any``.
        :param daily_cost: When set, also adds this increment to the
            user's daily rollup, as :meth:`add_daily_cost` would, in the
            same transaction: both land or neither does, with one commit.
        """
        ...

    def set_session_todos(
        self,
        conversation_id: str,
        todos: list[dict[str, Any]],
    ) -> SessionTodosUpdate | None:
        """Persist the Plan snapshot and return its update; missing metadata returns None."""
        raise NotImplementedError

    def add_new_sibling(
        self,
        source_id: str,
        session_id: str,
        *,
        user_id: str | None,
        move_existing: bool = False,
        fence_project: ProjectFence = False,
    ) -> None:
        """Join the source's family, detaching its oldest archived workers if full."""
        raise NotImplementedError

    def check_sibling_room(self, source_id: str) -> None:
        """Refuse a new sibling early when the source's family has no room for one.

        A fast path for creates: :meth:`add_new_sibling` decides admission under the
        family lock, so a store may leave this a no-op. It raises only the error that
        call would raise for a family that stays as it is now.
        """
        del source_id

    def set_session_nest(
        self,
        session_id: str,
        source_id: str | None,
        *,
        user_id: str | None,
        fence_project: ProjectFence = False,
    ) -> None:
        """Move one independent session into a nest, or detach it with ``None``."""
        raise NotImplementedError

    def archive_conversation_if_project(
        self,
        conversation_id: str,
        *,
        expected_project_id: str,
        return_transition: bool = False,
    ) -> bool | None:
        """Archive while the session still belongs to the expected project.

        By default return success. With ``return_transition``, return whether the
        locked row changed, or ``None`` when the session or project did not match.
        """
        raise NotImplementedError

    def get_session_family(self, session_id: str) -> list[Conversation]:
        """Return family members in stable creation order, including archived members."""
        raise NotImplementedError

    def get_session_families(
        self, family_ids: list[str], *, include_detail_blobs: bool = True
    ) -> dict[str, list[Conversation]]:
        """Batch-load bounded families in stable creation order, including archived members."""
        raise NotImplementedError

    def set_family_pin(self, session_id: str, value: str, *, user_id: str | None) -> None:
        """Pin a representative's family without changing individual session pins."""
        raise NotImplementedError

    def add_open_question(
        self,
        conversation_id: str,
        question_id: str,
        event: dict[str, Any],
    ) -> bool:
        """
        Store an open ``sys_ask_user_question`` card so it outlives a server restart.

        :param conversation_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :param event: The card's ``response.elicitation_request`` event dict.
        :returns: ``False`` when the session's metadata row no longer exists.
        :raises OpenQuestionLimitError: The session already holds
            :data:`MAX_OPEN_QUESTIONS` of its own open questions. An ancestor's
            copy of a sub-agent's card (``params.target_session_id`` set) is
            always stored.
        """
        raise NotImplementedError

    def remove_open_question(self, conversation_id: str, question_id: str) -> bool:
        """
        Forget a stored question card once it is answered; unknown ids are a no-op.

        :param conversation_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :returns: ``False`` when the session's metadata row no longer exists.
        """
        raise NotImplementedError

    def add_question_answer(
        self,
        conversation_id: str,
        question_id: str,
        answer: dict[str, Any],
    ) -> bool:
        """
        Store a question card's answer so ``sys_read_answer`` outlives a server restart.

        Past :data:`MAX_QUESTION_ANSWERS` the session's oldest answer is dropped.

        :param conversation_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :param answer: JSON fields of the answer, e.g. ``{"action": "accept"}``.
        :returns: ``False`` when the session's metadata row no longer exists.
        """
        raise NotImplementedError

    def remove_question_answer(self, conversation_id: str, question_id: str) -> bool:
        """
        Forget a stored answer that never reached the session; unknown ids are a no-op.

        :param conversation_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :returns: ``False`` when the session's metadata row no longer exists.
        """
        raise NotImplementedError

    def get_question_answer(self, conversation_id: str, question_id: str) -> dict[str, Any] | None:
        """
        Read the stored answer to a card that ``conversation_id`` asked.

        :param conversation_id: Session that asked, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :returns: The fields given to :meth:`add_question_answer`, or ``None``.
        """
        raise NotImplementedError

    def save_scheduled_task_proposal(
        self,
        conversation_id: str,
        question_id: str,
        proposal: dict[str, Any] | None,
        *,
        expected_status: str | None = None,
    ) -> bool:
        """
        Store, replace or drop the scheduled-task proposal a question card asks about.

        :param conversation_id: Session that proposed it, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :param proposal: JSON fields with a ``status``, or ``None`` to drop it.
        :param expected_status: Write only while the stored proposal has this status, so
            of two concurrent decisions one wins.
        :returns: ``False`` when nothing was written.
        """
        raise NotImplementedError

    def get_scheduled_task_proposal(
        self, conversation_id: str, question_id: str
    ) -> dict[str, Any] | None:
        """
        Read the proposal behind a question card that ``conversation_id`` posted.

        :param conversation_id: Session that proposed it, e.g. ``"conv_abc123"``.
        :param question_id: The card's id, e.g. ``"question_0f3a..."``.
        :returns: The stored fields, or ``None``.
        """
        raise NotImplementedError

    @abstractmethod
    def set_conversation_project(
        self,
        conversation_id: str,
        project_id: str | None,
        *,
        fence_project: ProjectFence = False,
    ) -> bool:
        """
        File a conversation into a first-class project (or unfile it).

        Sets ``omnigent_conversation_metadata.project_id``; ``None`` unfiles
        the session.

        :param conversation_id: The conversation to update, e.g. ``"conv_abc"``.
        :param project_id: The project id to file under, or ``None`` to unfile.
        :returns: ``True`` if a metadata row was updated; ``False`` if the
            conversation has no metadata row.
        """

    @abstractmethod
    def increment_session_usage(
        self,
        conversation_id: str,
        delta: dict[str, Any],
    ) -> dict[str, Any]:
        """
        Atomically apply a usage delta to a conversation's ``session_usage``.

        Reads the current JSON, applies *delta* (adding each key's value to the
        existing value, with ``by_model`` merged recursively), and writes back —
        all within a single database transaction. Concurrent writers are
        serialised via dialect-appropriate locking: ``SELECT FOR UPDATE`` on
        PostgreSQL / MySQL / MariaDB; ``BEGIN IMMEDIATE`` (write lock before
        the first read) on SQLite, which avoids ``SQLITE_BUSY_SNAPSHOT`` that
        a plain deferred ``SELECT``-then-``UPDATE`` would raise under concurrent
        writers. This prevents the read-modify-write
        race that caused concurrent relay completions to silently drop each
        other's cost / token deltas (#9).

        *delta* uses the same key layout as ``session_usage``:
        - flat numeric keys (``"input_tokens"``, ``"total_cost_usd"``, …) are
          added to the existing value (``0`` when absent).
        - ``"by_model"`` is a nested dict ``{model_id: {sub_key: value}}``; each
          model's sub-keys are added independently, creating the bucket on first
          use.

        :param conversation_id: The conversation to update,
            e.g. ``"conv_abc123"``.
        :param delta: Usage increments to apply, e.g.
            ``{"input_tokens": 1000, "total_cost_usd": 0.05,
            "by_model": {"claude-sonnet-4-6": {"input_tokens": 1000,
            "total_cost_usd": 0.05}}}``.
        :returns: The updated ``session_usage`` dict after the increment.
        """
        ...

    def record_child_usage(
        self,
        conversation_id: str,
        key: str,
        entry: dict[str, Any],
        *,
        max_entries: int,
    ) -> bool | None:
        """
        Record one child CLI run's usage under a session, once per *key*.

        Stores *entry* at ``session_usage["child_usage"][key]``, apart from the
        session's own counters and ``by_model`` rows (it is never summed into
        them). A repeated *key* replaces its entry, so one run counts once
        however often it is posted. The read-modify-write runs in one
        transaction, like :meth:`increment_session_usage`.

        :param conversation_id: The parent session, e.g. ``"conv_abc123"``.
        :param key: The child run's idempotency key, e.g. ``"run-7"``.
        :param entry: The JSON-serializable usage entry to store.
        :param max_entries: Most distinct keys kept per session; a new key past
            it is refused.
        :returns: ``True`` when *key* already had an entry (now replaced),
            ``False`` when it is new, ``None`` when the session is missing or
            holds *max_entries* other keys.
        """
        raise NotImplementedError

    @abstractmethod
    def add_daily_cost(self, user_id: str, day_utc: str, delta_usd: float) -> None:
        """
        Atomically add *delta_usd* to a user's spend for one UTC day.

        UPSERTs the ``user_daily_cost`` row keyed by
        ``(user_id, day_utc)``: inserts ``delta_usd`` when no row
        exists, otherwise increments the existing ``cost_usd`` by
        ``delta_usd`` in a single atomic statement (no
        read-modify-write, so concurrent turns and replicas don't lose
        updates). Records every priced turn and powers per-user daily
        budget reads, including sessions without a budget policy.

        :param user_id: The user the cost is attributed to (the session
            creator), e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :param delta_usd: USD amount to add. A no-op when ``<= 0`` so a
            zero-cost turn (e.g. pricing unavailable) never creates a
            row.
        """
        ...

    @abstractmethod
    def get_daily_cost(self, user_id: str, day_utc: str) -> float:
        """
        Return a user's accumulated LLM spend for one UTC day.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: The accumulated ``cost_usd`` for that
            ``(user_id, day_utc)``, or ``0.0`` when no row exists.
        """
        ...

    @abstractmethod
    def sum_daily_cost(self, user_id: str, since_day_utc: str) -> float:
        """
        Sum a user's LLM spend over all UTC days ``>= since_day_utc``.

        Backs the ``omni usage`` rolling-window summary: the daily rollup
        is time-attributed per calendar day, so summing the days in a
        window gives spend that actually happened in that window (a
        weeks-old session touched today no longer dumps its whole cost
        into "today"). Day strings sort lexicographically because they are
        zero-padded ``"YYYY-MM-DD"``, so the ``>=`` range works as a plain
        string comparison.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as an ISO date
            string ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: The summed ``cost_usd`` across matching days, or ``0.0``
            when no rows fall in the range.
        """
        ...

    @abstractmethod
    def list_daily_costs(self, user_id: str, since_day_utc: str) -> list[tuple[str, float]]:
        """
        Return per-day cost rows for a user from ``since_day_utc`` onward.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as ``"YYYY-MM-DD"``.
        :returns: List of ``(day_utc, cost_usd)`` tuples, ascending by day.
            Days with no spend are omitted.
        """
        ...

    @abstractmethod
    def get_daily_cost_state(self, user_id: str, day_utc: str) -> dict[str, float]:
        """
        Return a user's daily cost rollup state for one UTC day.

        Reads both the accumulated spend and the highest soft
        checkpoint already approved that day, in one lookup — what the
        per-user daily cost-budget policy needs.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param day_utc: UTC calendar day as an ISO date string
            ``"YYYY-MM-DD"``, e.g. ``"2026-06-05"``.
        :returns: ``{"cost_usd": <float>, "ask_approved_usd": <float>}``;
            both ``0.0`` when no row exists for ``(user_id, day_utc)``.
        """
        ...

    @abstractmethod
    def set_daily_ask_approved(self, user_id: str, day_utc: str, ask_approved_usd: float) -> None:
        """
        Record the highest approved soft checkpoint for a user+day.

        Sets ``ask_approved_usd`` without altering ``cost_usd`` (insert
        with ``cost_usd = 0`` when no row exists, else update only the
        approval field). Called when a per-user daily cost-budget ASK is
        approved, so an approved checkpoint does not re-prompt that user
        again the same day — including from other sessions.

        :param user_id: The user the approval is for, e.g.
            ``"alice@example.com"``.
        :param day_utc: UTC calendar day as ``"YYYY-MM-DD"``, e.g.
            ``"2026-06-05"``.
        :param ask_approved_usd: The crossed checkpoint value (USD) the
            user approved continuing past, e.g. ``0.05``.
        """
        ...

    @abstractmethod
    def list_daily_cost_states(
        self,
        user_id: str,
        since_day_utc: str,
    ) -> list[DailyCostState]:
        """
        Return daily cost states for a user from since_day_utc onward.

        Reads the full state (cost_usd, ask_approved_usd, day_utc) for
        each day with recorded cost >= since_day_utc. Used by both daily
        and period-based cost-budget policies.

        :param user_id: The user to read, e.g. ``"alice@example.com"``.
        :param since_day_utc: Inclusive lower-bound UTC day as ``"YYYY-MM-DD"``.
        :returns: List of :class:`DailyCostState` dicts. Days with no spend
            are omitted. Sorted ascending by day_utc.
        """
        ...

    @abstractmethod
    def get_session_owner(self, conversation_id: str, *, owner_only: bool = False) -> str | None:
        """
        Return the highest-privilege non-public grantee of a session.

        By default, lower-level grants are a fallback when no owner grant exists,
        preserving cost attribution for shared sessions. Use ``owner_only=True``
        for ownership checks; sharing alone does not establish ownership.

        :param conversation_id: The session to look up, e.g. ``"conv_abc123"``.
        :param owner_only: Require an explicit owner-level grant.
        :returns: The grantee's user id, or ``None`` if no qualifying grant exists.
        """
        ...

    @abstractmethod
    def get_session_owner_bounded(
        self,
        conversation_id: str,
        *,
        include_grants: bool = False,
        cursor_viewer: str | None = None,
    ) -> BoundedSessionOwner:
        """Read bounded owner grants and an optional cursor decision using database collation.

        ``include_grants`` opts into an ordered snapshot and the optional
        ``cursor_viewer`` decision. An indeterminate decision requires a point
        read beyond the prefix. The default preserves the owner-only statement.
        """
        ...

    @abstractmethod
    def get_session_owner_authority(
        self, conversation_id: str, *, owner_only: bool = False
    ) -> "AccountAuthority | None":
        """Capture the session owner's username and registration in one read.

        Session-attributed writes must retain this snapshot in a target account
        scope until the write validates it under the account lock. A null
        generation represents an external identity, not a future registration.
        """
        ...

    @abstractmethod
    def set_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        launch_binding: Conversation | None = None,
    ) -> bool:
        """
        Atomically pin ``conversations.runner_id`` only if currently NULL.

        Implemented as ``UPDATE ... WHERE id = :id AND runner_id IS NULL``
        so concurrent binders race safely: exactly one transitions the
        row from NULL → ``runner_id`` and gets ``True``; others (or an
        already-bound / missing row) get ``False``. Closes the TOCTOU on
        host-launch binding (see ``resolve_host_launch``).

        :param conversation_id: Conversation to pin, e.g.
            ``"conv_abc123"``.
        :param runner_id: Runner id to bind to, e.g.
            ``"runner_abc123"``.
        :param launch_binding: The session as its launch read it. While Factory guards its
            project, the session must still be filed there; an owner's archive since then
            binds, while cleanup's archive or completion certificate refuses.
        :returns: ``True`` if this call won the bind (NULL → runner_id);
            ``False`` if already bound or the row doesn't exist.
        :raises CleanupArchivedLaunchError: If project cleanup archived the session.
        """
        ...

    @abstractmethod
    def touch_runner_liveness(
        self, runner_ids: list[str], now: int, *, force: bool = False
    ) -> None:
        """
        Stamp ``runner_last_seen`` for every session bound to these runners.

        Called by the replica holding the runner tunnels (on connect and
        on a periodic sweep of the live registry) so any replica can
        derive ``runner_online`` from freshness. One bulk ``UPDATE``;
        must NOT bump ``updated_at`` (it drives sidebar ordering).

        :param runner_ids: Runner ids with a live tunnel,
            e.g. ``["runner_token_abc123"]``. Empty is a no-op.
        :param now: Epoch seconds to stamp.
        :param force: When ``True``, bypass per-runner write debouncing.
        """
        ...

    @abstractmethod
    def clear_runner_liveness(self, runner_id: str, not_after: int | None = None) -> None:
        """
        Clear ``runner_last_seen`` for every session bound to a runner.

        Called on a graceful tunnel disconnect so the sidebar flips
        offline immediately instead of waiting out
        :data:`RUNNER_LIVENESS_TTL_S`. Must NOT bump ``updated_at``.

        :param runner_id: The disconnected runner's id.
        :param not_after: When given, only clear a row whose
            ``runner_last_seen`` is ``NULL`` or ``<= not_after`` — the
            runner may have re-tunnelled to another replica, which
            stamps a newer value this clear must not erase. ``None``
            clears unconditionally (the pre-cross-replica behavior).
        """
        ...

    @abstractmethod
    def set_session_live_status(self, conversation_id: str, status: str) -> None:
        """
        Persist the relay-observed turn status for one session.

        Written by the replica whose SSE relay observed the transition
        (idle/running/waiting/failed) so any replica's session list can
        serve it. Must NOT bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param status: One of ``enum_codecs.SESSION_LIVE_STATUS``.
        """
        ...

    @abstractmethod
    def settle_intentionally_stopped_session(self, conversation_id: str, runner_id: str) -> bool:
        """Set idle only while this runner still owns a non-failed session.

        Match the current runner binding in the update, without changing labels
        or ``updated_at``. A failed status must survive teardown reconciliation.

        :param conversation_id: Session whose runner was intentionally stopped.
        :param runner_id: The stopped runner, which may have been replaced.
        :returns: Whether the conditional update matched the session.
        """
        ...

    @abstractmethod
    def settle_orphaned_live_status(self, conversation_id: str, stale_before: int) -> bool:
        """Atomically settle a stale running session to idle.

        The update must require a bound runner, ``running``/``waiting`` live
        status, and a missing or older ``runner_last_seen`` stamp. It must not
        bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param stale_before: Runner stamps at or after this epoch are fresh.
        :returns: Whether this call performed the transition.
        """
        ...

    @abstractmethod
    def set_pending_elicitation_count(self, conversation_id: str, count: int) -> None:
        """
        Persist the outstanding elicitation count for one session.

        Written on every pending-elicitation publish/resolve so any
        replica's session list shows parked approvals. Must NOT bump
        ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param count: Outstanding elicitations, ``>= 0``.
        """
        ...

    @abstractmethod
    def set_background_work_running(
        self,
        conversation_id: str,
        running: bool,
        *,
        runner_id: str | None = None,
        unseen_since: int | None = None,
        reported_at: int | None = None,
        lost_at: int | None = None,
    ) -> None:
        """
        Persist whether a session's background shells outlive its ended turn.

        Every replica's session list reads this value to show the session as
        working. Must NOT bump ``updated_at``. Changing or clearing the
        session's runner resets it.

        :param conversation_id: Session/conversation identifier.
        :param running: ``True`` while a background shell outlives the turn.
        :param runner_id: When set, write only while the session is still bound
            to this runner, so clearing a departed runner's flag cannot erase a
            replacement runner's report.
        :param unseen_since: When set, write only while ``runner_last_seen`` is
            NULL or earlier than this epoch second, so a runner that reconnected
            keeps its report.
        :param reported_at: When the runner decided *running*, in its epoch
            nanoseconds. When set, write only if no newer report is stored, and
            store it with the value.
        :param lost_at: Epoch seconds. When set, and the flag this write
            replaces was ``True``, record it as ``background_work_lost_at``: the
            runner holding that work went away with it.
        """
        ...

    @abstractmethod
    def clear_background_work_lost(self, conversation_id: str, lost_at: int | None) -> None:
        """
        Clear ``background_work_lost_at`` once the session was told, or kept its work.

        Must NOT bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param lost_at: Clear only while this loss is the stored one, so a newer
            loss stays flagged; ``None`` clears whatever is stored.
        """
        ...

    @abstractmethod
    def set_blocked_on(self, conversation_id: str, blocked_on: str | None) -> None:
        """
        Persist why a running session's agent is parked on a terminal prompt.

        Written by the replica that published the session's last status edge
        so any replica's session list can show it as needing input. Must NOT
        bump ``updated_at``.

        :param conversation_id: Session/conversation identifier.
        :param blocked_on: The reason, at most 128 characters, e.g.
            ``"permission prompt"``, or ``None`` when not parked.
        """
        ...

    @abstractmethod
    def replace_runner_id(
        self,
        conversation_id: str,
        runner_id: str,
        *,
        expected_runner_id: str | None = None,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Replace ``conversations.runner_id`` for a conversation.

        Atomic last-write-wins write. Public session binding routes
        validate session-scoped agent ownership before calling this
        method; internal sub-agent code also uses it to keep child
        conversations on the parent's current runner.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param runner_id: Runner identifier to bind to,
            e.g. ``"runner_abc123"``. Online-ness is validated
            by the route before calling the store.
        :param expected_runner_id: Update only while the old binding matches; otherwise
            return the current conversation unchanged. None means unconditional.
        :param expected_binding: Require its runner and host to match the current binding.
            A mismatch raises ValueError before any write.
        :param expected_runner: Require its runner (``None`` included) to still be the
            current one, whatever the host is now. A mismatch raises ValueError
            before any write.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def clear_runner_id(
        self,
        conversation_id: str,
        *,
        expected_binding: Conversation | None = None,
        expected_runner: Conversation | None = None,
    ) -> Conversation:
        """
        Null out ``conversations.runner_id``.

        Counterpart to :meth:`replace_runner_id` when detaching a session.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_binding: Require its runner and host to match the current binding.
            A mismatch raises ValueError before any write.
        :param expected_runner: Require its runner (``None`` included) to still be
            the current one, whatever the host is now. A mismatch raises
            ValueError before any write.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    def has_runner_dependents(self, session_id: str) -> bool:
        """Side chats and children can use the runner without a host binding."""
        return bool(
            self.list_side_chat_ids(session_id, limit=1)
            or self.list_child_conversation_ids_page(session_id, limit=1)
        )

    def handoff_archived_host(
        self,
        previous: Conversation,
        successor: Conversation,
        host: "Host",
        *,
        reuse: bool,
        to_stored: Callable[[str], str | None] | None = None,
        locally_busy: Callable[[Conversation], bool] | None = None,
    ) -> bool:
        """Move an exclusive host to the successor or detach it after another host bound."""
        del previous, successor, host, reuse, to_stored, locally_busy
        return False

    @abstractmethod
    def clear_host_binding(
        self,
        conversation_id: str,
        *,
        expected_host_id: str | None = None,
        expected_sandbox_id: str | None = None,
        expected_runner_id: str | None = None,
        keep_runner: bool = False,
        clear_profile: bool = False,
        return_conversation: bool = True,
    ) -> Conversation | None:
        """
        Revert a session to fully unbound: NULL ``host_id``,
        ``workspace``, ``git_branch``, and ``runner_id`` together.

        Used to undo a failed per-session bind (``POST
        /v1/hosts/{id}/runners``) after the runner was atomically
        bound and the binding fields persisted, but the launch
        failed and any worktree was rolled back. Clearing all four
        fields in one transaction keeps the row consistent with the
        host's actual state (no runner, no worktree) and lets a later
        rebind start from a clean slate. Nulling ``host_id`` and
        ``workspace`` together never violates
        ``ck_conversations_workspace_required_for_host`` (workspace
        is only required while ``host_id`` is set).

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param expected_host_id: When supplied, clear only if the current host
            still matches this identity; otherwise leave every binding field unchanged.
        :param expected_runner_id: When supplied, clear only if the current
            runner is still this one; otherwise leave every binding field unchanged.
        :param keep_runner: Leave ``runner_id`` in place and clear only the
            host fields, e.g. so a move keeps its claim while it detaches.
        :param clear_profile: Allow detaching a profiled session from a live host.
            When false, that binding is left unchanged. Accepted profile labels are retained.
        :param return_conversation: Set to false to skip loading the result and its labels.
        :returns: The current :class:`Conversation` if requested, otherwise ``None``.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        """
        ...

    @abstractmethod
    def list_runner_session_statuses(
        self, runner_id: str, *, after: str | None = None, limit: int = 200
    ) -> list[tuple[str, str | None]]:
        """Read a bounded page of session IDs and live statuses for runner teardown.

        Include archived sessions. Read bindings consistently with runner writes,
        in ascending session-ID order; use the last ID as the next page's cursor.
        A short page ends iteration. Do not hydrate conversation content or labels.

        :param runner_id: The runner being stopped.
        :param after: Exclusive session-ID cursor, or ``None`` for the first page.
        :param limit: Maximum number of rows, between 1 and 1000.
        :returns: ``(session_id, live_status)`` pairs; status can be unknown (``None``).
        """
        ...

    def accept_sandbox_profile(self, conversation_id: str, snapshot: dict[str, Any]) -> None:
        """Accept an immutable provider reference using protected session labels."""
        raise NotImplementedError

    def can_bind_profile_host(self, conversation_id: str, host_id: str) -> bool:
        """Check the session's existing host affinity."""
        raise NotImplementedError

    def get_runner_host_ids(self, runner_id: str) -> list[str]:
        """Find up to two hosts in one bounded snapshot of the existing runner index."""
        raise NotImplementedError

    def touch_profile_runner_liveness(self, runner_id: str, now: int) -> None:
        """Fence profile reconnects with a bounded write; reject overflow before stamping."""
        raise NotImplementedError

    def reassign_runner_with_host(
        self,
        conversation_id: str,
        host_id: str,
        runner_id: str | None,
        *,
        expected_runner_id: str | None,
        keep_hostless: bool = False,
        profile_snapshot: dict[str, Any] | None = None,
        launch_binding: Conversation | None = None,
    ) -> None:
        """Rotate a runner after accepting its profile, preserving its last host link."""
        raise NotImplementedError

    def get_profile_host_binding(self, conversation_id: str) -> ProfileHostBinding:
        """Read host metadata and canonical profile labels by their complete unique keys."""
        raise NotImplementedError

    def get_profile_labels(self, conversation_ids: list[str]) -> dict[str, dict[str, str]]:
        """Read many sessions' canonical profile labels in one query; unlabeled ones are absent."""
        raise NotImplementedError

    def bind_profiled_host(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str,
        snapshot: dict[str, Any],
        *,
        runner_id: str | None = None,
        git_branch: str | None = None,
        expected_binding: ProfileHostBinding | None = None,
        replace_stale_runner: bool = False,
        expected_runner_id: str | None = None,
        expected_host_id: str | None = None,
        launch_binding: Conversation | None = None,
    ) -> ProfileHostBinding:
        """
        Bind host/profile; stale replacement requires the expected binding on the same host.

        :param expected_runner_id: Bind only while the session's runner is still this
            one (a sandbox launch's claim) and it has no other host, even a deleted one.
        :param expected_host_id: Preserve a concurrent move by checking the locked host binding.
        :raises ValueError: If the binding no longer matches what the caller expected.
        """
        raise NotImplementedError

    def rollback_profiled_host(
        self,
        previous: ProfileHostBinding,
        *,
        expected_host_id: str,
        expected_runner_id: str,
    ) -> bool:
        """Restore the pre-launch state only while this attempt owns the binding."""
        raise NotImplementedError

    def rollback_runner_reassignment(
        self,
        previous: Conversation,
        *,
        expected_runner_id: str,
        expected_host_id: str | None,
    ) -> bool:
        """Restore a failed profile rotation unless its binding changed or is authoritative."""
        raise NotImplementedError

    def list_spawn_tree(self, root_conversation_id: str, *, limit: int) -> PagedList[Conversation]:
        """Read one spawn tree in a single bounded read, to rebuild its hierarchy.

        Returns up to *limit* conversations of the tree rooted at
        *root_conversation_id*: the root and sub-agents at every depth,
        archived included. They are ordered newest first, with timestamp ties
        broken the way :meth:`list_conversations` breaks them, so each
        parent's children appear in the order a one-level listing returns
        them. ``has_more`` means the tree holds more than *limit* rows.

        The default reads in id order (``sort_by="id"``, the root index's
        order in SQL stores, so *limit* bounds the rows examined) and breaks
        ties by id.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :returns: The tree's conversations in listing order.
        """
        page = self.list_conversations(
            limit=limit,
            kind=None,
            include_archived=True,
            root_conversation_id=root_conversation_id,
            order="asc",
            sort_by="id",
        )
        rows = sorted(page.data, key=lambda c: (c.created_at, c.id), reverse=True)
        return PagedList(
            data=rows,
            first_id=rows[0].id if rows else None,
            last_id=rows[-1].id if rows else None,
            has_more=page.has_more,
        )

    def list_spawn_tree_usage(
        self, root_conversation_id: str, *, limit: int, after: str | None = None
    ) -> PagedList[SpawnTreeUsage]:
        """Read one spawn tree's hierarchy and usage in a single bounded read.

        Like :meth:`list_spawn_tree` but without labels or other row data, so
        *limit* bounds all the work. ``has_more`` means the tree holds more
        than *limit* rows; rows come in id order.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum conversations to return.
        :param after: Optional continuation cursor (the previous page's ``last_id``).
        :returns: The tree's members with their parent and own usage.
        """
        page = self.list_conversations(
            limit=limit,
            after=after,
            kind=None,
            include_archived=True,
            root_conversation_id=root_conversation_id,
            order="asc",
            sort_by="id",
        )
        return PagedList(
            data=[
                SpawnTreeUsage(c.id, c.parent_conversation_id, c.session_usage) for c in page.data
            ],
            first_id=page.first_id,
            last_id=page.last_id,
            has_more=page.has_more,
        )

    def read_policy_tree(
        self, conversation_id: str, root_conversation_id: str, *, limit: int
    ) -> PolicyTreeRead | None:
        """
        Read what one policy decision needs in a single database statement.

        :param conversation_id: The session being evaluated.
        :param root_conversation_id: The root its tree is expected to have.
        :param limit: The largest tree to read this way.
        :returns: ``None`` when the store can't, the tree is larger than *limit*,
            or the session doesn't exist; the caller then reads step by step.
        """
        del conversation_id, root_conversation_id, limit
        return None

    @abstractmethod
    def list_runner_bound_session_ids(self, *, live_since: int | None) -> list[str]:
        """
        List the sessions bound to a runner.

        :param live_since: Keep only runners with a ``runner_last_seen`` stamp at
            or after this epoch second on any of their sessions, so a session
            bound since the last stamp is included. ``None`` lists every
            bound session.
        :returns: Session ids.
        """
        ...

    def list_spawn_tree_for_policy_page(
        self,
        root_conversation_id: str,  # noqa: ARG002 — default hook; backends override it
        *,
        full_row_ids: frozenset[str],  # noqa: ARG002
        limit: int,  # noqa: ARG002
        after: str | None = None,  # noqa: ARG002
    ) -> PagedList[Conversation | SpawnTreeUsage] | None:
        """
        Read one page of a spawn tree for building a policy engine.

        The engine takes labels, session state and the model override from the
        evaluated conversation and its tree root, and only each other member's
        place in the tree and usage. So members whose id is in *full_row_ids*
        come back as full :class:`Conversation` rows, and every other member as a
        :class:`SpawnTreeUsage`. Pages must hold exactly the members
        :meth:`list_conversations` returns for ``root_conversation_id`` with
        ``kind=None`` and ``include_archived=True``, as the same caller sees them:
        the engine reads in the caller's request context, so a store whose reads
        depend on the caller applies that caller here too.

        :param root_conversation_id: Root of the spawn tree.
        :param full_row_ids: Members to return as full rows, e.g. the evaluated
            conversation and the tree root.
        :param limit: Maximum members to return.
        :param after: Id of the previous page's last member, or ``None``.
        :returns: A page of members in a stable order, its ``last_id`` the cursor
            for the next page; or ``None`` when the store has no such read, and the
            engine lists full rows with :meth:`list_conversations`. The default
            returns ``None``.
        :raises StaleCursorError: If the store's cursor can go stale and *after* is
            no longer in the tree; the engine then restarts the walk.
        """
        return None

    def list_spawn_tree_usage_page(
        self,
        root_conversation_id: str,  # noqa: ARG002 — default hook; backends override it
        *,
        limit: int,  # noqa: ARG002
        after: str | None = None,  # noqa: ARG002
    ) -> PagedList[SpawnTreeUsage] | None:
        """
        Read one page of a spawn tree's hierarchy and usage for the usage roll-up.

        The roll-up sums the whole tree, so unlike :meth:`list_spawn_tree_usage`
        this pages rather than capping. It serves callers that have already
        authorized the session whose subtree they sum, so members are returned
        without per-member access checks, though still only from the current
        workspace, like every other read. Pages must cover every member the
        full-row listing returns, archived sessions and every kind included, or
        the roll-up undercounts. A store whose listing does per-member work the
        sums don't need (hydrating payloads, checking access) overrides this to
        read ids, parents and usage alone.

        :param root_conversation_id: Root of the spawn tree.
        :param limit: Maximum members to return.
        :param after: Id of the previous page's last member, or ``None``.
        :returns: A page of members in a stable order, or ``None`` when the
            store has no such read for this tree; the roll-up then lists full
            rows with :meth:`list_conversations`. The default returns ``None``.
        :raises StaleCursorError: If *after* is no longer in the tree.
        """
        return None

    def list_host_ids_for_runner(self, runner_id: str) -> set[str]:
        """
        Return the distinct host ids of the sessions bound to *runner_id*.

        Stores should override this with a metadata-only read; the default
        loads the bound sessions without labels.

        :param runner_id: Runner identifier, e.g. ``"runner_token_a1b2c3d4..."``.
        :returns: Host ids, e.g. ``{"host_a1b2c3d4..."}``; empty when none is bound.
        """
        return {
            conversation.host_id
            for conversation in self.list_conversations_by_runner_id(runner_id, label_keys=())
            if conversation.host_id
        }

    @abstractmethod
    def list_conversations_by_runner_id(
        self,
        runner_id: str,
        *,
        limit: int | None = None,
        after: str | None = None,
        label_keys: tuple[str, ...] | None = None,
    ) -> list[Conversation]:
        """
        Return the conversations bound to the given ``runner_id``.

        Used by the runner tunnel's connect/disconnect callbacks to
        find the sessions pinned to a specific runner. Implementations
        must be read-after-write consistent with ``set_runner_id`` /
        ``replace_runner_id``: the connect callback fires seconds after
        a session is bound, so an eventually-consistent source (e.g. a
        search index) misses just-created sessions and the runner's
        claude-native terminal bootstrap silently never fires.

        :param runner_id: Runner identifier, e.g.
            ``"runner_token_a1b2c3d4..."``.
        :param limit: The maximum number of conversations to return, taking the first
            ones by id, in id order, e.g. ``51``. ``None`` returns all of them.
        :param after: Exclusive session-id cursor for bounded recovery scans.
        :param label_keys: Exact label keys to hydrate; ``None`` loads all labels.
        :returns: List of :class:`Conversation` entities with
            ``runner_id`` matching the given value.
        """
        ...

    @abstractmethod
    def set_host_id(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str | None = None,
        git_branch: str | None = None,
        *,
        expected_runner_id: str | None = None,
        expected_host_id: str | None = None,
    ) -> Conversation:
        """
        Set the host that launched (or should launch) the runner.

        Used when the server asks a host to spawn a runner for
        an existing session. Last-write-wins semantics (like
        :meth:`replace_runner_id`) unless an expected runner or host is set.

        Runner/host binding is live state, not conversation activity, so
        this must NOT bump ``updated_at`` (it drives sidebar ordering
        and the unread dot).

        :param conversation_id: Session/conversation identifier,
            e.g. ``"conv_abc123"``.
        :param host_id: Host identifier, e.g.
            ``"host_a1b2c3d4..."``.
        :param workspace: Optional canonical absolute workspace
            path to set together with ``host_id``, e.g.
            ``"/Users/corey/projects/myapp"``. Required when the
            existing row has ``workspace=NULL`` (DB constraint
            ``ck_conversations_workspace_required_for_host``).
            ``None`` leaves the workspace untouched.
        :param git_branch: Optional git branch checked out in a
            server-created worktree, e.g. ``"feature/login"``. Set
            when binding an existing session to a freshly created
            worktree (the fork resume path). ``None`` preserves the
            branch on the same host/workspace, but clears it when
            the host or an explicitly supplied workspace changes.
        :param expected_runner_id: Bind only while the session's runner is
            still this one and it has no other host, checked atomically with
            the write, e.g. the claim a move holds on the session.
        :param expected_host_id: Preserve a concurrent move by checking the locked host binding.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        :raises ValueError: If an expected runner or host no longer matches the binding.
        """
        ...

    @abstractmethod
    def set_external_session_id(
        self,
        conversation_id: str,
        value: str,
    ) -> Conversation:
        """
        Set the runtime-native session id this conversation wraps.

        Captured by the wrapper bridge from the underlying runtime
        (Claude Code's session uuid today; Codex / Pi tomorrow) and
        recorded once per conversation so ``--resume`` can recover
        the external session's prior transcript on a fresh runner.

        Idempotent: setting the same value as the existing one is a
        no-op (the wrapper bridge may observe the value across
        multiple hook events). Setting a different value when the
        field is already populated raises ``ValueError`` —
        wrappers should observe exactly one runtime-native session
        id per conversation, and a divergent write signals a bug
        worth surfacing loudly rather than silently overwriting.

        :param conversation_id: Conversation to update, e.g.
            ``"conv_abc123"``.
        :param value: Runtime-native session id captured by the
            wrapper bridge, e.g. a Claude Code session uuid
            ``"a1b2c3d4-..."``.
        :returns: The updated :class:`Conversation`.
        :raises ConversationNotFoundError: If no conversation row
            with ``conversation_id`` exists.
        :raises ValueError: If
            ``conversation.external_session_id`` is already set
            to a different value.
        """
        ...

    @abstractmethod
    def create_session_with_agent(
        self,
        *,
        agent_id: str,
        agent_name: str,
        agent_bundle_location: str,
        agent_description: str | None,
        title: str | None = None,
        labels: dict[str, str] | None = None,
        reasoning_effort: str | None = None,
        model_override: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        terminal_launch_args: list[str] | None = None,
        parent_conversation_id: str | None = None,
        runner_id: str | None = None,
        project_id: str | None = None,
        host_id: str | None = None,
        inference_snapshot: dict[str, Any] | None = None,
        created_by: str | None = None,
        initial_subscription: tuple[str, int | None] | None = None,
        fence_project: ProjectFence = False,
    ) -> CreatedSession:
        """
        Atomically create a session and its session-scoped agent.

        The conversation row and agent row are written in one
        database transaction. If either insert or any label write
        fails, none of the database rows are committed.

        :param agent_id: Pre-generated agent id, e.g.
            ``"ag_abc123"``.
        :param agent_name: Human-readable agent name from the
            uploaded spec, e.g. ``"code-assistant"``.
        :param agent_bundle_location: Artifact-store key for the
            uploaded bundle, e.g. ``"ag_abc123/a1b2c3d4"``.
        :param agent_description: Optional spec description.
            ``None`` when the spec omits it.
        :param title: Optional session title, e.g.
            ``"debugging auth flow"``.
        :param labels: Optional initial guardrails labels,
            e.g. ``{"env": "test"}``. ``None`` writes no labels.
        :param reasoning_effort: Optional per-session
            reasoning-effort hint, e.g. ``"high"``. ``None``
            means use the agent default.
        :param workspace: Optional starting cwd to record on the
            session, e.g. ``"/Users/corey/projects/myapp"``.
            ``None`` leaves the column NULL.
        :param git_branch: Optional branch associated with ``workspace``.
        :param terminal_launch_args: Optional pass-through CLI args
            for a native terminal wrapper (claude / codex), e.g.
            ``["--dangerously-skip-permissions"]``. ``None`` leaves
            the column NULL.
        :param parent_conversation_id: Optional parent conversation
            id, e.g. ``"conv_parent1"``. When set, the new session
            is a sub-agent child of that conversation
            (``kind="sub_agent"``) and inherits its spawn-tree root.
            ``None`` creates a top-level session.
        :param runner_id: Optional runner binding to persist at
            creation time, e.g. ``"runner_abc123"``. Child sessions
            inherit the parent's binding through this field.
        :param host_id: Optional external host the session binds to,
            e.g. ``"host_a1b2c3d4..."``. Requires a non-``None``
            ``workspace``. ``None`` leaves the session unbound.
        :param created_by: Identity of the creating user, recorded on the
            session-scoped agent so its code can only be mutated by the
            owner. ``None`` in single-user mode.
        :returns: The committed conversation and agent entities.
        :raises ConversationNotFoundError: If
            ``parent_conversation_id`` is set but no such
            conversation exists.
        :raises Exception: Backend errors propagate after rollback.
        """
        ...

    @abstractmethod
    def fork_conversation(
        self,
        source_conversation_id: str,
        *,
        title: str | None = None,
        agent_id: str | None = None,
        cloned_agent_name: str | None = None,
        cloned_agent_bundle_location: str | None = None,
        cloned_agent_description: str | None = None,
        copy_model_settings: bool = True,
        copy_terminal_launch_args: bool = True,
        copy_inference_snapshot: bool = True,
        override_model_override: str | None = None,
        override_model_override_set: bool = False,
        override_reasoning_effort: str | None = None,
        override_reasoning_effort_set: bool = False,
        override_terminal_launch_args: list[str] | None = None,
        override_terminal_launch_args_set: bool = False,
        dropped_label_keys: frozenset[str] = frozenset(),
        extra_labels: dict[str, str] | None = None,
        carry_history_into_native: bool = False,
        resume_source_native_session: bool = True,
        presentation_labels: dict[str, str] | None = None,
        up_to_response_id: str | None = None,
        before_item_id: str | None = None,
        copy_items: bool = True,
        copy_journal: bool = True,
        continue_source: bool = False,
        project_id: str | None = None,
        file_id_map: Mapping[str, str] | None = None,
        created_by: str | None = None,
        conversation_id: str | None = None,
        side_chat_parent_id: str | None = None,
        forked_by_owner: bool | None = None,
        max_copied_items: int | None = None,
        fence_project: ProjectFence = False,
    ) -> Conversation:
        """
        Deep-copy a conversation and its items into a new conversation.

        Creates a new top-level conversation
        (``kind="default"``, ``parent_conversation_id=None``)
        with the source's ``reasoning_effort``, then copies every
        item (with fresh IDs) preserving position order,
        ``response_id``, ``type``, ``status``, and ``data``. FTS
        records are inserted for each copied item. The entire
        operation runs in a single transaction for atomicity.
        Source ``workspace_missing`` errors become historical notices and
        matching failure labels are omitted; the fork binds its own workspace.

        :param source_conversation_id: ID of the conversation to
            fork, e.g. ``"conv_abc123"``.
        :param title: Title for the new conversation. When
            ``None``, defaults to ``"Fork of <source_title>"``
            (or ``"Fork of <source_id>"`` when the source has no
            title).
        :param agent_id: Agent ID to bind the fork to. When ``None``,
            the fork inherits the source's ``agent_id``. With
            ``cloned_agent_bundle_location`` set, a fresh agent row is
            created with this id; otherwise it must name an existing
            agent, whose ``session_id`` is repointed at the fork.
        :param cloned_agent_name: Name for the cloned agent row.
            Required when ``cloned_agent_bundle_location`` is set.
        :param cloned_agent_bundle_location: When set, clone this
            bundle into a new session-scoped agent row created
            atomically in the fork transaction, so a fork failure rolls
            it back instead of orphaning a ``session_id IS NULL``
            built-in. ``None`` keeps the legacy bind-existing behavior.
        :param cloned_agent_description: Optional description for the
            cloned agent row. Ignored unless
            ``cloned_agent_bundle_location`` is set.
        :param copy_model_settings: When ``True`` (default), copy the
            source's ``model_override`` / ``reasoning_effort``. When
            ``False``, both are left ``None`` so the fork falls back to
            the bound agent's defaults — used when the fork switches to
            an agent in a different provider family, where the source's
            model id is meaningless (a model is provider-bound).
        :param copy_inference_snapshot: When ``True`` (default), the fork
            keeps the source's saved provider binding. When ``False``, it has
            none and resolves its provider like a new session: used when the
            fork binds another agent, whose provider may differ.
        :param copy_terminal_launch_args: When ``True`` (default), copy the
            source's ``terminal_launch_args``. When ``False``, the fork starts
            with none — used when the fork switches to a different CLI, where
            the source's flags are meaningless or rejected (e.g. Claude Code's
            ``--permission-mode`` would make ``pi`` exit at launch).
        :param override_model_override: Explicit ``model_override`` for the
            fork, applied only when ``override_model_override_set`` — then it
            supersedes the ``copy_model_settings`` copy.
        :param override_model_override_set: Whether the caller chose an
            explicit ``model_override`` (fork dialog's model picker).
        :param override_reasoning_effort: Explicit ``reasoning_effort`` for
            the fork, applied only when ``override_reasoning_effort_set``.
        :param override_reasoning_effort_set: Whether the caller chose an
            explicit ``reasoning_effort``.
        :param override_terminal_launch_args: Explicit
            ``terminal_launch_args`` for the fork (the permission-mode
            selector), applied only when ``override_terminal_launch_args_set``
            — then it supersedes the ``copy_terminal_launch_args`` copy.
        :param override_terminal_launch_args_set: Whether the caller chose
            explicit launch args.
        :param dropped_label_keys: Source labels to NOT copy onto the fork,
            beyond the always-dropped instance-scoped set (e.g. the
            permission-mode / codex-bypass label keys when the dialog picks
            explicit launch args, so a stale copied label can't shadow the
            freshly chosen mode).
        :param extra_labels: Labels stamped on the fork AFTER copy/drop, so a
            deliberate opt-in beats the always-drop rule — e.g. the fork
            dialog re-arming the DANGEROUS ``codex_native.bypass_sandbox``
            label (the only path that sets it; the source's is always dropped).
        :param carry_history_into_native: When ``True``, stamp
            :data:`FORK_CARRY_HISTORY_LABEL_KEY` on the fork so a native
            target harness rebuilds its transcript (clone the source's
            native transcript, or build from the copied Omnigent items) instead
            of starting fresh. Set by the route only for native targets whose
            harness can replay fork history.
        :param resume_source_native_session: When ``True`` (default), a
            full fork of a source with a native session stamps
            :data:`FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY` so the runner
            clones the source's local native transcript. ``False`` when the
            fork switches to an agent in a DIFFERENT provider family: the
            source's native transcript is the wrong format for the target
            harness, so the directive is skipped and the runner builds the
            native transcript from the copied Omnigent items instead.
        :param presentation_labels: When not ``None``, replace the source's
            harness-presentation labels (``omnigent.ui`` /
            ``omnigent.wrapper``) on the clone with these. Used when the
            fork switches agents so the clone's UI mode matches the TARGET
            harness: a native target supplies ``{ui: terminal, wrapper:
            ...}``; an SDK target supplies ``{}`` (drop them → chat mode).
            ``None`` (default, same-agent fork) keeps the copied labels.
        :param up_to_response_id: When set, copy only the items up to and
            including the last item of this response (by position), e.g.
            ``"resp_abc123"`` — a "fork from this response" truncation.
            A truncated fork drops the source's external-session fork
            directive so a native target rebuilds its transcript from the
            truncated items instead of resuming the full source
            transcript; when the response is the source's last one, the
            copy is equivalent to a full fork and the directive is kept.
            ``None`` (default) copies the full history.
        :param before_item_id: When set, copy only the items positioned
            before this item, e.g. ``"msg_abc123"`` — the item and
            everything after it are dropped (the first item keeps nothing,
            as ``/clear`` does). Always a truncation, so the external-session fork
            directive is dropped. Mutually exclusive with
            ``up_to_response_id``.
        :param copy_items: ``False`` copies no items at all, whatever the
            source holds when the fork commits, e.g. for ``/clear``. A
            truncation; exclusive with both cutoffs.
        :param copy_journal: ``False`` leaves the source's journal behind, so
            the fork starts with none, e.g. an automation run's copy of its
            source session, which plans its own work.
        :param continue_source: Also copy the source's host, workspace and
            branch (in the same write that creates the fork), its routing
            switches and its workspace-file sharing, for a same-owner
            continuation of the source's work.
        :param project_id: First-class project to file the fork into
            (``metadata.project_id``), or ``None`` (default) to leave it
            unfiled. The caller resolves whether the fork keeps the
            source's project — projects are owner-private, so the route
            passes the source's id only when the forker owns it.
        :param file_id_map: Source file id → fork-owned file id for the
            session-scoped file resources the caller copies into the fork.
            Copied items that reference a mapped id (message attachment
            blocks, file resource events) are rewritten to the fork's copy,
            so the fork never references files it does not own. ``None`` or
            empty leaves every copied payload verbatim.
        :param created_by: Identity of the forking user, recorded on the
            cloned session-scoped agent so its code can only be mutated by
            the owner. ``None`` in single-user mode or when no clone is made.
        :param conversation_id: Id for the fork, chosen by a caller that must
            be able to remove it even if this call is interrupted; ``None``
            generates one.
        :param side_chat_parent_id: The session whose Workspace rail lists the
            fork as a side chat, e.g. ``"conv_abc123"``; written with the fork's
            metadata. Its copied items get ids starting with the fork's first
            ``SIDE_CHAT_COPY_ID_PREFIX_LEN`` id characters, so the side chat can
            hide them.
        :param forked_by_owner: Whether the forking user owns the source's tree,
            decided by the caller while Mac Chrome provenance is tracked. ``False``
            gives the fork the foreign-input mark, since its history is another
            person's input; ``True`` marks it only when the source's root is
            marked. Either way the fork is tracked when the source's root is.
            ``None`` (tracking off) reads nothing beyond the source's own labels,
            so only a fork of a root keeps its tracked stamp.
        :param max_copied_items: Most items the fork may copy, e.g. ``20000``.
            Counted with one read of at most this many rows plus one, before any item
            is loaded; a longer history raises instead of being copied in part.
            ``None`` copies all of it.
        :returns: The newly created :class:`Conversation`.
        :raises LookupError: If no conversation with
            *source_conversation_id* exists.
        :raises ValueError: If *up_to_response_id* is set but no item in
            the source conversation has that ``response_id``, if the history to
            copy has more than *max_copied_items* items, if
            *before_item_id* names no item in the source conversation, or
            if both are set.
        """
        ...

    def list_session_roots_for_agent(self, agent_id: str, limit: int) -> list[str]:
        """
        Up to *limit* distinct spawn-tree roots of sessions that use *agent_id*.

        Forks of one user's sessions share an agent row, so several roots can
        use it. Lets a caller be authorized by READ on any of them. Reads a
        bounded number of rows, so an agent used very widely may return fewer.
        Default: none (stores without the lookup authorize against one root only).

        :param agent_id: Agent id, e.g. ``"0f1a2b3c..."``.
        :param limit: Most roots to return, e.g. ``50``.
        :returns: Distinct root conversation ids, at most *limit*.
        """
        del agent_id, limit
        return []

    def count_sessions_for_agent(self, agent_id: str, cap: int) -> int:
        """
        Count sessions that use *agent_id*, reading at most *cap* of them.

        Any kind, archived included. Default: one bounded conversation page.

        :param agent_id: Agent id, e.g. ``"0f1a2b3c..."``.
        :param cap: Most sessions to count, e.g. ``101``.
        :returns: The count, at most *cap*.
        """
        page = self.list_conversations(
            limit=cap, kind=None, agent_id=agent_id, include_archived=True
        )
        return len(page.data)

    @abstractmethod
    def has_other_live_session_in_workspace(
        self,
        *,
        host_id: str,
        workspace: str,
        exclude_conversation_id: str,
        include_subdirectories: bool = False,
        include_archived: bool = False,
    ) -> bool:
        """
        Does another conversation use this workspace (active only unless ``include_archived``)?

        Sessions routinely share one directory: a fork reusing the source's
        worktree, or several sessions attached to the same existing worktree
        via the picker. Worktree cleanup must not remove a directory a live
        session still runs in, so this is the "is it in use?" gate.

        Archived sessions count only with ``include_archived=True``. Cleanup uses
        that flag to preserve files needed when an archived session resumes.

        :param host_id: Host owning the worktree, e.g. ``"host_a1b2..."``.
        :param workspace: Absolute worktree path, e.g. ``"/w/feature-login"``.
        :param exclude_conversation_id: The conversation being deleted or
            archived — its own row must not count as "another session".
        :param include_subdirectories: Also protect sessions inside this worktree root.
        :returns: ``True`` when at least one other live conversation
            references the pair, else ``False``.
        """
        ...

    @abstractmethod
    def add_session_subscription(
        self, subscriber_id: str, target_id: str, *, quiet_seconds: int | None = None
    ) -> bool:
        """
        Subscribe one session to another's turn ends and prompts.

        Subscribing again keeps the row and sets its *quiet_seconds*. Refuses a
        subscription that would close a loop: *subscriber_id* already reachable
        from *target_id* along subscriptions (the target hears the subscriber,
        directly or through others), or one past
        :data:`MAX_SUBSCRIPTIONS_PER_SESSION` for the subscriber. The checks and
        the insert run in one serialized transaction, so concurrent creations
        cannot close a loop or overshoot the cap between them.

        :param subscriber_id: Session that receives the notices.
        :param target_id: Session being watched.
        :param quiet_seconds: Hold for a completed turn end's notice, or ``None``.
        :returns: ``True`` when the row was created, ``False`` when it existed.
        :raises SubscriptionCycleError: The subscription would close a loop, or
            the search hit its bound first.
        :raises SubscriptionLimitError: The subscriber is at the cap.
        """
        ...

    @abstractmethod
    def delete_session_subscription(self, subscriber_id: str, target_id: str) -> bool:
        """
        Remove one subscription and settle, unposted, the pair's pending notices.

        :returns: ``True`` when a row was removed.
        """
        ...

    @abstractmethod
    def has_session_subscription(self, subscriber_id: str, target_id: str) -> bool:
        """Whether *subscriber_id* watches *target_id*."""
        ...

    @abstractmethod
    def get_session_item_stats(
        self, conversation_ids: Sequence[str]
    ) -> dict[str, SessionItemStats]:
        """
        Aggregate each session's items: counts, turns and tool calls by name.

        Read-only. Backs ``GET /v1/usage/telemetry``, which passes a bounded
        list of sessions, so no call reads more than those sessions' items.

        :param conversation_ids: Sessions to aggregate.
        :returns: Stats by session id; a session with no items maps to an
            empty :class:`SessionItemStats`.
        """
        ...

    @abstractmethod
    def list_session_subscriptions(
        self, subscriber_id: str, *, after: str | None = None, limit: int = 100
    ) -> list[str]:
        """
        One page of the sessions *subscriber_id* watches, sorted by id.

        :param after: Continuation key: the last id of the previous page.
        :param limit: Page size.
        """
        ...

    def list_session_subscription_settings(
        self, subscriber_id: str, *, after: str | None = None, limit: int = 100
    ) -> list[SessionSubscription]:
        """:meth:`list_session_subscriptions` with each subscription's settings."""
        target_ids = self.list_session_subscriptions(subscriber_id, after=after, limit=limit)
        if not target_ids:
            return []
        settings = self.get_session_subscriptions(subscriber_id, target_ids)
        return [
            settings.get(target_id, SessionSubscription(subscriber_id, target_id, None))
            for target_id in target_ids
        ]

    @abstractmethod
    def list_session_subscribers(
        self, target_id: str, *, after: str | None = None, limit: int = 100
    ) -> list[str]:
        """
        One page of the sessions watching *target_id*, sorted by id.

        :param after: Continuation key: the last id of the previous page.
        :param limit: Page size.
        """
        ...

    @abstractmethod
    def list_session_subscriber_settings(
        self, target_id: str, *, after: str | None = None, limit: int = 100
    ) -> list[SessionSubscription]:
        """:meth:`list_session_subscribers` with each subscription's settings."""
        ...

    @abstractmethod
    def get_session_subscriptions(
        self, subscriber_id: str, target_ids: list[str]
    ) -> dict[str, SessionSubscription]:
        """
        The subscriptions *subscriber_id* holds to *target_ids*, by target id.

        :param target_ids: Watched sessions to look up; one not watched is left out.
        """
        ...

    @abstractmethod
    def delete_session_subscriptions_for(
        self, conversation_id: str, *, including_watchers: bool = False
    ) -> int:
        """
        Drop the subscriptions the session holds, in bounded batches with one
        transaction each, and settle, unposted, the notices still pending to it.

        Subscriptions aimed at the session stay, with the notices it owes them,
        so an archived session's watchers hear it again once it is restored.

        :param including_watchers: Also drop the subscriptions aimed at the
            session and settle their pending notices, for a deleted session.
        :returns: Number of rows removed.
        """
        ...

    @abstractmethod
    def enqueue_subscription_deliveries(
        self,
        subscriber_ids: list[str],
        target_id: str,
        event_key: str,
        outcome: int,
        *,
        due_at: int,
        attempts: int = 1,
        supersede_at: int | None = None,
        superseded_outcome: int | None = None,
    ) -> list[str]:
        """
        Record a notice owed to each subscriber, once per event, in one transaction.

        A subscriber that no longer holds a subscription to *target_id* gets no row.

        Each new row is pending with *attempts* started; *due_at* is when the
        retry sweep may take it over if the caller never finishes the attempt.

        :param subscriber_ids: Subscribers of *target_id* to record the event for.
        :param event_key: Digest identifying the event (at most 64 chars).
        :param outcome: Small code for what happened; the caller owns its meaning.
        :param due_at: Unix epoch seconds.
        :param attempts: Attempts counted as started; ``0`` for a row only held.
        :param supersede_at: When set, each created row settles, at this time,
            its subscriber's other pending rows for *target_id* with *outcome*.
        :param superseded_outcome: The outcome of the rows *supersede_at* settles,
            when it is not *outcome*.
        :returns: The subscribers whose row this call created; one that already
            had the event (delivered, pending or dropped) is left out.
        """
        ...

    @abstractmethod
    def claim_due_subscription_deliveries(
        self, *, now: int, lease_until: int, limit: int
    ) -> list[SubscriptionDelivery]:
        """
        Take over pending deliveries due by *now*, across workspaces.

        Each returned row has its attempt count bumped and is hidden from other
        sweeps until *lease_until*.
        """
        ...

    @abstractmethod
    def claim_subscription_delivery(
        self,
        subscriber_id: str,
        target_id: str,
        event_key: str,
        *,
        leased_until: int,
        lease_until: int,
    ) -> bool:
        """
        Take a pending delivery still leased until *leased_until*, extending it.

        :returns: ``False`` when the row is settled or another attempt took it.
        """
        ...

    @abstractmethod
    def get_claimed_delivery_subscription(
        self,
        subscriber_id: str,
        target_id: str,
        event_key: str,
        *,
        leased_until: int | None = None,
    ) -> SessionSubscription | None:
        """
        The pair's subscription, while the delivery is still pending under the claim.

        :param leased_until: The claim's lease; ``None`` accepts any pending row.
        :returns: ``None`` when the row is settled, another attempt took it, or
            the subscription is gone.
        """
        ...

    @abstractmethod
    def settle_subscription_delivery(
        self,
        subscriber_id: str,
        target_id: str,
        event_key: str,
        *,
        settled_at: int,
        leased_until: int | None = None,
    ) -> None:
        """
        Mark a delivery done (posted or dropped); it is kept for dedupe until pruned.

        :param leased_until: When set, only a row still under this claim is settled.
        """
        ...

    @abstractmethod
    def reschedule_subscription_delivery(
        self,
        subscriber_id: str,
        target_id: str,
        event_key: str,
        *,
        due_at: int,
        attempts: int | None = None,
        leased_until: int | None = None,
    ) -> None:
        """
        Leave a delivery pending until *due_at*, resetting its count to *attempts* if set.

        :param leased_until: When set, only a row still under this claim is rescheduled.
        """
        ...

    @abstractmethod
    def list_settled_subscription_deliveries(
        self, *, settled_before: int, limit: int
    ) -> list[SubscriptionDelivery]:
        """Up to *limit* deliveries settled before *settled_before*, oldest first."""
        ...

    @abstractmethod
    def delete_subscription_deliveries(self, deliveries: list[SubscriptionDelivery]) -> int:
        """
        Delete the given deliveries by their full keys.

        :returns: Number of rows removed.
        """
        ...

    @abstractmethod
    def touch_subscription_deliveries(
        self, deliveries: list[SubscriptionDelivery], *, settled_at: int
    ) -> None:
        """Move settled deliveries' settle time to *settled_at*; the prune skips them till then."""
        ...

    @abstractmethod
    def record_usage_snapshot(
        self,
        conversation_id: str,
        *,
        recorded_at_ms: int | None = None,
        response_id: str | None = None,
        model: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_read_input_tokens: int = 0,
        cache_creation_input_tokens: int = 0,
        reasoning_output_tokens: int = 0,
        cost_usd: float | None = None,
        context_tokens: int | None = None,
        context_window: int | None = None,
        cumulative_cost_usd: float | None = None,
        source: str = "relay_turn",
    ) -> UsageSnapshot:
        """Persist one per-turn usage snapshot with the next monotonic ``turn_index``."""
        ...

    @abstractmethod
    def backfill_latest_usage_snapshot_context(
        self,
        conversation_id: str,
        *,
        context_tokens: int | None = None,
        context_window: int | None = None,
    ) -> bool:
        """Populate missing context fields on the session's most recent usage snapshot."""
        ...

    @abstractmethod
    def list_usage_snapshots(
        self,
        conversation_id: str,
        *,
        limit: int = 200,
        after_ms: int | None = None,
        after_id: str | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> tuple[list[UsageSnapshot], bool, int]:
        """Return ``(snapshots, has_more, total_count)`` for a session's usage timeline."""
        ...

    @abstractmethod
    def record_wait_transition(
        self,
        conversation_id: str,
        *,
        wait_kind: str,
        target_id: str | None = None,
        detail: str | None = None,
        started_at_ms: int | None = None,
    ) -> WaitTransition:
        """Open a structured wait transition, deduplicating or superseding any open interval."""
        ...

    @abstractmethod
    def close_wait_transition(
        self,
        conversation_id: str,
        *,
        wake_trigger: str,
        ended_at_ms: int | None = None,
    ) -> WaitTransition | None:
        """Close any currently open wait transition for *conversation_id*."""
        ...

    @abstractmethod
    def list_wait_transitions(
        self,
        conversation_id: str,
        *,
        limit: int = 200,
        after_ms: int | None = None,
        after_id: str | None = None,
        order: Literal["asc", "desc"] = "asc",
    ) -> tuple[list[WaitTransition], bool]:
        """Return ``(transitions, has_more)`` for a session's wait timeline."""
        ...

    def get_open_wait_transition(self, conversation_id: str) -> WaitTransition | None:
        """Return the currently open wait transition for *conversation_id*, if any."""
        transitions, _ = self.list_wait_transitions(conversation_id, limit=10, order="desc")
        for transition in transitions:
            if transition.ended_at_ms is None:
                return transition
        return None

    @abstractmethod
    async def delete_conversation(
        self,
        conversation_id: str,
        *,
        preserve_host_binding: str | None = None,
        run_delete_hooks: bool = True,
    ) -> bool:
        """
        Delete a conversation and all its items.

        Async because it may need to cancel in-flight responses
        in the conversation first.

        :param conversation_id: Unique conversation identifier,
            e.g. ``"conv_abc123"``.
        :param preserve_host_binding: Keep the root's metadata reservation when
            it is bound to this host, for replacement under the same session id.
        :param run_delete_hooks: Notify registered hooks after deletion. Internal
            creates that fail or lose the binding can skip these notifications.
        :returns: ``True`` if the conversation existed,
            ``False`` otherwise.
        """
        ...

    def classify_import_error(
        self,
        exc: BaseException,  # noqa: ARG002 - the default hook; backends override it
    ) -> "LocalImportError | None":
        """
        Classify a storage failure raised while persisting one imported session.

        The import routes call this for any non-``OmnigentError`` exception
        from create/append/label writes, so a backend can turn its own errors
        (e.g. a gRPC ``RESOURCE_EXHAUSTED`` for an oversized item) into an
        actionable per-session failure instead of a generic internal error.

        :param exc: The exception the store raised.
        :returns: A :class:`~omnigent.session_import.errors.LocalImportError`
            carrying the import code and user message, or ``None`` when the
            backend doesn't recognize the error (reported as ``internal``).
        """
        return None

    def bind_session_role_alias(
        self,
        owner_id: str,
        alias: str,
        session_id: str,
    ) -> SessionRoleAlias:
        """Bind or update an owner-scoped ``role:<slug>`` alias to *session_id*."""
        raise NotImplementedError

    def get_session_role_alias(
        self,
        owner_id: str,  # noqa: ARG002
        alias: str,  # noqa: ARG002
    ) -> SessionRoleAlias | None:
        """Return the binding for ``(owner_id, alias)``, or ``None`` if unbound."""
        return None

    def list_session_role_aliases(
        self,
        owner_id: str,  # noqa: ARG002
        *,
        after: str | None = None,  # noqa: ARG002
        limit: int = 100,  # noqa: ARG002
    ) -> list[SessionRoleAlias]:
        """List one page of role aliases owned by *owner_id*, ordered by alias."""
        return []

    def delete_session_role_alias(
        self,
        owner_id: str,
        alias: str,
    ) -> bool:
        """Unbind ``(owner_id, alias)``. Returns ``True`` if a binding was removed."""
        raise NotImplementedError

    def rebind_session_role_alias(
        self,
        owner_id: str,
        alias: str,
        new_session_id: str,
        *,
        previous_session_id: str | None = None,
        expected_previous_session_id: str | ExpectedAliasHolderUnset | None = (
            UNSET_EXPECTED_ALIAS_HOLDER
        ),
        expected_target_ids: Collection[str] | None = None,
    ) -> SessionRebindResult:
        """Atomically rebind *alias* to *new_session_id*, transfer subscriptions, and supersede."""
        raise NotImplementedError

    def get_session_supersession(
        self,
        session_id: str,  # noqa: ARG002
    ) -> SessionSupersession | None:
        """Return the direct supersession record for *session_id*, if any."""
        return None

    def set_session_supersession(
        self,
        old_session_id: str,
        new_session_id: str,
        *,
        alias: str | None = None,
    ) -> SessionSupersession:
        """Record ``old_session_id -> new_session_id`` supersession directly."""
        raise NotImplementedError

    def resolve_superseded_session(
        self,
        session_id: str,
        *,
        max_hops: int = MAX_SUPERSEDED_REDIRECT_HOPS,  # noqa: ARG002
    ) -> ResolvedSupersededTarget:
        """Follow ``session_supersessions`` from *session_id* with cycle and hop-depth guards."""
        return ResolvedSupersededTarget(
            original_session_id=session_id,
            resolved_session_id=session_id,
            redirected=False,
            hops=0,
        )


def read_fresh_conversation(store: ConversationStore, session_id: str) -> Conversation | None:
    """Read a session past this replica's cache, where the store has one."""
    read: Any = store.get_conversation
    try:
        return read(session_id, use_cache=False)
    except TypeError:
        return read(session_id)
