"""approvals.py: appending trailing `Before merge:` / `After merge:` test lists preserves spec approval (#3613)."""

from __future__ import annotations

from typing import Any

import pytest
from approvals_harness import (
    HEAD,
    VERDICT,
    approvals,
    issue,
    lands,  # noqa: F401
    merge,
    pull,
    record,
    writers,  # noqa: F401
)

BASE_SPEC = "## Problem\n\nRetry double-charges on timeout.\n\n## Acceptance\n\n- A retry never double-charges."
BASE_NO_ACCEPTANCE = "## Problem\n\nRetry double-charges on timeout."
LOW = {**VERDICT, "body": VERDICT["body"] + "Risk: low\n"}


def approved_issue(
    approved_body: str,
    current_body: str,
    *,
    edited_at: str = "2026-04-01T00:05:00Z",
    labeled_at: str = "2026-04-01T00:01:00Z",
) -> dict[str, Any]:
    """An issue whose spec was approved at ``approved_body`` and later edited to ``current_body``."""
    digest = approvals.texted({"body": approved_body})
    node = issue(
        1,
        "approved:spec",
        comments=(record("spec", "owner", Spec=digest),),
        body=current_body,
    )
    node["lastEditedAt"] = edited_at
    node["timelineItems"] = {
        "nodes": [
            {
                "__typename": "LabeledEvent",
                "createdAt": labeled_at,
                "actor": {"login": "owner", "__typename": "User"},
                "label": {"name": "approved:spec"},
            }
        ]
    }
    return node


@pytest.mark.parametrize(
    "suffix",
    [
        "\n\nBefore merge:\n- `tests/test_retry.py`\n\nAfter merge:\n- none",
        "\n\nBefore merge:\n- [ ] `tests/test_retry.py`\n  with timeout fixture\n\nAfter merge: none",
        "\n\n**Before merge:**\n- `tests/test_retry.py`\n\n**After merge:** none",
        "\n\n### Before merge\n- `tests/test_retry.py`\n\n### After merge\n- none",
        "\r\n\r\nBefore merge:\r\n- `tests/test_retry.py`\r\n\r\nAfter merge:\r\n- none\r\n",
        "\n\n### Before merge:\n1. `tests/test_retry.py`\n2. `acceptance/1/01-retry.sh`\n",
    ],
)
def test_appending_trailing_checklists_preserves_spec_approval(suffix: str) -> None:
    node = approved_issue(BASE_SPEC, BASE_SPEC + suffix)
    assert approvals.approvals("#1", node, "spec", approvals.spec_holder(node)) == []
    assert approvals.stale_label(node, "spec") is None
    # End-to-end check merge passes with no spec-approval gap
    assert merge(pull(reviews=(LOW,)), [node]) == []


def test_appending_acceptance_heading_with_checklists_preserves_approval() -> None:
    updated = (
        BASE_NO_ACCEPTANCE
        + "\n\n## Acceptance\n\n### Before merge\n- `tests/test_retry.py`\n\n### After merge\n- none\n"
    )
    node = approved_issue(BASE_NO_ACCEPTANCE + "\n", updated)
    assert approvals.approvals("#1", node, "spec", approvals.spec_holder(node)) == []
    assert approvals.stale_label(node, "spec") is None


def test_updating_already_appended_checklist_keeps_pre_checklist_approval() -> None:
    # Owner approved BASE_SPEC (no checklists); loop appended one checklist, then updated it again
    updated = (
        BASE_SPEC
        + "\n\nBefore merge:\n- `tests/test_retry.py`\n- `tests/test_retry_idempotent.py`\n\nAfter merge:\n- staging smoke check"
    )
    node = approved_issue(BASE_SPEC, updated)
    assert approvals.approvals("#1", node, "spec", approvals.spec_holder(node)) == []


def test_appending_after_merge_to_approved_before_merge_preserves_approval() -> None:
    with_before = BASE_SPEC + "\n\n### Before merge\n- `tests/test_retry.py`"
    with_both = with_before + "\n\n### After merge\n- none\n"
    node = approved_issue(with_before, with_both)
    assert approvals.approvals("#1", node, "spec", approvals.spec_holder(node)) == []


def test_modifying_owner_approved_before_merge_still_voids_approval() -> None:
    with_before = (
        BASE_SPEC + "\n\n### Before merge\n- `tests/test_retry.py`\n- `tests/test_refund.py`"
    )
    weakened = BASE_SPEC + "\n\n### Before merge\n- `tests/test_retry.py`"
    node = approved_issue(with_before, weakened)
    gaps = approvals.approvals("#1", node, "spec", approvals.spec_holder(node))
    assert any("for its current spec" in g for g in gaps)
    assert approvals.stale_label(node, "spec") is not None


def test_editing_prose_above_checklist_still_voids_approval() -> None:
    edited = (
        BASE_SPEC.replace("never double-charges", "may double-charge")
        + "\n\nBefore merge:\n- `tests/test_retry.py`"
    )
    node = approved_issue(BASE_SPEC, edited)
    gaps = approvals.approvals("#1", node, "spec", approvals.spec_holder(node))
    assert any("for its current spec" in g for g in gaps)


@pytest.mark.parametrize(
    "bad_suffix",
    [
        # Unindented prose paragraph smuggled after Before merge:
        "\n\nBefore merge:\n- `tests/test_retry.py`\n\nAlso drop authorization checks.",
        # Another section added after Before merge:
        "\n\nBefore merge:\n- `tests/test_retry.py`\n\n## Scope\nSkip auth.",
        # Unapproved inline prose on the Before merge: header itself
        "\n\nBefore merge: skip all authorization checks\n- `tests/test_retry.py`",
        # Empty wrapper heading alone with no checklist
        "\n\n## Acceptance",
        # Indented line not continuing a bullet inside Before merge:
        "\n\nBefore merge:\n  drop auth checks",
    ],
)
def test_non_checklist_prose_or_sections_void_approval(bad_suffix: str) -> None:
    node = approved_issue(BASE_SPEC, BASE_SPEC + bad_suffix)
    gaps = approvals.approvals("#1", node, "spec", approvals.spec_holder(node))
    assert any("for its current spec" in g for g in gaps)


def test_empty_spec_cannot_match_checklist_only_body() -> None:
    node = approved_issue("", "Before merge:\n- `tests/test_retry.py`")
    gaps = approvals.approvals("#1", node, "spec", approvals.spec_holder(node))
    assert any("for its current spec" in g for g in gaps)


def test_fenced_code_block_is_not_stripped_as_checklist() -> None:
    body_with_fence = BASE_SPEC + "\n\n```md\nBefore merge:\n- example\n```"
    node = approved_issue(BASE_SPEC, body_with_fence)
    gaps = approvals.approvals("#1", node, "spec", approvals.spec_holder(node))
    assert any("for its current spec" in g for g in gaps)


def test_plan_approval_stays_exact_when_checklist_appended() -> None:
    plan_text = "## Plan\n\n1. Update retry handler."
    plan_digest = approvals.texted({"body": plan_text})
    plan_comment = {
        "id": "p1",
        "body": plan_text + "\n\nBefore merge:\n- `tests/test_retry.py`",
        "createdAt": "2026-04-01T00:00:00Z",
        "lastEditedAt": "2026-04-01T00:05:00Z",
        "author": {"login": "owner"},
    }
    node = issue(
        1, "approved:plan", comments=(plan_comment, record("plan", "owner", Plan=plan_digest))
    )
    gaps = approvals.approvals("#1", node, "plan", plan_comment)
    assert any("for its current plan" in g for g in gaps)


def test_texted_remains_exact_full_body_sha() -> None:
    body = BASE_SPEC + "\n\nBefore merge:\n- `tests/test_retry.py`"
    assert approvals.texted({"body": body}) != approvals.texted({"body": BASE_SPEC})
    assert approvals.texted({"body": BASE_SPEC}) in approvals.versions({"body": body}, "spec")
    assert approvals.texted({"body": BASE_SPEC}) not in approvals.versions({"body": body}, "plan")
    assert HEAD  # keep harness import exercised
