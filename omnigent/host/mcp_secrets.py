"""MCP header secrets: resolved on the host, kept out of runner and agent environments.

An MCP server's HTTP headers can name host environment variables (Claude Code's
``${VAR}``, Codex's ``env_http_headers`` and ``bearer_token_env_var``). Left to the
harness, those variables must sit in the agent's environment, where any shell command
can expand them onto a command line. The host instead:

* finds the variable names the served harnesses' MCP servers use in headers,
* resolves each server's finished headers from its own environment, and
* writes them to an owner-only file the runner reads at launch.

The runner environment then omits those names (see
:func:`omnigent.host.connect._build_runner_env`), and each harness launch overlays the
finished headers through its own per-session config file, never argv or environment.

Claude Code, Codex and agy are served. Servers the host cannot override by name (Claude
Code's enterprise ``managed-mcp.json``, plugin-provided servers, and the Cursor and Pi
harnesses) keep reading their variables from the environment, so a name those servers
use is never withheld.
"""

from __future__ import annotations

import json
import logging
import os
import re
from collections.abc import Iterable, Mapping, MutableMapping
from dataclasses import dataclass, field
from pathlib import Path

_logger = logging.getLogger(__name__)

#: Runner environment variable holding the path of the resolved-headers file.
RESOLVED_FILE_ENV_VAR = "OMNIGENT_MCP_RESOLVED_FILE"

#: Harnesses whose launches read the resolved file.
SERVED_HARNESSES = ("claude", "codex", "agy")

_REFERENCE = re.compile(r"\$\{([^}]+)\}")
_HEADER_KEYS = ("headers", "http_headers")


@dataclass(frozen=True)
class McpHeaderServer:
    """One configured MCP server, as far as its header secrets are concerned."""

    harness: str
    name: str
    config: Mapping[str, object]
    #: Whether a per-session file can replace this server by name.
    served: bool = True


@dataclass
class McpSecretPlan:
    """What the host resolved for one session launch."""

    #: Variable names to drop from the runner environment.
    names: frozenset[str] = frozenset()
    #: ``{harness: {server: {header: finished value}}}``.
    headers: dict[str, dict[str, dict[str, str]]] = field(default_factory=dict)
    #: ``{name: value}`` for the withheld names, for agent specs' own ``${VAR}`` headers.
    values: dict[str, str] = field(default_factory=dict)

    def payload(self) -> dict[str, object]:
        return {"version": 1, "headers": self.headers, "values": self.values}


def _reference_name(reference: str, harness: str) -> str | None:
    """The variable a ``${...}`` body names for *harness*, or ``None`` for a non-variable."""
    key = reference
    if harness == "cursor":
        if not key.startswith("env:"):
            return None
        key = key[4:]
    return key.partition(":-")[0] or None


def _string_map(value: object) -> dict[str, str]:
    if isinstance(value, Mapping):
        return {k: v for k, v in value.items() if isinstance(k, str) and isinstance(v, str)}
    return {}


def header_secret_names(server: McpHeaderServer) -> frozenset[str]:
    """Variable names a server's headers read from the environment."""
    config = server.config
    if not isinstance(config.get("url"), str) and config.get("type") == "stdio":
        return frozenset()
    names: set[str] = set()
    for key in _HEADER_KEYS:
        for value in _string_map(config.get(key)).values():
            for match in _REFERENCE.finditer(value):
                if (name := _reference_name(match[1], server.harness)) is not None:
                    names.add(name)
    if server.harness == "codex":
        names.update(_string_map(config.get("env_http_headers")).values())
        token_var = config.get("bearer_token_env_var")
        if isinstance(token_var, str) and token_var:
            names.add(token_var)
    return frozenset(names)


def _expand(value: str, harness: str, env: Mapping[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        body = match[1]
        name = _reference_name(body, harness)
        if name is None:
            raise ValueError("unsupported substitution")
        if name in env:
            return env[name]
        _, separator, default = body.partition(":-")
        if separator:
            return default
        raise ValueError("unresolved substitution")

    return _REFERENCE.sub(replace, value)


def resolve_server_headers(server: McpHeaderServer, env: Mapping[str, str]) -> dict[str, str]:
    """The server's finished headers, or ``{}`` when it has no secret or one is unset.

    A server whose variable is missing is left to the harness, as before this change.
    """
    config = server.config
    if not header_secret_names(server):
        return {}
    try:
        headers: dict[str, str] = {}
        for key in _HEADER_KEYS:
            headers.update(
                {
                    k: _expand(v, server.harness, env)
                    for k, v in _string_map(config.get(key)).items()
                }
            )
        if server.harness == "codex":
            for header, variable in _string_map(config.get("env_http_headers")).items():
                headers[header] = env[variable]
            token_var = config.get("bearer_token_env_var")
            if isinstance(token_var, str) and token_var:
                headers["Authorization"] = f"Bearer {env[token_var]}"
    except (ValueError, KeyError):
        return {}
    return headers


def _read_json_servers(path: Path) -> dict[str, object]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return dict(servers) if isinstance(servers, MutableMapping) else {}


def collect_header_servers(
    workspace: Path | None, home: Path | None = None
) -> list[McpHeaderServer]:
    """Every configured Claude, Codex and agy server whose headers may name a variable."""
    from omnigent.host.mcp_inventory import configured_mcp_servers

    home = home or Path.home()
    out: list[McpHeaderServer] = []
    claude_seen: set[str] = set()
    for configured in configured_mcp_servers():
        summary = configured.summary
        harness = summary["harness"]
        if harness not in ("claude", "codex", "cursor", "pi"):
            continue
        # A plugin's server, an enterprise-managed one, and the other harnesses' servers
        # cannot be replaced by a per-session file, so they stay on the environment.
        served = (
            harness in ("claude", "codex")
            and "plugin" not in summary
            and summary.get("managed") != "true"
        )
        if harness == "claude" and served:
            claude_seen.add(summary["name"])
        out.append(McpHeaderServer(harness, summary["name"], configured.config, served))
    if workspace is not None:
        for name, config in _read_json_servers(workspace / ".mcp.json").items():
            if isinstance(config, Mapping):
                out.append(McpHeaderServer("claude", name, config, True))
    agy_path = home / ".gemini" / "config" / "mcp_config.json"
    for name, config in _read_json_servers(agy_path).items():
        if isinstance(config, Mapping):
            out.append(McpHeaderServer("agy", name, config, True))
    return out


def plan_mcp_secrets(
    base_env: Mapping[str, str],
    workspace: Path | None,
    *,
    home: Path | None = None,
    keep_names: Iterable[str] = (),
    servers: list[McpHeaderServer] | None = None,
) -> McpSecretPlan:
    """Decide which names to withhold and resolve the finished headers for them.

    :param base_env: The host environment the variables resolve from.
    :param workspace: The session workspace, whose ``.mcp.json`` Claude Code also reads.
    :param keep_names: Names that must stay (harness credentials, say).
    :param servers: Override the discovered servers, for tests.
    """
    found = collect_header_servers(workspace, home) if servers is None else servers
    served_names: set[str] = set()
    pinned_names: set[str] = set(keep_names)
    for server in found:
        names = header_secret_names(server)
        if server.served and server.harness in SERVED_HARNESSES:
            served_names |= names
        else:
            pinned_names |= names
    withheld = frozenset(name for name in served_names - pinned_names if name in base_env)
    plan = McpSecretPlan(names=withheld)
    if not withheld:
        return plan
    for server in found:
        if not server.served or not header_secret_names(server) & withheld:
            continue
        headers = resolve_server_headers(server, base_env)
        if headers:
            plan.headers.setdefault(server.harness, {})[server.name] = headers
    plan.values = {name: base_env[name] for name in sorted(withheld)}
    return plan


def load_resolved(environ: Mapping[str, str] | None = None) -> dict[str, object]:
    """The host's resolved file for this runner, or ``{}`` when none was written."""
    source = os.environ if environ is None else environ
    path = source.get(RESOLVED_FILE_ENV_VAR)
    if not path:
        return {}
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _logger.warning("Could not read the resolved MCP header file; servers keep their config")
        return {}
    return data if isinstance(data, dict) else {}


def resolved_headers(
    harness: str, environ: Mapping[str, str] | None = None
) -> dict[str, dict[str, str]]:
    """``{server: {header: value}}`` the host resolved for *harness*."""
    headers = load_resolved(environ).get("headers")
    table = headers.get(harness) if isinstance(headers, dict) else None
    if not isinstance(table, dict):
        return {}
    return {name: _string_map(entry) for name, entry in table.items() if isinstance(entry, dict)}


def resolved_values(environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``{name: value}`` of the withheld variables, for an agent spec's own headers."""
    return _string_map(load_resolved(environ).get("values"))


def overlay_json_server(
    entry: Mapping[str, object], headers: Mapping[str, str]
) -> dict[str, object]:
    """Copy of a JSON-config server with its header maps replaced by the finished headers."""
    updated = dict(entry)
    key = next((k for k in _HEADER_KEYS if k in updated), "headers")
    for other in _HEADER_KEYS:
        updated.pop(other, None)
    updated[key] = dict(headers)
    return updated


def apply_to_codex_config(config_path: Path, headers: Mapping[str, Mapping[str, str]]) -> None:
    """Rewrite a private Codex ``config.toml``'s servers to carry their finished headers.

    The user's copy is never touched: the session's own copy loses ``env_http_headers``
    and ``bearer_token_env_var`` and gains ``http_headers``, so Codex needs neither the
    variable nor a ``-c`` flag.
    """
    if not headers or not config_path.is_file() or config_path.is_symlink():
        return
    import tomlkit

    document = tomlkit.parse(config_path.read_text(encoding="utf-8"))
    servers = document.get("mcp_servers")
    if not isinstance(servers, MutableMapping):
        return
    changed = False
    for name, finished in headers.items():
        table = servers.get(name)
        if not isinstance(table, MutableMapping) or not finished:
            continue
        for key in ("env_http_headers", "bearer_token_env_var", "http_headers"):
            table.pop(key, None)
        table["http_headers"] = dict(finished)
        changed = True
    if changed:
        fd = os.open(config_path, os.O_WRONLY | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(tomlkit.dumps(document))
        os.chmod(config_path, 0o600)
