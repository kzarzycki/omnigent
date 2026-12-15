"""Linked-PR watches: sessions are woken by generic forge events through a durable outbox."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.git_providers import ParsedPullRequest
from omnigent.runner.tool_dispatch import execute_tool
from omnigent.runtime import session_stream
from omnigent.server import idle_queue, pr_watches
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.pr_watches import Fetched, NotModified, PrSnapshot
from omnigent.server.routes import sessions as sessions_facade
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.pr_watch_store import MAX_PR_WATCHES_PER_SESSION, PrWatchStore
from omnigent.tools.builtins.pr_watches import (
    SysPrUnwatchTool,
    SysPrWatchesTool,
    SysPrWatchTool,
)
from tests.server.helpers import create_test_session

pytestmark = pytest.mark.asyncio

PR = "https://github.com/acme/app/pull/7"
OTHER_PR = "https://github.com/acme/app/pull/8"
SECRET = "test-webhook-secret"  # pragma: allowlist secret


class _Runner:
    """Stands in for every session's runner and records the messages it gets."""

    def __init__(self) -> None:
        self.events: list[tuple[str, dict[str, Any]]] = []
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.split("/")[3]
        if request.content:
            self.events.append((session_id, json.loads(request.content)))
        return httpx.Response(200, json={"queued": False})

    def notices(self, session_id: str) -> list[str]:
        return [
            body["content"][0]["text"]
            for sid, body in self.events
            if sid == session_id and body.get("type") == "message"
        ]


@pytest.fixture
async def runner(monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[_Runner]:
    fake = _Runner()

    async def get_runner_client(*_args: Any, **_kwargs: Any) -> httpx.AsyncClient:
        return fake.client

    monkeypatch.setattr(sessions_facade, "_get_runner_client", get_runner_client)
    async with fake.client:
        yield fake


class _Fetcher:
    """Serves scripted PR reads and records the ETags it was asked with."""

    def __init__(self) -> None:
        self.script: dict[str, list[NotModified | Fetched | Exception]] = {}
        self.etags: list[tuple[str, str | None]] = []

    def push(self, url: str, *results: NotModified | Fetched | Exception) -> None:
        self.script.setdefault(url, []).extend(results)

    async def fetch(self, pr: ParsedPullRequest, etag: str | None) -> NotModified | Fetched:
        self.etags.append((pr.url, etag))
        result = self.script[pr.url].pop(0)
        if isinstance(result, Exception):
            raise result
        return result


@pytest.fixture
def fetcher(app: Any) -> _Fetcher:
    fake = _Fetcher()
    pr_watches._fetcher = fake
    return fake


def _snap(**fields: Any) -> Fetched:
    etag = fields.pop("etag", None)
    return Fetched(PrSnapshot(**fields), etag)


async def _watch(
    client: httpx.AsyncClient,
    session_id: str,
    events: list[str],
    *,
    pr_url: str = PR,
    label: str | None = None,
) -> httpx.Response:
    body: dict[str, Any] = {"pr_url": pr_url, "events": events}
    if label is not None:
        body["label"] = label
    return await client.post(f"/v1/sessions/{session_id}/pr-watches", json=body)


async def _listed(client: httpx.AsyncClient, session_id: str, **params: Any) -> dict[str, Any]:
    response = await client.get(f"/v1/sessions/{session_id}/pr-watches", params=params)
    assert response.status_code == 200, response.text
    return response.json()


def _store(db_uri: str) -> PrWatchStore:
    return PrWatchStore(db_uri)


def _wakes(db_uri: str, session_id: str) -> list[str]:
    """Every wake recorded for a session, in event-key order (a busy session holds all but one)."""
    rows = _store(db_uri).list_deliveries(session_id)
    assert all(row.state == "delivered" for row in rows)
    return sorted(row.message_text for row in rows)


async def _settle() -> None:
    await asyncio.sleep(0)
    await asyncio.gather(*list(idle_queue._tasks), return_exceptions=True)


# ── tool schemas and runner dispatch ────────────────────────────────────


async def test_the_tools_have_the_documented_schemas() -> None:
    watch = SysPrWatchTool().get_schema()["function"]["parameters"]
    assert watch["required"] == ["pr_url", "events"]
    assert watch["properties"]["events"]["items"]["enum"] == list(pr_watches.PR_WATCH_EVENTS)
    assert watch["properties"]["events"]["minItems"] == 1
    assert SysPrUnwatchTool().get_schema()["function"]["parameters"]["required"] == ["pr_url"]
    assert "after" in SysPrWatchesTool().get_schema()["function"]["parameters"]["properties"]


async def _call(client: httpx.AsyncClient, name: str, session_id: str, **args: Any) -> Any:
    output = await execute_tool(
        tool_name=name,
        arguments=json.dumps(args),
        server_client=client,
        conversation_id=session_id,
        agent_spec=AgentSpec(spec_version=1),
    )
    return json.loads(output)


async def test_the_tools_reach_the_routes_and_validate_their_arguments(
    client: httpx.AsyncClient,
) -> None:
    session = (await create_test_session(client))["id"]

    watched = await _call(
        client, "sys_pr_watch", session, pr_url=PR, events=["label_added"], label="ready"
    )
    assert watched["pr_url"] == PR
    assert watched["label"] == "ready"
    listed = await _call(client, "sys_pr_watches", session)
    assert [item["pr_url"] for item in listed["data"]] == [PR]

    for bad in (
        {"pr_url": PR},
        {"pr_url": PR, "events": []},
        {"pr_url": PR, "events": ["nope"]},
        {"pr_url": PR, "events": ["merged"], "label": "x"},
        {"events": ["merged"]},
    ):
        assert "error" in await _call(client, "sys_pr_watch", session, **bad)
    assert "error" in await _call(client, "sys_pr_unwatch", session)

    assert await _call(client, "sys_pr_unwatch", session, pr_url=PR) == {"unwatched": PR}
    assert (await _listed(client, session))["data"] == []


# ── REST ────────────────────────────────────────────────────────────────


async def test_watches_are_created_idempotently_listed_and_deleted(
    client: httpx.AsyncClient,
) -> None:
    session = (await create_test_session(client))["id"]

    first = await _watch(client, session, ["merged", "closed"])
    again = await _watch(client, session, ["merged"])
    assert first.status_code == again.status_code == 200
    assert again.json()["events"] == ["merged"]
    assert again.json()["repository"] == "acme/app"
    assert again.json()["number"] == 7
    assert (await _listed(client, session))["data"][0]["events"] == ["merged"]

    path = f"/v1/sessions/{session}/pr-watches"
    assert (await client.delete(path, params={"pr_url": PR})).status_code == 204
    assert (await client.delete(path, params={"pr_url": PR})).status_code == 204
    assert (await _listed(client, session))["data"] == []


async def test_listing_pages_by_pr_url(client: httpx.AsyncClient) -> None:
    session = (await create_test_session(client))["id"]
    for number in (3, 1, 2):
        await _watch(
            client, session, ["merged"], pr_url=f"https://github.com/acme/app/pull/{number}"
        )

    first = await _listed(client, session, limit=2)
    second = await _listed(client, session, limit=2, after=first["last_id"])

    assert [w["number"] for w in first["data"]] == [1, 2]
    assert first["has_more"] is True
    assert first["first_id"].endswith("/pull/1")
    assert [w["number"] for w in second["data"]] == [3]
    assert second["has_more"] is False


@pytest.mark.parametrize(
    "body",
    [
        {"pr_url": "https://github.com/acme/app/issues/7", "events": ["merged"]},
        {"pr_url": "not a url", "events": ["merged"]},
        {"pr_url": PR, "events": []},
        {"pr_url": PR, "events": ["merged", "deployed"]},
        {"pr_url": PR, "events": ["merged"], "label": "x"},
        {"pr_url": PR, "events": ["label_added"], "label": ""},
        {"pr_url": PR, "events": ["label_added"], "label": "   "},
    ],
)
async def test_bad_watch_requests_are_rejected(
    client: httpx.AsyncClient, body: dict[str, Any]
) -> None:
    session = (await create_test_session(client))["id"]

    response = await client.post(f"/v1/sessions/{session}/pr-watches", json=body)

    assert response.status_code in (400, 422)
    assert (await _listed(client, session))["data"] == []


async def test_enterprise_pr_urls_are_accepted(client: httpx.AsyncClient) -> None:
    session = (await create_test_session(client))["id"]

    response = await _watch(
        client, session, ["merged"], pr_url="https://git.example.com/acme/app/pull/4"
    )

    assert response.status_code == 200
    assert response.json()["pr_url"] == "https://git.example.com/acme/app/pull/4"


async def test_a_session_holds_a_bounded_number_of_watches(client: httpx.AsyncClient) -> None:
    session = (await create_test_session(client))["id"]
    for number in range(1, MAX_PR_WATCHES_PER_SESSION + 1):
        url = f"https://github.com/acme/app/pull/{number}"
        assert (await _watch(client, session, ["merged"], pr_url=url)).status_code == 200

    extra = await _watch(client, session, ["merged"], pr_url=OTHER_PR.replace("8", "999"))
    again = await _watch(client, session, ["closed"], pr_url="https://github.com/acme/app/pull/1")

    assert extra.status_code == 409
    assert again.status_code == 200


async def test_an_archived_session_cannot_watch(client: httpx.AsyncClient, db_uri: str) -> None:
    session = (await create_test_session(client))["id"]
    SqlAlchemyConversationStore(db_uri).update_conversation(session, archived=True)

    assert (await _watch(client, session, ["merged"])).status_code == 409
    assert (
        await _watch(client, "00000000000000000000000000000001", ["merged"])
    ).status_code == 404


async def test_watching_needs_edit_and_listing_needs_read(
    auth_client: httpx.AsyncClient, db_uri: str
) -> None:
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    readable, editable, foreign = (store.create_conversation().id for _ in range(3))
    for user in ("bob@example.com", "carol@example.com"):
        permissions.ensure_user(user)
    permissions.grant("bob@example.com", readable, LEVEL_READ)
    permissions.grant("bob@example.com", editable, LEVEL_EDIT)
    permissions.grant("carol@example.com", foreign, LEVEL_EDIT)
    bob = {"X-Forwarded-Email": "bob@example.com"}
    body = {"pr_url": PR, "events": ["merged"]}

    async def post(session: str) -> int:
        return (
            await auth_client.post(f"/v1/sessions/{session}/pr-watches", json=body, headers=bob)
        ).status_code

    assert await post(readable) == 403
    assert await post(foreign) == 404
    assert await post(editable) == 200
    delete = await auth_client.delete(
        f"/v1/sessions/{readable}/pr-watches", params={"pr_url": PR}, headers=bob
    )
    assert delete.status_code == 403
    for session, expected in ((readable, 200), (editable, 200), (foreign, 404)):
        listed = await auth_client.get(f"/v1/sessions/{session}/pr-watches", headers=bob)
        assert listed.status_code == expected


# ── persistence and de-duplication ──────────────────────────────────────


async def test_watches_survive_a_store_reload(client: httpx.AsyncClient, db_uri: str) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"], label="ready")

    reloaded = _store(db_uri).get_watch(session, PR)

    assert reloaded is not None
    assert (reloaded.events, reloaded.label_filter, reloaded.repository) == (
        ["label_added"],
        "ready",
        "acme/app",
    )


async def test_the_outbox_deduplicates_by_event_key(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    store = _store(db_uri)
    kwargs: dict[str, Any] = {
        "event_key": "merged",
        "event_type": "merged",
        "payload": {},
        "message_text": "x",
    }

    assert store.record_delivery(session, PR, **kwargs) is True
    assert store.record_delivery(session, PR, **kwargs) is False
    assert len(store.list_deliveries(session)) == 1


async def test_repeated_polls_of_the_same_state_deliver_once(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client, title="watcher"))["id"]
    await _watch(client, session, ["label_added"])
    fetcher.push(
        PR,
        _snap(head_sha="abc", etag="e1"),
        _snap(head_sha="abc", labels=("ready",), etag="e2"),
        _snap(head_sha="abc", labels=("ready",), etag="e2"),
    )

    for _ in range(3):
        await pr_watches.poll_once()
    await _settle()

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]"
    ]


async def test_a_not_modified_poll_emits_nothing_and_keeps_the_etag(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    fetcher.push(PR, _snap(etag="e1"), NotModified(), NotModified())

    for _ in range(3):
        await pr_watches.poll_once()
    await _settle()

    assert fetcher.etags == [(PR, None), (PR, "e1"), (PR, "e1")]
    assert _store(db_uri).get_watch(session, PR).etag == "e1"  # type: ignore[union-attr]
    assert runner.notices(session) == []


async def test_a_pr_watched_twice_is_fetched_once_per_poll(
    client: httpx.AsyncClient, fetcher: _Fetcher
) -> None:
    first = (await create_test_session(client))["id"]
    second = (await create_test_session(client))["id"]
    await _watch(client, first, ["merged"])
    await _watch(client, second, ["merged"])
    fetcher.push(PR, _snap())

    await pr_watches.poll_once()

    assert fetcher.etags == [(PR, None)]


async def test_a_failed_fetch_leaves_the_watch_for_the_next_poll(
    client: httpx.AsyncClient, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    fetcher.push(PR, RuntimeError("boom"))

    assert await pr_watches.poll_once() == 0
    assert _store(db_uri).get_watch(session, PR) is not None


# ── the five transitions ────────────────────────────────────────────────


async def _poll_twice(fetcher: _Fetcher, before: Fetched, after: Fetched, url: str = PR) -> None:
    fetcher.push(url, before, after)
    await pr_watches.poll_once()
    await pr_watches.poll_once()
    await _settle()


async def test_checks_settling_wakes_the_session(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["checks_settled"])

    await _poll_twice(
        fetcher,
        _snap(head_sha="abc"),
        _snap(head_sha="abc", checks_settled=True, checks_conclusion="failure"),
    )

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 checks_settled (checks failure) \u2014 {PR}]"
    ]


async def test_no_checks_event_while_checks_are_pending(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["checks_settled"])

    await _poll_twice(fetcher, _snap(head_sha="abc"), _snap(head_sha="def"))

    assert runner.notices(session) == []


@pytest.mark.parametrize(
    ("label", "expected"), [(None, ["ready", "wip"]), ("ready", ["ready"]), ("other", [])]
)
async def test_added_labels_wake_the_session_through_the_filter(
    client: httpx.AsyncClient,
    runner: _Runner,
    fetcher: _Fetcher,
    db_uri: str,
    label: str | None,
    expected: list[str],
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"], label=label)

    await _poll_twice(fetcher, _snap(labels=("old",)), _snap(labels=("old", "ready", "wip")))

    assert _wakes(db_uri, session) == [
        f"[System: PR acme/app#7 label_added (label {name}) \u2014 {PR}]" for name in expected
    ]
    assert len(runner.notices(session)) == min(len(expected), 1)


async def test_a_review_wakes_the_session(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["review_submitted"])

    await _poll_twice(
        fetcher,
        _snap(),
        _snap(review_ids=("11",), reviews={"11": "alice APPROVED"}),
    )

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 review_submitted (alice APPROVED) \u2014 {PR}]"
    ]


@pytest.mark.parametrize(
    ("state", "merged", "event", "summary"),
    [("MERGED", True, "merged", "merged"), ("CLOSED", False, "closed", "closed without merging")],
)
async def test_a_terminal_transition_wakes_once_and_ends_the_watch(
    client: httpx.AsyncClient,
    runner: _Runner,
    fetcher: _Fetcher,
    db_uri: str,
    state: str,
    merged: bool,
    event: str,
    summary: str,
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, [event])
    fetcher.push(PR, _snap(), _snap(state=state, merged=merged))

    await pr_watches.poll_once()
    await pr_watches.poll_once()
    await pr_watches.poll_once()
    await _settle()

    assert runner.notices(session) == [f"[System: PR acme/app#7 {event} ({summary}) \u2014 {PR}]"]
    assert _store(db_uri).get_watch(session, PR) is None
    assert fetcher.etags == [(PR, None), (PR, None)]


async def test_a_watch_on_an_already_merged_pr_settles_at_once(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    fetcher.push(PR, _snap(state="MERGED", merged=True, labels=("old",), review_ids=("1",)))

    await pr_watches.poll_once()
    await _settle()

    assert len(runner.notices(session)) == 1
    assert _store(db_uri).get_watch(session, PR) is None


async def test_the_baseline_emits_no_history(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added", "review_submitted", "checks_settled"])
    fetcher.push(
        PR,
        _snap(
            labels=("old",),
            review_ids=("1",),
            checks_settled=True,
            checks_conclusion="success",
            head_sha="abc",
        ),
    )

    await pr_watches.poll_once()
    await _settle()

    assert runner.notices(session) == []
    assert _store(db_uri).get_watch(session, PR).last_snapshot["labels"] == ["old"]  # type: ignore[union-attr, index]


async def test_an_unwatched_terminal_event_still_ends_the_watch(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"])
    fetcher.push(PR, _snap(), _snap(state="MERGED", merged=True))

    await pr_watches.poll_once()
    await pr_watches.poll_once()
    await _settle()

    assert runner.notices(session) == []
    assert _store(db_uri).get_watch(session, PR) is None


# ── delivery ────────────────────────────────────────────────────────────


async def test_a_wake_waits_for_a_busy_session_then_arrives(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    fetcher.push(PR, _snap(), _snap(state="MERGED", merged=True))
    status = {"type": "external_session_status"}
    await client.post(
        f"/v1/sessions/{session}/events",
        json={**status, "data": {"status": "running", "response_id": "turn_1"}},
    )

    await pr_watches.poll_once()
    await pr_watches.poll_once()
    await _settle()
    assert runner.notices(session) == []

    await client.post(
        f"/v1/sessions/{session}/events",
        json={
            **status,
            "data": {"status": "idle", "turn_completed": True, "response_id": "turn_1"},
        },
    )
    await _settle()
    assert runner.notices(session) == [f"[System: PR acme/app#7 merged (merged) \u2014 {PR}]"]


async def test_wakes_are_posted_with_queue_on_idle(
    client: httpx.AsyncClient, fetcher: _Fetcher, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The server's idle-queue poster is the one that relaunches an idle-reaped runner."""
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    posted: list[tuple[str, str]] = []

    async def post(session_id: str, _owner: str | None, text: str) -> None:
        posted.append((session_id, text))

    monkeypatch.setattr(pr_watches, "_post_on_idle", post)
    fetcher.push(PR, _snap(), _snap(state="MERGED", merged=True))

    await pr_watches.poll_once()
    await pr_watches.poll_once()

    assert [sid for sid, _ in posted] == [session]


async def test_a_failed_post_is_retried_with_backoff_and_survives_a_restart(
    client: httpx.AsyncClient,
    runner: _Runner,
    fetcher: _Fetcher,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    real_post = pr_watches._post_on_idle

    async def failing(*_args: Any) -> None:
        raise RuntimeError("runner unavailable")

    monkeypatch.setattr(pr_watches, "_post_on_idle", failing)
    fetcher.push(PR, _snap(), _snap(state="MERGED", merged=True))
    await pr_watches.poll_once()
    await pr_watches.poll_once()

    (pending,) = _store(db_uri).list_deliveries(session, state="pending")
    assert pending.attempts == 1
    assert pending.due_at > 0
    assert runner.notices(session) == []

    # A restart: the outbox row is read back from the database and posted.
    monkeypatch.setattr(pr_watches, "_post_on_idle", real_post)
    _store(db_uri).reschedule_delivery(session, PR, pending.event_key, due_at=0)
    assert await pr_watches.retry_due_deliveries() == 1
    await _settle()

    assert len(runner.notices(session)) == 1
    assert _store(db_uri).list_deliveries(session, state="pending") == []
    assert await pr_watches.retry_due_deliveries() == 0


async def test_a_watching_session_hears_a_wake_published_on_its_stream(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"])
    seen: list[dict[str, Any]] = []
    ready = asyncio.Event()

    async def listen() -> None:
        async for event in session_stream.subscribe(session, ready_event={"type": "ready"}):
            if event["type"] == "ready":
                ready.set()
            elif event["type"] == "pr.watch.event":
                seen.append(event)
                return

    task = asyncio.create_task(listen())
    await asyncio.wait_for(ready.wait(), 5)
    await _poll_twice(fetcher, _snap(), _snap(labels=("ready",)))
    await asyncio.wait_for(task, 5)

    assert seen == [
        {
            "type": "pr.watch.event",
            "conversation_id": session,
            "pr_url": PR,
            "repository": "acme/app",
            "number": 7,
            "event": "label_added",
            "event_key": "label_added:ready",
            "details": {"label": "ready"},
        }
    ]


# ── webhooks ────────────────────────────────────────────────────────────


def _signed(payload: dict[str, Any], secret: str = SECRET) -> tuple[bytes, str]:
    raw = json.dumps(payload).encode()
    return raw, "sha256=" + hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()


async def _hook(
    client: httpx.AsyncClient, event: str, payload: dict[str, Any], *, secret: str = SECRET
) -> httpx.Response:
    raw, signature = _signed(payload, secret)
    return await client.post(
        "/v1/webhooks/github",
        content=raw,
        headers={
            "X-GitHub-Event": event,
            "X-Hub-Signature-256": signature,
            "Content-Type": "application/json",
        },
    )


def _pr_payload(action: str, **extra: Any) -> dict[str, Any]:
    return {
        "action": action,
        "pull_request": {"html_url": PR, "number": 7, **extra.pop("pull_request", {})},
        "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
        **extra,
    }


async def test_the_webhook_fails_closed_without_a_secret(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OMNIGENT_GITHUB_WEBHOOK_SECRET", raising=False)

    response = await _hook(client, "pull_request", _pr_payload("closed"))

    assert response.status_code == 404


async def test_the_webhook_rejects_a_missing_or_wrong_signature(
    client: httpx.AsyncClient, runner: _Runner, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_GITHUB_WEBHOOK_SECRET", SECRET)
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    payload = _pr_payload("closed", pull_request={"merged": True})

    unsigned = await client.post("/v1/webhooks/github", json=payload)
    wrong = await _hook(client, "pull_request", payload, secret=f"{SECRET}-wrong")
    await _settle()

    assert (unsigned.status_code, wrong.status_code) == (401, 401)
    assert runner.notices(session) == []


@pytest.fixture
def secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OMNIGENT_GITHUB_WEBHOOK_SECRET", SECRET)


async def test_signed_webhooks_wake_watchers_once(
    client: httpx.AsyncClient, runner: _Runner, secret: None, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added", "review_submitted", "checks_settled"])
    labeled = _pr_payload("labeled", label={"name": "ready"})
    review = {
        **_pr_payload("submitted"),
        "review": {"id": 55, "state": "approved", "user": {"login": "alice"}},
    }
    suite = {
        "action": "completed",
        "check_suite": {
            "head_sha": "abc",
            "conclusion": "success",
            "pull_requests": [{"number": 7}],
        },
        "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
    }

    for _ in range(2):
        assert (await _hook(client, "pull_request", labeled)).status_code == 200
        assert (await _hook(client, "pull_request_review", review)).status_code == 200
        assert (await _hook(client, "check_suite", suite)).status_code == 200
    await _settle()

    assert _wakes(db_uri, session) == sorted(
        [
            f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]",
            f"[System: PR acme/app#7 review_submitted (alice APPROVED) \u2014 {PR}]",
            f"[System: PR acme/app#7 checks_settled (checks success) \u2014 {PR}]",
        ]
    )


@pytest.mark.parametrize(("merged", "event"), [(True, "merged"), (False, "closed")])
async def test_a_closed_webhook_wakes_and_ends_the_watch(
    client: httpx.AsyncClient,
    runner: _Runner,
    secret: None,
    db_uri: str,
    merged: bool,
    event: str,
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, [event])

    response = await _hook(
        client, "pull_request", _pr_payload("closed", pull_request={"merged": merged})
    )
    await _hook(client, "pull_request", _pr_payload("closed", pull_request={"merged": merged}))
    await _settle()

    assert response.json() == {"recorded": 1}
    assert len(runner.notices(session)) == 1
    assert _store(db_uri).get_watch(session, PR) is None


async def test_a_status_webhook_finds_watchers_by_head_commit(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["checks_settled"])
    fetcher.push(PR, _snap(head_sha="abc"))
    await pr_watches.poll_once()

    response = await _hook(
        client,
        "status",
        {"sha": "abc", "state": "failure", "repository": {"full_name": "acme/app"}},
    )
    await _settle()

    assert response.json() == {"recorded": 1}
    assert runner.notices(session) == [
        f"[System: PR acme/app#7 checks_settled (checks failure) \u2014 {PR}]"
    ]


# ── cleanup ─────────────────────────────────────────────────────────────


async def test_cleanup_archiving_the_session_removes_its_watches(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    from unittest.mock import patch

    from omnigent.server.routes._sessions import orchestration

    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    await _watch(client, session, ["merged"], pr_url=OTHER_PR)

    with patch.object(sessions_facade, "_ARCHIVE_STOP_UNDO_GRACE_S", 0.0):
        response = await client.patch(f"/v1/sessions/{session}", json={"archived": True})
        assert response.status_code == 200
        await asyncio.gather(*list(orchestration._detached_stop_tasks), return_exceptions=True)

    assert _store(db_uri).list_watches(session) == []
    assert await pr_watches.poll_once() == 0
    assert fetcher.etags == []


async def test_cleanup_deleting_the_session_removes_watches_and_pending_wakes(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    store = _store(db_uri)
    store.record_delivery(
        session, PR, event_key="merged", event_type="merged", payload={}, message_text="x"
    )

    response = await client.delete(f"/v1/sessions/{session}")
    assert response.status_code in (200, 204), response.text

    assert store.list_watches(session) == []
    assert store.list_deliveries(session, state="pending") == []
    assert await pr_watches.retry_due_deliveries() == 0
    assert runner.notices(session) == []


async def test_cleanup_a_wake_for_an_archived_session_is_dropped(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    store = _store(db_uri)
    store.upsert_watch(
        session,
        PR,
        provider="github",
        repository="acme/app",
        pr_number=7,
        events=["merged"],
        label_filter=None,
    )
    store.record_delivery(
        session, PR, event_key="merged", event_type="merged", payload={}, message_text="x"
    )
    SqlAlchemyConversationStore(db_uri).update_conversation(session, archived=True)

    await pr_watches.retry_due_deliveries()

    assert store.list_deliveries(session)[0].state == "dropped"
    assert runner.notices(session) == []


async def test_cleanup_unwatching_stops_further_wakes(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"])
    fetcher.push(PR, _snap())
    await pr_watches.poll_once()

    await client.delete(f"/v1/sessions/{session}/pr-watches", params={"pr_url": PR})
    fetcher.push(PR, _snap(labels=("ready",)))
    await pr_watches.poll_once()
    await _settle()

    assert runner.notices(session) == []
    assert fetcher.etags == [(PR, None)]


async def test_cleanup_a_runner_reported_merge_ends_the_watch(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    pr_watches.set_loop(asyncio.get_running_loop())

    pr_watches.note_pr_state(PR, "MERGED")
    for _ in range(20):
        await asyncio.sleep(0.05)
        if _store(db_uri).get_watch(session, PR) is None:
            break
    await _settle()

    assert _store(db_uri).get_watch(session, PR) is None
    assert runner.notices(session) == [f"[System: PR acme/app#7 merged (merged) \u2014 {PR}]"]


async def test_cleanup_watches_are_workspace_scoped(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])

    with workspace_scope(7):
        assert _store(db_uri).list_watches(session) == []
        assert _store(db_uri).delete_watches_for_session(session) == 0

    assert len(_store(db_uri).list_watches(session)) == 1


async def test_github_fetcher_detects_settled_checks_on_pr_304(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    """Checks settling still wakes a polling watcher when GET /pulls/{n} returns 304."""
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["checks_settled"])
    phase = {"poll": 0}
    seen_headers: list[tuple[str, str | None]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        inm = request.headers.get("If-None-Match")
        seen_headers.append((path, inm))
        if path.endswith("/pulls/7"):
            if inm == '"pr-1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                headers={"ETag": '"pr-1"'},
                json={"state": "open", "merged": False, "labels": [], "head": {"sha": "abc123"}},
            )
        if path.endswith("/commits/abc123/check-runs"):
            if phase["poll"] == 1:
                return httpx.Response(
                    200,
                    headers={"ETag": '"runs-1"'},
                    json={"check_runs": [{"status": "in_progress", "conclusion": None}]},
                )
            if inm == '"runs-2"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                headers={"ETag": '"runs-2"'},
                json={"check_runs": [{"status": "completed", "conclusion": "success"}]},
            )
        if path.endswith("/commits/abc123/status"):
            if inm == '"status-1"':
                return httpx.Response(304)
            return httpx.Response(
                200,
                headers={"ETag": '"status-1"'},
                json={"state": "pending", "total_count": 0},
            )
        return httpx.Response(404)

    pr_watches._fetcher = pr_watches.GitHubFetcher(
        token="tok", transport=httpx.MockTransport(handler)
    )

    phase["poll"] = 1
    assert await pr_watches.poll_once() == 0
    phase["poll"] = 2
    assert await pr_watches.poll_once() == 1
    phase["poll"] = 3
    assert await pr_watches.poll_once() == 0
    await _settle()

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 checks_settled (checks success) \u2014 {PR}]"
    ]
    # Poll 3 sent conditional ETags on every endpoint and received all 304s.
    assert ("/repos/acme/app/pulls/7", '"pr-1"') in seen_headers
    assert ("/repos/acme/app/commits/abc123/check-runs", '"runs-2"') in seen_headers
    assert ("/repos/acme/app/commits/abc123/status", '"status-1"') in seen_headers


async def test_readded_label_on_new_head_sha_wakes_again(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    """A label removed and re-added on a newer commit wakes again instead of deduplicating away."""
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"], label="needs-work")
    fetcher.push(
        PR,
        _snap(head_sha="sha1"),
        _snap(head_sha="sha1", labels=("needs-work",)),
        _snap(head_sha="sha2", labels=()),
        _snap(head_sha="sha2", labels=("needs-work",)),
    )

    for _ in range(2):
        await pr_watches.poll_once()
    await _settle()
    # Mark the session idle after handling the first wake so the second arrives immediately.
    await client.post(
        f"/v1/sessions/{session}/events",
        json={
            "type": "external_session_status",
            "data": {"status": "idle", "turn_completed": True, "response_id": "turn_1"},
        },
    )
    for _ in range(2):
        await pr_watches.poll_once()
    await _settle()

    expected = f"[System: PR acme/app#7 label_added (label needs-work) \u2014 {PR}]"
    assert runner.notices(session) == [expected, expected]


async def test_webhook_wakes_watches_in_non_default_workspace(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Signed webhooks route to watches in any workspace, not only workspace 0."""
    monkeypatch.setenv("OMNIGENT_GITHUB_WEBHOOK_SECRET", SECRET)
    with workspace_scope(7):
        conv = SqlAlchemyConversationStore(db_uri).create_conversation(
            agent_id="00000000000000000000000000000001", title="ws7-watcher"
        )
        _store(db_uri).upsert_watch(
            conv.id,
            PR,
            provider="github",
            repository="acme/app",
            pr_number=7,
            events=["label_added"],
            label_filter=None,
        )

    res = await _hook(
        client,
        "pull_request",
        {
            "action": "labeled",
            "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
            "pull_request": {"html_url": PR, "head": {"sha": "abc"}},
            "label": {"name": "ready"},
        },
    )
    await _settle()

    assert res.status_code == 200
    assert res.json() == {"recorded": 1}
    assert runner.notices(conv.id) == [
        f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]"
    ]
