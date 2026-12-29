"""Browser E2E: a page that stays open and visible is still signed in after its session's expiry.

A real accounts server, the real built SPA and Chromium's own cookie jar. Only the page's clock
is moved, to reach the 12 hours after which it asks again; the session expires in real time.
"""

from __future__ import annotations

import secrets
import time
from collections.abc import Iterator

import jwt
import pytest
from playwright.sync_api import Page, expect

from tests.e2e_ui.auth._accounts_server import (
    ADMIN_USERNAME,
    AccountsServer,
    sign_in_as_admin,
    spawn_accounts_server,
)

_SECRET = secrets.token_hex(32)
_SESSION_LEFT_S = 15


@pytest.fixture
def accounts_server(
    built_spa: None,
    mock_llm_server_url: str,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[AccountsServer]:
    monkeypatch.setenv("OMNIGENT_FEATURES", "sliding_browser_sessions")
    yield from spawn_accounts_server(
        mock_llm_server_url,
        tmp_path_factory.mktemp("e2e_ui_session_renewal"),
        cookie_secret=_SECRET,
    )


def _session_cookie(page: Page) -> dict:
    [cookie] = [c for c in page.context.cookies() if c["name"] == "ap_session"]
    return cookie


def _signed_in_as(page: Page) -> str | None:
    return page.evaluate(
        """async () => {
            const r = await fetch("/auth/me", { cache: "no-store" });
            return r.ok ? (await r.json()).id : null;
        }"""
    )


def test_open_page_outlives_its_session_expiry(
    accounts_server: AccountsServer, page: Page
) -> None:
    page.clock.install()
    sign_in_as_admin(page, accounts_server)
    with page.expect_response("**/v1/info"):
        page.goto(accounts_server.public_url)
    page.wait_for_load_state("networkidle")

    # Near its end, as after hours of use without a reload.
    cookie = _session_cookie(page)
    key = bytes.fromhex(_SECRET)
    claims = jwt.decode(cookie["value"], key, algorithms=["HS256"])
    ends_at = int(time.time()) + _SESSION_LEFT_S
    ending = jwt.encode(claims | {"exp": ends_at}, key, algorithm="HS256")
    page.context.add_cookies([cookie | {"value": ending, "expires": ends_at}])

    with page.expect_response("**/v1/me") as asked:
        page.clock.fast_forward("12:15:00")
    assert asked.value.status == 200

    renewed = _session_cookie(page)
    assert renewed["value"] != ending
    assert renewed["expires"] > ends_at + 3600
    while time.time() <= ends_at:
        page.wait_for_timeout(250)
    assert _signed_in_as(page) == ADMIN_USERNAME
    expect(page.locator("#login-username")).to_have_count(0)
