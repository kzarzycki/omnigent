"""Session-independent execution contract for managed MCP gateways."""

from __future__ import annotations

from typing import Any, Protocol

from mcp.types import CallToolResult, Tool

from omnigent.server.mcp_registry import McpRegistry, McpService


class McpGatewayBackend(Protocol):
    """Execute approved operations; session authorization belongs to the adapter."""

    async def list_tools(
        self, service: McpService, user_id: str, *, session_id: str | None = None
    ) -> list[Tool]:
        """Discover tools using the authenticated caller's account.

        *session_id* names the Omnigent session the call is for (None when sessionless);
        a backend may use it for per-session upstream state, never as a credential.
        """

    async def call_tool(
        self,
        service: McpService,
        user_id: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> CallToolResult:
        """Execute a policy-approved call using the authenticated caller's account."""


class RegistryMcpBackend:
    """Use existing credentials and refresh for an HTTP MCP server or gateway."""

    def __init__(self, registry: McpRegistry, app_state: Any) -> None:
        self.registry = registry
        self.app_state = app_state

    async def list_tools(
        self, service: McpService, user_id: str, *, session_id: str | None = None
    ) -> list[Tool]:
        return await self.registry.execute(
            service.id, user_id, self.app_state, session_id=session_id
        )

    async def call_tool(
        self,
        service: McpService,
        user_id: str,
        tool: str,
        arguments: dict[str, Any],
        *,
        session_id: str | None = None,
    ) -> CallToolResult:
        return await self.registry.execute(
            service.id,
            user_id,
            self.app_state,
            tool=tool,
            arguments=arguments,
            session_id=session_id,
        )


def gateway_backend(registry: McpRegistry, app_state: Any) -> McpGatewayBackend:
    return getattr(app_state, "mcp_gateway_backend", None) or RegistryMcpBackend(
        registry, app_state
    )
