"""Send push notices to phones through Google's Firebase Cloud Messaging HTTP v1 API.

Google passes an iPhone's notices on to Apple, so one sender covers both. Tokens,
keys and Google's replies are never logged: a reply can repeat the token.
"""

from __future__ import annotations

import asyncio
import json
import logging
import stat
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
import jwt

_logger = logging.getLogger(__name__)

_TOKEN_URL = "https://oauth2.googleapis.com/token"
_SEND_URL = "https://fcm.googleapis.com/v1/projects/{project}/messages:send"
_SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
_HTTP_TIMEOUT_S = 15.0
_ATTEMPTS = 3
_BACKOFF_S = 1.0
# A longer wait than this isn't worth it: the notice is dropped.
_MAX_WAIT_S = 60.0
# A phone that was off longer than this gets no stale notice.
NOTICE_LIFETIME_S = 4 * 60 * 60
# Android replaces a notice that has the same tag and id, so the id never changes.
_ANDROID_NOTIFICATION_ID = 1


class SendResult(StrEnum):
    """What became of one notice."""

    SENT = "sent"
    DROPPED = "dropped"
    UNREGISTERED = "unregistered"


@dataclass(frozen=True)
class ServiceAccount:
    """The Google project and key this server sends with."""

    project_id: str
    client_email: str
    private_key: str = field(repr=False)


def load_service_account(path: Path) -> ServiceAccount:
    """
    Read a Google service-account key file.

    :param path: The JSON file, readable by its owner only.
    :raises PermissionError: When others may read the file.
    :raises ValueError: When it isn't a usable service-account key.
    """
    if stat.S_IMODE(path.stat().st_mode) & 0o077:
        raise PermissionError("the Google service-account file must have mode 0600")
    try:
        content = json.loads(path.read_text(encoding="utf-8"))
        account = ServiceAccount(
            project_id=content["project_id"],
            client_email=content["client_email"],
            private_key=content["private_key"],
        )
        _signed_grant(account, now=0)
    except (KeyError, TypeError, ValueError, jwt.PyJWTError):
        # No chained cause: the original error can quote the file.
        raise ValueError("the Google service-account file is not a usable key") from None
    return account


def _signed_grant(account: ServiceAccount, *, now: int) -> str:
    return jwt.encode(
        {
            "iss": account.client_email,
            "scope": _SCOPE,
            "aud": _TOKEN_URL,
            "iat": now,
            "exp": now + 3600,
        },
        account.private_key,
        algorithm="RS256",
    )


def build_message(
    platform: str, token: str, *, title: str, session_id: str, now: float
) -> dict[str, Any]:
    """The request body for one notice: delivery fields, a generic title and a session id."""
    message: dict[str, Any] = {
        "token": token,
        "notification": {"title": title},
        "data": {"session_id": session_id},
    }
    if platform == "android":
        # A remote notification reaches a sleeping phone at once. Google translates it for
        # apps built with an older version of its library.
        message["androidV2"] = {
            "ttl": f"{NOTICE_LIFETIME_S}s",
            "remoteNotification": {
                "notification": {"tag": session_id, "id": _ANDROID_NOTIFICATION_ID}
            },
        }
    else:
        message["apns"] = {
            "headers": {
                "apns-priority": "10",
                "apns-expiration": str(int(now) + NOTICE_LIFETIME_S),
                "apns-collapse-id": session_id,
            },
            "payload": {"aps": {"sound": "default"}},
        }
    return {"message": message}


def _error_code(response: httpx.Response) -> str:
    """Google's published error name for a refused send, or ``""``."""
    try:
        details = response.json()["error"].get("details", [])
        return next(str(item["errorCode"]) for item in details if "errorCode" in item)
    except (ValueError, KeyError, TypeError, AttributeError, StopIteration):
        return ""


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    try:
        return max(float(response.headers["retry-after"]), 0.0)
    except (KeyError, ValueError):
        return _BACKOFF_S * 2**attempt


class PhonePushSender:
    """Sends one notice at a time, with short retries."""

    def __init__(
        self,
        account: ServiceAccount,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.time,
    ) -> None:
        """
        :param account: The Google project and key.
        :param transport: Replaces the network in tests.
        :param sleep: Waits between attempts (injected in tests).
        :param clock: Epoch seconds (injected in tests).
        """
        self._account = account
        self._transport = transport
        self._sleep = sleep
        self._clock = clock
        self._access_token = ""
        self._access_token_expires = 0.0
        self._access_lock = asyncio.Lock()

    async def send(self, platform: str, token: str, *, title: str, session_id: str) -> SendResult:
        """Send one notice; every failure is logged without the token, never raised."""
        body = build_message(
            platform, token, title=title, session_id=session_id, now=self._clock()
        )
        reason = ""
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S, transport=self._transport) as client:
            for attempt in range(_ATTEMPTS):
                wait = _BACKOFF_S * 2**attempt
                try:
                    response = await self._attempt(client, body)
                except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    reason = type(exc).__name__
                else:
                    if response.is_success:
                        return SendResult.SENT
                    code = _error_code(response)
                    if code == "UNREGISTERED":
                        return SendResult.UNREGISTERED
                    reason = f"HTTP {response.status_code} {code}".rstrip()
                    if response.status_code == 401:
                        self._access_token = ""
                        wait = 0.0
                    elif response.status_code == 429 or response.status_code >= 500:
                        wait = _retry_wait(response, attempt)
                    else:
                        break
                if wait > _MAX_WAIT_S or attempt == _ATTEMPTS - 1:
                    break
                await self._sleep(wait)
        _logger.warning("phone push dropped (%s)", reason)
        return SendResult.DROPPED

    async def _attempt(self, client: httpx.AsyncClient, body: dict[str, Any]) -> httpx.Response:
        access_token = await self._authorize(client)
        return await client.post(
            _SEND_URL.format(project=quote(self._account.project_id, safe="")),
            json=body,
            headers={"Authorization": f"Bearer {access_token}"},
        )

    async def _authorize(self, client: httpx.AsyncClient) -> str:
        """An access token for the send call, kept until a minute before it expires."""
        async with self._access_lock:
            now = self._clock()
            if not self._access_token or now >= self._access_token_expires:
                response = await client.post(
                    _TOKEN_URL,
                    data={
                        "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
                        "assertion": _signed_grant(self._account, now=int(now)),
                    },
                )
                response.raise_for_status()
                granted = response.json()
                self._access_token = granted["access_token"]
                self._access_token_expires = now + float(granted["expires_in"]) - 60
            return self._access_token
