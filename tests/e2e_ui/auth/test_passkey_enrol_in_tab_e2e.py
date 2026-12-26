"""Browser E2E: a mobile app's settings page enrols passkeys through a system browser tab (#3801).

A real accounts-mode server, the real built SPA and Chromium's own WebAuthn stack. ``page`` plays
the app's WebView, where WebAuthn fails the way Android's does without a port-443 vouching file,
and a second browser context plays the system browser, which shares no session with it. Only the
Kotlin that opens the tab is stood in for: ``web/android/app/src/test`` covers it.
"""

from __future__ import annotations

from pathlib import Path

from playwright.sync_api import Browser, Page, expect

from tests.e2e_ui.auth._accounts_server import ADMIN_PASSWORD, AccountsServer, sign_in_as_admin
from tests.e2e_ui.auth.test_passkey_login_e2e import (  # noqa: F401 - accounts_server is a fixture
    _add_authenticator,
    accounts_server,
)
from tests.e2e_ui.auth.test_reauth_e2e import _tab_with_passkey

_VIEWPORTS = ((1500, 900), (390, 844), (360, 800))
# The app's own injected script, posting to a transport this test reads instead of Kotlin.
_BRIDGE_SCRIPT = (
    Path(__file__).parents[3]
    / "web/android/app/src/main/java/ai/omnigent/android/NativeBridgeScript.kt"
)
_WEBVIEW = """
(() => {
  const refuse = () => Promise.reject(
    new DOMException("Error connecting to Web Authentication service.", "NotSupportedError"));
  navigator.credentials.create = refuse;
  navigator.credentials.get = refuse;
  window.omnigentNativeBridge = {
    postMessage(data) {
      const message = JSON.parse(data);
      if (message.method === "openBrowserTab") window.__tab = message;
    },
  };
})();
"""


def _app_shell() -> str:
    source = _BRIDGE_SCRIPT.read_text().split('"""')[1]
    source = source.replace("${OmnigentBridgeListener.JS_OBJECT_NAME}", "omnigentNativeBridge")
    return _WEBVIEW + source.replace("${'$'}", "$")


def _opened_tab_url(page: Page) -> str:
    page.wait_for_function("() => window.__tab")
    return page.evaluate("() => window.__tab.url")


def _answer(page: Page, link: str | None) -> None:
    page.evaluate(
        """(link) => {
            const { state } = window.__tab;
            window.__tab = null;
            window.__omnigentNativeEmitBrowserTabResult(state, link);
        }""",
        link,
    )


def _app_link(tab: Page) -> str:
    open_app = tab.get_by_role("link", name="Open the app")
    expect(open_app).to_be_visible(timeout=20_000)
    link = open_app.get_attribute("href")
    assert link is not None and link.startswith("omnigent://auth/passkey?state=")
    return link


def _create_in_tab(tab: Page, url: str) -> str:
    tab.goto(url)
    button = tab.get_by_role("button", name="Create passkey")
    expect(button).to_be_visible(timeout=20_000)
    for width, height in _VIEWPORTS:
        tab.set_viewport_size({"width": width, "height": height})
        expect(button).to_be_in_viewport(ratio=1)
        overflow = "document.documentElement.scrollWidth - document.documentElement.clientWidth"
        assert tab.evaluate(overflow) <= 0, (width, height)
    button.click()
    return _app_link(tab)


def test_the_app_enrols_passkeys_through_a_browser_tab(
    accounts_server: AccountsServer,  # noqa: F811
    page: Page,
    browser: Browser,
) -> None:
    page.add_init_script(_app_shell())
    sign_in_as_admin(page, accounts_server)
    page.goto(f"{accounts_server.public_url}/settings/passkeys")
    enrol = page.get_by_role("button", name="Enrol passkey")

    page.locator("#passkey-name").fill("Phone")
    page.locator("#passkey-password").fill(ADMIN_PASSWORD)
    enrol.click()
    url = _opened_tab_url(page)
    assert url.startswith(f"{accounts_server.public_url}/create-passkey#")

    # Closing the browser saves nothing, and the page can try again.
    _answer(page, None)
    expect(page.get_by_role("alert")).to_contain_text("browser closed")
    enrol.click()

    system_browser = browser.new_context()
    try:
        tab = system_browser.new_page()
        cdp, authenticator_id = _add_authenticator(tab)
        _answer(page, _create_in_tab(tab, _opened_tab_url(page)))
        expect(page.get_by_text('Enrolled passkey "Phone".')).to_be_visible(timeout=15_000)
        page.reload()
        rows = page.locator('[data-testid^="passkey-row-"]')
        expect(rows).to_have_count(1)
        expect(rows).to_contain_text("Phone")
        # The tab was never signed in.
        assert tab.evaluate("async () => (await fetch('/v1/me')).status") == 401

        # A second one, confirmed with the first: both steps run in the browser.
        page.locator("#passkey-name").fill("Security key")
        page.get_by_role("radio", name="Existing passkey").click()
        enrol.click()
        [passkey] = cdp.send("WebAuthn.getCredentials", {"authenticatorId": authenticator_id})[
            "credentials"
        ]
        # Each step has its own tab, as in the app: the last one waits to leave for the app.
        confirming = _tab_with_passkey(system_browser, passkey)
        confirming.goto(_opened_tab_url(page))
        confirming.get_by_role("button", name="Confirm with passkey").click()
        _answer(page, _app_link(confirming))

        other = system_browser.new_page()
        _add_authenticator(other)
        _answer(page, _create_in_tab(other, _opened_tab_url(page)))
        expect(page.get_by_text('Enrolled passkey "Security key".')).to_be_visible(timeout=15_000)
        expect(rows).to_have_count(2)
    finally:
        system_browser.close()
