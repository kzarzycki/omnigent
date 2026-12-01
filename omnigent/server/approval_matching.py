"""Target pattern validation and grant matching for the approval broker.

Matching is exact, with ``*`` allowed only as the final character (prefix
match). Regular expressions are deliberately unsupported so the owner can
always tell what a grant covers at a glance.
"""

from __future__ import annotations

from typing import Any

from omnigent.stores.approval_store import ApprovalGrant, DurationKind, ScopeType

VALID_DURATIONS: frozenset[str] = frozenset({"once", "1h", "until_revoked"})
VALID_SCOPES: frozenset[str] = frozenset({"session", "host", "everywhere"})
ONE_HOUR_SECONDS = 3600
SUDO_ONCE_EXPIRY_SECONDS = 120
_SUDO_DURABLE_KEYS = ("hid", "argv", "cwd", "ruid", "rgid")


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
) -> None:
    """Validate grant parameters before issuing a challenge or creating a grant.

    Enforces:
    - exact or trailing-``*`` target pattern (for non-sudo actions)
    - ``target_pattern`` covers ``target`` when tied to a specific request
    - ``sudo`` grants require an exact command (no ``*`` wildcard overrides),
      disallow ``everywhere`` scope, require verified session attribution for
      ``session`` scope, and disallow lasting durations when the target
      executable or script is agent-writable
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
            if target_pattern != target:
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
    else:
        validate_target_pattern(target_pattern)
        if target is not None and not target_matches_pattern(target, target_pattern):
            raise ValueError("Target pattern does not cover the requested target")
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
    for key in _SUDO_DURABLE_KEYS:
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
        if grant.target_pattern != target:
            return False
        if not _sudo_constraints_match(grant.exec_constraints, exec_constraints):
            return False
    else:
        try:
            if not target_matches_pattern(target, grant.target_pattern):
                return False
        except ValueError:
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
