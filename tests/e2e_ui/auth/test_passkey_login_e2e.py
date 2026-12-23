"""Browser E2E: enrol a passkey, sign out, sign in with it, and hand a sign-in to the mobile app.

A real accounts-mode server (``create_app`` in its own process), the real built SPA, and
Chromium's own WebAuthn stack with a virtual authenticator attached over CDP
(``WebAuthn.addVirtualAuthenticator``): the browser builds and signs every credential and the
server verifies it over HTTP. Nothing of ``navigator.credentials`` or the API is stubbed.

Served from ``localhost``, the one plain-HTTP host browsers allow WebAuthn on.
"""

from __future__ import annotations

import base64
import hashlib
import re
import secrets
from collections.abc import Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, CDPSession, Page, expect

from tests.e2e_ui.auth._accounts_server import (
    ADMIN_PASSWORD,
    ADMIN_USERNAME,
    AccountsServer,
    sign_in_as_admin,
    spawn_accounts_server,
)

_APP_REDIRECT = "omnigent://auth/callback?state=e2e-state"
# The virtual authenticator answers the autofill offer by itself, as if the user had picked the
# passkey at once. Tests of the button and of the password form keep that offer from being made.
_NO_AUTOFILL = "PublicKeyCredential.isConditionalMediationAvailable = async () => false;"


@pytest.fixture
def accounts_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[AccountsServer]:
    monkeypatch.setenv("OMNIGENT_FEATURES", "approval_broker")
    server_tmp: Path = tmp_path_factory.mktemp("e2e_ui_passkey_login")
    yield from spawn_accounts_server(mock_llm_server_url, server_tmp, browser_host="localhost")


def _add_authenticator(page: Page) -> tuple[CDPSession, str]:
    """Attach a platform authenticator that verifies its user, like a phone or laptop."""
    cdp = page.context.new_cdp_session(page)
    cdp.send("WebAuthn.enable")
    added = cdp.send(
        "WebAuthn.addVirtualAuthenticator",
        {
            "options": {
                "protocol": "ctap2",
                "transport": "internal",
                "hasResidentKey": True,
                "hasUserVerification": True,
                "isUserVerified": True,
                "automaticPresenceSimulation": True,
            }
        },
    )
    return cdp, added["authenticatorId"]


def _enrol_passkey(page: Page, server: AccountsServer) -> None:
    page.goto(f"{server.public_url}/settings/passkeys")
    page.locator("#passkey-name").fill("Virtual phone")
    page.locator("#passkey-password").fill(ADMIN_PASSWORD)
    page.get_by_role("button", name="Enrol passkey").click()
    expect(page.get_by_text('Enrolled passkey "Virtual phone".')).to_be_visible(timeout=15_000)


def _post(page: Page, path: str, body: dict[str, object] | None = None) -> tuple[int, dict]:
    """POST from inside the page, so with its cookies and its origin."""
    status, payload = page.evaluate(
        """async ([path, body]) => {
            const r = await fetch(path, {
                method: "POST",
                headers: { "content-type": "application/json" },
                body: JSON.stringify(body),
            });
            return [r.status, await r.json().catch(() => ({}))];
        }""",
        [path, body or {}],
    )
    return status, payload


def _pkce_pair() -> tuple[str, str]:
    """A fresh PKCE verifier and its S256 challenge, made as the app would (RFC 7636)."""
    verifier = secrets.token_urlsafe(32)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _handoff_login_url(server: AccountsServer, code_challenge: str, method: str = "S256") -> str:
    return (
        f"{server.public_url}/login?mobile_handoff=1"
        "&redirect_uri=omnigent%3A%2F%2Fauth%2Fcallback%3Fstate%3De2e-state"
        f"&code_challenge={code_challenge}&code_challenge_method={method}"
    )


def _signed_in_as(page: Page) -> str | None:
    return page.evaluate(
        """async () => {
            const r = await fetch("/auth/me", { cache: "no-store" });
            return r.ok ? (await r.json()).id : null;
        }"""
    )


def test_enrol_sign_out_and_sign_in_with_the_passkey(
    accounts_server: AccountsServer, page: Page
) -> None:
    page.context.add_init_script(_NO_AUTOFILL)
    cdp, authenticator_id = _add_authenticator(page)
    sign_in_as_admin(page, accounts_server)
    _enrol_passkey(page, accounts_server)
    [credential] = cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})[
        "credentials"
    ]
    assert credential["isResidentCredential"] is True

    assert _post(page, "/auth/logout")[0] == 204
    page.goto(f"{accounts_server.public_url}/login?return_to=/settings/passkeys")
    assert _signed_in_as(page) is None
    # No username: the passkey alone says who is signing in.
    page.locator("#login-username").fill("")
    page.get_by_role("button", name="Sign in with passkey").click()

    expect(page).to_have_url(f"{accounts_server.public_url}/settings/passkeys", timeout=15_000)
    expect(page.get_by_text("Virtual phone")).to_be_visible()
    assert _signed_in_as(page) == ADMIN_USERNAME

    # Named, the account's own passkey is asked for and signs in again.
    assert _post(page, "/auth/logout")[0] == 204
    page.goto(f"{accounts_server.public_url}/login")
    page.locator("#login-username").fill(ADMIN_USERNAME)
    page.get_by_role("button", name="Sign in with passkey").click()
    expect(page).not_to_have_url(re.compile(r"/login"), timeout=15_000)
    assert _signed_in_as(page) == ADMIN_USERNAME


def test_username_field_autofill_signs_in(accounts_server: AccountsServer, page: Page) -> None:
    _add_authenticator(page)
    sign_in_as_admin(page, accounts_server)
    _enrol_passkey(page, accounts_server)
    assert _post(page, "/auth/logout")[0] == 204

    # No click: the page's conditional request alone completes, once the passkey is "picked".
    page.goto(f"{accounts_server.public_url}/login")
    expect(page).not_to_have_url(re.compile(r"/login"), timeout=15_000)
    assert _signed_in_as(page) == ADMIN_USERNAME


def test_mobile_handoff_moves_the_sign_in_to_the_app(
    accounts_server: AccountsServer, page: Page, browser: Browser
) -> None:
    page.context.add_init_script(_NO_AUTOFILL)
    cdp, _authenticator_id = _add_authenticator(page)
    sign_in_as_admin(page, accounts_server)
    _enrol_passkey(page, accounts_server)
    assert _post(page, "/auth/logout")[0] == 204

    app_opens: list[str] = []
    cdp.on("Page.frameRequestedNavigation", lambda event: app_opens.append(event["url"]))
    cdp.send("Page.enable")
    verifier, challenge = _pkce_pair()
    page.goto(_handoff_login_url(accounts_server, challenge))
    page.get_by_role("button", name="Sign in with passkey").click()

    open_app = page.get_by_role("link", name="Open the app")
    expect(open_app).to_be_visible(timeout=15_000)
    link = open_app.get_attribute("href")
    assert link is not None and link.startswith(f"{_APP_REDIRECT}&code=")
    assert app_opens == [link]
    # The tab only carried the sign-in; it is not signed in itself.
    assert _signed_in_as(page) is None

    # The app's WebView shares nothing with the browser tab but the code.
    code = link.removeprefix(f"{_APP_REDIRECT}&code=")
    webview = browser.new_context()
    try:
        app = webview.new_page()
        app.goto(f"{accounts_server.public_url}/health")
        assert _signed_in_as(app) is None
        status, session = _post(
            app, "/auth/mobile-handoff/exchange", {"code": code, "code_verifier": verifier}
        )
        assert (status, session["user"]["id"]) == (200, ADMIN_USERNAME)
        assert _signed_in_as(app) == ADMIN_USERNAME
        app.goto(accounts_server.public_url)
        expect(app).not_to_have_url(re.compile(r"/login"))
    finally:
        webview.close()

    # The code is spent, even for whoever knows the verifier too.
    replay = {"code": code, "code_verifier": verifier}
    assert _post(page, "/auth/mobile-handoff/exchange", replay)[0] == 401
    assert _signed_in_as(page) is None

    # An app that catches the link before the real one has the code but not the verifier.
    # The form is skipped: Chromium ignores clicks in a tab that has just followed an app link.
    login = {
        "username": ADMIN_USERNAME,
        "password": ADMIN_PASSWORD,
        "mobile_handoff": True,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    for guess in ({}, {"code_verifier": _pkce_pair()[0]}):
        status, issued = _post(page, "/auth/login", login)
        assert status == 200
        caught = {"code": issued["handoff_code"], **guess}
        assert _post(page, "/auth/mobile-handoff/exchange", caught)[0] == 401
        assert _signed_in_as(page) is None


@pytest.mark.parametrize("problem", ["foreign redirect", "no challenge", "plain challenge"])
def test_unsafe_handoff_link_is_refused(
    accounts_server: AccountsServer, page: Page, problem: str
) -> None:
    page.context.add_init_script(_NO_AUTOFILL)
    _add_authenticator(page)
    _verifier, challenge = _pkce_pair()
    page.goto(
        {
            "foreign redirect": _handoff_login_url(accounts_server, challenge).replace(
                "omnigent%3A%2F%2Fauth", "https%3A%2F%2Fevil.example"
            ),
            "no challenge": _handoff_login_url(accounts_server, ""),
            "plain challenge": _handoff_login_url(accounts_server, challenge, "plain"),
        }[problem]
    )
    expect(page.get_by_role("alert")).to_contain_text("isn't valid")
    page.locator("#login-username").fill(ADMIN_USERNAME)
    page.locator("#login-password").fill(ADMIN_PASSWORD)
    expect(page.get_by_role("button", name="Sign in", exact=True)).to_be_disabled()
    expect(page.get_by_role("button", name="Sign in with passkey")).to_have_count(0)
