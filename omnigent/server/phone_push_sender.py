"""Post notices to one topic on a self-hosted ntfy server.

The topic's address, its token and ntfy's replies are never logged.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import stat
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import SplitResult, urlsplit

import httpx

_logger = logging.getLogger(__name__)

_HTTP_TIMEOUT_S = 15.0
_ATTEMPTS = 3
_BACKOFF_S = 1.0
# A longer wait than this isn't worth it: the notice is dropped.
_MAX_WAIT_S = 60.0
_TOPIC = re.compile(r"/[A-Za-z0-9_-]{1,64}")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")


@dataclass(frozen=True)
class NtfyTopic:
    """Where notices go, and the token that may write there."""

    server: str = field(repr=False)
    name: str = field(repr=False)
    token: str = field(repr=False)
    publish_server: str | None = field(default=None, repr=False)

    @property
    def publish_url(self) -> str:
        """Base URL the server posts to; defaults to :attr:`server`."""
        return self.publish_server or self.server

    @property
    def app_link(self) -> str | None:
        """Opens the topic in the ntfy app; ``None`` for an address only this machine has."""
        parts = urlsplit(self.server)
        return None if parts.hostname in _LOOPBACK else f"ntfy://{parts.netloc}/{self.name}"


def _has_valid_port(parts: SplitResult) -> bool:
    try:
        port = parts.port
    except ValueError:
        return False
    return port is None or 1 <= port <= 65535


def _is_local_or_private_host(host: str) -> bool:
    normalized = host.rstrip(".").lower()
    if not normalized:
        return False
    if normalized in _LOOPBACK or normalized == "host.docker.internal":
        return True
    try:
        addr = ipaddress.ip_address(normalized)
    except ValueError:
        return "." not in normalized
    return addr.is_private or addr.is_loopback or addr.is_link_local


def _parse_publish_url(publish_url: str) -> str:
    parts = urlsplit(publish_url)
    if (
        parts.scheme not in ("http", "https")
        or not parts.hostname
        or not _has_valid_port(parts)
        or "@" in parts.netloc
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise ValueError("phone_push.ntfy_publish_url must be http(s)://host[:port]")
    if parts.scheme == "http" and not _is_local_or_private_host(parts.hostname):
        raise ValueError(
            "phone_push.ntfy_publish_url must use https, except for local or private hosts"
        )
    return f"{parts.scheme}://{parts.netloc}"


def load_topic(url: str, token_file: Path, *, publish_url: str | None = None) -> NtfyTopic:
    """
    Read the topic from the server config.

    :param url: The topic's address, e.g. ``"https://ntfy.example/omnigent"``.
    :param token_file: Holds an ntfy access token, readable by its owner only.
    :param publish_url: Optional base URL the server posts to instead of *url*'s host,
        e.g. ``"http://127.0.0.1:2586"`` when the server cannot reach the public address.
    :raises PermissionError: When others may read the token.
    :raises ValueError: When the address or the token is unusable.
    """
    parts = urlsplit(url)
    if (
        not parts.hostname
        or not _has_valid_port(parts)
        or "@" in parts.netloc
        or parts.query
        or parts.fragment
    ):
        raise ValueError("phone_push.ntfy_topic_url must be https://host/topic")
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in _LOOPBACK):
        raise ValueError("phone_push.ntfy_topic_url must use https, except on this machine")
    if not _TOPIC.fullmatch(parts.path):
        raise ValueError("phone_push.ntfy_topic_url must end in one topic name")
    publish_server = _parse_publish_url(publish_url) if publish_url else None
    if stat.S_IMODE(token_file.stat().st_mode) & 0o077:
        raise PermissionError("the ntfy token file must have mode 0600")
    token = token_file.read_text(encoding="utf-8").strip()
    if not re.fullmatch(r"[!-~]+", token):
        raise ValueError("the ntfy token file must hold one token")
    return NtfyTopic(
        f"{parts.scheme}://{parts.netloc}",
        parts.path[1:],
        token,
        publish_server=publish_server,
    )


def _retry_wait(response: httpx.Response, attempt: int) -> float:
    try:
        return max(float(response.headers["retry-after"]), 0.0)
    except (KeyError, ValueError):
        return _BACKOFF_S * 2**attempt


class PhonePushSender:
    """Posts notices, with short retries."""

    def __init__(
        self,
        topic: NtfyTopic,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        """
        :param topic: Where notices go.
        :param transport: Replaces the network in tests.
        :param sleep: Waits between attempts (injected in tests).
        """
        self.topic = topic
        self._transport = transport
        self._sleep = sleep

    async def send(self, *, title: str, text: str, link: str, session_id: str) -> str | None:
        """
        Post one notice, which replaces the session's last one.

        :returns: Why it was dropped, or ``None`` once ntfy accepted it.
        """
        notice = {
            "topic": self.topic.name,
            "title": title,
            "message": text,
            "click": link,
            "sequence_id": session_id,
        }
        return await self._request("POST", "/", notice)

    async def clear(self, session_id: str) -> str | None:
        """Take the session's notice off the phone; returns why that failed, if it did."""
        return await self._request("PUT", f"/{self.topic.name}/{session_id}/clear", None)

    async def _request(self, method: str, path: str, body: dict[str, str] | None) -> str | None:
        reason = ""
        async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT_S, transport=self._transport) as client:
            for attempt in range(_ATTEMPTS):
                wait = _BACKOFF_S * 2**attempt
                try:
                    response = await client.request(
                        method,
                        self.topic.publish_url + path,
                        json=body,
                        headers={"Authorization": f"Bearer {self.topic.token}"},
                    )
                except httpx.HTTPError as exc:
                    reason = type(exc).__name__
                else:
                    if response.is_success:
                        return None
                    reason = f"HTTP {response.status_code}"
                    if response.status_code != 429 and response.status_code < 500:
                        break
                    wait = _retry_wait(response, attempt)
                if wait > _MAX_WAIT_S or attempt == _ATTEMPTS - 1:
                    break
                await self._sleep(wait)
        _logger.warning("phone push dropped (%s)", reason)
        return reason
