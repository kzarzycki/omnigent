"""Browser E2E: an osudo request raises the Inbox badge and card, and resolving it drains them
(#2478, #2473).

A real accounts-mode server (`approval_broker` on, so the owner's account password is a step-up
method) and the real built SPA. Requests are raised the way the gate raises them: `POST
/v1/approvals/requests` with the per-host osudo token. The test asserts in a real browser that
the left-sidebar Inbox badge counts a card created while the page is open (the broker query
polls every 3s, no reload), that the Inbox card names the host by its human-readable name beside
the command, that approving with the account password from the card releases the waiting `osudo`
with a signed grant and decrements the badge, and that denying from the UI and from the API each
decrement it too. Passkey and end-to-end execution are covered over real HTTP in
`tests/host/test_osudo_live_e2e.py`.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from playwright.sync_api import Locator, Page, expect

from omnigent.host.osudo.security import SHELL_FILTER_HINT
from tests.e2e_ui.auth._accounts_server import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    AccountsServer,
    spawn_accounts_server,
)

_HOST_NAME = "browser-e2e-box"
_BADGE_TIMEOUT_MS = 20_000  # the broker query refetches every 3s


@pytest.fixture
def accounts_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[AccountsServer]:
    monkeypatch.setenv("OMNIGENT_FEATURES", "approval_broker")
    server_tmp: Path = tmp_path_factory.mktemp("e2e_ui_osudo_inbox")
    yield from spawn_accounts_server(mock_llm_server_url, server_tmp)


def _raise_sudo_request(
    base: str,
    headers: dict[str, str],
    argv: list[str],
    risk_warnings: list[dict[str, str]] | None = None,
) -> str:
    resp = httpx.post(
        f"{base}/v1/approvals/requests",
        headers=headers,
        json={
            "action_kind": "sudo",
            "argv": argv,
            "cwd": "/srv/app",
            "caller_uid": 1000,
            "unattributed": True,
            "request_nonce": uuid.uuid4().hex,
            "argv0_sha256": "a" * 64,
            "risk_warnings": risk_warnings or [],
        },
    )
    assert resp.status_code == 202, resp.text
    return resp.json()["request_id"]


def _badge(page: Page) -> Locator:
    return page.get_by_test_id("inbox-button").locator("[aria-label$='waiting']")


def _expect_badge(page: Page, count: int) -> None:
    if count == 0:
        expect(_badge(page)).to_have_count(0, timeout=_BADGE_TIMEOUT_MS)
        return
    label = "1 inbox item waiting" if count == 1 else f"{count} inbox items waiting"
    expect(_badge(page)).to_have_attribute("aria-label", label, timeout=_BADGE_TIMEOUT_MS)


def _browser_post(page: Page, path: str, body: dict) -> tuple[int, dict]:
    """POST as the signed-in owner, from inside the page (its cookie, its origin)."""
    status, payload = page.evaluate(
        """async ([path, body]) => {
            const r = await fetch(path, {
                method: "POST",
                headers: {"Content-Type": "application/json"},
                body: JSON.stringify(body),
            });
            return [r.status, await r.json().catch(() => ({}))];
        }""",
        [path, body],
    )
    return status, payload


def _wait_status(base: str, headers: dict[str, str], request_id: str) -> dict:
    resp = httpx.get(
        f"{base}/v1/approvals/requests/{request_id}/wait", params={"timeout": 5}, headers=headers
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


def test_osudo_request_raises_and_drains_the_inbox_badge(
    page: Page, accounts_server: AccountsServer
) -> None:
    base, public = accounts_server.base_url, accounts_server.public_url  # REST / browser origin
    page.goto(f"{public}/login")
    page.locator("#login-username").fill(ADMIN_USERNAME)
    page.locator("#login-password").fill(ADMIN_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_test_id("inbox-button")).to_be_visible(timeout=20_000)
    expect(_badge(page)).to_have_count(0)

    # Enrol the host the way `omnigent host osudo install` does: the owner mints its osudo token.
    host_id = uuid.uuid4().hex
    status, minted = _browser_post(page, f"/v1/hosts/{host_id}/osudo-token", {"name": _HOST_NAME})
    assert status == 200, minted
    headers = {
        "X-Omnigent-Osudo-Token": minted["token"],
        "X-Omnigent-Host-Id": host_id,
    }

    # A request raised while the page is open shows up on the badge without a reload.
    deny_ui = _raise_sudo_request(base, headers, ["/usr/bin/id"])
    _expect_badge(page, 1)
    approve_ui = _raise_sudo_request(base, headers, ["/usr/bin/whoami"])
    deny_api = _raise_sudo_request(base, headers, ["/usr/bin/uptime"])
    _expect_badge(page, 3)

    page.get_by_test_id("inbox-button").click()
    cards = page.get_by_test_id("hard-approval-card")
    expect(cards).to_have_count(3, timeout=_BADGE_TIMEOUT_MS)
    # #2473: the card names the host humanly, not only by its raw id.
    expect(page.get_by_test_id("hard-approval-host").first).to_contain_text(_HOST_NAME)

    # Deny from the UI: the card goes and the badge drops.
    cards.filter(has_text="/usr/bin/id").get_by_role("button", name="Deny").click()
    expect(cards).to_have_count(2, timeout=_BADGE_TIMEOUT_MS)
    _expect_badge(page, 2)
    assert _wait_status(base, headers, deny_ui)["status"] == "denied"

    # Approve from the UI with the account password (step-up): the waiting osudo gets a grant.
    card = cards.filter(has_text="/usr/bin/whoami")
    card.get_by_role("button", name="Approve with password").click()
    card.get_by_placeholder("Account password").fill(ADMIN_PASSWORD)
    card.get_by_role("button", name="Confirm").click()
    expect(cards.filter(has_text="/usr/bin/whoami")).to_have_count(0, timeout=_BADGE_TIMEOUT_MS)
    _expect_badge(page, 1)
    decision = _wait_status(base, headers, approve_ui)
    assert decision["status"] == "approved" and decision["approved"] is True
    assert decision["grant"]["signed_token"]

    # Resolve the last one elsewhere (API): the open page drains on its next poll.
    status, denied = _browser_post(page, f"/v1/approvals/requests/{deny_api}/deny", {})
    assert status == 200, denied
    _expect_badge(page, 0)
    expect(cards).to_have_count(0, timeout=_BADGE_TIMEOUT_MS)


def test_lone_shell_filter_hint_is_not_shown_as_a_security_warning(
    page: Page, accounts_server: AccountsServer
) -> None:
    base, public = accounts_server.base_url, accounts_server.public_url
    page.goto(f"{public}/login")
    page.locator("#login-username").fill(ADMIN_USERNAME)
    page.locator("#login-password").fill(ADMIN_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    expect(page.get_by_test_id("inbox-button")).to_be_visible(timeout=20_000)

    host_id = uuid.uuid4().hex
    status, minted = _browser_post(page, f"/v1/hosts/{host_id}/osudo-token", {"name": _HOST_NAME})
    assert status == 200, minted
    headers = {"X-Omnigent-Osudo-Token": minted["token"], "X-Omnigent-Host-Id": host_id}
    _raise_sudo_request(
        base,
        headers,
        ["/usr/bin/bash", "-c", "docker ps -a | head"],
        [{"code": "shell_output_filter", "severity": "warning", "message": SHELL_FILTER_HINT}],
    )

    page.get_by_test_id("inbox-button").click()
    card = page.get_by_test_id("hard-approval-card")
    expect(card.get_by_test_id("hard-approval-hints")).to_contain_text(
        SHELL_FILTER_HINT, timeout=_BADGE_TIMEOUT_MS
    )
    expect(card.get_by_test_id("hard-approval-risk-warnings")).to_have_count(0)
