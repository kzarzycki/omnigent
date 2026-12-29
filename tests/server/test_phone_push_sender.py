"""The exact request sent to Google, and what its answers do."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from omnigent.server.phone_push import sender_from_config
from omnigent.server.phone_push_sender import PhonePushSender, SendResult, load_service_account

_NOW = 1_700_000_000
_SESSION = "a" * 32
_TOKEN = "phone-address"
_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture()
def key_file(tmp_path: Path) -> Path:
    path = tmp_path / "service-account.json"
    pem = _KEY.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    )
    path.write_text(
        json.dumps(
            {
                "project_id": "demo-project",
                "client_email": "push@demo-project.example",
                "private_key": pem.decode(),
            }
        )
    )
    path.chmod(0o600)
    return path


class _Google:
    """A fake Google: grants access tokens and answers sends from a script."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.grants: list[httpx.Request] = []
        self.sends: list[httpx.Request] = []
        self.waits: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.host == "oauth2.googleapis.com":
            self.grants.append(request)
            return httpx.Response(
                200, json={"access_token": f"access-{len(self.grants)}", "expires_in": 3599}
            )
        self.sends.append(request)
        answer = self.answers.pop(0) if self.answers else httpx.Response(200, json={})
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def sender(self, key_file: Path, clock: Callable[[], float] = lambda: _NOW) -> PhonePushSender:
        return PhonePushSender(
            load_service_account(key_file),
            transport=httpx.MockTransport(self.handle),
            sleep=self.sleep,
            clock=clock,
        )


def _refusal(status: int, code: str, **headers: str) -> httpx.Response:
    detail = {"@type": "type.googleapis.com/google.firebase.fcm.v1.FcmError", "errorCode": code}
    return httpx.Response(
        status,
        json={"error": {"code": status, "message": _TOKEN, "details": [detail]}},
        headers=headers,
    )


async def _send(sender: PhonePushSender, platform: str = "android") -> SendResult:
    return await sender.send(platform, _TOKEN, title="An agent finished", session_id=_SESSION)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("platform", "delivery"),
    [
        (
            "android",
            {
                "androidV2": {
                    "ttl": "14400s",
                    "remoteNotification": {"notification": {"tag": _SESSION, "id": 1}},
                }
            },
        ),
        (
            "ios",
            {
                "apns": {
                    "headers": {
                        "apns-priority": "10",
                        "apns-expiration": str(_NOW + 14400),
                        "apns-collapse-id": _SESSION,
                    },
                    "payload": {"aps": {"sound": "default"}},
                }
            },
        ),
    ],
)
async def test_a_notice_holds_only_delivery_fields_a_title_and_the_session(
    key_file: Path, platform: str, delivery: dict[str, Any]
) -> None:
    google = _Google()
    assert await _send(google.sender(key_file), platform) is SendResult.SENT

    (request,) = google.sends
    assert request.method == "POST"
    assert str(request.url) == (
        "https://fcm.googleapis.com/v1/projects/demo-project/messages:send"
    )
    assert request.headers["authorization"] == "Bearer access-1"
    assert json.loads(request.content) == {
        "message": {
            "token": _TOKEN,
            "notification": {"title": "An agent finished"},
            "data": {"session_id": _SESSION},
            **delivery,
        }
    }


@pytest.mark.asyncio
async def test_access_is_granted_for_a_signed_request_and_kept_until_it_expires(
    key_file: Path,
) -> None:
    google = _Google()
    now = [float(_NOW)]
    sender = google.sender(key_file, clock=lambda: now[0])
    await _send(sender)
    await _send(sender)
    assert len(google.grants) == 1

    form = parse_qs(google.grants[0].content.decode())
    assert form["grant_type"] == ["urn:ietf:params:oauth:grant-type:jwt-bearer"]
    claims = jwt.decode(
        form["assertion"][0],
        _KEY.public_key(),
        algorithms=["RS256"],
        audience="https://oauth2.googleapis.com/token",
        options={"verify_exp": False, "verify_iat": False},
    )
    assert claims == {
        "iss": "push@demo-project.example",
        "scope": "https://www.googleapis.com/auth/firebase.messaging",
        "aud": "https://oauth2.googleapis.com/token",
        "iat": _NOW,
        "exp": _NOW + 3600,
    }

    now[0] += 3600
    await _send(sender)
    assert len(google.grants) == 2


@pytest.mark.asyncio
async def test_a_rate_limit_is_retried_after_the_wait_google_asks_for(key_file: Path) -> None:
    google = _Google(_refusal(429, "QUOTA_EXCEEDED", **{"retry-after": "7"}))
    assert await _send(google.sender(key_file)) is SendResult.SENT
    assert google.waits == [7.0]
    assert len(google.sends) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "waits"),
    [
        ([_refusal(503, "UNAVAILABLE")] * 3, [1.0, 2.0]),
        ([httpx.ConnectError("no route")] * 3, [1.0, 2.0]),
        ([_refusal(429, "QUOTA_EXCEEDED", **{"retry-after": "3600"})], []),
        ([_refusal(400, "INVALID_ARGUMENT")], []),
        ([_refusal(403, "SENDER_ID_MISMATCH")], []),
    ],
    ids=["server-error", "network", "long-wait", "bad-request", "wrong-project"],
)
async def test_a_notice_that_cannot_be_sent_is_dropped_and_logged_without_the_token(
    key_file: Path,
    caplog: pytest.LogCaptureFixture,
    answers: list[httpx.Response | Exception],
    waits: list[float],
) -> None:
    google = _Google(*answers)
    with caplog.at_level(logging.DEBUG):
        assert await _send(google.sender(key_file)) is SendResult.DROPPED
    assert google.waits == waits
    assert not google.answers
    assert "phone push dropped" in caplog.text
    assert _TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_an_unregistered_token_is_reported_so_its_phone_is_deleted(key_file: Path) -> None:
    google = _Google(_refusal(404, "UNREGISTERED"))
    assert await _send(google.sender(key_file)) is SendResult.UNREGISTERED
    assert google.waits == []


@pytest.mark.asyncio
async def test_a_refused_access_token_is_replaced(key_file: Path) -> None:
    google = _Google(httpx.Response(401, json={}))
    assert await _send(google.sender(key_file)) is SendResult.SENT
    assert [request.headers["authorization"] for request in google.sends] == [
        "Bearer access-1",
        "Bearer access-2",
    ]


def test_a_key_file_others_can_read_is_refused(
    key_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = {"phone_push": {"google_service_account": str(key_file)}}
    assert sender_from_config(config) is not None

    key_file.chmod(0o640)
    assert sender_from_config(config) is None
    assert "must have mode 0600" in caplog.text


@pytest.mark.parametrize("content", ["not json", "[]", '{"project_id": "p"}', "bad key"])
def test_an_unusable_key_file_leaves_push_off_and_its_content_out_of_the_log(
    key_file: Path, caplog: pytest.LogCaptureFixture, content: str
) -> None:
    if content == "bad key":
        content = json.dumps(
            {"project_id": "p", "client_email": "e", "private_key": "hidden-value"}
        )
    key_file.write_text(content)
    assert sender_from_config({"phone_push": {"google_service_account": str(key_file)}}) is None
    assert "not a usable key" in caplog.text
    assert "hidden-value" not in caplog.text


@pytest.mark.parametrize(
    "section", [None, "text", {}, {"google_service_account": ""}, {"google_service_account": "/x"}]
)
def test_a_missing_or_broken_section_leaves_push_off(section: object) -> None:
    assert sender_from_config({"phone_push": section}) is None
