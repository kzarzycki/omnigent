"""Single-use codes that carry a browser-tab sign-in into a mobile app's WebView.

A mobile shell opens ``/login?mobile_handoff=1`` in a system browser tab, where
passkeys work for any origin. The login answers with a code instead of a session,
the tab hands the code to the app through its ``omnigent://`` link, and the app's
WebView trades it for its own session cookie.

Any app can claim ``omnigent://`` and receive the code, so each one is bound to a
PKCE challenge (RFC 7636, S256 only): only the app that opened the tab holds the
verifier that redeems it.

A re-authentication run in such a tab (:mod:`omnigent.server.step_up`) carries its proof
back the same way.

Codes live in process memory, like the WebAuthn challenges they follow, and only
their digests are kept.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Generic, TypeVar

from omnigent.server.oidc import CODE_VERIFIER_RE, S256_CHALLENGE_RE, derive_code_challenge

MOBILE_HANDOFF_TTL_SECONDS = 60

_Carried = TypeVar("_Carried")


@dataclass(frozen=True)
class _PendingHandoff(Generic[_Carried]):
    carried: _Carried
    code_challenge: str
    expires_at: float


def _digest(code: str) -> bytes:
    return hashlib.sha256(code.encode("utf-8")).digest()


def is_s256_challenge(code_challenge: str | None, code_challenge_method: str | None) -> bool:
    """Whether a login carries the PKCE challenge a handoff needs; ``plain`` never counts."""
    return (
        code_challenge_method == "S256"
        and code_challenge is not None
        and S256_CHALLENGE_RE.fullmatch(code_challenge) is not None
    )


class MobileHandoffCodes(Generic[_Carried]):
    """Issues codes that each stand for one value, and redeems them, in one server process."""

    def __init__(self) -> None:
        self._pending: dict[bytes, _PendingHandoff[_Carried]] = {}
        # Issuing may run on a worker thread while redeeming runs on the event loop.
        self._lock = threading.Lock()

    def issue(self, carried: _Carried, code_challenge: str) -> str:
        """Return a new code that stands for *carried*, bound to *code_challenge*."""
        now = time.monotonic()
        code = secrets.token_urlsafe(32)
        pending = _PendingHandoff(
            carried=carried,
            code_challenge=code_challenge,
            expires_at=now + MOBILE_HANDOFF_TTL_SECONDS,
        )
        with self._lock:
            for digest in [k for k, v in self._pending.items() if v.expires_at <= now]:
                del self._pending[digest]
            self._pending[_digest(code)] = pending
        return code

    def redeem(self, code: str, code_verifier: str | None) -> _Carried | None:
        """Consume *code*, returning what it stands for or ``None``.

        The pop is locked, so of two concurrent redemptions only one succeeds. It comes
        first, so a wrong or missing verifier burns the code instead of allowing a retry.
        """
        with self._lock:
            pending = self._pending.pop(_digest(code), None)
        if pending is None or pending.expires_at <= time.monotonic():
            return None
        if code_verifier is None or CODE_VERIFIER_RE.fullmatch(code_verifier) is None:
            return None
        if not hmac.compare_digest(derive_code_challenge(code_verifier), pending.code_challenge):
            return None
        return pending.carried
