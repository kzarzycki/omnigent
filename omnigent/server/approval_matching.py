"""Target pattern validation and grant matching for the approval broker.

Matching is exact, with ``*`` allowed only as the final character (prefix
match). Regular expressions are deliberately unsupported so the owner can
always tell what a grant covers at a glance.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from omnigent.host.osudo.templates import COMMAND_TEMPLATES, TEMPLATE_DURATIONS, requires_one_shot
from omnigent.stores.approval_store import ApprovalGrant, DurationKind, ScopeType

VALID_DURATIONS: frozenset[str] = frozenset({"once", "1h", "until_revoked"})
VALID_SCOPES: frozenset[str] = frozenset({"session", "host", "everywhere"})
ONE_HOUR_SECONDS = 3600
SUDO_ONCE_EXPIRY_SECONDS = 120
_SUDO_DURABLE_KEYS = ("hid", "argv", "cwd", "ruid", "rgid")
_SUDO_TEMPLATE_KEYS = ("template_id", "hid", "ruid", "rgid", "argv0_sha256")


def validate_target_pattern(pattern: str) -> str:
    """Validate a target pattern: non-empty, ``*`` permitted only as the last character.

    :param pattern: Exact target or prefix ending in ``*``.
    :returns: The validated pattern string.
    :raises ValueError: If empty, overly long, or containing ``*`` before the end.
    """
    if not pattern or len(pattern) > 512:
        raise ValueError("Target pattern must be between 1 and 512 characters")
    star_index = pattern.find("*")
    if star_index != -1 and star_index != len(pattern) - 1:
        raise ValueError("Wildcard '*' is allowed only at the end of a target pattern")
    return pattern


def target_matches_pattern(target: str, pattern: str) -> bool:
    """Return True when *target* satisfies exact or trailing-``*`` prefix *pattern*."""
    validate_target_pattern(pattern)
    if pattern.endswith("*"):
        return target.startswith(pattern[:-1])
    return target == pattern


@dataclass(frozen=True)
class EgressTarget:
    """A canonical egress request: the broker target plus whether only an exact grant may match."""

    method: str
    host: str
    path: str
    target: str
    exact_only: bool

    @property
    def host_wildcard(self) -> str:
        """The widened pattern: the whole host for this one method."""
        return f"{self.method} {self.host}/*"


_ENCODED_SEGMENT_RE = re.compile(r"%(?:2f|2e|5c|00|2a)", re.IGNORECASE)
_METHOD_RE = re.compile(r"\A[A-Z]{1,16}\Z")
_HOST_RE = re.compile(r"\A[a-z0-9.-]{1,253}\Z")
EGRESS_ACTION_KIND = "egress"
EGRESS_EXACT_ONLY_KEY = "exact_only"


def canonical_egress_target(method: str, host: str, path: str) -> EgressTarget:
    """Build the one canonical broker target ``METHOD host/path`` for an egress request.

    The host is lower-cased, the query string and fragment are dropped, and literal
    dot-segments are resolved. A path with an encoded ``/``, ``.``, ``\\``, NUL or ``*`` can
    be asked exactly but never matches a wildcard grant (``exact_only``).

    :raises ValueError: On a method or host outside the proxy's grammar, a path with control
        characters or whitespace, or a target over 512 characters.
    """
    method = method.strip().upper()
    if not _METHOD_RE.match(method):
        raise ValueError("Invalid HTTP method")
    host = host.strip().lower().rstrip(".")
    if not _HOST_RE.match(host):
        raise ValueError("Invalid host")
    for sep in ("?", "#"):
        path = path.split(sep, 1)[0]
    if not path.startswith("/"):
        path = "/" + path
    if any(ord(ch) < 0x21 or ord(ch) == 0x7F for ch in path):
        raise ValueError("Path contains control characters or whitespace")
    exact_only = bool(_ENCODED_SEGMENT_RE.search(path) or "\\" in path or "*" in path)
    path = path.replace("*", "%2A")
    segments: list[str] = []
    parts = path.split("/")[1:]
    for index, segment in enumerate(parts):
        last = index == len(parts) - 1
        if segment == "..":
            if segments:
                segments.pop()
            if last:
                segments.append("")
        elif segment == ".":
            if last:
                segments.append("")
        else:
            segments.append(segment)
    resolved = "/" + "/".join(segments)
    target = f"{method} {host}{resolved}"
    if len(target) > 512:
        raise ValueError("Egress target exceeds 512 characters")
    return EgressTarget(method, host, resolved, target, exact_only)


def validate_grant_parameters(
    *,
    action_kind: str,
    target: str | None = None,
    target_pattern: str,
    duration: DurationKind,
    scope_type: ScopeType,
    scope_value: str | None,
    has_writable_path_warning: bool = False,
    session_attribution_verified: bool = True,
    exact_only: bool = False,
    template_pattern: str | None = None,
    one_shot_only: bool = False,
) -> None:
    """Validate grant parameters before issuing a challenge or creating a grant.

    Enforces:
    - exact or trailing-``*`` target pattern (for non-sudo actions)
    - ``target_pattern`` covers ``target`` when tied to a specific request
    - ``sudo`` grants require an exact command (no ``*`` wildcard overrides) or
      *template_pattern*, the command template this request matched, which is lasting only;
      they disallow lasting durations for an interpreter or exec wrapper (*one_shot_only*),
      disallow ``everywhere`` scope, require verified session attribution for
      ``session`` scope, and disallow lasting durations when the target
      executable or script is agent-writable
    - ``egress`` grants cover only the asked request or, unless it is ``exact_only``, the whole
      host for the same method (``METHOD host/*``): never a wider method, host or subdomain
    - ``session`` and ``host`` scopes carry a non-empty ``scope_value``
    """
    if duration not in VALID_DURATIONS:
        raise ValueError(f"Unsupported duration: {duration!r}")
    if scope_type not in VALID_SCOPES:
        raise ValueError(f"Unsupported scope: {scope_type!r}")
    if action_kind == "sudo":
        if not target_pattern or len(target_pattern) > 512:
            raise ValueError("Target pattern must be between 1 and 512 characters")
        if target is not None:
            if template_pattern is not None and target_pattern == template_pattern:
                if duration not in TEMPLATE_DURATIONS:
                    raise ValueError("Approving once covers only the exact command")
            elif target_pattern != target:
                raise ValueError("A sudo grant requires the exact command without wildcards")
        elif target_pattern.endswith("*"):
            raise ValueError("A sudo grant requires an exact command without '*'")
        if scope_type == "everywhere":
            raise ValueError("Scope 'everywhere' is not permitted for sudo grants")
        if scope_type == "session" and not session_attribution_verified:
            raise ValueError(
                "Session scope requires verified session attribution "
                "(runner must not share a UID with the calling agent)"
            )
        if has_writable_path_warning and duration != "once":
            raise ValueError(
                "Lasting sudo grants are disallowed when the target path is writable by the caller"
            )
        if one_shot_only and duration != "once":
            raise ValueError(
                "Lasting sudo grants are disallowed for interpreters and commands that run others"
            )
    else:
        validate_target_pattern(target_pattern)
        if target is not None and not target_matches_pattern(target, target_pattern):
            raise ValueError("Target pattern does not cover the requested target")
        if action_kind == EGRESS_ACTION_KIND and target is not None:
            method, _, rest = target.partition(" ")
            allowed = {target}
            if not exact_only:
                allowed.add(f"{method} {rest.partition('/')[0]}/*")
            if target_pattern not in allowed:
                raise ValueError(
                    "A network grant covers this request or the whole host for the same method"
                )
    if scope_type in ("session", "host") and not scope_value:
        raise ValueError(f"Scope {scope_type!r} requires a non-empty {scope_type} identifier")
    if scope_type == "everywhere" and scope_value is not None:
        raise ValueError("Scope 'everywhere' cannot carry a scope value")


def compute_grant_expiry(
    duration: DurationKind, *, created_at: int, action_kind: str | None = None
) -> int | None:
    """Compute the Unix epoch expiry for *duration*, or ``None`` for ``until_revoked``."""
    if duration == "1h":
        return created_at + ONE_HOUR_SECONDS
    if duration == "once":
        if action_kind == "sudo":
            return created_at + SUDO_ONCE_EXPIRY_SECONDS
        # One-shot grants are consumed immediately when the waiting request resumes;
        # a bounded expiry ensures an orphaned one-shot token cannot linger.
        return created_at + ONE_HOUR_SECONDS
    return None


def _sudo_constraints_match(
    grant_constraints: dict[str, Any] | None,
    request_constraints: dict[str, Any] | None,
) -> bool:
    if not isinstance(grant_constraints, dict) or not isinstance(request_constraints, dict):
        return False
    keys = _SUDO_DURABLE_KEYS
    if "template_id" in grant_constraints:
        template = COMMAND_TEMPLATES.get(grant_constraints["template_id"])
        if template is None:
            return False
        keys = _SUDO_TEMPLATE_KEYS if template.ignore_cwd else (*_SUDO_TEMPLATE_KEYS, "cwd")
    for key in keys:
        if key not in grant_constraints or key not in request_constraints:
            return False
        if grant_constraints[key] != request_constraints[key]:
            return False
    # Bind caller_uid strictly whenever present so grants never cross Unix user boundaries.
    if ("cuid" in grant_constraints or "cuid" in request_constraints) and (
        grant_constraints.get("cuid") != request_constraints.get("cuid")
    ):
        return False
    return True


def grant_matches_request(
    grant: ApprovalGrant,
    *,
    user_id: str,
    action_kind: str,
    target: str,
    session_id: str | None,
    host_id: str | None,
    now: int,
    exec_constraints: dict[str, Any] | None = None,
) -> bool:
    """Return True if *grant* is live and authorizes the incoming request at *now*."""
    if grant.user_id != user_id:
        return False
    if grant.action_kind != action_kind:
        return False
    if grant.revoked_at is not None:
        return False
    if grant.consumed_at is not None or grant.duration_kind == "once":
        return False
    if grant.expires_at is not None and grant.expires_at <= now:
        return False
    if action_kind == "sudo":
        if grant.scope_type == "everywhere":
            return False
        if not _sudo_constraints_match(grant.exec_constraints, exec_constraints):
            return False
        assert grant.exec_constraints is not None and exec_constraints is not None
        # The gate refuses such a grant offline, so matching it would block the command for good.
        if requires_one_shot(exec_constraints["argv"]):
            return False
        if "template_id" not in grant.exec_constraints and grant.target_pattern != target:
            return False
    else:
        try:
            if not target_matches_pattern(target, grant.target_pattern):
                return False
        except ValueError:
            return False
        if (
            action_kind == EGRESS_ACTION_KIND
            and grant.target_pattern.endswith("*")
            and isinstance(exec_constraints, dict)
            and exec_constraints.get(EGRESS_EXACT_ONLY_KEY)
        ):
            return False
    if grant.scope_type == "everywhere":
        return True
    if grant.scope_type == "host":
        return bool(grant.scope_value) and host_id is not None and grant.scope_value == host_id
    if grant.scope_type == "session":
        return (
            bool(grant.scope_value) and session_id is not None and grant.scope_value == session_id
        )
    return False
