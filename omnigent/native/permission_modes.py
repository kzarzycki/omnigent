"""Native permission modes accepted by automations and their launch arguments."""

from collections.abc import Collection, Sequence

# Any explicit agent choice, including yolo: false, suppresses automatic defaults.
SPEC_PERMISSION_MODE_KEYS = ("permission_mode", "yolo", "exec_mode")

# Keep these mappings aligned with the web permission constants in
# claudePermissionMode.ts and nativeHarnessModes.ts.
PERMISSION_LAUNCH_ARGS: dict[str, dict[str, list[str]]] = {
    "claude-native": {
        "default": ["--permission-mode", "default"],
        "auto": ["--permission-mode", "auto"],
        "acceptEdits": ["--permission-mode", "acceptEdits"],
        "plan": ["--permission-mode", "plan"],
        "dontAsk": ["--permission-mode", "dontAsk"],
        "bypassPermissions": ["--permission-mode", "bypassPermissions"],
    },
    "codex-native": {
        "default": [],
        "ask-for-approval": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="user"',
        ],
        "approve-for-me": [
            "--sandbox",
            "workspace-write",
            "--ask-for-approval",
            "on-request",
            "-c",
            'approvals_reviewer="auto_review"',
        ],
        "full-access": ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
        "read-only": ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
        "bypass": [],
    },
    "cursor-native": {
        "default": [],
        "auto-review": ["--auto-review"],
        "plan": ["--mode", "plan"],
        "ask": ["--mode", "ask"],
        "yolo": ["--yolo"],
    },
    "antigravity-native": {"default": [], "skip": ["--dangerously-skip-permissions"]},
    "devin-native": {
        "normal": [],
        "accept-edits": ["--permission-mode", "accept-edits"],
        "smart": ["--permission-mode", "smart"],
        "dangerous": ["--permission-mode", "dangerous"],
    },
}

# Shared by every rejection of an automation's permission_mode.
AGENT_DEFAULT_PERMISSION_MODE_HINT = "JSON null (not the string 'null') for the agent default"

# Modes that skip the approval prompt (``dontAsk`` denies instead, by rules the server
# cannot see). An automation runs in one only when the task itself selects it, never
# through an agent default or a reused session's live mode.
APPROVAL_SKIPPING_PERMISSION_MODES: frozenset[str] = frozenset(
    {
        "bypassPermissions",  # claude-native, claude-sdk, acp
        "dontAsk",  # claude-native
        "full-access",  # codex-native
        "bypass",  # codex-native
        "yolo",  # cursor-native
        "skip",  # antigravity-native
        "dangerous",  # devin-native
    }
)


# Modes of each harness from strictest to loosest. A request may name a mode only when it is
# no looser than the agent's default. Positions are a fixed policy, not a measurement:
# a mode that asks the user before acting ranks stricter than one that decides alone.
PERMISSION_MODE_STRICTNESS: dict[str, tuple[str, ...]] = {
    "claude-native": ("plan", "default", "acceptEdits", "auto", "dontAsk", "bypassPermissions"),
    "codex-native": (
        "read-only",
        "ask-for-approval",
        "default",
        "approve-for-me",
        "full-access",
        "bypass",
    ),
    "cursor-native": ("ask", "plan", "default", "auto-review", "yolo"),
    "antigravity-native": ("default", "skip"),
    "devin-native": ("normal", "accept-edits", "smart", "dangerous"),
    "acp": ("auto", "bypassPermissions"),
}

# Launch args that stand for a mode whose table entry carries no args.
_BYPASS_LAUNCH_ARGS: dict[str, tuple[tuple[str, ...], str]] = {
    "codex-native": (("--dangerously-bypass-approvals-and-sandbox",), "bypass"),
}


def _canonical_mode(harness: str | None, mode: str | None) -> str | None:
    """Map cross-harness ``bypassPermissions`` to ``antigravity-native``'s ``skip``."""
    if harness == "antigravity-native" and mode == "bypassPermissions":
        return "skip"
    return mode


def mode_for_launch_args(harness: str | None, args: list[str] | None) -> str | None:
    """
    Name the mode that *args* launch *harness* in, for comparing against a requested mode.

    :param harness: Canonical harness, e.g. ``"codex-native"``.
    :param args: Launch args derived for the session, or ``None`` for the harness's own stance.
    :returns: The mode, or ``None`` when *args* match no mode of the harness.
    """
    modes = PERMISSION_LAUNCH_ARGS.get(harness or "")
    if modes is None:
        return None
    if not args:
        if "default" in modes:
            return "default"
        return next((name for name, mode_args in modes.items() if not mode_args), None)
    bypass = _BYPASS_LAUNCH_ARGS.get(harness or "")
    if bypass is not None and tuple(args) == bypass[0]:
        return bypass[1]
    return next((name for name, mode_args in modes.items() if mode_args == args), None)


def launch_args_for_mode(harness: str | None, mode: str) -> list[str] | None:
    """Launch args of *mode*, for a mode the agent's default has already allowed."""
    resolved = _canonical_mode(harness, mode) or mode
    bypass = _BYPASS_LAUNCH_ARGS.get(harness or "")
    if bypass is not None and resolved == bypass[1]:
        return list(bypass[0])
    return list(PERMISSION_LAUNCH_ARGS.get(harness or "", {}).get(resolved, [])) or None


def permission_mode_is_looser(harness: str | None, mode: str | None, default: str | None) -> bool:
    """Whether *mode* ranks looser than *default* for *harness*; unknown modes never do."""
    order = PERMISSION_MODE_STRICTNESS.get(harness or "", ())
    resolved_mode = _canonical_mode(harness, mode)
    resolved_default = _canonical_mode(harness, default)
    return (
        resolved_mode in order
        and resolved_default in order
        and order.index(resolved_mode) > order.index(resolved_default)
    )


def permission_mode_exceeds_default(
    harness: str | None, mode: str | None, default: str | None
) -> bool:
    """Whether *mode* is looser than *default*, or skips approval when no default is declared."""
    if mode is None:
        return False
    resolved_mode = _canonical_mode(harness, mode)
    if default is None:
        return resolved_mode in APPROVAL_SKIPPING_PERMISSION_MODES
    return permission_mode_is_looser(harness, resolved_mode, default)


def check_permission_mode_not_looser(harness: str | None, mode: str, default: str | None) -> None:
    """
    Refuse *mode* when it is looser than the agent's *default*.

    The agent's definition is the owner's word on how far it may skip approval; a mode a
    session asks for is picked by an agent, and what it reads can steer that pick.

    :param harness: Canonical harness of the new session.
    :param mode: The mode the request names.
    :param default: The agent's default mode, or ``None`` when its definition declares no
        stance, which allows any mode that asks for approval.
    :raises ValueError: *mode* is looser than the default, or not a mode of the harness.
    """
    order = PERMISSION_MODE_STRICTNESS.get(harness or "", ())
    resolved_mode = _canonical_mode(harness, mode)
    if resolved_mode not in order:
        choices = [name for name in order if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    if default is None:
        if resolved_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
            raise ValueError(
                f"permission_mode {mode!r} skips approval, but this agent's definition "
                "declares no default that skips it; omit permission_mode or choose a mode "
                "that asks for approval"
            )
        return
    if permission_mode_is_looser(harness, resolved_mode, default):
        raise ValueError(
            f"permission_mode {mode!r} is looser than this agent's default {default!r}; "
            "a request can only tighten the default, so omit it or choose a stricter mode"
        )


def created_session_launch_args(harness: str | None, mode: str) -> list[str] | None:
    """
    Launch args for a session created with ``permission_mode``, e.g. by ``sys_session_create``.

    The creating agent chooses the mode, and what it reads (a ticket, a message)
    can try to steer that choice, so a mode that skips approval is refused: the
    new session keeps an approval prompt or the harness's own reviewer.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :param mode: A mode in that harness's vocabulary, e.g. ``"approve-for-me"``.
    :returns: The CLI args, or ``None`` when the mode is the harness's own default.
    :raises ValueError: The mode skips approval, or the harness doesn't offer it.
    """
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise ValueError(
            f"permission_mode {mode!r} skips approval, which a created session can't use; "
            "choose a mode that asks for approval or uses the harness's reviewer"
        )
    modes = PERMISSION_LAUNCH_ARGS.get(harness or "", {})
    if mode not in modes:
        choices = [name for name in modes if name not in APPROVAL_SKIPPING_PERMISSION_MODES]
        supported = f"use one of {', '.join(map(repr, choices))}" if choices else "omit it"
        raise ValueError(
            f"permission_mode {mode!r} is not a mode of {harness or 'this agent'!r}; {supported}"
        )
    return list(modes[mode]) or None


def without_codex_permission_args(
    args: Sequence[str] | None,
    *,
    required_value_options: Collection[str] = (),
    stop_at_separator: bool = False,
) -> list[str]:
    """
    Drop supported separated, equals-joined, and standalone Codex permission selectors.

    :param args: Launch args, e.g. ``["--sandbox", "workspace-write", "--verbose"]``.
    :param required_value_options: Other options that own their next argument, even if it
        looks like an option.
    :param stop_at_separator: Preserve an unowned ``--`` and all arguments after it.
    :returns: The other args in order, e.g. ``["--verbose"]``.
    """
    config_keys = {
        "approval_policy",
        "approvals_reviewer",
        "default_permissions",
        "sandbox_mode",
    }
    value_options = {"--ask-for-approval", "-a", "--sandbox", "-s"}
    kept: list[str] = []
    args = list(args or ())
    index = 0
    while index < len(args):
        arg = args[index]
        if stop_at_separator and arg == "--":
            kept.extend(args[index:])
            break
        if arg in required_value_options:
            kept.extend(args[index : index + 2])
            index += 2
            continue
        # A following option is never a value; e.g. a bare ``-c`` is Claude's ``--continue``.
        has_value = index + 1 < len(args) and not args[index + 1].startswith("-")
        if arg == "--dangerously-bypass-approvals-and-sandbox":
            index += 1
            continue
        if arg in value_options:
            index += 2 if has_value else 1
            continue
        if arg.startswith(("--ask-for-approval=", "-a=", "--sandbox=", "-s=")):
            index += 1
            continue
        if arg in {"--config", "-c"} and has_value:
            key, separator, _ = args[index + 1].partition("=")
            if separator and key.strip() in config_keys:
                index += 2
                continue
            kept.extend(args[index : index + 2])
            index += 2
            continue
        if arg.startswith(("--config=", "-c=")):
            key, separator, _ = arg.split("=", 1)[1].partition("=")
            if separator and key.strip() in config_keys:
                index += 1
                continue
        kept.append(arg)
        index += 1
    return kept


# The shared meaning of each mode across harness vocabularies. Keep aligned with
# ``PERMISSION_MODE_CONCEPTS`` in nativeHarnessModes.ts, which draws the mode icons.
PERMISSION_MODE_CONCEPTS: dict[str, dict[str, str]] = {
    "claude-native": {
        "default": "manual",
        "auto": "automatic",
        "acceptEdits": "edit-automatic",
        "plan": "read-only",
        "dontAsk": "deny",
        "bypassPermissions": "full-access",
    },
    "codex-native": {
        "default": "manual",
        "ask-for-approval": "manual",
        "approve-for-me": "automatic",
        "full-access": "full-access",
        "read-only": "read-only",
        "bypass": "full-access",
    },
    "cursor-native": {
        "default": "manual",
        "auto-review": "automatic",
        "plan": "read-only",
        "ask": "read-only",
        "yolo": "full-access",
    },
    "antigravity-native": {"default": "manual", "skip": "full-access"},
}

# A child spawned to do work inherits these. A planning or read-only parent's
# child would stop to ask before its first edit, so those modes stay with the parent.
_INHERITED_PERMISSION_CONCEPTS: frozenset[str] = frozenset(
    {"manual", "automatic", "edit-automatic"}
)


def inherited_permission_mode(
    parent_harness: str, parent_mode: str, child_harness: str | None
) -> str | None:
    """
    The mode a sub-agent inherits from its parent's live permission mode.

    The same harness keeps the parent's mode. Another harness gets its one mode
    with the same concept, e.g. Claude Code ``auto`` becomes Codex ``approve-for-me``.
    Approval-skipping, planning and read-only modes, and a parent's harness
    default, aren't inherited.

    :param parent_harness: The parent's canonical harness, e.g. ``"claude-native"``.
    :param parent_mode: The parent's current mode in that harness, e.g. ``"auto"``.
    :param child_harness: The child's canonical harness, e.g. ``"codex-native"``.
    :returns: A mode in the child's vocabulary, or ``None`` to keep its default.
    """
    if parent_mode == "default" or parent_mode in APPROVAL_SKIPPING_PERMISSION_MODES:
        return None
    concept = PERMISSION_MODE_CONCEPTS.get(parent_harness, {}).get(parent_mode)
    if concept not in _INHERITED_PERMISSION_CONCEPTS:
        return None
    if child_harness == parent_harness:
        return parent_mode
    matches = [
        mode
        for mode, mode_concept in PERMISSION_MODE_CONCEPTS.get(child_harness or "", {}).items()
        if mode_concept == concept and mode != "default"
    ]
    return matches[0] if len(matches) == 1 else None


# Each harness's automatic-review mode: a reviewer, not a person, answers approval
# prompts, and a risky action is still refused.
AUTOMATIC_REVIEW_PERMISSION_MODES: dict[str, str] = {
    "claude-native": "auto",
    "codex-native": "approve-for-me",
    "cursor-native": "auto-review",
    "devin-native": "smart",
}


def automatic_review_launch_args(harness: str | None) -> list[str] | None:
    """
    Launch args that start *harness* in its automatic-review mode.

    :param harness: The new session's canonical harness, e.g. ``"codex-native"``.
    :returns: The CLI args, or ``None`` when the harness has no such mode, so it
        keeps its own default rather than any mode that skips approval.
    """
    mode = AUTOMATIC_REVIEW_PERMISSION_MODES.get(harness or "")
    if mode is None:
        return None
    return created_session_launch_args(harness, mode)


# Each harness's explicit manual mode: a person answers every approval prompt. It is
# named on the command line because launching without a flag takes the CLI's own
# default, which the user's CLI settings may point at an automatic reviewer. Codex's
# is Ask for approval: Approve for me's sandbox, with a person as the reviewer. Cursor
# and Devin have no flag for their prompting default, so they keep it.
MANUAL_REVIEW_PERMISSION_MODES: dict[str, str] = {
    "claude-native": "default",
    "codex-native": "ask-for-approval",
}


def manual_review_launch_args(harness: str | None) -> list[str] | None:
    """
    Launch args that start *harness* in its explicit manual mode.

    :param harness: The new session's canonical harness, e.g. ``"claude-native"``.
    :returns: The CLI args, or ``None`` when the harness has no flag for it.
    """
    mode = MANUAL_REVIEW_PERMISSION_MODES.get(harness or "")
    if mode is None:
        return None
    return created_session_launch_args(harness, mode)
