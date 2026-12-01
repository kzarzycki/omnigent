"""Process-wide hook letting the server's burn-rate circuit breaker fence policy phases.

The runtime must not import the server, so the breaker installs a check here and
:class:``~omnigent.runtime.policies.engine.PolicyEngine`` reads it on the ``request`` and
``tool_call`` phases. With no check installed (the default, and in every runner process)
nothing is ever fenced.
"""

from __future__ import annotations

from collections.abc import Callable

FENCE_POLICY_NAME = "burn_rate_circuit_breaker"

_check: Callable[[str], str | None] | None = None


def set_session_fence_check(check: Callable[[str], str | None] | None) -> None:
    """
    Install the fence check, or ``None`` to remove it.

    :param check: Maps a root session id to the reason its spawn tree is fenced, or
        ``None`` when it is not.
    """
    global _check
    _check = check


def session_fence_reason(root_conversation_id: str) -> str | None:
    """
    Why the spawn tree of *root_conversation_id* is fenced, or ``None``.

    :param root_conversation_id: The root session id, e.g. ``"conv_abc123"``.
    """
    return None if _check is None else _check(root_conversation_id)
