"""Browser E2E: re-authenticate through ``/auth/reauth`` to let an ``osudo`` command run (#3610).

Real servers in their own processes, the real built SPA, Chromium's own WebAuthn stack with a
virtual authenticator, and the fake IdP over HTTP. A request is raised as the gate raises it, and
the test checks the gate's side got its grant. Covers the passkey and the SSO sign-in on the web,
and a mobile app sending the user through a system browser tab; the password on the card is
``tests/e2e_ui/approvals/test_osudo_inbox_badge.py``'s.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from playwright.sync_api import Browser, BrowserContext, Page, expect

from tests.e2e_ui.approvals.test_osudo_inbox_badge import _raise_sudo_request, _wait_status
from tests.e2e_ui.auth._accounts_server import ADMIN_USERNAME, AccountsServer, sign_in_as_admin
from tests.e2e_ui.auth._oidc_server import OIDCServer, spawn_oidc_server
from tests.e2e_ui.auth.test_passkey_login_e2e import (  # noqa: F401 - accounts_server is a fixture
    _add_authenticator,
    _enrol_passkey,
    _pkce_pair,
    _post,
    accounts_server,
)

_APP_LINK = "omnigent://reauth/callback?state=e2e-state"
_COMMAND = "/usr/bin/systemctl restart web"
_CHOICE = {"duration": "once", "scope": "host"}
_VIEWPORTS = ((1500, 900), (390, 844), (360, 800))


@pytest.fixture
def oidc_server(
    built_spa: None, mock_llm_server_url: str, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[OIDCServer]:
    yield from spawn_oidc_server(
        mock_llm_server_url,
        tmp_path_factory.mktemp("e2e_ui_reauth_sso"),
        extra_env={"OMNIGENT_FEATURES": "approval_broker"},
    )


def _raise_card(page: Page, base_url: str) -> tuple[dict[str, str], str]:
    """Enrol a host as the signed-in owner and run osudo on it; return its headers and the id."""
    host_id = uuid.uuid4().hex
    status, minted = _post(page, f"/v1/hosts/{host_id}/osudo-token", {"name": host_id[:8]})
    assert status == 200, minted
    gate = {"X-Omnigent-Osudo-Token": minted["token"], "X-Omnigent-Host-Id": host_id}
    return gate, _raise_sudo_request(base_url, gate, _COMMAND.split())


def test_a_passkey_approves_an_osudo_card(
    accounts_server: AccountsServer,  # noqa: F811
    page: Page,
) -> None:
    _add_authenticator(page)
    sign_in_as_admin(page, accounts_server)
    _enrol_passkey(page, accounts_server)
    gate, request_id = _raise_card(page, accounts_server.base_url)

    # Being signed in approves nothing.
    status, _refused = _post(page, f"/v1/approvals/requests/{request_id}/approve", _CHOICE)
    assert status == 403

    page.goto(f"{accounts_server.public_url}/inbox")
    card = page.get_by_test_id("hard-approval-card").filter(has_text=_COMMAND)
    card.get_by_role("button", name="Approve with passkey").click()
    expect(card).to_have_count(0, timeout=20_000)
    decision = _wait_status(accounts_server.base_url, gate, request_id)
    assert decision["approved"] is True and decision["grant"]["signed_token"]


def test_an_sso_sign_in_approves_an_osudo_card(oidc_server: OIDCServer, page: Page) -> None:
    page.goto(oidc_server.public_url)
    page.locator("#fake-idp-continue").click()
    expect(page.locator('[data-testid="sidebar-brand"]')).to_be_visible(timeout=20_000)
    gate, request_id = _raise_card(page, oidc_server.base_url)

    page.goto(f"{oidc_server.public_url}/inbox")
    card = page.get_by_test_id("hard-approval-card").filter(has_text=_COMMAND)
    card.get_by_role("button", name="Approve with sign-in").click()
    # The provider is asked for a sign-in made now, whatever session it holds.
    sign_in = page.locator("#fake-idp-continue")
    expect(sign_in).to_be_visible(timeout=20_000)
    assert "prompt=login" in page.url and "max_age=0" in page.url
    sign_in.click()

    # Back on the card, which finishes by itself.
    expect(page).to_have_url(f"{oidc_server.public_url}/inbox", timeout=20_000)
    expect(card).to_have_count(0, timeout=20_000)
    decision = _wait_status(oidc_server.base_url, gate, request_id)
    assert decision["approved"] is True


def _confirm_in_tab(tab: Page, url: str) -> str:
    """Confirm with the passkey on the page the app opened; return the code its link carries."""
    tab.goto(url)
    expect(tab.get_by_text(_COMMAND)).to_be_visible(timeout=20_000)
    expect(tab.get_by_text(ADMIN_USERNAME, exact=True)).to_be_visible()
    for width, height in _VIEWPORTS:
        tab.set_viewport_size({"width": width, "height": height})
        button = tab.get_by_role("button", name="Confirm with passkey")
        expect(button).to_be_in_viewport(ratio=1)
        overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        assert tab.evaluate(overflow) <= 0, (width, height)
    tab.get_by_role("button", name="Confirm with passkey").click()
    open_app = tab.get_by_role("link", name="Open the app")
    expect(open_app).to_be_visible(timeout=20_000)
    link = open_app.get_attribute("href")
    assert link is not None and link.startswith(f"{_APP_LINK}&code=")
    return link.removeprefix(f"{_APP_LINK}&code=")


def _tab_with_passkey(context: BrowserContext, credential: dict) -> Page:
    tab = context.new_page()
    cdp, authenticator_id = _add_authenticator(tab)
    cdp.send(
        "WebAuthn.addCredential",
        {"authenticatorId": authenticator_id, "credential": credential},
    )
    return tab


def test_a_mobile_app_approves_through_a_browser_tab(
    accounts_server: AccountsServer,  # noqa: F811
    page: Page,
    browser: Browser,
) -> None:
    # `page` is the app's WebView; the system browser shares nothing with it but the passkey.
    cdp, authenticator_id = _add_authenticator(page)
    sign_in_as_admin(page, accounts_server)
    _enrol_passkey(page, accounts_server)
    gate, request_id = _raise_card(page, accounts_server.base_url)
    verifier, challenge = _pkce_pair()
    begin = {
        "purpose": "approval",
        "request_id": request_id,
        **_CHOICE,
        "redirect_uri": _APP_LINK,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }

    def confirmed_code(system_browser: BrowserContext) -> str:
        status, begun = _post(page, "/auth/reauth/begin", begin)
        assert status == 200, begun
        [credential] = cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})[
            "credentials"
        ]
        # The server saw the last tab count further than the app's copy of the passkey.
        credential["signCount"] += 10 * len(system_browser.pages)
        tab = _tab_with_passkey(system_browser, credential)
        code = _confirm_in_tab(tab, f"{accounts_server.public_url}{begun['url']}")
        # The tab is not signed in, and has no proof of its own to use.
        assert _post(tab, "/auth/reauth/begin", begin)[0] == 401
        return code

    approve = f"/v1/approvals/requests/{request_id}/approve"
    system_browser = browser.new_context()
    try:
        # An app that catches the link has the code but not the verifier.
        caught = confirmed_code(system_browser)
        stolen = {"code": caught, "code_verifier": _pkce_pair()[0]}
        assert _post(page, "/auth/reauth/exchange", stolen)[0] == 403
        assert _post(page, approve, {**_CHOICE, "reauth_proof": caught})[0] == 403

        code = confirmed_code(system_browser)
        redeem = {"code": code, "code_verifier": verifier}
        status, exchanged = _post(page, "/auth/reauth/exchange", redeem)
        assert status == 200, exchanged
        assert _post(page, "/auth/reauth/exchange", redeem)[0] == 403
    finally:
        system_browser.close()

    proof = {"reauth_proof": exchanged["proof"]}
    # For exactly what was confirmed, and once.
    status, approved = _post(page, approve, {**_CHOICE, **proof})
    assert status == 200, approved
    decision = _wait_status(accounts_server.base_url, gate, request_id)
    assert decision["approved"] is True
    _gate, other = _raise_card(page, accounts_server.base_url)
    replay = _post(page, f"/v1/approvals/requests/{other}/approve", {**_CHOICE, **proof})
    assert replay[0] == 403
