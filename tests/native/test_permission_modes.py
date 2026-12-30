"""Ordering and launch args of permission modes a created session may request."""

from __future__ import annotations

import pytest

from omnigent.native.permission_modes import (
    APPROVAL_SKIPPING_PERMISSION_MODES,
    PERMISSION_LAUNCH_ARGS,
    PERMISSION_MODE_CONCEPTS,
    PERMISSION_MODE_STRICTNESS,
    automatic_review_launch_args,
    check_permission_mode_not_looser,
    created_session_launch_args,
    genie_agent_created_launch_args,
    genie_permission_mode_from_launch_args,
    genie_session_permission_mode,
    inherited_permission_mode,
    launch_args_for_mode,
    manual_review_launch_args,
    mode_for_launch_args,
    permission_mode_exceeds_default,
    without_codex_permission_args,
)

_GATED = [
    (harness, mode)
    for harness, modes in PERMISSION_LAUNCH_ARGS.items()
    for mode in modes
    if mode not in APPROVAL_SKIPPING_PERMISSION_MODES
]
_SKIPPING = [
    (harness, mode)
    for harness, modes in PERMISSION_LAUNCH_ARGS.items()
    for mode in modes
    if mode in APPROVAL_SKIPPING_PERMISSION_MODES
]


@pytest.mark.parametrize(("harness", "mode"), _GATED)
def test_modes_that_keep_approval_use_the_automation_launch_args(harness: str, mode: str) -> None:
    assert created_session_launch_args(harness, mode) == (
        list(PERMISSION_LAUNCH_ARGS[harness][mode]) or None
    )


@pytest.mark.parametrize(("harness", "mode"), _SKIPPING)
def test_modes_that_skip_approval_are_refused(harness: str, mode: str) -> None:
    # Every harness has one, so the refusal can't be bypassed by picking another harness.
    with pytest.raises(ValueError, match="skips approval"):
        created_session_launch_args(harness, mode)


def test_every_launch_mode_has_a_strictness_position() -> None:
    for harness, modes in PERMISSION_LAUNCH_ARGS.items():
        assert set(modes) == set(PERMISSION_MODE_STRICTNESS[harness])


@pytest.mark.parametrize("harness", list(PERMISSION_MODE_STRICTNESS))
def test_skipping_modes_rank_looser_than_every_asking_mode(harness: str) -> None:
    order = PERMISSION_MODE_STRICTNESS[harness]
    skipping = [i for i, mode in enumerate(order) if mode in APPROVAL_SKIPPING_PERMISSION_MODES]
    asking = [i for i, mode in enumerate(order) if mode not in APPROVAL_SKIPPING_PERMISSION_MODES]
    # A harness can have only asking modes, e.g. pi-native.
    assert max(asking) < min(skipping, default=len(order))


@pytest.mark.parametrize(
    ("harness", "mode", "default"),
    [
        ("claude-native", "plan", None),
        ("claude-native", "acceptEdits", "acceptEdits"),
        ("claude-native", "default", "bypassPermissions"),
        ("claude-native", "bypassPermissions", "bypassPermissions"),
        ("codex-native", "full-access", "bypass"),
        ("acp", "auto", "bypassPermissions"),
        ("acp", "bypassPermissions", "bypassPermissions"),
        ("antigravity-native", "skip", "skip"),
        ("antigravity-native", "bypassPermissions", "skip"),
        ("antigravity-native", "bypassPermissions", "bypassPermissions"),
        ("antigravity-native", "default", "skip"),
        ("antigravity-native", "default", "bypassPermissions"),
        ("antigravity-native", "default", None),
    ],
)
def test_equal_or_stricter_modes_are_accepted(
    harness: str, mode: str, default: str | None
) -> None:
    check_permission_mode_not_looser(harness, mode, default)


@pytest.mark.parametrize(
    ("harness", "mode", "default", "reason"),
    [
        ("claude-native", "bypassPermissions", None, "declares no default that skips it"),
        ("claude-native", "bypassPermissions", "acceptEdits", "looser than this agent's default"),
        ("codex-native", "bypass", "full-access", "looser than this agent's default"),
        ("acp", "bypassPermissions", "auto", "looser than this agent's default"),
        ("acp", "bypassPermissions", None, "skips approval"),
        ("antigravity-native", "bypassPermissions", None, "declares no default that skips it"),
        (
            "antigravity-native",
            "bypassPermissions",
            "default",
            "looser than this agent's default",
        ),
        ("antigravity-native", "skip", "default", "looser than this agent's default"),
    ],
)
def test_looser_modes_are_refused_with_a_reason(
    harness: str, mode: str, default: str | None, reason: str
) -> None:
    with pytest.raises(ValueError, match=reason):
        check_permission_mode_not_looser(harness, mode, default)


def test_refusal_names_the_harness_choices() -> None:
    with pytest.raises(ValueError) as error:
        check_permission_mode_not_looser("codex-native", "auto", None)
    message = str(error.value)
    assert "is not a mode of 'codex-native'" in message
    assert "'approve-for-me'" in message
    assert "'full-access'" not in message


@pytest.mark.parametrize("harness", ["claude-sdk", None])
def test_harness_without_modes_is_refused(harness: str | None) -> None:
    with pytest.raises(ValueError, match="omit it"):
        check_permission_mode_not_looser(harness, "default", None)


@pytest.mark.parametrize(
    ("harness", "args", "mode"),
    [
        ("codex-native", None, "default"),
        ("codex-native", [], "default"),
        ("devin-native", [], "normal"),
        ("codex-native", ["--dangerously-bypass-approvals-and-sandbox"], "bypass"),
        ("codex-native", PERMISSION_LAUNCH_ARGS["codex-native"]["read-only"], "read-only"),
        ("claude-native", ["--permission-mode", "plan"], "plan"),
        ("cursor-native", ["--yolo"], "yolo"),
        ("claude-sdk", ["--yolo"], None),
    ],
)
def test_launch_args_map_back_to_their_mode(harness: str, args: list[str] | None, mode) -> None:
    assert mode_for_launch_args(harness, args) == mode


def test_a_mode_with_no_table_args_launches_with_its_bypass_flag() -> None:
    assert launch_args_for_mode("codex-native", "bypass") == [
        "--dangerously-bypass-approvals-and-sandbox"
    ]
    assert launch_args_for_mode("codex-native", "default") is None
    assert launch_args_for_mode("antigravity-native", "bypassPermissions") == [
        "--dangerously-skip-permissions"
    ]
    assert launch_args_for_mode("antigravity-native", "skip") == ["--dangerously-skip-permissions"]
    assert launch_args_for_mode("antigravity-native", "default") is None


@pytest.mark.parametrize(
    ("harness", "mode", "default", "exceeds"),
    [
        ("claude-native", None, "plan", False),
        ("claude-native", "bypassPermissions", None, True),
        ("claude-native", "acceptEdits", None, False),
        ("cursor-native", "yolo", None, True),
        ("claude-native", "bypassPermissions", "acceptEdits", True),
        ("claude-native", "plan", "acceptEdits", False),
        ("codex-native", "bypass", "bypass", False),
    ],
)
def test_a_mode_exceeds_the_default_when_looser_or_skipping_without_one(
    harness: str, mode: str | None, default: str | None, exceeds: bool
) -> None:
    assert permission_mode_exceeds_default(harness, mode, default) is exceeds


@pytest.mark.parametrize(
    ("parent_harness", "parent_mode", "child_harness", "expected"),
    [
        ("claude-native", "auto", "claude-native", "auto"),
        ("claude-native", "auto", "codex-native", "approve-for-me"),
        ("claude-native", "auto", "cursor-native", "auto-review"),
        ("claude-native", "auto", "genie", "approve-for-me"),
        ("genie", "approve-for-me", "claude-native", "auto"),
        ("genie", "ask-for-approval", "genie", "ask-for-approval"),
        ("codex-native", "approve-for-me", "claude-native", "auto"),
        ("claude-native", "acceptEdits", "claude-native", "acceptEdits"),
        ("codex-native", "ask-for-approval", "codex-native", "ask-for-approval"),
        # No mode of the child's harness has the same meaning.
        ("claude-native", "acceptEdits", "codex-native", None),
        ("codex-native", "ask-for-approval", "claude-native", None),
        ("claude-native", "auto", "antigravity-native", None),
        ("claude-native", "auto", "claude-sdk", None),
        ("claude-native", "auto", None, None),
        # A child starts at its own default rather than a parent's.
        ("claude-native", "default", "claude-native", None),
        ("codex-native", "default", "claude-native", None),
        # A planning child would stop to ask before its first edit.
        ("claude-native", "plan", "codex-native", None),
        ("codex-native", "read-only", "codex-native", None),
        ("claude-native", "not-a-mode", "claude-native", None),
    ],
)
def test_inherited_permission_mode(
    parent_harness: str, parent_mode: str, child_harness: str | None, expected: str | None
) -> None:
    assert inherited_permission_mode(parent_harness, parent_mode, child_harness) == expected


@pytest.mark.parametrize(
    ("harness", "mode"),
    [
        (harness, mode)
        for harness, modes in PERMISSION_MODE_CONCEPTS.items()
        for mode in modes
        if mode in APPROVAL_SKIPPING_PERMISSION_MODES
    ],
)
@pytest.mark.parametrize("child_harness", ["claude-native", "codex-native", "cursor-native"])
def test_a_mode_that_skips_approval_is_not_inherited(
    harness: str, mode: str, child_harness: str
) -> None:
    assert inherited_permission_mode(harness, mode, child_harness) is None


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("claude-native", ["--permission-mode", "auto"]),
        (
            "codex-native",
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="auto_review"',
            ],
        ),
        ("cursor-native", ["--auto-review"]),
        ("devin-native", ["--permission-mode", "smart"]),
        # Antigravity's only other mode skips approval, so it keeps its default.
        ("antigravity-native", None),
        ("claude-sdk", None),
    ],
)
def test_automatic_review_launch_args(harness: str, expected: list[str] | None) -> None:
    assert automatic_review_launch_args(harness) == expected


@pytest.mark.parametrize(
    ("harness", "expected"),
    [
        ("claude-native", ["--permission-mode", "default"]),
        ("codex-native", PERMISSION_LAUNCH_ARGS["codex-native"]["ask-for-approval"]),
        # No flag names their prompting default, so they keep it.
        ("cursor-native", None),
        ("devin-native", None),
        ("claude-sdk", None),
    ],
)
def test_manual_review_launch_args(harness: str, expected: list[str] | None) -> None:
    assert manual_review_launch_args(harness) == expected


@pytest.mark.parametrize(
    "mode", [mode for mode, args in PERMISSION_LAUNCH_ARGS["codex-native"].items() if args]
)
def test_every_codex_mode_preset_is_dropped(mode: str) -> None:
    preset = PERMISSION_LAUNCH_ARGS["codex-native"][mode]
    assert without_codex_permission_args([*preset, "--verbose"]) == ["--verbose"]


@pytest.mark.parametrize(
    ("args", "named"),
    [
        (["--genie-permission-mode", "ask-for-approval"], "ask-for-approval"),
        (["--genie-permission-mode", "approve-for-me"], "approve-for-me"),
        (["--genie-permission-mode=approve-for-me"], "approve-for-me"),
        # A flag with a value Omnigent doesn't know asks, rather than naming no mode.
        (["--genie-permission-mode", "bypass"], "ask-for-approval"),
        (["--genie-permission-mode=full"], "ask-for-approval"),
        (["--genie-permission-mode"], "ask-for-approval"),
        # The last flag before the prompt separator wins, even when its value is invalid.
        (
            [
                "--genie-permission-mode",
                "ask-for-approval",
                "--genie-permission-mode",
                "full-access",
            ],
            "full-access",
        ),
        (
            ["--genie-permission-mode", "full-access", "--genie-permission-mode", "bogus"],
            "ask-for-approval",
        ),
        (
            ["--genie-permission-mode", "full-access", "--genie-permission-mode=approve-for-me"],
            "approve-for-me",
        ),
        (
            [
                "--genie-permission-mode",
                "full-access",
                "--",
                "--genie-permission-mode",
                "ask-for-approval",
            ],
            "full-access",
        ),
        # Unflagged: created before Genie had modes, or by a client that sends none.
        (["--", "--genie-permission-mode", "full-access"], None),
        (["--sandbox", "read-only"], None),
        ([], None),
        (None, None),
    ],
)
def test_genie_reads_its_mode_from_launch_args(args: list[str] | None, named: str | None) -> None:
    from omnigent.entities import Conversation
    from omnigent.server.scheduled.harness_settings import _launch_permission_mode

    session = Conversation.__new__(Conversation)
    session.terminal_launch_args = args
    session.labels = {}

    assert genie_permission_mode_from_launch_args(args) == named
    assert _launch_permission_mode(session, "genie") == named
    # A session whose args name no mode runs with full access, as before Genie had modes.
    assert genie_session_permission_mode(args) == (named or "full-access")


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--sandbox=read-only", "-a=never", "--model", "opus"], ["--model", "opus"]),
        (["-s", "read-only", "-a", "never"], []),
        (["--dangerously-bypass-approvals-and-sandbox"], []),
        (["--config=approval_policy=never", "-c", "sandbox_mode=read-only"], []),
        (["-c", "model=gpt-5", "--config=model_reasoning_effort=high"], None),
        (["-c", "sandbox_mode"], None),
        (["--config=sandbox_mode", "-c=approval_policy"], None),
        (["-c", "--verbose"], None),
        (["-c", "--sandbox", "workspace-write", "--verbose"], ["-c", "--verbose"]),
        (["--sandbox", "--permission-mode", "plan"], ["--permission-mode", "plan"]),
        (["-c"], None),
        (None, []),
    ],
    ids=[
        "joined-forms",
        "short-forms",
        "bypass-flag",
        "permission-config-keys",
        "other-config-keys-kept",
        "claude-continue-with-permission-key-prompt",
        "joined-config-without-assignment-kept",
        "claude-continue-flag-kept",
        "claude-continue-before-codex-flag",
        "valueless-selector-before-option",
        "trailing-config-flag-kept",
        "none",
    ],
)
def test_without_codex_permission_args(args: list[str] | None, expected: list[str] | None) -> None:
    assert without_codex_permission_args(args) == (args if expected is None else expected)


@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (None, ["--genie-permission-mode", "ask-for-approval"]),
        (
            ["--", "prompt"],
            ["--genie-permission-mode", "ask-for-approval", "--", "prompt"],
        ),
        # A mode chosen or inherited before stays.
        (
            ["--genie-permission-mode", "approve-for-me"],
            ["--genie-permission-mode", "approve-for-me"],
        ),
        (["--genie-permission-mode=approve-for-me"], ["--genie-permission-mode=approve-for-me"]),
    ],
)
def test_an_agent_created_genie_session_asks_unless_it_names_a_mode(
    args: list[str] | None, expected: list[str]
) -> None:
    assert genie_agent_created_launch_args(args) == expected
