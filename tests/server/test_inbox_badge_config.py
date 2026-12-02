"""The setup default for the sidebar Inbox badge (``OMNIGENT_INBOX_BADGE`` / ``inbox_badge``)."""

from __future__ import annotations

import logging

import pytest

from omnigent.server.server_config import INBOX_BADGE_ENV_VAR, load_inbox_badge


def test_unset_is_all_so_upstream_behavior_is_kept() -> None:
    assert load_inbox_badge({}, {}) == "all"


@pytest.mark.parametrize("blank", ["", "   "])
def test_blank_env_and_blank_yaml_are_all(blank: str) -> None:
    assert load_inbox_badge({"inbox_badge": blank}, {INBOX_BADGE_ENV_VAR: blank}) == "all"


def test_env_approvals_only() -> None:
    assert load_inbox_badge({}, {INBOX_BADGE_ENV_VAR: "approvals_only"}) == "approvals_only"


def test_yaml_alone_works() -> None:
    assert load_inbox_badge({"inbox_badge": "approvals_only"}, {}) == "approvals_only"


def test_env_wins_over_yaml() -> None:
    config = {"inbox_badge": "approvals_only"}
    assert load_inbox_badge(config, {INBOX_BADGE_ENV_VAR: "all"}) == "all"
    assert load_inbox_badge({"inbox_badge": "all"}, {INBOX_BADGE_ENV_VAR: "approvals_only"}) == (
        "approvals_only"
    )


def test_blank_env_falls_through_to_yaml() -> None:
    assert load_inbox_badge({"inbox_badge": "approvals_only"}, {INBOX_BADGE_ENV_VAR: " "}) == (
        "approvals_only"
    )


@pytest.mark.parametrize("raw", ["APPROVALS_ONLY", "  approvals_only\n", "All"])
def test_case_and_whitespace_are_tolerated(raw: str) -> None:
    expected = "all" if raw.strip().lower() == "all" else "approvals_only"
    assert load_inbox_badge({}, {INBOX_BADGE_ENV_VAR: raw}) == expected


@pytest.mark.parametrize("garbage", ["nope", "approvals", "true"])
def test_garbage_is_all_with_a_warning(garbage: str, caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert load_inbox_badge({}, {INBOX_BADGE_ENV_VAR: garbage}) == "all"
    assert INBOX_BADGE_ENV_VAR in caplog.text


def test_garbage_yaml_is_all_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING):
        assert load_inbox_badge({"inbox_badge": 7}, {}) == "all"
    assert "inbox_badge" in caplog.text
