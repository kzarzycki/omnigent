"""MCP header secrets: resolved on the host, kept out of runner and agent environments.

An MCP server's HTTP headers can name host environment variables (Claude Code's
``${VAR}``, Codex's ``env_http_headers`` and ``bearer_token_env_var``). Left to the
harness, those variables must sit in the agent's environment, where any shell command
can expand them onto a command line. The host instead:

* finds the variable names the served harnesses' MCP servers use in headers,
* resolves each server's finished headers from the environment the runner would have
  received anyway (never from the rest of the host's environment), and
* writes them to an owner-only file the runner reads at launch.

The runner environment then omits those names (see
:func:`omnigent.host.connect._build_runner_env`), and each harness launch overlays the
finished headers through its own per-session config file, never argv or environment.
A finished header lands only on the server it was resolved for: the same harness, name
and URL.

Served: Claude Code's user-scope servers (by ``claude``-native and ``claude-sdk``),
Codex's ``config.toml`` servers and agy's ``mcp_config.json`` servers. Every other
consumer keeps reading its variables from the environment, so a name it uses is never
withheld: Claude Code's enterprise ``managed-mcp.json``, plugin servers, a workspace's
``.mcp.json`` (Claude Code asks before it trusts one, and a ``--mcp-config`` server
would skip that), Claude Code's local scope and any user server those shadow, Codex
profiles, the Cursor and Pi harnesses, and any reference outside a header (a stdio
``env`` block, Codex ``env_vars``, a URL or an argument).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
import tomllib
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
#: Codex fields that name a header's variable directly.
_CODEX_HEADER_KEYS = ("env_http_headers", "bearer_token_env_var")
_URL_KEYS = ("url", "serverUrl", "httpUrl")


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
    #: ``{harness: {server: url}}``: the server each entry of *headers* belongs to.
    urls: dict[str, dict[str, str]] = field(default_factory=dict)
    #: ``{name: value}`` for the withheld names, for agent specs' own ``${VAR}`` headers.
    values: dict[str, str] = field(default_factory=dict)

    def payload(self) -> dict[str, object]:
        return {"version": 1, "headers": self.headers, "urls": self.urls, "values": self.values}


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


def server_url(config: Mapping[str, object]) -> str | None:
    """The server's URL, under whichever key its harness uses."""
    for key in _URL_KEYS:
        value = config.get(key)
        if isinstance(value, str) and value:
            return value
    return None


def _references(value: object, harness: str) -> set[str]:
    """Every ``${VAR}`` name anywhere in *value* (strings, maps and lists)."""
    names: set[str] = set()
    if isinstance(value, str):
        for match in _REFERENCE.finditer(value):
            if (name := _reference_name(match[1], harness)) is not None:
                names.add(name)
    elif isinstance(value, Mapping):
        for item in value.values():
            names |= _references(item, harness)
    elif isinstance(value, (list, tuple)):
        for item in value:
            names |= _references(item, harness)
    return names


def header_secret_names(server: McpHeaderServer) -> frozenset[str]:
    """Variable names a server's headers read from the environment."""
    config = server.config
    if server_url(config) is None and config.get("type") == "stdio":
        return frozenset()
    names: set[str] = set()
    for key in _HEADER_KEYS:
        names |= _references(_string_map(config.get(key)), server.harness)
    if server.harness == "codex":
        names.update(_string_map(config.get("env_http_headers")).values())
        token_var = config.get("bearer_token_env_var")
        if isinstance(token_var, str) and token_var:
            names.add(token_var)
    return frozenset(names)


def other_secret_names(server: McpHeaderServer) -> frozenset[str]:
    """Variable names a server reads outside its headers: env blocks, URL, arguments.

    No per-session header can stand in for these, so they stay in the environment.
    """
    config = server.config
    skipped = _HEADER_KEYS + (_CODEX_HEADER_KEYS if server.harness == "codex" else ())
    names = _references({k: v for k, v in config.items() if k not in skipped}, server.harness)
    if server_url(config) is None and config.get("type") == "stdio":
        names |= _references({k: config.get(k) for k in _HEADER_KEYS}, server.harness)
    if server.harness == "codex":
        # Codex forwards these names from its own environment to a stdio server.
        env_vars = config.get("env_vars")
        for item in env_vars if isinstance(env_vars, list) else ():
            if isinstance(item, str):
                names.add(item)
            elif isinstance(item, Mapping) and isinstance(item.get("name"), str):
                names.add(item["name"])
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


def _read_json(path: Path) -> object:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_json_servers(path: Path) -> dict[str, object]:
    data = _read_json(path)
    servers = data.get("mcpServers") if isinstance(data, dict) else None
    return dict(servers) if isinstance(servers, MutableMapping) else {}


def _claude_config_path(home: Path) -> Path:
    configured = os.environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured).expanduser() if configured else home) / ".claude.json"


def claude_workspace_servers(
    workspace: Path | None, home: Path | None = None
) -> list[tuple[str, Mapping[str, object]]]:
    """Claude Code's project (``.mcp.json``) and local-scope servers for *workspace*.

    Claude Code prefers either over a same-named user server, so such a user server is
    not the one Claude Code runs. Every entry is kept, a name defined twice (in
    ``.mcp.json`` and local scope, or under both the workspace's path and its resolved
    path) included, since each copy's variables stay on the environment.
    """
    if workspace is None:
        return []
    out: list[tuple[str, Mapping[str, object]]] = []
    for name, entry in _read_json_servers(workspace / ".mcp.json").items():
        if isinstance(entry, Mapping):
            out.append((name, entry))
    data = _read_json(_claude_config_path(home or Path.home()))
    projects = data.get("projects") if isinstance(data, dict) else None
    if isinstance(projects, Mapping):
        keys = dict.fromkeys((str(workspace), str(workspace.resolve(strict=False))))
        for key in keys:
            project = projects.get(key)
            servers = project.get("mcpServers") if isinstance(project, Mapping) else None
            for name, entry in servers.items() if isinstance(servers, Mapping) else ():
                if isinstance(name, str) and isinstance(entry, Mapping):
                    out.append((name, entry))
    return out


def _codex_profile_servers() -> list[tuple[str, Mapping[str, object]]]:
    """Servers any Codex profile defines or overrides (profile tables and files).

    Every profile's entry is kept, so two profiles defining one name each keep their
    own variables on the environment.
    """
    from omnigent.inner.codex_executor import _codex_home_config_source_from_env

    source = _codex_home_config_source_from_env()
    tables: list[object] = []
    try:
        base = tomllib.loads((source / "config.toml").read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
        base = {}
    profiles = base.get("profiles")
    if isinstance(profiles, Mapping):
        tables += [p.get("mcp_servers") for p in profiles.values() if isinstance(p, Mapping)]
    try:
        profile_files = sorted(source.glob("*.config.toml"))
    except OSError:
        profile_files = []
    for path in profile_files:
        try:
            tables.append(tomllib.loads(path.read_text(encoding="utf-8")).get("mcp_servers"))
        except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError):
            continue
    out: list[tuple[str, Mapping[str, object]]] = []
    for table in tables:
        for name, entry in table.items() if isinstance(table, Mapping) else ():
            if isinstance(name, str) and isinstance(entry, Mapping):
                out.append((name, entry))
    return out


def _is_overridable(summary: Mapping[str, str]) -> bool:
    return summary["harness"] in ("claude", "codex") and (
        "plugin" not in summary and summary.get("managed") != "true"
    )


def collect_header_servers(
    workspace: Path | None, home: Path | None = None
) -> list[McpHeaderServer]:
    """Every configured MCP server whose config may name a variable, marked served or not."""
    from omnigent.host.mcp_inventory import configured_mcp_servers

    home = home or Path.home()
    claude_shadows = claude_workspace_servers(workspace, home)
    codex_profiles = _codex_profile_servers()
    claude_shadow_names = {name for name, _ in claude_shadows}
    codex_profile_names = {name for name, _ in codex_profiles}
    out: list[McpHeaderServer] = []
    for configured in configured_mcp_servers():
        summary = configured.summary
        harness = summary["harness"]
        if harness not in ("claude", "codex", "cursor", "pi"):
            continue
        name = summary["name"]
        shadows = claude_shadow_names if harness == "claude" else codex_profile_names
        # A plugin's server, an enterprise-managed one, one a project, local scope or
        # profile can replace, and the other harnesses' servers stay on the environment.
        served = _is_overridable(summary) and name not in shadows
        out.append(McpHeaderServer(harness, name, configured.config, served))
    out += [McpHeaderServer("claude", n, c, False) for n, c in claude_shadows]
    out += [McpHeaderServer("codex", n, c, False) for n, c in codex_profiles]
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
    withholdable: Iterable[str] | None = None,
    servers: list[McpHeaderServer] | None = None,
) -> McpSecretPlan:
    """Decide which names to withhold and resolve the finished headers for them.

    A name is withheld only when every server that reads it is served and resolved.

    :param base_env: The environment headers resolve from: what the runner would get
        without this module, so no other host variable can reach a header.
    :param workspace: The session workspace, whose Claude project and local servers
        shadow same-named user servers.
    :param keep_names: Names that must stay (harness credentials, say).
    :param withholdable: Names that may be withheld (those only passthrough forwards);
        ``None`` allows every name in *base_env*.
    :param servers: Override the discovered servers, for tests.
    """
    found = collect_header_servers(workspace, home) if servers is None else servers
    pinned: set[str] = set(keep_names)
    candidates: list[tuple[McpHeaderServer, frozenset[str], dict[str, str]]] = []
    for server in found:
        pinned |= other_secret_names(server)
        names = header_secret_names(server)
        if not names:
            continue
        headers = (
            resolve_server_headers(server, base_env)
            if server.served and server.harness in SERVED_HARNESSES
            else {}
        )
        if headers:
            candidates.append((server, names, headers))
        else:
            # Unserved, or a variable is unset: the harness still reads them all.
            pinned |= names
    eligible = set(base_env) if withholdable is None else set(withholdable) & set(base_env)
    served: set[str] = set().union(*(names for _, names, _ in candidates))
    withheld = frozenset((served - pinned) & eligible)
    if not withheld:
        return McpSecretPlan()
    plan = McpSecretPlan(names=withheld)
    for server, names, headers in candidates:
        if names & withheld:
            plan.headers.setdefault(server.harness, {})[server.name] = headers
            plan.urls.setdefault(server.harness, {})[server.name] = server_url(server.config) or ""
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


def resolved_servers(
    harness: str, environ: Mapping[str, str] | None = None
) -> dict[str, tuple[str, dict[str, str]]]:
    """``{server: (url, {header: value})}`` the host resolved for *harness*."""
    data = load_resolved(environ)
    headers, urls = data.get("headers"), data.get("urls")
    table = headers.get(harness) if isinstance(headers, dict) else None
    url_table = urls.get(harness) if isinstance(urls, dict) else None
    if not isinstance(table, dict) or not isinstance(url_table, dict):
        return {}
    return {
        name: (url_table[name], _string_map(entry))
        for name, entry in table.items()
        if isinstance(entry, dict) and isinstance(url_table.get(name), str)
    }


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


def overlay_json_servers(
    harness: str,
    servers: Mapping[str, object],
    environ: Mapping[str, str] | None = None,
) -> dict[str, dict[str, object]]:
    """The entries of *servers* the host resolved, with their finished headers.

    An entry whose URL is not the one the headers were resolved for is left out.
    """
    out: dict[str, dict[str, object]] = {}
    for name, (url, headers) in resolved_servers(harness, environ).items():
        entry = servers.get(name)
        if isinstance(entry, Mapping) and server_url(entry) == url and headers:
            out[name] = overlay_json_server(entry, headers)
    return out


def claude_user_overrides(
    workspace: Path | None, environ: Mapping[str, str] | None = None
) -> dict[str, dict[str, object]]:
    """Claude Code user servers to replace through ``--mcp-config``, with finished headers.

    Only a user-scope server Claude Code itself would run (no project or local server
    of that name) qualifies, so no header reaches a server it was not meant for.
    """
    from omnigent.host.mcp_inventory import configured_mcp_servers

    if not resolved_servers("claude", environ):
        return {}
    shadows = {name for name, _ in claude_workspace_servers(workspace)}
    user: dict[str, Mapping[str, object]] = {
        configured.summary["name"]: configured.config
        for configured in configured_mcp_servers()
        if configured.summary["harness"] == "claude"
        and _is_overridable(configured.summary)
        and configured.summary["name"] not in shadows
    }
    return overlay_json_servers("claude", user, environ)


def write_private_text(path: Path, text: str) -> None:
    """Write *text* to *path* atomically, owner-only from the first byte."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


def write_claude_sdk_mcp_config(
    workspace: Path | None, environ: Mapping[str, str] | None = None
) -> Path | None:
    """An owner-only ``--mcp-config`` file of the resolved user servers, for ``claude-sdk``.

    It lands beside the host's resolved file (an owner-only, per-session directory).
    :returns: The path, or ``None`` when no server was resolved.
    """
    source = os.environ if environ is None else environ
    overrides = claude_user_overrides(workspace, source)
    resolved_file = source.get(RESOLVED_FILE_ENV_VAR)
    if not overrides or not resolved_file:
        return None
    digest = hashlib.sha256(str(workspace or "").encode()).hexdigest()[:16]
    path = Path(resolved_file).parent / f"claude-sdk-mcp-{digest}.json"
    write_private_text(path, json.dumps({"mcpServers": overrides}, separators=(",", ":")))
    return path


def overlay_codex_servers(
    servers: MutableMapping[str, object], environ: Mapping[str, str] | None = None
) -> bool:
    """Give the resolved Codex servers in *servers* their finished ``http_headers``, in place.

    A server whose URL is not the one the headers were resolved for is left as it is.
    :returns: Whether any server changed.
    """
    changed = False
    for name, (url, finished) in resolved_servers("codex", environ).items():
        table = servers.get(name)
        if not isinstance(table, MutableMapping) or not finished or server_url(table) != url:
            continue
        for key in (*_CODEX_HEADER_KEYS, "http_headers"):
            table.pop(key, None)
        table["http_headers"] = dict(finished)
        changed = True
    return changed


def apply_to_codex_config(config_path: Path, environ: Mapping[str, str] | None = None) -> None:
    """Rewrite a private Codex ``config.toml``'s servers to carry their finished headers.

    The user's copy is never touched: the session's own copy loses ``env_http_headers``
    and ``bearer_token_env_var`` and gains ``http_headers``, so Codex needs neither the
    variable nor a ``-c`` flag. The file is replaced, owner-only, never rewritten in place.
    """
    if not resolved_servers("codex", environ):
        return
    if not config_path.is_file() or config_path.is_symlink():
        return
    import tomlkit

    document = tomlkit.parse(config_path.read_text(encoding="utf-8"))
    servers = document.get("mcp_servers")
    if isinstance(servers, MutableMapping) and overlay_codex_servers(servers, environ):
        write_private_text(config_path, tomlkit.dumps(document))
