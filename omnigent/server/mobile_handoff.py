"""Single-use codes that carry a browser-tab sign-in into a mobile app's WebView.

A mobile shell opens ``/login?mobile_handoff=1`` in a system browser tab, where
passkeys work for any origin. The login answers with a code instead of a session,
the tab hands the code to the app through its ``omnigent://`` link, and the app's
WebView trades it for its own session cookie.

Codes live in process memory, like the WebAuthn challenges they follow, and only
their digests are kept.
"""

from __future__ import annotations

import hashlib
import secrets
import time
from dataclasses import dataclass

MOBILE_HANDOFF_TTL_SECONDS = 60


@dataclass(frozen=True)
class _PendingHandoff:
    user_id: str
    account_generation: str
    expires_at: float


def _digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("utf-8")).digest()


class MobileHandoffCodes:
    """Issues and redeems the codes of one server process."""

    def __init__(self) -> None:
        self._pending: dict[bytes, _PendingHandoff] = {}

    def issue(self, user_id: str, account_generation: str) -> str:
        """Return a new code for a user who has just signed in."""
        now = time.monotonic()
        for digest in [k for k, v in self._pending.items() if v.expires_at <= now]:
            self._pending.pop(digest, None)
        code = secrets.token_urlsafe(32)
        self._pending[_digest(code)] = _PendingHandoff(
            user_id=user_id,
            account_generation=account_generation,
            expires_at=now + MOBILE_HANDOFF_TTL_SECONDS,
        )
        return code

    def redeem(self, code: str) -> tuple[str, str] | None:
        """Consume *code*, returning ``(user_id, account_generation)`` or ``None``.

        The pop is atomic, so of two concurrent redemptions only one succeeds.
        """
        pending = self._pending.pop(_digest(code), None)
        if pending is None or pending.expires_at <= time.monotonic():
            return None
        return pending.user_id, pending.account_generation
