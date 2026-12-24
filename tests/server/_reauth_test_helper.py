"""Run ``/auth/reauth`` as the web client does, to get the proof a privileged call needs."""

from __future__ import annotations

from typing import Any

import httpx

from omnigent.server.approval_broker import ApprovalBroker
from omnigent.stores.approval_store import DurationKind, ScopeType
from tests.server._webauthn_test_helper import VirtualPasskey


def approval(request_id: str, **choice: Any) -> dict[str, Any]:
    """The ``begin`` body for approving *request_id* with the grant options in *choice*."""
    return {"purpose": "approval", "request_id": request_id, **choice}


ENROL = {"purpose": "passkey_enrol"}


async def reauth(
    client: httpx.AsyncClient,
    action: dict[str, Any],
    *,
    password: str | None = None,
    passkey: VirtualPasskey | None = None,
    origin: str = "",
    headers: dict[str, str] | None = None,
) -> httpx.Response:
    """Re-authenticate for *action*; return the ``finish`` response."""
    begun = await client.post("/auth/reauth/begin", json=action, headers=headers)
    assert begun.status_code == 200, begun.text
    body: dict[str, Any] = {"challenge_id": begun.json()["challenge_id"]}
    if passkey is not None:
        body["credential"] = passkey.authenticate(begun.json()["options"], origin=origin)
    if password is not None:
        body["password"] = password
    return await client.post("/auth/reauth/finish", json=body, headers=headers)


async def reauth_proof(client: httpx.AsyncClient, action: dict[str, Any], **kwargs: Any) -> str:
    """Re-authenticate for *action*, which must succeed; return the proof."""
    finished = await reauth(client, action, **kwargs)
    assert finished.status_code == 200, finished.text
    return finished.json()["proof"]


def broker_proof(
    broker: ApprovalBroker,
    passkey: VirtualPasskey,
    request_id: str,
    *,
    user_id: str = "alice",
    duration: DurationKind = "once",
    scope: ScopeType = "session",
    target_pattern: str | None = None,
    origin: str,
    rp_id: str,
) -> str:
    """The same, straight on *broker*, for tests without an HTTP app."""
    challenge = broker.step_up.begin(
        user_id=user_id,
        action=broker.approval_action(
            request_id=request_id,
            user_id=user_id,
            duration=duration,
            scope=scope,
            target_pattern=target_pattern,
        ),
        browser_secret="browser",  # pragma: allowlist secret
        webauthn=(origin, rp_id),
    )
    assert challenge.passkey_options is not None
    finished = broker.step_up.finish(
        challenge.challenge_id,
        user_id=user_id,
        browser_secret=None,
        credential=passkey.authenticate(challenge.passkey_options, origin=origin),
    )
    assert finished.proof is not None
    return finished.proof
