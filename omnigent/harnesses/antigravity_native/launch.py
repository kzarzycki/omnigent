"""Launch-config helpers for native Antigravity (agy) TUI sessions.

This module assembles the ``agy`` command-line arguments and environment
overrides needed to start or resume a native agy session.  It contains only
argument builders and setup credential resolution.

Key design points:

* **Authentication** — an Omnigent Gemini provider selects the API key and
  endpoint together. Otherwise agy inherits the user's existing login.

* **Per-session identity is discovered, not assigned** — agy mints its own UUID
  conversation and ignores the ``ANTIGRAVITY_CONVERSATION_ID`` env var
  (verified empirically; see ``docs/claude/antigravity-spike-findings.md``). A
  fresh session therefore sets nothing for identity; the forwarder discovers
  agy's real id from the newest ``brain/<uuid>`` dir and persists it. A resume
  passes ``--conversation <id>`` with that discovered id on the command line.

* **Workspace = the agy process cwd** — agy runs its tools in its own working
  directory (verified empirically: a tmux-launched agy with ``cwd`` set to a
  project dir ran ``run_command`` with that ``Cwd``, never the default
  ``scratch`` dir). The launcher pins the terminal cwd to the session working
  directory, so no ``--add-dir`` flag is required.

* **Minimal env knobs** — agy ignores ``ANTIGRAVITY_SIDECAR_WEB_PORT`` (it binds
  its own ephemeral ports) and ``ANTIGRAVITY_EXECUTABLE_DATA_DIR`` (its
  conversation store stays under the default ``~/.gemini/antigravity-cli``) for
  the host process; both are sidecar-plugin-scoped no-ops. It does honor
  ``ANTIGRAVITY_SERVER_CSRF_TOKEN`` for its local RPC server, so
  :func:`build_agy_launch` delivers the per-launch CSRF token via env rather
  than ``--csrf_token`` on argv.

* **Auth is inherited** — current agy releases accept either their persisted
  Google OAuth login or ``GEMINI_API_KEY``. The isolated settings prepared by
  the bridge select the Gemini provider when the key is present.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import secrets
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.models.model_catalog_store import (
    binary_identity,
    ensure_catalog,
    fingerprint_of,
)
from omnigent.onboarding.gemini_auth import gemini_auth_has_credential

if TYPE_CHECKING:
    from omnigent.harnesses.antigravity_native.credentials import AntigravityCredentials

_logger = logging.getLogger(__name__)

# Env var agy reads for its local RPC server CSRF token (keeps it off argv).
AGY_CSRF_TOKEN_ENV = "ANTIGRAVITY_SERVER_CSRF_TOKEN"
# agy's coarse permission control. agy honors exactly one pre-emptive flag,
# ``--dangerously-skip-permissions`` ("Auto-approve all tool permission requests
# without prompting"); without it agy defaults to ``toolPermission=request-review``
# and prompts in the TUI for each tool. This is the ONLY pre-emptive control agy
# exposes — its ``hooks.json`` PreToolUse hook does not fire on tool execution in
# 1.0.8 (verified; see docs/claude/antigravity-native-governance-design.md §2.3),
# so there is no per-tool / web-routed gate. Omnigent therefore maps its
# ``permission_mode`` onto this single flag.
_SKIP_PERMISSIONS_FLAG = "--dangerously-skip-permissions"
# Omnigent permission modes that map to agy's all-or-nothing bypass
# (``"bypassPermissions"`` is the cross-harness mode; ``"skip"`` is
# antigravity-native's mode name in ``PERMISSION_LAUNCH_ARGS``).
_BYPASS_PERMISSION_MODES: frozenset[str] = frozenset({"bypassPermissions", "skip"})
# Fallback binary path when ``agy`` is not on PATH.
_AGY_FALLBACK_PATH = Path.home() / ".local" / "bin" / "agy"
# Install instructions surfaced in the RuntimeError when agy is missing.
_AGY_INSTALL_HINT = (
    "Install agy via the Antigravity installer script:\n"
    "  curl -fsSL https://antigravity.google/cli/install.sh | bash\n"
    "Then restart your shell so ~/.local/bin is on PATH."
)
# Minimum agy version supporting synchronous blocking PreToolUse policy hooks.
MIN_POLICY_ENFORCEMENT_AGY_VERSION: tuple[int, int, int] = (1, 5, 0)
_AGY_VERSION_TIMEOUT_S = 10.0
_AGY_VERSION_RE = re.compile(r"(?<![A-Za-z0-9.])v?(\d+)\.(\d+)(?:\.(\d+))?(?![0-9])")


def parse_agy_version(output: str) -> tuple[int, int, int] | None:
    """Parse a semantic version tuple ``(major, minor, patch)`` from ``agy --version`` output."""
    cleaned = _ANSI_ESCAPE_RE.sub("", output)
    match = _AGY_VERSION_RE.search(cleaned)
    if match is None:
        return None
    major, minor, patch = match.groups()
    return (int(major), int(minor), int(patch) if patch is not None else 0)


def probe_agy_version(
    binary: str | None = None,
    *,
    timeout_s: float = _AGY_VERSION_TIMEOUT_S,
) -> tuple[int, int, int] | None:
    """Run ``agy --version`` and return the parsed version tuple, or ``None`` on failure."""
    executable = binary or agy_binary_path()
    try:
        completed = subprocess.run(
            [executable, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    return parse_agy_version(completed.stdout) or parse_agy_version(completed.stderr)


def ensure_agy_policy_enforcement_version(
    binary: str | None = None,
    *,
    min_version: tuple[int, int, int] = MIN_POLICY_ENFORCEMENT_AGY_VERSION,
) -> tuple[int, int, int]:
    """Verify the installed ``agy`` binary meets *min_version* for policy enforcement.

    :raises RuntimeError: When the version cannot be determined or is below *min_version*.
    """
    executable = binary or agy_binary_path()
    version = probe_agy_version(executable)
    min_str = ".".join(str(part) for part in min_version)
    if version is None:
        raise RuntimeError(
            "require_policy_enforcement is enabled, but could not determine agy version "
            f"from '{executable} --version' (minimum required: {min_str})."
        )
    if version < min_version:
        actual_str = ".".join(str(part) for part in version)
        raise RuntimeError(
            "require_policy_enforcement is enabled, but installed agy version "
            f"{actual_str} is below the minimum required version {min_str} "
            "for synchronous PreToolUse policy hooks."
        )
    return version


# agy takes its local RPC token only as ``--csrf_token`` on its command line, which
# another local account can read from /proc unless /proc is mounted with hidepid.
# Set this to 1 to refuse to launch agy on such a host, or on one whose /proc state
# can't be verified; unset, a known exposure proceeds and is logged.
REQUIRE_HIDEPID_ENV_VAR = "OMNIGENT_ANTIGRAVITY_REQUIRE_HIDEPID"
# hidepid values that hide other users' /proc/<pid>/cmdline (proc(5)).
_HIDEPID_PROTECTED_VALUES = frozenset({"1", "2", "4", "noaccess", "invisible", "ptraceable"})
_PROC_MOUNTINFO = Path("/proc/self/mountinfo")
_PROC_ROOT = Path("/proc")


def _proc_mount_options(mountinfo: Path | None = None) -> dict[str, str] | None:
    """
    Mount options of the /proc mount in ``mountinfo``, the least protective if stacked.

    :param mountinfo: The mountinfo file to read; ``None`` reads this process's.
    :returns: The options, e.g. ``{"hidepid": "invisible", "gid": "0"}``, or ``None``
        when the file can't be read or lists no /proc mount.
    """
    try:
        # Mount paths are not guaranteed to be UTF-8, and a decode error here would
        # break every launch, so undecodable bytes are carried through unchanged.
        text = (mountinfo or _PROC_MOUNTINFO).read_text(errors="surrogateescape")
    except OSError:
        return None
    records: list[dict[str, str]] = []
    for line in text.splitlines():
        mount_fields, separator, fs_fields = line.partition(" - ")
        mount_parts = mount_fields.split()
        fs_parts = fs_fields.split()
        if not separator or len(mount_parts) < 5 or len(fs_parts) < 3:
            continue
        if mount_parts[4] != "/proc" or fs_parts[0] != "proc":
            continue
        options: dict[str, str] = {}
        for option in fs_parts[2].split(","):
            if option:
                key, _, value = option.partition("=")
                options[key] = value
        records.append(options)
    # Stacked /proc mounts don't say which one path lookup sees, so the least
    # protective of them is reported.
    for options in records:
        if not _options_hide_other_users_cmdlines(options):
            return options
    return records[0] if records else None


def _options_hide_other_users_cmdlines(options: dict[str, str]) -> bool:
    """Whether one /proc mount's options hide other users' command lines."""
    # Members of a non-root gid= group read other users' cmdlines as though hidepid
    # were off, so hidepid alone does not hide the token from them.
    if options.get("gid", "0") != "0":
        return False
    return options.get("hidepid", "0") in _HIDEPID_PROTECTED_VALUES


def proc_hides_other_users_cmdlines(mountinfo: Path | None = None) -> bool | None:
    """
    Whether /proc hides other users' process command lines on this Linux host.

    :param mountinfo: The mountinfo file to read, e.g. ``Path("/proc/self/mountinfo")``;
        ``None`` reads this process's.
    :returns: ``True`` when the /proc mount sets a protecting ``hidepid`` and no
        non-root ``gid`` group, ``False`` when it does not, ``None`` when it can't be
        told (no /proc mount listed or the file can't be read).
    """
    options = _proc_mount_options(mountinfo)
    if options is None:
        return None
    return _options_hide_other_users_cmdlines(options)


def _current_uid() -> int:
    return os.getuid()


def _other_users_cmdline_readable() -> bool:
    """
    Whether this user can read the command line of a process owned by another account.

    Used when the /proc mount can't be checked: if another account's cmdline is readable
    here, hidepid is not hiding it from us, so it is not hiding agy's token from them
    either. Unreadable cmdlines (hidden, or the process is gone) count as protected.
    """
    uid = _current_uid()
    try:
        pids = [entry for entry in os.listdir(_PROC_ROOT) if entry.isdigit()]
    except OSError:
        return False
    for pid in pids:
        cmdline = _PROC_ROOT / pid / "cmdline"
        try:
            if cmdline.stat().st_uid == uid:
                continue
            cmdline.read_bytes()
        except OSError:
            continue
        return True
    return False


# Why other local accounts can read agy's token, keyed by the refusal message's cause.
_EXPOSED_GID = "gid"
_EXPOSED_NO_HIDEPID = "no_hidepid"
_EXPOSED_PROBE = "probe"
_EXPOSURE_MESSAGES = {
    _EXPOSED_GID: (
        "Remove gid= from the /proc mount, which lets that group read other accounts' command "
        f"lines. Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a host-daemon restart."
    ),
    _EXPOSED_NO_HIDEPID: (
        "Mount /proc with hidepid=invisible: it is mounted without hidepid, so other accounts "
        f"can read agy's token. Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a "
        "host-daemon restart."
    ),
    _EXPOSED_PROBE: (
        "Mount /proc with hidepid=invisible: other accounts' command lines are readable here. "
        f"Or unset {REQUIRE_HIDEPID_ENV_VAR}; it takes effect after a host-daemon restart."
    ),
}


def _token_exposure() -> str | None:
    """
    The reason other local accounts can read agy's token, or ``None`` when /proc hides it.

    :returns: A key of :data:`_EXPOSURE_MESSAGES`, or ``None``.
    """
    options = _proc_mount_options()
    if options is None:
        return _EXPOSED_PROBE if _other_users_cmdline_readable() else None
    if options.get("gid", "0") != "0":
        return _EXPOSED_GID
    if options.get("hidepid", "0") not in _HIDEPID_PROTECTED_VALUES:
        return _EXPOSED_NO_HIDEPID
    return None


# Title of the failure the runner reports for this refusal. The CLI matches it, together
# with the bound runner's id, to stop waiting for the runner instead of launching locally.
ARGV_TOKEN_REFUSAL_TITLE = "Antigravity can't start on this host"


class ArgvTokenExposureRefused(OmnigentError):
    """The refusal :func:`check_argv_token_exposure` raises when the switch is on."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code=ErrorCode.HARNESS_NOT_CONFIGURED)


def check_argv_token_exposure() -> None:
    """
    Refuse, or log, an agy launch whose RPC token other local accounts can read.

    agy accepts its RPC token only on its command line, so on a Linux host whose /proc
    lets other accounts read command lines, any of them can read it and drive the
    session. With :data:`REQUIRE_HIDEPID_ENV_VAR` set the launch is refused on such a
    host; otherwise it proceeds with a warning. A host whose /proc can't be checked is
    refused only when another account's command line is readable there. Other platforms
    are not checked.

    :raises ArgvTokenExposureRefused: When the token may be exposed and the refusal is on.
    """
    if not sys.platform.startswith("linux"):
        return
    cause = _token_exposure()
    if cause is None:
        return
    if os.environ.get(REQUIRE_HIDEPID_ENV_VAR, "").strip().lower() in ("1", "true", "yes"):
        raise ArgvTokenExposureRefused(_EXPOSURE_MESSAGES[cause])
    _logger.warning(
        "Starting agy with its session token on the command line, where other local accounts "
        "on this host can read it (%s). Set %s=1 to refuse.",
        cause,
        REQUIRE_HIDEPID_ENV_VAR,
    )


def agy_binary_path() -> str:
    """Return the absolute path to the ``agy`` CLI executable.

    Searches PATH first via :func:`shutil.which`, then falls back to
    ``~/.local/bin/agy`` (the installer's default location).

    :returns: Absolute path string for the agy executable, e.g.
        ``"/home/user/.local/bin/agy"``.
    :raises RuntimeError: When agy is not found on PATH and
        ``~/.local/bin/agy`` does not exist.  The error message includes
        the curl installer command.
    """
    on_path = shutil.which("agy")
    if on_path is not None:
        return on_path
    if _AGY_FALLBACK_PATH.is_file():
        return str(_AGY_FALLBACK_PATH)
    raise RuntimeError(
        f"agy CLI not found on PATH and not at {_AGY_FALLBACK_PATH}.\n{_AGY_INSTALL_HINT}"
    )


@dataclass(frozen=True)
class NativeAntigravityLaunch:
    """How a native Antigravity (agy) session should be launched.

    :param auth_mode: "api-key" for a resolved Gemini credential, otherwise
        "subscription" to let agy use its existing login.
    :param model: Optional model label to pass to agy via ``--model``, e.g.
        ``"gemini-2.5-pro"``.  ``None`` lets agy use its own default.
    :param extra_env: Additional environment variables to inject into the
        agy process, beyond those set by :func:`build_agy_launch`.  Empty
        by default.
    """

    auth_mode: str
    model: str | None
    extra_env: dict[str, str] = field(default_factory=dict, repr=False)


def resolve_native_antigravity_launch(
    *,
    model: str | None = None,
) -> NativeAntigravityLaunch:
    """Resolve setup credentials and a model override for native agy.

    Configured Gemini providers take precedence over legacy keys and ambient
    credentials. With no API key, agy retains its existing OAuth/ADC behavior.
    """
    from omnigent.harnesses.antigravity_native.credentials import resolve_antigravity_credentials

    try:
        credentials = resolve_antigravity_credentials()
    except OmnigentError as exc:
        if exc.code != ErrorCode.INVALID_INPUT:
            raise
        raise OmnigentError(
            exc.message + " Run omni setup on the host to repair the Gemini configuration.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        ) from None
    if credentials is not None:
        return NativeAntigravityLaunch(
            auth_mode="api-key",
            model=model if model is not None else credentials.model,
            extra_env=credentials.environment(),
        )
    if not gemini_auth_has_credential():
        _logger.warning(
            "No agy credential found (checked GEMINI_API_KEY, ~/.gemini/oauth_creds.json "
            "and ~/.gemini/antigravity-cli/antigravity-oauth-token, plus "
            "`agy models` for an OS keyring login); "
            "agy will prompt for login on first run."
        )
    return NativeAntigravityLaunch(auth_mode="subscription", model=model)


def should_skip_permissions(
    *,
    permission_mode: str | None,
    headless: bool,
) -> bool:
    """Decide whether ``--dangerously-skip-permissions`` should be appended.

    agy's only pre-emptive permission control is the all-or-nothing bypass flag
    (see :data:`_SKIP_PERMISSIONS_FLAG`). The flag is appended when **either**:

    * ``permission_mode == "bypassPermissions"`` — the user/worker explicitly
      asked for full auto-approval (the truthful analogue of how
      ``claude-native`` maps ``--permission-mode bypassPermissions`` and
      ``codex-native`` maps ``--dangerously-bypass-approvals-and-sandbox``); or
    * the launch is **headless** — no interactive client will attach to answer
      agy's ``request-review`` TUI prompt, so leaving it on would hang the turn
      forever. Headless/unattended antigravity-native launches (sandbox,
      autonomous, server-spawned sub-agents) therefore auto-bypass, matching how
      the SDK/headless flavors run unattended.

    For a non-bypass, interactive (attended) launch the flag is omitted so agy's
    default ``request-review`` prompts the user per tool — answered by the
    attached TTY (CLI) or, on the host-spawned web path, surfaced as a real-time
    Omnigent elicitation by the RPC read driver's interaction bridge (see
    :mod:`omnigent.harnesses.antigravity_native.reader` /
    :mod:`omnigent.harnesses.antigravity_native.interactions`). agy exposes no firing
    pre-tool hook, so Omnigent cannot pre-empt a tool before it runs; the
    elicitation card is the honest gate.

    .. warning:: The ``headless`` argument is currently derived from the
       launching process's TTY (``_launch_is_headless`` in
       :mod:`omnigent.harnesses.antigravity_native.main`). That is sound only while
       antigravity-native is CLI-launched. If a Phase-5 server-spawn / web-attach
       launch path is added, "headless" must be redefined as "no web client
       attached" — otherwise a web-attended session would auto-bypass here. See
       the matching note on ``_launch_is_headless``.

    :param permission_mode: The session's effective Omnigent permission mode,
        e.g. ``"bypassPermissions"`` / ``"default"`` / ``"acceptEdits"``.
        ``None`` is treated as a non-bypass mode.
    :param headless: ``True`` when no interactive client will attach (sandbox /
        autonomous / server-spawned / detached launch).
    :returns: ``True`` when the bypass flag should be appended to the agy argv.
    """
    if permission_mode in _BYPASS_PERMISSION_MODES:
        return True
    return headless


def build_agy_launch(
    *,
    conversation_id: str | None,
    model: str | None,
    resume: bool,
    permission_mode: str | None = None,
    headless: bool = False,
    extra_args: tuple[str, ...] = (),
    log_dir: Path | None = None,
    autocompact_tokens: int | None = None,
    require_policy_enforcement: bool = False,
    check_exposure: bool = True,
) -> tuple[list[str], dict[str, str]]:
    """Build the argv and environment overrides for an agy launch.

    Each launch receives a fresh CSRF token for its local RPC server unless
    the caller supplies one in ``extra_args``.

    Two launch modes are supported:

    * **Fresh session** (``resume=False``) — nothing is set for identity. agy
      mints its own UUID conversation and ignores any
      ``ANTIGRAVITY_CONVERSATION_ID`` we set (verified empirically), so
      *conversation_id* is not used and the forwarder discovers agy's real id
      afterward. The ``--conversation`` flag is NOT added to argv.

    * **Resume session** (``resume=True``) — ``--conversation <id>`` is
      appended to argv so agy resumes the existing conversation. Here
      *conversation_id* MUST be agy's real (discovered) UUID, persisted from a
      prior launch; agy cannot resume the launcher's minted placeholder.

    **Permission mode → agy flag.** ``--dangerously-skip-permissions`` is
    appended when :func:`should_skip_permissions` says so — i.e. when
    ``permission_mode == "bypassPermissions"`` OR the launch is *headless*
    (no interactive client will attach to answer agy's ``request-review``
    prompt, which would otherwise hang an unattended turn). Otherwise it is
    omitted so agy's default ``request-review`` prompts the attached user. This
    is the *only* pre-emptive control agy honors; it is all-or-nothing and
    cannot be routed to the web UI or made per-tool (the genuine Omnigent policy
    gate for this harness is post-hoc/audit-only). The flag is not duplicated
    when *extra_args* already carries it.

    Both launch paths resolve setup credentials here and pass the resulting
    environment to the child. The terminal spec supplies the workspace cwd.

    :param conversation_id: agy's real conversation id to resume, e.g.
        ``"68caaeac-..."``. Required (non-``None``) when ``resume=True``;
        ignored when ``resume=False``.
    :param model: Optional model label, e.g. ``"gemini-2.5-pro"``.
        ``None`` omits ``--model`` so agy uses its default.
    :param resume: ``True`` to resume an existing conversation; ``False``
        to start a fresh one.
    :param permission_mode: The session's effective Omnigent permission mode,
        e.g. ``"bypassPermissions"``. ``None`` (the default) is a non-bypass
        mode. See :func:`should_skip_permissions`.
    :param headless: ``True`` when no interactive client will attach to the agy
        TUI (sandbox / autonomous / server-spawned / detached). Forces the
        bypass flag so agy does not hang waiting for a ``request-review``
        answer. See :func:`should_skip_permissions`.
    :param extra_args: Additional raw CLI args appended after all generated
        flags, e.g. ``("--print-timeout", "30")``.
    :param log_dir: Private directory for this launch's RPC discovery log.
    :param autocompact_tokens: Optional central auto-compaction token cap passed
        via ``AGY_CLI_AUTO_COMPACT_OVERRIDE`` unless explicitly set in env.
    :param check_exposure: ``False`` when the caller already ran
        :func:`check_argv_token_exposure` before tearing down existing launch state,
        so the launch isn't checked twice.
    :returns: A ``(argv, env_overrides)`` tuple where *argv* is the full
        command list starting with the agy binary path and *env_overrides*
        is a dict of env variables to layer on top of the process
        environment.
    :raises ValueError: When ``resume=True`` but *conversation_id* is ``None``
        or empty (agy needs a real id to resume).
    :raises OmnigentError: When saved credentials need repair through setup, or when
        :func:`check_argv_token_exposure` refuses the launch.
    :raises RuntimeError: When the agy executable cannot be found.
    """
    if check_exposure:
        check_argv_token_exposure()
    launch = resolve_native_antigravity_launch(model=model)
    model = launch.model
    binary = agy_binary_path()
    if require_policy_enforcement:
        ensure_agy_policy_enforcement_version(binary)
    argv: list[str] = [binary]
    env_overrides = dict(launch.extra_env)
    if (
        not any(arg == "--csrf_token" or arg.startswith("--csrf_token=") for arg in extra_args)
        and AGY_CSRF_TOKEN_ENV not in env_overrides
    ):
        env_overrides[AGY_CSRF_TOKEN_ENV] = secrets.token_urlsafe(32)
    if autocompact_tokens is not None:
        from omnigent.autocompact import agy_autocompact_env_override

        env_overrides.update(
            agy_autocompact_env_override(
                autocompact_tokens=autocompact_tokens,
                target_env=env_overrides,
            )
        )
    if log_dir is not None:
        argv.append(f"--log-file={log_dir / f'agy-{secrets.token_hex(16)}.log'}")
    if resume:
        if not conversation_id:
            raise ValueError("Resuming an agy conversation requires a conversation id.")
        argv.extend(["--conversation", conversation_id])
    if model is not None:
        argv.extend(["--model", model])
    # Append the coarse bypass flag iff permission mode / headless calls for it,
    # and only when the caller's pass-through args have not already added it
    # (a user can pass it explicitly; avoid a confusing duplicate).
    if should_skip_permissions(permission_mode=permission_mode, headless=headless) and (
        _SKIP_PERMISSIONS_FLAG not in extra_args
    ):
        argv.append(_SKIP_PERMISSIONS_FLAG)
    argv.extend(extra_args)

    return argv, env_overrides


_AGY_MODEL_LIST_TIMEOUT_S = 15.0
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]")
_AGY_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*$")

#: Canonical effort rung ordering recognized in ``agy models`` ids/labels.
ANTIGRAVITY_EFFORTS: tuple[str, ...] = (
    "none",
    "minimal",
    "low",
    "medium",
    "high",
    "xhigh",
    "max",
)
_ANTIGRAVITY_EFFORT_LABEL_RE = re.compile(
    r"\s*\((?:none|minimal|low|medium|high|xhigh|max)\)\s*$",
    re.IGNORECASE,
)


def _split_antigravity_effort(model_id: str) -> tuple[str, str | None]:
    """Split a trailing ``-<effort>`` suffix from an ``agy`` model id.

    :param model_id: Raw model id, e.g. ``"gemini-4-neon-xhigh"``.
    :returns: ``(family_id, effort)`` when *model_id* ends with a known effort
        rung and a non-empty prefix, otherwise ``(model_id, None)``.
    """
    lower = model_id.lower()
    for effort in ANTIGRAVITY_EFFORTS:
        suffix = f"-{effort}"
        if lower.endswith(suffix) and len(model_id) > len(suffix):
            return model_id[: -len(suffix)], effort
    return model_id, None


def _strip_antigravity_effort_label(display_name: str, family_id: str) -> str:
    """Drop a trailing ``(High)`` / ``(XHigh)`` effort tag from a display name."""
    stripped = _ANTIGRAVITY_EFFORT_LABEL_RE.sub("", display_name).strip()
    return stripped or family_id


def _credentials_fingerprint(
    credentials: AntigravityCredentials | None,
) -> str | None:
    """Stable fingerprint of resolved antigravity credentials.

    Includes everything that changes the model catalog: profile (for Databricks),
    base_url, and a hash of the API key (never the secret itself).
    """
    if credentials is None:
        return None
    # Hash the API key so we never store the secret, but the fingerprint
    # changes when the key changes.
    key_hash = hashlib.sha256(credentials.api_key.encode("utf-8")).hexdigest()[:16]
    parts = [
        credentials.profile or "",
        credentials.base_url,
        key_hash,
    ]
    return fingerprint_of(*parts)


def antigravity_catalog_fingerprint() -> str:
    """The launch fingerprint keying agy's shared model catalog.

    One formula for every consumer (host boot probe, runner launch, session
    listing), so they read and write the same catalog file.

    The agy executable is part of the key. The catalog holds that binary's
    own answer, so an upgraded CLI must re-probe instead of serving model
    names the previous release printed.

    :returns: A stable fingerprint string.
    """
    from omnigent.harnesses.antigravity_native.credentials import resolve_antigravity_credentials

    credentials = None
    try:
        credentials = resolve_antigravity_credentials()
    except OmnigentError:
        credentials = None
    creds_fp = _credentials_fingerprint(credentials)
    command = agy_binary_path()
    return fingerprint_of(
        "antigravity-native",
        "model-catalog-v1",
        creds_fp,
        command,
        binary_identity(command),
    )


async def antigravity_launch_catalog() -> list[dict[str, object]] | None:
    """
    The shared catalog for this launch config: read the store, probe on miss.

    The store read is what keeps launches fast once the host's boot probe
    (or a previous launch) has run; a cold miss pays one probe and persists
    the answer for every later consumer.

    :returns: Catalog rows, or ``None`` when no catalog could be obtained.
    """
    try:
        fingerprint = antigravity_catalog_fingerprint()
    except RuntimeError:
        _logger.warning("Antigravity model catalog unavailable", exc_info=True)
        return None
    return await ensure_catalog(
        "antigravity-native", fingerprint, _probe_antigravity_model_catalog
    )


async def _probe_antigravity_model_catalog() -> list[dict[str, object]] | None:
    """Probe agy models off the event loop and return parsed rows, or None on failure."""
    try:
        return await asyncio.to_thread(list_antigravity_cli_model_options)
    except Exception:  # no catalog, never a crash
        _logger.warning("Antigravity model catalog unavailable", exc_info=True)
        return None


def parse_antigravity_cli_model_options(output: str) -> list[dict[str, object]]:
    """Parse ``agy models`` stdout into grouped host model-options picker rows.

    ``agy models`` writes one ``<model_id>\\t<display_name>`` line per model
    when stdout is piped. Only tab-separated rows are accepted; blank lines,
    ANSI escapes, and non-model status text are ignored.

    Effort-suffixed rows (``-low``, ``-medium``, ``-high``, ``-xhigh``, etc.)
    are grouped into one row per family with ``supportedReasoningEfforts``,
    ``defaultReasoningEffort`` (from the family's first listed row), and
    ``aliases`` (concrete variant ids). Standalone models without an effort
    suffix stay single rows with no effort ladder.

    :param output: Raw stdout from ``agy models``.
    :returns: Ordered picker rows with ``id``, ``model``, ``displayName``,
        ``isDefault`` (first listed family/model), and effort metadata when
        applicable.
    :raises ValueError: When *output* contains no valid model rows.
    """
    raw_rows: list[tuple[str, str]] = []
    seen_ids: set[str] = set()
    for raw_line in output.splitlines():
        cleaned = _ANSI_ESCAPE_RE.sub("", raw_line).replace("\r", "").strip()
        if not cleaned:
            continue
        # Only accept tab-separated rows as model entries.
        if "\t" not in cleaned:
            continue
        raw_id, raw_name = cleaned.split("\t", 1)
        model_id = raw_id.strip()
        if not _AGY_MODEL_ID_RE.fullmatch(model_id) or model_id in seen_ids:
            continue
        seen_ids.add(model_id)
        raw_rows.append((model_id, raw_name.strip() or model_id))

    if not raw_rows:
        raise ValueError("agy models output did not contain any valid models")

    # Group effort-suffixed ids by family while preserving first-seen order.
    family_order: list[str] = []
    family_display: dict[str, str] = {}
    family_efforts: dict[str, dict[str, str]] = {}
    family_default_effort: dict[str, str] = {}
    family_aliases: dict[str, list[str]] = {}

    for model_id, display_name in raw_rows:
        family_id, effort = _split_antigravity_effort(model_id)
        if family_id not in family_display:
            family_order.append(family_id)
            family_display[family_id] = (
                _strip_antigravity_effort_label(display_name, family_id)
                if effort is not None
                else display_name
            )
            family_efforts[family_id] = {}
            family_aliases[family_id] = []
        elif effort is None:
            # Prefer a standalone row's explicit display name if one appears.
            family_display[family_id] = display_name

        if effort is not None:
            if effort not in family_efforts[family_id]:
                family_efforts[family_id][effort] = model_id
            if family_id not in family_default_effort:
                family_default_effort[family_id] = effort
            if model_id not in family_aliases[family_id]:
                family_aliases[family_id].append(model_id)

    options: list[dict[str, object]] = []
    for index, family_id in enumerate(family_order):
        option: dict[str, object] = {
            "id": family_id,
            "model": family_id,
            "displayName": family_display[family_id],
            "isDefault": index == 0,
        }
        efforts_map = family_efforts[family_id]
        if efforts_map:
            ordered_efforts = [effort for effort in ANTIGRAVITY_EFFORTS if effort in efforts_map]
            option["supportedReasoningEfforts"] = [
                {"reasoningEffort": effort} for effort in ordered_efforts
            ]
            default_effort = family_default_effort.get(family_id)
            if default_effort is not None:
                option["defaultReasoningEffort"] = default_effort
            aliases = family_aliases[family_id]
            if aliases:
                option["aliases"] = aliases
        options.append(option)
    return options


def _option_aliases(option: Mapping[str, object]) -> list[str]:
    raw = option.get("aliases")
    if not isinstance(raw, list):
        return []
    return [alias for alias in raw if isinstance(alias, str) and alias]


def _option_supported_efforts(option: Mapping[str, object]) -> list[str]:
    raw = option.get("supportedReasoningEfforts")
    if not isinstance(raw, list):
        return []
    efforts: list[str] = []
    for entry in raw:
        if isinstance(entry, Mapping):
            effort = entry.get("reasoningEffort")
            if isinstance(effort, str) and effort and effort not in efforts:
                efforts.append(effort)
    return efforts


def _find_antigravity_option(
    model: str,
    options: Sequence[Mapping[str, object]],
) -> Mapping[str, object] | None:
    """Locate the catalog row for a family id or concrete variant id."""
    base, _ = _split_antigravity_effort(model)
    for option in options:
        option_id = option.get("id")
        if option_id == model or model in _option_aliases(option):
            return option
    for option in options:
        if option.get("id") == base:
            return option
    return None


def _variant_for_effort(option: Mapping[str, object], effort: str) -> str:
    """Return the concrete ``agy`` model id for *effort* on *option*."""
    option_id = str(option.get("id") or "")
    target_lower = f"{option_id}-{effort}".lower()
    for alias in _option_aliases(option):
        if alias.lower() == target_lower:
            return alias
    return f"{option_id}-{effort}"


def compose_antigravity_model(
    model: str | None,
    effort: str | None,
    *,
    options: Sequence[Mapping[str, object]] | None = None,
) -> str | None:
    """Combine an Antigravity model family and effort rung into an ``agy --model`` id.

    ``agy`` has no ``--effort`` flag: effort is encoded as a suffix on the model
    id (e.g. ``gemini-4-neon-medium``). This helper recombines a family id +
    effort pair into the concrete id while keeping already-suffixed ids and
    standalone models (without an effort ladder) working unchanged.

    :param model: Family id, standalone id, already-suffixed variant id, or
        ``None`` (default family).
    :param effort: Requested reasoning effort (e.g. ``"medium"``), or ``None``.
    :param options: Grouped catalog rows from :func:`parse_antigravity_cli_model_options`;
        ``None`` skips catalog validation and composes offline.
    :returns: Concrete ``--model`` value for ``agy``, or ``None`` when neither
        model nor resolvable default effort was requested.
    """
    normalized_model = model.strip() if isinstance(model, str) and model.strip() else None
    normalized_effort = (
        effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    )

    if normalized_model is None:
        if normalized_effort is None or not options:
            return None
        default_option = next(
            (opt for opt in options if opt.get("isDefault") is True),
            options[0],
        )
        supported = _option_supported_efforts(default_option)
        if not supported:
            return None
        if normalized_effort in supported:
            return _variant_for_effort(default_option, normalized_effort)
        return None

    _, existing_effort = _split_antigravity_effort(normalized_model)

    if options is None:
        if normalized_effort is None:
            return normalized_model
        base, _ = _split_antigravity_effort(normalized_model)
        return f"{base}-{normalized_effort}"

    matched = _find_antigravity_option(normalized_model, options)
    if matched is None:
        return normalized_model

    supported = _option_supported_efforts(matched)
    if not supported:
        # Standalone model without an effort ladder: launch with its exact id.
        return str(matched.get("id") or normalized_model)

    if normalized_effort is None:
        # Already-suffixed concrete variant passes through unchanged.
        if existing_effort is not None and normalized_model in _option_aliases(matched):
            return normalized_model
        default_effort = matched.get("defaultReasoningEffort")
        if isinstance(default_effort, str) and default_effort in supported:
            return _variant_for_effort(matched, default_effort)
        return _variant_for_effort(matched, supported[0])

    if normalized_effort in supported:
        return _variant_for_effort(matched, normalized_effort)

    # Family lacks the requested rung: fall back to its default rung so launch
    # still runs the requested model instead of failing on an unknown variant.
    default_effort = matched.get("defaultReasoningEffort")
    if isinstance(default_effort, str) and default_effort in supported:
        return _variant_for_effort(matched, default_effort)
    return _variant_for_effort(matched, supported[0])


def resolve_antigravity_launch_model(
    model: str | None,
    effort: str | None = None,
) -> str | None:
    """Resolve a session's ``(model_override, reasoning_effort)`` into an ``agy --model`` id.

    Already-suffixed ids with no separate effort pass through immediately without
    probing ``agy models``. Otherwise probes the installed ``agy`` catalog so
    family ids, default-model effort overrides, and standalone models all resolve
    to valid concrete ``agy`` ids.
    """
    normalized_model = model.strip() if isinstance(model, str) and model.strip() else None
    normalized_effort = (
        effort.strip().lower() if isinstance(effort, str) and effort.strip() else None
    )
    if normalized_model is None and normalized_effort is None:
        return None
    if normalized_model is not None and normalized_effort is None:
        _, existing_effort = _split_antigravity_effort(normalized_model)
        if existing_effort is not None:
            return normalized_model
    try:
        options: Sequence[Mapping[str, object]] | None = list_antigravity_cli_model_options()
    except (RuntimeError, subprocess.SubprocessError, OSError, ValueError):
        options = None
    return compose_antigravity_model(normalized_model, normalized_effort, options=options)


def list_antigravity_cli_model_options(
    *,
    env: Mapping[str, str] | None = None,
    timeout_s: float = _AGY_MODEL_LIST_TIMEOUT_S,
) -> list[dict[str, object]]:
    """Discover Antigravity model options by probing ``agy models``.

    :param env: Optional process environment for the ``agy`` subprocess. When
        ``None``, inherits the host environment plus any configured Omnigent
        Gemini provider credentials.
    :param timeout_s: Subprocess timeout in seconds.
    :returns: Picker rows parsed by :func:`parse_antigravity_cli_model_options`.
    :raises RuntimeError: When the ``agy`` executable cannot be found.
    :raises subprocess.SubprocessError: When ``agy models`` fails or times out.
    :raises ValueError: When ``agy models`` emits no parseable model rows.
    """
    executable = agy_binary_path()
    run_env: dict[str, str] | None
    if env is not None:
        run_env = dict(env)
    else:
        from omnigent.harnesses.antigravity_native.credentials import (
            resolve_antigravity_credentials,
        )

        extra_env: dict[str, str] = {}
        try:
            credentials = resolve_antigravity_credentials()
        except OmnigentError:
            credentials = None
        if credentials is not None:
            extra_env = credentials.environment()
        run_env = {**os.environ, **extra_env} if extra_env else None
    completed = subprocess.run(
        [executable, "models"],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        env=run_env,
    )
    return parse_antigravity_cli_model_options(completed.stdout)
