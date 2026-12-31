"""The exact request sent to ntfy, and what its answers do."""

from __future__ import annotations

import json
import logging
from pathlib import Path

import httpx
import pytest

from omnigent.server.phone_push import sender_from_config
from omnigent.server.phone_push_sender import PhonePushSender, load_topic

_SESSION = "a" * 32
_TOKEN = "write-only"
_URL = "https://ntfy.example/omnigent"


@pytest.fixture()
def token_file(tmp_path: Path) -> Path:
    path = tmp_path / "ntfy-token"
    path.write_text(f"{_TOKEN}\n")
    path.chmod(0o600)
    return path


class _Ntfy:
    """A fake ntfy that answers from a script, then accepts everything."""

    def __init__(self, *answers: httpx.Response | Exception) -> None:
        self.answers = list(answers)
        self.requests: list[httpx.Request] = []
        self.waits: list[float] = []

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.answers.pop(0) if self.answers else httpx.Response(200, json={})
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    def sender(self, token_file: Path) -> PhonePushSender:
        return PhonePushSender(
            load_topic(_URL, token_file),
            transport=httpx.MockTransport(self.handle),
            sleep=self.sleep,
        )


async def _send(sender: PhonePushSender) -> str | None:
    return await sender.send(
        title="An agent finished",
        text="Fix the build",
        link=f"omnigent://omnigent.example/c/{_SESSION}",
        session_id=_SESSION,
    )


@pytest.mark.asyncio
async def test_a_notice_holds_only_the_titles_the_link_and_its_place(token_file: Path) -> None:
    ntfy = _Ntfy()
    assert await _send(ntfy.sender(token_file)) is None

    (request,) = ntfy.requests
    assert (request.method, str(request.url)) == ("POST", "https://ntfy.example/")
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert json.loads(request.content) == {
        "topic": "omnigent",
        "title": "An agent finished",
        "message": "Fix the build",
        "click": f"omnigent://omnigent.example/c/{_SESSION}",
        "sequence_id": _SESSION,
    }


@pytest.mark.asyncio
async def test_a_notice_is_cleared_by_its_session(token_file: Path) -> None:
    ntfy = _Ntfy()
    assert await ntfy.sender(token_file).clear(_SESSION) is None
    (request,) = ntfy.requests
    assert (request.method, str(request.url)) == ("PUT", f"{_URL}/{_SESSION}/clear")
    assert request.headers["authorization"] == f"Bearer {_TOKEN}"
    assert request.content == b""


@pytest.mark.asyncio
async def test_a_rate_limit_is_retried_after_the_wait_ntfy_asks_for(token_file: Path) -> None:
    ntfy = _Ntfy(httpx.Response(429, headers={"retry-after": "7"}))
    assert await _send(ntfy.sender(token_file)) is None
    assert ntfy.waits == [7.0]
    assert len(ntfy.requests) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("answers", "waits", "reason"),
    [
        ([httpx.Response(503)] * 3, [1.0, 2.0], "HTTP 503"),
        ([httpx.ConnectError(_URL)] * 3, [1.0, 2.0], "ConnectError"),
        ([httpx.Response(429, headers={"retry-after": "3600"})], [], "HTTP 429"),
        ([httpx.Response(403, text=_TOKEN)], [], "HTTP 403"),
    ],
    ids=["server-error", "network", "long-wait", "refused"],
)
async def test_a_dropped_notice_says_why_and_logs_no_address_or_token(
    token_file: Path,
    caplog: pytest.LogCaptureFixture,
    answers: list[httpx.Response | Exception],
    waits: list[float],
    reason: str,
) -> None:
    ntfy = _Ntfy(*answers)
    with caplog.at_level(logging.DEBUG, logger="omnigent"):
        assert await _send(ntfy.sender(token_file)) == reason
    assert ntfy.waits == waits
    assert not ntfy.answers
    assert f"phone push dropped ({reason})" in caplog.text
    assert _TOKEN not in caplog.text
    assert "ntfy.example" not in caplog.text


@pytest.mark.parametrize(
    ("url", "link"),
    [
        (_URL, "ntfy://ntfy.example/omnigent"),
        ("https://ntfy.example:8443/omnigent", "ntfy://ntfy.example:8443/omnigent"),
        # The phone can't reach an address only the server's machine has.
        ("http://127.0.0.1:2586/omnigent", None),
    ],
)
def test_the_topic_can_be_opened_in_the_ntfy_app(
    token_file: Path, url: str, link: str | None
) -> None:
    topic = load_topic(url, token_file)
    assert topic.app_link == link
    assert _TOKEN not in repr(topic)


@pytest.mark.parametrize(
    "url",
    [
        "http://ntfy.example/omnigent",
        "https://ntfy.example",
        "https://ntfy.example/a/b",
        f"https://user:{_TOKEN}@ntfy.example/omnigent",
        f"https://ntfy.example/omnigent?auth={_TOKEN}",
        "ntfy.example/omnigent",
        "https://ntfy.example:abc/omnigent",
        "https://ntfy.example:99999/omnigent",
        "https://ntfy.example:0/omnigent",
    ],
)
def test_an_unusable_address_leaves_push_off_and_stays_out_of_the_log(
    token_file: Path, caplog: pytest.LogCaptureFixture, url: str
) -> None:
    section = {"ntfy_topic_url": url, "ntfy_token_file": str(token_file)}
    assert sender_from_config({"phone_push": section}, single_user=True) is None
    assert "phone push is off: phone_push.ntfy_topic_url" in caplog.text
    assert _TOKEN not in caplog.text


def test_a_token_others_can_read_is_refused(
    token_file: Path, caplog: pytest.LogCaptureFixture
) -> None:
    config = {"phone_push": {"ntfy_topic_url": _URL, "ntfy_token_file": str(token_file)}}
    assert sender_from_config(config, single_user=True) is not None

    token_file.chmod(0o640)
    assert sender_from_config(config, single_user=True) is None
    assert "must have mode 0600" in caplog.text


def test_a_server_with_accounts_must_name_whom_to_notify(token_file: Path) -> None:
    section = {"ntfy_topic_url": _URL, "ntfy_token_file": str(token_file)}
    assert sender_from_config({"phone_push": section}, single_user=False) is None
    built = sender_from_config({"phone_push": {**section, "user": "alice"}}, single_user=False)
    assert built is not None and built[1] == "alice"


@pytest.mark.parametrize("token", ["", "two words", "two\nlines"])
def test_a_token_file_must_hold_one_token(token_file: Path, token: str) -> None:
    token_file.write_text(token)
    section = {"ntfy_topic_url": _URL, "ntfy_token_file": str(token_file)}
    assert sender_from_config({"phone_push": section}, single_user=True) is None


@pytest.mark.parametrize(
    "section",
    [
        None,
        "text",
        {},
        {"ntfy_topic_url": _URL},
        {"ntfy_topic_url": _URL, "ntfy_token_file": "/x"},
    ],
)
def test_a_missing_or_broken_section_leaves_push_off(section: object) -> None:
    assert sender_from_config({"phone_push": section}, single_user=True) is None


@pytest.mark.asyncio
async def test_publish_url_overrides_where_notices_are_posted_while_keeping_topic_link(
    token_file: Path,
) -> None:
    ntfy = _Ntfy()
    built = sender_from_config(
        {
            "phone_push": {
                "ntfy_topic_url": _URL,
                "ntfy_publish_url": "http://127.0.0.1:2586/",
                "ntfy_token_file": str(token_file),
            }
        },
        single_user=True,
    )
    assert built is not None
    topic = built[0].topic
    assert topic.app_link == "ntfy://ntfy.example/omnigent"
    assert "127.0.0.1" not in repr(topic)

    sender = PhonePushSender(topic, transport=httpx.MockTransport(ntfy.handle), sleep=ntfy.sleep)
    assert await _send(sender) is None
    assert await sender.clear(_SESSION) is None
    assert [(r.method, str(r.url)) for r in ntfy.requests] == [
        ("POST", "http://127.0.0.1:2586/"),
        ("PUT", f"http://127.0.0.1:2586/omnigent/{_SESSION}/clear"),
    ]


@pytest.mark.parametrize(
    ("publish_url", "expected"),
    [
        ("http://127.0.0.1:2586", "http://127.0.0.1:2586"),
        ("http://localhost:2586/", "http://localhost:2586"),
        ("http://[::1]:2586", "http://[::1]:2586"),
        ("http://10.0.0.5:2586", "http://10.0.0.5:2586"),
        ("http://172.20.0.1:2586", "http://172.20.0.1:2586"),
        ("http://192.168.1.10:2586", "http://192.168.1.10:2586"),
        ("http://169.254.1.1:2586", "http://169.254.1.1:2586"),
        ("http://ntfy:80", "http://ntfy:80"),
        ("http://host.docker.internal:2586", "http://host.docker.internal:2586"),
        ("https://ntfy-internal.example.com:8443", "https://ntfy-internal.example.com:8443"),
    ],
)
def test_publish_url_accepts_local_private_http_and_https(
    token_file: Path, publish_url: str, expected: str
) -> None:
    built = sender_from_config(
        {
            "phone_push": {
                "ntfy_topic_url": _URL,
                "ntfy_publish_url": publish_url,
                "ntfy_token_file": str(token_file),
            }
        },
        single_user=True,
    )
    assert built is not None
    assert built[0].topic.publish_url == expected
    assert built[0].topic.app_link == "ntfy://ntfy.example/omnigent"


@pytest.mark.parametrize(
    ("publish_url", "leaked"),
    [
        ("ftp://127.0.0.1:2586", "127.0.0.1"),
        ("http://127.0.0.1:2586/omnigent", "127.0.0.1"),
        (f"http://user:{_TOKEN}@127.0.0.1:2586", "127.0.0.1"),
        (f"http://127.0.0.1:2586?auth={_TOKEN}", "127.0.0.1"),
        ("127.0.0.1:2586", "127.0.0.1"),
        ("http://127.0.0.1:abc", "127.0.0.1"),
        ("http://127.0.0.1:99999", "127.0.0.1"),
        ("http://127.0.0.1:0", "127.0.0.1"),
        ("http://ntfy.example.com", "ntfy.example.com"),
        ("http://ntfy.example.com:8080", "ntfy.example.com"),
        ("http://8.8.8.8:2586", "8.8.8.8"),
        ("http://[2001:4860:4860::8888]:2586", "2001:4860"),
    ],
)
def test_an_unusable_publish_url_leaves_push_off_and_stays_out_of_the_log(
    token_file: Path, caplog: pytest.LogCaptureFixture, publish_url: str, leaked: str
) -> None:
    section = {
        "ntfy_topic_url": _URL,
        "ntfy_publish_url": publish_url,
        "ntfy_token_file": str(token_file),
    }
    assert sender_from_config({"phone_push": section}, single_user=True) is None
    assert "phone push is off: phone_push.ntfy_publish_url" in caplog.text
    assert _TOKEN not in caplog.text
    assert leaked not in caplog.text
