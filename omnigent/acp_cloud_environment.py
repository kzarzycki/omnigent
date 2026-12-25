"""Per-session Claude cloud source (environment, remote URL, ref) for ACP agents."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace

from omnigent.spec.types import AgentSpec

# Server-owned labels holding the cloud launch source a session was created with.
# Clients set them only through the create request fields, never as raw labels.
CLOUD_ENVIRONMENT_LABEL_KEY = "omnigent.acp.cloud_environment_id"
CLOUD_REMOTE_URL_LABEL_KEY = "omnigent.acp.cloud_remote_url"
CLOUD_REF_LABEL_KEY = "omnigent.acp.cloud_ref"

# Sent on the runner's bundle download because these values are per session while
# the runner caches one parsed spec per bundle.
CLOUD_ENVIRONMENT_HEADER = "X-Omnigent-Cloud-Environment-Id"
CLOUD_REMOTE_URL_HEADER = "X-Omnigent-Cloud-Remote-Url"
CLOUD_REF_HEADER = "X-Omnigent-Cloud-Ref"

# Variables the claude-cloud bridge also reads as fallback alongside session/new _meta.
CLOUD_ENVIRONMENT_ENV_VAR = "CLAUDE_CLOUD_ENVIRONMENT_ID"
CLOUD_REMOTE_URL_ENV_VAR = "CLAUDE_CLOUD_REMOTE_URL"
CLOUD_REF_ENV_VAR = "CLAUDE_CLOUD_REF"

# Spawn-env JSON object forwarded into ACP ``session/new`` ``_meta``.
ACP_SESSION_NEW_META_ENV_VAR = "HARNESS_ACP_SESSION_NEW_META"

# Spec config keys for the session's cloud launch source.
SESSION_CLOUD_ENVIRONMENT_CONFIG_KEY = "acp_session_cloud_environment_id"
SESSION_CLOUD_REMOTE_URL_CONFIG_KEY = "acp_session_cloud_remote_url"
SESSION_CLOUD_REF_CONFIG_KEY = "acp_session_cloud_ref"

_CLOUD_ENVIRONMENT_ID_RE = re.compile(r"env_[A-Za-z0-9]{8,64}")
_CLOUD_REMOTE_URL_RE = re.compile(
    r"^(?:(?:https?|ssh)://[^\s\x00-\x1f\x7f]+|[\w.-]+@[\w.-]+:[^\s\x00-\x1f\x7f]+)$"
)
_CLOUD_REF_FORBIDDEN_RE = re.compile(r"[\s\x00-\x1f\x7f~^:?*\[\\]|\.\.|@\{")


def validate_cloud_environment_id(value: str) -> str:
    """Return *value* when it has the form of a Claude cloud environment id.

    :param value: Requested id, e.g. ``"env_01AbCdEfGhIjKlMn"``.
    :raises ValueError: When the id is not ``env_`` plus letters and digits.
    """
    if not _CLOUD_ENVIRONMENT_ID_RE.fullmatch(value):
        raise ValueError(
            f"cloud_environment_id {value!r} is not a Claude cloud environment id "
            "(expected the form env_01...)"
        )
    return value


def validate_cloud_remote_url(value: str) -> str:
    """Return *value* stripped when it is a valid git remote URL.

    Accepts ``https://``, ``http://``, ``ssh://``, and SCP-style ``git@host:org/repo``
    URLs without whitespace or control characters.

    :param value: Requested remote URL, e.g. ``"https://github.com/org/repo"``.
    :raises ValueError: When *value* is empty, too long, or not a valid remote URL.
    """
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > 512
        or cleaned.startswith("-")
        or not _CLOUD_REMOTE_URL_RE.fullmatch(cleaned)
    ):
        raise ValueError(
            f"remote_url {value!r} is not a valid git remote URL "
            "(expected https://..., ssh://..., or git@host:owner/repo)"
        )
    return cleaned


def validate_cloud_ref(value: str) -> str:
    """Return *value* stripped when it is a safe git branch, tag, ref, or commit SHA.

    :param value: Requested ref, e.g. ``"main"`` or ``"refs/heads/feature"``.
    :raises ValueError: When *value* is empty, too long, or contains forbidden git-ref syntax.
    """
    cleaned = value.strip()
    if (
        not cleaned
        or len(cleaned) > 256
        or cleaned.startswith(("-", "/"))
        or cleaned.endswith(("/", ".", ".lock"))
        or "//" in cleaned
        or _CLOUD_REF_FORBIDDEN_RE.search(cleaned)
    ):
        raise ValueError(f"cloud_ref {value!r} is not a valid git ref")
    return cleaned


def with_cloud_environment_id(spec: AgentSpec, environment_id: str) -> AgentSpec:
    """Return *spec* carrying the session's cloud environment id."""
    return with_cloud_source(spec, environment_id=environment_id)


def with_cloud_source(
    spec: AgentSpec,
    *,
    environment_id: str | None = None,
    remote_url: str | None = None,
    cloud_ref: str | None = None,
) -> AgentSpec:
    """Return *spec* carrying any non-None cloud launch source fields."""
    updates: dict[str, object] = {}
    if environment_id:
        updates[SESSION_CLOUD_ENVIRONMENT_CONFIG_KEY] = environment_id
    if remote_url:
        updates[SESSION_CLOUD_REMOTE_URL_CONFIG_KEY] = remote_url
    if cloud_ref:
        updates[SESSION_CLOUD_REF_CONFIG_KEY] = cloud_ref
    if not updates:
        return spec
    config = {**spec.executor.config, **updates}
    return replace(spec, executor=replace(spec.executor, config=config))


def apply_cloud_environment_env(
    env: dict[str, str], config: Mapping[str, object], *, meta_only: bool = False
) -> None:
    """Propagate the session's cloud launch source into *env* and ``session/new`` ``_meta``.

    Sets both ``HARNESS_ACP_SESSION_NEW_META`` (so ``AcpExecutor`` sends
    ``_meta.claudeCloud.{remote_url, ref, environment_id}`` in ``session/new``) and
    the corresponding ``CLAUDE_CLOUD_*`` passthrough env vars for older bridges.
    With *meta_only* it sets only the first: a process serving several sessions must not
    carry one session's source in its environment.
    """
    claude_cloud_meta: dict[str, str] = {}
    passthrough_added: list[str] = []

    for config_key, env_var, meta_key in (
        (SESSION_CLOUD_ENVIRONMENT_CONFIG_KEY, CLOUD_ENVIRONMENT_ENV_VAR, "environment_id"),
        (SESSION_CLOUD_REMOTE_URL_CONFIG_KEY, CLOUD_REMOTE_URL_ENV_VAR, "remote_url"),
        (SESSION_CLOUD_REF_CONFIG_KEY, CLOUD_REF_ENV_VAR, "ref"),
    ):
        value = config.get(config_key)
        if not isinstance(value, str) or not value:
            continue
        claude_cloud_meta[meta_key] = value
        if not meta_only:
            env[env_var] = value
            passthrough_added.append(env_var)

    if not claude_cloud_meta:
        return

    if passthrough_added:
        existing = env.get("HARNESS_ACP_ENV_PASSTHROUGH", "").split(",")
        names = {n.strip() for n in existing if n.strip()} | set(passthrough_added)
        env["HARNESS_ACP_ENV_PASSTHROUGH"] = ",".join(sorted(names))

    existing_raw = env.get(ACP_SESSION_NEW_META_ENV_VAR, "").strip()
    meta: dict[str, object] = {}
    if existing_raw:
        parsed = json.loads(existing_raw)
        if isinstance(parsed, dict):
            meta = dict(parsed)
    meta["claudeCloud"] = claude_cloud_meta
    env[ACP_SESSION_NEW_META_ENV_VAR] = json.dumps(meta)
