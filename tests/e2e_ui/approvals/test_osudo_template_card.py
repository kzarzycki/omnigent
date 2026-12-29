"""Browser E2E: an osudo card offers its command template, and granting it stops the cards (#3902).

The same real accounts-mode server, SPA and per-host osudo token as
`test_osudo_inbox_badge.py`. The test asserts in a real browser, on a desktop and two phone
viewports, that a matched card preselects approving the exact command once, that picking the
template swaps the durations to the lasting ones, that approving it with the account password
lets a different command of that template through without a card, and that revoking it from the
Grants page brings the card back. An unmatched command offers no template.
"""

from __future__ import annotations

import uuid

import httpx
import pytest
from playwright.sync_api import Page, expect

from omnigent.host.osudo.templates import COMMAND_TEMPLATES
from tests.e2e_ui.approvals.test_osudo_inbox_badge import (
    _BADGE_TIMEOUT_MS,
    _browser_post,
    _raise_sudo_request,
    accounts_server,
)
from tests.e2e_ui.auth._accounts_server import ADMIN_PASSWORD, ADMIN_USERNAME, AccountsServer

__all__ = ["accounts_server"]

_PRUNE = ["/usr/bin/docker", "builder", "prune", "-f"]


@pytest.mark.parametrize("viewport", [(1500, 900), (390, 844), (360, 800)])
def test_osudo_card_grants_its_template_until_revoked(
    page: Page,
    accounts_server: AccountsServer,
    viewport: tuple[int, int],
) -> None:
    base, public = accounts_server.base_url, accounts_server.public_url
    page.set_viewport_size({"width": viewport[0], "height": viewport[1]})
    page.goto(f"{public}/login")
    page.locator("#login-username").fill(ADMIN_USERNAME)
    page.locator("#login-password").fill(ADMIN_PASSWORD)
    page.get_by_role("button", name="Sign in").click()
    page.wait_for_url(lambda url: "/login" not in url, timeout=20_000)

    host_id = uuid.uuid4().hex
    status, minted = _browser_post(
        page, f"/v1/hosts/{host_id}/osudo-token", {"name": "browser-e2e-box"}
    )
    assert status == 200, minted
    headers = {
        "X-Omnigent-Osudo-Token": minted["token"],
        "X-Omnigent-Host-Id": host_id,
        "X-Omnigent-Osudo-Templates": ",".join(COMMAND_TEMPLATES),
    }
    _raise_sudo_request(base, headers, _PRUNE)
    _raise_sudo_request(base, headers, [*_PRUNE, "--all"])

    page.goto(f"{public}/inbox")
    cards = page.get_by_test_id("hard-approval-card")
    expect(cards).to_have_count(2, timeout=_BADGE_TIMEOUT_MS)

    # --all is outside the template: exact options only.
    unmatched = cards.filter(has_text="--all")
    expect(unmatched.get_by_role("radiogroup", name="Grant covers")).to_have_count(0)
    unmatched.get_by_role("button", name="Deny").click()
    expect(cards).to_have_count(1, timeout=_BADGE_TIMEOUT_MS)

    durations = cards.get_by_role("radiogroup", name="Grant duration").get_by_role("radio")
    expect(cards.get_by_role("radio", name="This exact command")).to_be_checked()
    expect(durations).to_have_text(["Once"])
    expect(cards.get_by_role("button", name="Approve once with password")).to_be_visible()

    cards.get_by_role("radio", name="docker builder prune").click()
    expect(durations).to_have_text(["1 hour", "Until revoked"])
    expect(cards.get_by_test_id("hard-approval-target-description")).to_contain_text(
        "from any directory"
    )
    approve = cards.get_by_role("button", name="Approve docker builder prune with password")
    card_box, button_box = cards.bounding_box(), approve.bounding_box()
    assert card_box and button_box
    assert button_box["x"] + button_box["width"] <= card_box["x"] + card_box["width"]
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")

    approve.click()
    cards.get_by_placeholder("Account password").fill(ADMIN_PASSWORD)
    cards.get_by_role("button", name="Confirm").click()
    expect(cards).to_have_count(0, timeout=_BADGE_TIMEOUT_MS)

    # Another command of the template, from another directory, runs without a card.
    variant = {
        "argv": [*_PRUNE, "--filter", "until=24h"],
        "cwd": "/elsewhere",
        "caller_uid": 1000,
        "unattributed": True,
        "request_nonce": uuid.uuid4().hex,
        "argv0_sha256": "a" * 64,
    }
    covered = httpx.post(f"{base}/v1/approvals/requests", headers=headers, json=variant)
    assert (covered.status_code, covered.json()["status"]) == (200, "granted"), covered.text

    page.goto(f"{public}/grants")
    row = page.locator("[data-testid^='grant-row-']")
    expect(row).to_contain_text("docker builder prune")
    row.get_by_role("button", name="Revoke").click()
    expect(row).to_have_count(0)
    asked = httpx.post(f"{base}/v1/approvals/requests", headers=headers, json=variant)
    assert asked.status_code == 202, asked.text
