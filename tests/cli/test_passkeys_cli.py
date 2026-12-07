"""Unit tests for the ``omnigent passkeys enroll-code`` CLI helper."""

from __future__ import annotations

import pytest
from click.testing import CliRunner

from omnigent.cli_passkeys import passkeys_group
from omnigent.stores.approval_store import SqlAlchemyApprovalStore


def test_passkeys_enroll_code_mints_redeemable_single_use_code(
    tmp_path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_APPROVAL_STEP_UP", raising=False)
    db_uri = f"sqlite:///{tmp_path / 'cli_passkeys.db'}"
    runner = CliRunner()
    result = runner.invoke(
        passkeys_group,
        ["enroll-code", "--user", "alice@example.test", "--ttl", "300", "--database-uri", db_uri],
    )
    assert result.exit_code == 0, result.output
    code_line = next(line for line in result.output.splitlines() if line.startswith("Code:"))
    code = code_line.split(":", 1)[1].strip()
    assert len(code) >= 24

    store = SqlAlchemyApprovalStore(db_uri)
    # Wrong user cannot redeem.
    assert store.redeem_enrolment_code("bob@example.test", code) is False
    # Right user redeems once; second attempt fails.
    assert store.redeem_enrolment_code("alice@example.test", code) is True
    assert store.redeem_enrolment_code("alice@example.test", code) is False


@pytest.mark.parametrize("value", ["oidc", "odic"])
def test_passkeys_enroll_code_refused_unless_passkeys_are_on(
    tmp_path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    """OMNIGENT_APPROVAL_STEP_UP=oidc (or a typo of it) mints no enrolment code."""
    monkeypatch.setenv("OMNIGENT_APPROVAL_STEP_UP", value)
    db_uri = f"sqlite:///{tmp_path / 'cli_passkeys.db'}"
    result = CliRunner().invoke(
        passkeys_group, ["enroll-code", "--user", "alice@example.test", "--database-uri", db_uri]
    )
    assert result.exit_code != 0
    assert "OMNIGENT_APPROVAL_STEP_UP" in result.output
    assert "Code:" not in result.output
