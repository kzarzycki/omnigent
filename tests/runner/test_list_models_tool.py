"""Runner dispatch tests for legacy and host-scoped sys_list_models."""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from httpx import AsyncClient

from omnigent.runner.tool_dispatch import execute_tool
from omnigent.spec.types import AgentSpec

pytestmark = pytest.mark.asyncio

_HOST_ID = "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4"


def _mock_client(handler: Any) -> AsyncClient:
    return AsyncClient(transport=httpx.MockTransport(handler), base_url="http://test")


async def _call(
    args: dict[str, Any],
    *,
    agent_spec: AgentSpec | None = None,
    server_client: AsyncClient | None = None,
) -> dict[str, Any]:
    raw = await execute_tool(
        tool_name="sys_list_models",
        arguments=json.dumps(args),
        agent_spec=agent_spec,
        server_client=server_client,
    )
    return json.loads(raw)


async def test_sys_list_models_zero_arg_preserves_legacy_catalog_for_spec() -> None:
    """Zero-arg calls use catalog_for_spec(agent_spec) without touching server_client."""
    spec = AgentSpec(spec_version=1, spawn=True)
    fake_catalog = {
        "self": {
            "source": "static",
            "verified": False,
            "models": [{"id": "claude-sonnet-4-5", "family": "anthropic"}],
            "note": "",
        }
    }
    called_http = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called_http
        called_http = True
        return httpx.Response(500)

    with patch(
        "omnigent.models.model_catalog.catalog_for_spec", return_value=fake_catalog
    ) as mock:
        async with _mock_client(handler) as client:
            parsed = await _call({}, agent_spec=spec, server_client=client)

    mock.assert_called_once_with(spec)
    assert not called_http
    assert parsed == fake_catalog


async def test_sys_list_models_host_scoped_proxies_model_options() -> None:
    """Passing (host_id, harness) proxies GET /v1/hosts/{id}/harnesses/{harness}/model-options."""
    seen_paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_paths.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "models": [
                    {
                        "id": "claude-opus-4-6",
                        "label": "Opus 4.6",
                        "reasoning_efforts": ["low", "medium", "high"],
                    }
                ],
                "routable_models": ["claude-opus-4-6"],
                "error": None,
            },
        )

    async with _mock_client(handler) as client:
        parsed = await _call(
            {"host_id": _HOST_ID, "harness": "claude-native"},
            agent_spec=AgentSpec(spec_version=1, spawn=True),
            server_client=client,
        )

    assert seen_paths == [f"/v1/hosts/{_HOST_ID}/harnesses/claude-native/model-options"]
    assert parsed == {
        "host_id": _HOST_ID,
        "harness": "claude-native",
        "models": [
            {
                "id": "claude-opus-4-6",
                "label": "Opus 4.6",
                "reasoning_efforts": ["low", "medium", "high"],
            }
        ],
        "routable_models": ["claude-opus-4-6"],
        "error": None,
    }


@pytest.mark.parametrize(
    "args",
    [
        {"host_id": _HOST_ID},
        {"harness": "claude-native"},
        {"host_id": _HOST_ID, "harness": "  "},
        {"host_id": "", "harness": "claude-native"},
    ],
)
async def test_sys_list_models_rejects_partial_host_or_harness_args(
    args: dict[str, Any],
) -> None:
    """Passing only host_id or only harness (or blank strings) is rejected cleanly."""
    called_http = False

    def handler(_request: httpx.Request) -> httpx.Response:
        nonlocal called_http
        called_http = True
        return httpx.Response(200, json={})

    with patch("omnigent.models.model_catalog.catalog_for_spec") as mock_catalog:
        async with _mock_client(handler) as client:
            parsed = await _call(
                args,
                agent_spec=AgentSpec(spec_version=1, spawn=True),
                server_client=client,
            )

    assert not called_http
    mock_catalog.assert_not_called()
    assert parsed["models"] == []
    assert parsed["routable_models"] == []
    assert "invalid_arguments" in parsed["error"]


@pytest.mark.parametrize(
    ("status_code", "expected_prefix"),
    [
        (404, "host_not_found"),
        (403, "access_denied"),
        (409, "host_offline"),
        (501, "unsupported_harness"),
        (502, "host_unavailable"),
        (504, "host_timeout"),
    ],
)
async def test_sys_list_models_host_scoped_maps_http_errors(
    status_code: int, expected_prefix: str
) -> None:
    """Server error codes map cleanly into structured error strings."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code, json={"detail": "failure detail"})

    async with _mock_client(handler) as client:
        parsed = await _call(
            {"host_id": _HOST_ID, "harness": "codex-native"},
            server_client=client,
        )

    assert parsed["host_id"] == _HOST_ID
    assert parsed["harness"] == "codex-native"
    assert parsed["models"] == []
    assert parsed["routable_models"] == []
    assert parsed["error"].startswith(expected_prefix)
