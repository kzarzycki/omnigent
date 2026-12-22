"""Resolve a replacement bearer before retiring a working tunnel."""

from __future__ import annotations

import time

import httpx
import pytest

from omnigent.runner import _entry
from omnigent.runner.mcp_execution_registry import McpExecutionRegistry
from omnigent.runner.proxy_mcp_manager import ProxyMcpManager
from omnigent.runner.server_restart_retry import ServerRestartRetryClient


@pytest.mark.parametrize("failure", ["missing", "error"])
def test_proactive_refresh_preserves_bootstrap_until_replacement_is_available(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    available = False

    def provider() -> str | None:
        if available:
            return "renewed-token"
        if failure == "error":
            raise OSError("credential service unavailable")
        return None

    # Credential discovery represents external SDK/OIDC storage, not the factory.
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda *args, **kwargs: provider)
    factory = _entry._InitialAuthTokenFactory("bootstrap", "https://example.invalid")
    assert factory() == "bootstrap"
    if failure == "error":
        with pytest.raises(OSError, match="credential service unavailable"):
            factory.refresh()
    else:
        assert factory.refresh() is None
    assert factory() == "bootstrap"

    available = True
    assert factory.refresh() == "renewed-token"
    assert factory() == "renewed-token"


def test_failed_proactive_refresh_does_not_restore_a_rejected_bootstrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda *args, **kwargs: lambda: None)
    factory = _entry._InitialAuthTokenFactory("rejected", "https://example.invalid")
    factory.invalidate()
    assert factory.refresh() is None
    assert factory() is None


def test_deferred_renewal_leaves_the_relogin_error_for_a_real_rejection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The bootstrap still works, so a failed renewal must not ask for a re-login."""
    monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda *args, **kwargs: None)
    monkeypatch.setattr(_entry, "_AUTH_DISCOVERY_RETRY_INTERVAL_S", 0.0)
    factory = _entry._InitialAuthTokenFactory("bootstrap", "https://example.invalid")

    with caplog.at_level("ERROR", logger=_entry.__name__):
        assert factory.refresh() is None
        assert factory.refresh() is None
        assert factory() == "bootstrap"
        assert "databricks auth login" not in caplog.text

        factory.invalidate()
        assert factory() is None
    assert caplog.text.count("databricks auth login") == 1


def test_auth_flow_reprobes_credentials_inside_the_discovery_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rejected bootstrap plus a backed-off discovery must not fail a call that never left."""
    import httpx

    available = False

    def provider() -> str | None:
        return "renewed-token"

    # No credential source at first (a restart left the adopted runner with none).
    monkeypatch.setattr(
        _entry, "_make_auth_token_factory", lambda *args, **kwargs: provider if available else None
    )
    monkeypatch.setattr(_entry, "_AUTH_DISCOVERY_RETRY_INTERVAL_S", 3600.0)
    factory = _entry._InitialAuthTokenFactory("bootstrap", "https://example.invalid")
    factory.invalidate()
    assert factory() is None  # discovery finds nothing and starts the back-off
    available = True
    assert factory() is None  # source now exists, but the back-off hides it

    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        return httpx.Response(200)

    with httpx.Client(
        transport=httpx.MockTransport(handler), auth=_entry._RunnerDatabricksAuth(factory)
    ) as client:
        assert client.get("https://example.invalid/x").status_code == 200
    assert seen == ["Bearer renewed-token"]


def _expired_session_factory(
    monkeypatch: pytest.MonkeyPatch, outcomes: list[Exception | str]
) -> _entry._ManagedMintTokenFactory:
    """A long-lived runner's mint factory whose cached token ran out; *outcomes* answer mints."""

    def mint(*_args: object, **_kwargs: object) -> tuple[str, float]:
        outcome = outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome, time.time() + 3600

    monkeypatch.setattr(_entry, "_mint_managed_owner_token", mint)
    factory = _entry._ManagedMintTokenFactory(
        "https://example.invalid/v1/runners/r/token", "https://example.invalid", "binding"
    )
    factory._cached_token, factory._cached_expires_at = "expired", time.time() - 1
    return factory


def _restarting(kind: str) -> Exception:
    if kind == "refused":
        return httpx.ConnectError("connection refused")
    request = httpx.Request("POST", "https://example.invalid/token")
    return httpx.HTTPStatusError(
        "bad gateway", request=request, response=httpx.Response(502, request=request)
    )


@pytest.mark.parametrize("bootstrapped", [False, True])
@pytest.mark.parametrize("restart", ["refused", "gateway"])
async def test_mcp_call_during_a_server_restart_waits_for_the_token_mint(
    monkeypatch: pytest.MonkeyPatch, restart: str, bootstrapped: bool
) -> None:
    """An expired token plus a restarting server must delay the call, not fail it."""
    mint = _expired_session_factory(
        monkeypatch, [_restarting(restart), _restarting(restart), "renewed"]
    )
    factory: _entry._InitialAuthTokenFactory | _entry._ManagedMintTokenFactory = mint
    if bootstrapped:
        monkeypatch.setattr(_entry, "_make_auth_token_factory", lambda *args, **kwargs: mint)
        factory = _entry._InitialAuthTokenFactory("bootstrap", "https://example.invalid")
        factory.invalidate()
    seen: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("authorization"))
        result = {"content": [{"type": "text", "text": "done"}], "isError": False}
        return httpx.Response(200, json={"jsonrpc": "2.0", "id": 1, "result": result})

    async def no_sleep(_delay: float) -> None:
        return None

    async with ServerRestartRetryClient(
        transport=httpx.MockTransport(handler),
        base_url="https://example.invalid",
        auth=_entry._RunnerDatabricksAuth(factory),
        sleep=no_sleep,
    ) as client:
        manager = ProxyMcpManager("conv_test", client, execution_registry=McpExecutionRegistry())
        assert await manager.call_tool(None, "sys_session_message", {}) == "done"
    assert seen == ["Bearer renewed"]


def test_a_refused_mint_from_a_running_server_is_not_reported_as_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only a down server is worth waiting for; a refusal must still fail at once."""
    request = httpx.Request("POST", "https://example.invalid/token")
    refused = httpx.HTTPStatusError(
        "unauthorized", request=request, response=httpx.Response(401, request=request)
    )
    factory = _expired_session_factory(monkeypatch, [_restarting("refused"), refused])
    factory._proxy_bearer = "expired"

    with httpx.Client(
        transport=httpx.MockTransport(lambda _request: httpx.Response(200)),
        auth=_entry._RunnerDatabricksAuth(factory),
    ) as client:
        with pytest.raises(httpx.ConnectError):
            client.get("https://example.invalid/x")
        with pytest.raises(httpx.RequestError) as failure:
            client.get("https://example.invalid/x")
    assert not isinstance(failure.value, httpx.TransportError)
