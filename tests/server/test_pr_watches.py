"""Linked-PR watches: sessions are woken by generic forge events through a durable outbox."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
import pytest

from omnigent.db.db_models import workspace_scope
from omnigent.git_providers import ParsedPullRequest
from omnigent.runner.tool_dispatch import build_native_relay_tool_schemas, execute_tool
from omnigent.runtime import session_stream
from omnigent.server import idle_queue, pr_watches
from omnigent.server import session_pull_requests as server_prs
from omnigent.server.auth import LEVEL_EDIT, LEVEL_READ
from omnigent.server.pr_watches import Fetched, NotModified, PrSnapshot
from omnigent.server.routes import sessions as sessions_facade
from omnigent.spec.types import AgentSpec
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.pr_watch_store import MAX_PR_WATCHES_PER_SESSION, PrWatchStore
from omnigent.stores.session_pull_request_store import PullRequestReport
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
        self.arrived = asyncio.Event()
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._handle), base_url="http://runner"
        )

    def _handle(self, request: httpx.Request) -> httpx.Response:
        session_id = request.url.path.split("/")[3]
        if request.content:
            self.events.append((session_id, json.loads(request.content)))
            self.arrived.set()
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
        if not self.script.get(pr.url):
            return Fetched(PrSnapshot())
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


@pytest.fixture(autouse=True)
def _no_github(request: pytest.FixtureRequest) -> None:
    """Keep a registering watch from reaching the real GitHub: nothing is scripted by default."""
    for name, app_fixture in (("client", "app"), ("auth_client", "auth_app")):
        if name in request.fixturenames:
            request.getfixturevalue(app_fixture)
            pr_watches._fetcher = _Fetcher()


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


async def test_enterprise_pr_urls_are_accepted(
    client: httpx.AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "git.example.com")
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
    fetcher.push(PR, _snap(labels=("old",)))
    await _watch(client, session, ["label_added"], label=label)

    fetcher.push(PR, _snap(labels=("old", "ready", "wip")))
    await pr_watches.poll_once()
    await _settle()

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
    await _watch(client, session, ["label_added", "review_submitted", "checks_settled"])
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
    await _watch(client, session, ["label_added", "review_submitted"])
    labeled = _pr_payload("labeled", label={"name": "ready"})
    review = {
        **_pr_payload("submitted"),
        "review": {"id": 55, "state": "approved", "user": {"login": "alice"}},
    }

    for _ in range(2):
        assert (await _hook(client, "pull_request", labeled)).status_code == 200
        assert (await _hook(client, "pull_request_review", review)).status_code == 200
    await _settle()

    assert _wakes(db_uri, session) == sorted(
        [
            f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]",
            f"[System: PR acme/app#7 review_submitted (alice APPROVED) \u2014 {PR}]",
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


def _suite(sha: str, pr_number: int = 7) -> dict[str, Any]:
    return {
        "action": "completed",
        "check_suite": {
            "head_sha": sha,
            "conclusion": "success",
            "pull_requests": [{"number": pr_number}],
        },
        "repository": {"full_name": "acme/app", "html_url": "https://github.com/acme/app"},
    }


_SETTLED = {"checks_settled": True, "checks_conclusion": "success"}


async def test_a_check_suite_webhook_rereads_the_pr_and_wakes_on_what_it_finds(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["checks_settled"])
    fetcher.push(PR, _snap(head_sha="abc", **_SETTLED))

    response = await _hook(client, "check_suite", _suite("abc"))
    await _settle()

    assert response.json() == {"recorded": 1}
    assert runner.notices(session) == [
        f"[System: PR acme/app#7 checks_settled (checks success) \u2014 {PR}]"
    ]


async def test_a_check_suite_for_an_older_commit_is_ignored(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="new"))
    await _watch(client, session, ["checks_settled"])
    fetcher.push(PR, _snap(head_sha="old", **_SETTLED))

    response = await _hook(client, "check_suite", _suite("old"))
    await _settle()

    assert response.json() == {"recorded": 0}
    assert fetcher.etags == [(PR, None)]  # only the baseline read
    assert runner.notices(session) == []
    stored = _store(db_uri).get_watch(session, PR)
    assert stored is not None and stored.last_snapshot is not None
    assert stored.last_snapshot["head_sha"] == "new"


async def test_a_successful_status_does_not_settle_checks_that_are_still_pending(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["checks_settled"])
    fetcher.push(PR, _snap(head_sha="abc", checks_settled=False))

    response = await _hook(
        client,
        "status",
        {"sha": "abc", "state": "success", "repository": {"full_name": "acme/app"}},
    )
    await _settle()

    assert response.json() == {"recorded": 0}
    assert fetcher.etags == [(PR, None), (PR, None)]  # the status re-read the whole PR
    assert runner.notices(session) == []


async def test_a_status_webhook_wakes_once_the_full_read_settles(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["checks_settled"])
    fetcher.push(PR, _snap(head_sha="abc", checks_settled=True, checks_conclusion="failure"))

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
    await asyncio.wait_for(runner.arrived.wait(), 5)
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


# ── F2: credentials stay with trusted hosts; a session watches only its own PRs ──

GHE_PR = "https://ghe.example.com/acme/app/pull/7"


def _api_transport(seen: list[httpx.Request], **overrides: Any) -> httpx.MockTransport:
    """A GitHub API that answers a quiet PR, recording every request it gets."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        for suffix, response in overrides.items():
            if path.endswith(suffix.replace("__", "/")):
                return response(request) if callable(response) else response
        if path.endswith("/pulls/7"):
            return httpx.Response(
                200, json={"state": "open", "labels": [], "head": {"sha": "abc123"}}
            )
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 0, "check_runs": []})
        if path.endswith("/status"):
            return httpx.Response(200, json={"state": "pending", "total_count": 0})
        if path.endswith("/reviews"):
            return httpx.Response(200, json=[])
        return httpx.Response(404)

    return httpx.MockTransport(handler)


async def test_an_unconfigured_host_cannot_be_watched(client: httpx.AsyncClient) -> None:
    session = (await create_test_session(client))["id"]

    response = await _watch(client, session, ["merged"], pr_url=GHE_PR)

    assert response.status_code == 400
    assert (await _listed(client, session))["data"] == []


async def test_the_fetcher_refuses_an_unconfigured_host_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GITHUB_TOKEN", "gh-env-value")  # pragma: allowlist secret
    seen: list[httpx.Request] = []
    fetcher = pr_watches.GitHubFetcher(transport=_api_transport(seen))
    parsed = pr_watches.parse_pr_url(GHE_PR)
    assert parsed is not None

    with pytest.raises(ValueError, match="Unconfigured GitHub host"):
        await fetcher.fetch(parsed, None)

    assert seen == []


async def test_a_configured_enterprise_host_never_receives_the_github_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "ghe.example.com")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-env-value")  # pragma: allowlist secret
    monkeypatch.delenv("OMNIGENT_GITHUB_ENTERPRISE_TOKEN", raising=False)
    seen: list[httpx.Request] = []
    fetcher = pr_watches.GitHubFetcher(transport=_api_transport(seen))
    enterprise = pr_watches.parse_pr_url(GHE_PR)
    public = pr_watches.parse_pr_url(PR)
    assert enterprise is not None and public is not None

    await fetcher.fetch(enterprise, None)
    assert seen
    assert {request.url.host for request in seen} == {"ghe.example.com"}
    assert all("Authorization" not in request.headers for request in seen)

    seen.clear()
    await fetcher.fetch(public, None)
    assert {request.url.host for request in seen} == {"api.github.com"}
    assert all(request.headers["Authorization"] == "Bearer gh-env-value" for request in seen)


async def test_a_configured_enterprise_host_uses_only_its_own_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("OMNIGENT_GIT_PROVIDER_GITHUB_HOSTS", "ghe.example.com")
    monkeypatch.setenv("GITHUB_TOKEN", "gh-env-value")  # pragma: allowlist secret
    seen: list[httpx.Request] = []
    fetcher = pr_watches.GitHubFetcher(
        enterprise_token="ghe-own-value",  # pragma: allowlist secret
        transport=_api_transport(seen),
    )
    parsed = pr_watches.parse_pr_url(GHE_PR)
    assert parsed is not None

    await fetcher.fetch(parsed, None)

    assert {r.headers["Authorization"] for r in seen} == {"Bearer ghe-own-value"}


async def test_a_synced_session_can_only_watch_its_linked_prs(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    unsynced = await _watch(client, session, ["merged"], pr_url=OTHER_PR)
    assert unsynced.status_code == 200
    now = time.time()
    pr_store = server_prs.open_store(SqlAlchemyConversationStore(db_uri))
    assert pr_store is not None
    pr_store.apply_report(
        session,
        [
            PullRequestReport(
                url=PR,
                provider="github",
                host="github.com",
                repository="acme/app",
                number=7,
                relationship="attached",
                first_seen_at=now,
                last_seen_at=now,
            )
        ],
        fetched=[],
        requested_at=now,
        complete=True,
    )

    other = await _watch(client, session, ["merged"], pr_url="https://github.com/acme/app/pull/9")
    linked = await _watch(client, session, ["merged"])

    assert other.status_code == 403
    assert linked.status_code == 200


# ── F3 + F7: one claim, one post ────────────────────────────────────────


async def _watched_delivery(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[str, PrWatchStore, list[tuple[str, str]]]:
    """A session with a label watch and one due wake, and a poster that records."""
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["label_added"])
    store = _store(db_uri)
    store.record_delivery(
        session,
        PR,
        event_key="label_added:ready:abc",
        event_type="label_added",
        payload={},
        message_text="wake",
    )
    posted: list[tuple[str, str]] = []

    async def post(session_id: str, _owner: str | None, text: str) -> None:
        posted.append((session_id, text))

    monkeypatch.setattr(pr_watches, "_post_on_idle", post)
    monkeypatch.setattr(pr_watches, "_store", store)
    return session, store, posted


async def test_a_delivery_has_one_claimant_until_its_lease_runs_out(
    client: httpx.AsyncClient, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    store = _store(db_uri)
    store.record_delivery(
        session, PR, event_key="merged", event_type="merged", payload={}, message_text="x"
    )
    now = int(time.time())
    target = (session, PR, "merged")

    assert store.claim_delivery(*target, now=now, lease_until=now + 60) is True
    assert store.claim_delivery(*target, now=now, lease_until=now + 60) is False
    assert store.list_due_deliveries(now=now) == []
    assert store.is_delivery_still_claimed(*target, lease_until=now + 60) is True
    assert store.claim_delivery(*target, now=now + 61, lease_until=now + 121) is True
    assert store.is_delivery_still_claimed(*target, lease_until=now + 60) is False


async def test_a_failed_settle_keeps_the_lease_so_a_restart_does_not_post_twice(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, store, posted = await _watched_delivery(client, db_uri, monkeypatch)

    def settle_fails(*_args: Any, **_kwargs: Any) -> bool:
        raise RuntimeError("database went away")

    monkeypatch.setattr(store, "mark_delivery_delivered", settle_fails)
    (row,) = store.list_due_deliveries()
    await pr_watches._deliver(row)
    assert posted == [(session, "wake")]

    # A restart: a fresh store over the same database finds the row pending but leased.
    reopened = _store(db_uri)
    monkeypatch.setattr(pr_watches, "_store", reopened)
    pr_watches._inflight.clear()
    assert await pr_watches.retry_due_deliveries() == 0
    assert posted == [(session, "wake")]


async def test_a_delivery_dropped_after_its_batch_was_read_is_not_posted(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, store, posted = await _watched_delivery(client, db_uri, monkeypatch)
    (row,) = store.list_due_deliveries()

    store.delete_watch(session, PR)
    await pr_watches._deliver(row)

    assert posted == []
    assert store.list_deliveries(session)[0].state == "dropped"


async def test_a_failed_post_releases_the_lease_for_the_backoff_retry(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    session, store, posted = await _watched_delivery(client, db_uri, monkeypatch)

    async def failing(*_args: Any) -> None:
        raise RuntimeError("runner unavailable")

    monkeypatch.setattr(pr_watches, "_post_on_idle", failing)
    (row,) = store.list_due_deliveries()
    await pr_watches._deliver(row)

    (pending,) = store.list_deliveries(session, state="pending")
    assert (pending.attempts, pending.lease_until) == (1, None)
    assert posted == []


# ── F4: the registration baseline ───────────────────────────────────────


async def test_events_added_after_registration_fire_on_first_poll(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["label_added", "checks_settled", "review_submitted"])
    fetcher.push(
        PR,
        _snap(
            head_sha="abc",
            labels=("ready",),
            review_ids=("5",),
            reviews={"5": "bob APPROVED"},
            **_SETTLED,
        ),
    )

    assert await pr_watches.poll_once() == 3
    await _settle()

    assert len(_wakes(db_uri, session)) == 3


async def test_a_watch_registered_on_a_merged_pr_settles_during_registration(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(state="MERGED", merged=True))

    response = await _watch(client, session, ["merged"])
    await _settle()

    assert response.status_code == 200
    assert _store(db_uri).get_watch(session, PR) is None
    assert len(runner.notices(session)) == 1


@pytest.mark.parametrize("error", [RuntimeError("github is down"), TimeoutError()])
async def test_registration_fails_closed_when_baseline_read_fails(
    client: httpx.AsyncClient, fetcher: _Fetcher, db_uri: str, error: Exception
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, error)

    response = await _watch(client, session, ["merged"])

    assert response.status_code == 503
    assert _store(db_uri).get_watch(session, PR) is None


# ── F5: a repeat on one commit is a new event ───────────────────────────


async def test_repeated_cycles_on_one_commit_are_new_events_but_repeats_are_not(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    session = (await create_test_session(client))["id"]
    quiet = {"head_sha": "abc"}
    busy = {"head_sha": "abc", "labels": ("ready",), **_SETTLED}
    fetcher.push(PR, _snap(**quiet))
    await _watch(client, session, ["label_added", "checks_settled"])
    fetcher.push(PR, _snap(**busy), _snap(**quiet), _snap(**busy), _snap(**quiet))
    fetcher.push(PR, _snap(**quiet), _snap(**quiet))

    counts = [await pr_watches.poll_once() for _ in range(4)]
    repeats = [await pr_watches.poll_once() for _ in range(2)]

    assert counts == [2, 0, 2, 0]
    assert repeats == [0, 0]


def test_the_epoch_suffixes_are_stable_and_survive_a_reload() -> None:
    quiet = PrSnapshot(head_sha="abc")
    busy = PrSnapshot(
        head_sha="abc", labels=("ready",), checks_settled=True, checks_conclusion="success"
    )

    first, snap = pr_watches.advance_snapshot(quiet, busy)
    _, snap = pr_watches.advance_snapshot(snap, quiet)
    snap = PrSnapshot.from_dict(snap.to_dict())
    second, snap = pr_watches.advance_snapshot(snap, busy)
    _, snap = pr_watches.advance_snapshot(snap, PrSnapshot(head_sha="def"))
    third, _ = pr_watches.advance_snapshot(
        snap, PrSnapshot(head_sha="def", checks_settled=True, checks_conclusion="success")
    )

    assert [t.event_key for t in first] == [
        "checks_settled:abc:success",
        "label_added:ready:abc",
    ]
    assert [t.event_key for t in second] == [
        "checks_settled:abc:success:e2",
        "label_added:ready:abc:e2",
    ]
    assert [t.event_key for t in third] == ["checks_settled:def:success"]


# ── F8 + F9: partial reads never settle, every page is read ─────────────


def _page_responses(pages: list[Any], request: httpx.Request, **body: Any) -> httpx.Response:
    """Serve page N of a list as the GitHub API does, linking the next page."""
    number = int(request.url.params.get("page", "1"))
    headers = {}
    if number < len(pages):
        headers["Link"] = (
            f"<https://api.github.com{request.url.path}?per_page=100&page={number + 1}>; "
            'rel="next"'
        )
    items = pages[number - 1]
    return httpx.Response(200, headers=headers, json={**body, "items": items} if body else items)


def _runs(count: int, status: str = "completed") -> list[dict[str, Any]]:
    return [{"status": status, "conclusion": "success"} for _ in range(count)]


async def _fetch_checks(**overrides: Any) -> Any:
    seen: list[httpx.Request] = []
    fetcher = pr_watches.GitHubFetcher(transport=_api_transport(seen, **overrides))
    parsed = pr_watches.parse_pr_url(PR)
    assert parsed is not None
    return await fetcher.fetch(parsed, None, wanted_events=frozenset({"checks_settled"}))


@pytest.mark.parametrize("endpoint", ["check-runs", "status"])
async def test_a_failing_checks_endpoint_raises_instead_of_reading_as_success(
    endpoint: str,
) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        await _fetch_checks(**{endpoint: httpx.Response(503)})


async def test_a_failing_reviews_endpoint_raises() -> None:
    seen: list[httpx.Request] = []
    fetcher = pr_watches.GitHubFetcher(transport=_api_transport(seen, reviews=httpx.Response(503)))
    parsed = pr_watches.parse_pr_url(PR)
    assert parsed is not None

    with pytest.raises(httpx.HTTPStatusError):
        await fetcher.fetch(parsed, None, wanted_events=frozenset({"review_submitted"}))


async def test_a_poll_that_hits_a_503_keeps_the_last_snapshot_and_wakes_nobody(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    broken = {"on": False}
    seen: list[httpx.Request] = []

    def runs(_request: httpx.Request) -> httpx.Response:
        if broken["on"]:
            return httpx.Response(503)
        return httpx.Response(200, json={"total_count": 1, "check_runs": _runs(1, "in_progress")})

    pr_watches._fetcher = pr_watches.GitHubFetcher(
        transport=_api_transport(seen, **{"check-runs": runs})
    )
    await _watch(client, session, ["checks_settled"])
    before = _store(db_uri).get_watch(session, PR)
    assert before is not None and before.last_snapshot is not None
    broken["on"] = True

    assert await pr_watches.poll_once() == 0
    await _settle()

    after = _store(db_uri).get_watch(session, PR)
    assert after is not None and after.last_snapshot == before.last_snapshot
    assert runner.notices(session) == []


async def test_a_pending_run_on_the_second_page_keeps_checks_unsettled() -> None:
    pages = [_runs(100), _runs(1, "in_progress")]

    def runs(request: httpx.Request) -> httpx.Response:
        return _page_responses(pages, request)

    def as_runs(request: httpx.Request) -> httpx.Response:
        response = runs(request)
        return httpx.Response(
            200,
            headers=response.headers,
            json={"total_count": 101, "check_runs": json.loads(response.content)},
        )

    result = await _fetch_checks(**{"check-runs": as_runs})

    assert result.snapshot.checks_settled is False
    assert result.snapshot.checks_conclusion is None


async def test_a_truncated_check_run_list_never_settles() -> None:
    def runs(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"total_count": 150, "check_runs": _runs(100)})

    result = await _fetch_checks(**{"check-runs": runs})

    assert result.snapshot.checks_settled is False


async def test_every_page_of_runs_is_read_before_settling() -> None:
    pages = [_runs(100), _runs(1)]

    def runs(request: httpx.Request) -> httpx.Response:
        response = _page_responses(pages, request)
        return httpx.Response(
            200,
            headers=response.headers,
            json={"total_count": 101, "check_runs": json.loads(response.content)},
        )

    result = await _fetch_checks(**{"check-runs": runs})

    assert result.snapshot.checks_settled is True
    assert result.snapshot.checks_conclusion == "success"


# ── F11: the real thing, end to end ─────────────────────────────────────


def _review_pages(count: int) -> list[list[dict[str, Any]]]:
    reviews = [
        {"id": number, "state": "COMMENTED", "user": {"login": "alice"}}
        for number in range(1, count + 1)
    ]
    return [reviews[:100], reviews[100:]] if count > 100 else [reviews]


async def test_a_review_on_the_second_page_wakes_through_the_real_fetcher(
    client: httpx.AsyncClient, runner: _Runner, db_uri: str
) -> None:
    session = (await create_test_session(client))["id"]
    count = {"reviews": 101}
    seen: list[httpx.Request] = []

    def reviews(request: httpx.Request) -> httpx.Response:
        return _page_responses(_review_pages(count["reviews"]), request)

    pr_watches._fetcher = pr_watches.GitHubFetcher(transport=_api_transport(seen, reviews=reviews))
    await _watch(client, session, ["review_submitted"])
    seeded = _store(db_uri).get_watch(session, PR)
    assert seeded is not None and seeded.last_snapshot is not None
    assert len(seeded.last_snapshot["review_ids"]) == 101
    assert seeded.etag is None  # a multi-page list is never read conditionally

    count["reviews"] = 102
    assert await pr_watches.poll_once() == 1
    await _settle()

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 review_submitted (alice COMMENTED) \u2014 {PR}]"
    ]


@pytest.fixture
def fast_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pr_watches, "_INITIAL_DELAY_S", 0.05)
    monkeypatch.setattr(pr_watches, "poll_interval_s", lambda: 0.2)


async def test_the_lifespan_loop_polls_and_delivers_without_being_called(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, app: Any, fast_loop: None
) -> None:
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap())
    await _watch(client, session, ["label_added"])
    fetcher.push(PR, _snap(labels=("ready",)))

    async with app.router.lifespan_context(app):
        assert pr_watches._loop is asyncio.get_running_loop()
        await asyncio.wait_for(runner.arrived.wait(), 15)

    assert runner.notices(session) == [
        f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]"
    ]


async def test_a_runner_reported_merge_wakes_through_the_lifespan(
    client: httpx.AsyncClient,
    runner: _Runner,
    app: Any,
    db_uri: str,
) -> None:
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    pr_store = server_prs.open_store(SqlAlchemyConversationStore(db_uri))
    assert pr_store is not None
    info = {"selected_pr_url": PR, "pr": {"state": "MERGED", "number": 7}}

    async with app.router.lifespan_context(app):
        await asyncio.to_thread(
            server_prs.ingest_info, pr_store, session, info, requested_at=time.time()
        )
        await asyncio.wait_for(runner.arrived.wait(), 15)

    assert runner.notices(session) == [f"[System: PR acme/app#7 merged (merged) \u2014 {PR}]"]
    assert _store(db_uri).get_watch(session, PR) is None


async def test_a_restarted_server_delivers_a_pending_wake_on_its_own(
    client: httpx.AsyncClient,
    runner: _Runner,
    fetcher: _Fetcher,
    app: Any,
    db_uri: str,
    tmp_path: Any,
    runtime_init: None,
    fast_loop: None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.app import create_app
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.artifact_store.local import LocalArtifactStore
    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore

    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap())
    await _watch(client, session, ["merged"])
    fetcher.push(PR, _snap(state="MERGED", merged=True))

    async def failing(*_args: Any) -> None:
        raise RuntimeError("runner unavailable")

    with monkeypatch.context() as first_server:
        first_server.setattr(pr_watches, "_post_on_idle", failing)
        async with app.router.lifespan_context(app):
            await pr_watches.poll_once()
    (pending,) = _store(db_uri).list_deliveries(session, state="pending")
    assert pending.attempts == 1
    assert runner.notices(session) == []

    artifacts = LocalArtifactStore(str(tmp_path / "artifacts-2"))
    second = create_app(
        agent_store=SqlAlchemyAgentStore(db_uri),
        file_store=SqlAlchemyFileStore(db_uri),
        conversation_store=SqlAlchemyConversationStore(db_uri),
        artifact_store=artifacts,
        agent_cache=AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache-2"),
        comment_store=SqlAlchemyCommentStore(db_uri),
    )
    settled = asyncio.Event()
    loop = asyncio.get_running_loop()
    store = pr_watches.get_store()
    assert store is not None
    real_settle = store.mark_delivery_delivered

    def settle_and_signal(*args: Any) -> bool:
        result = real_settle(*args)
        loop.call_soon_threadsafe(settled.set)
        return result

    monkeypatch.setattr(store, "mark_delivery_delivered", settle_and_signal)
    async with second.router.lifespan_context(second):
        await asyncio.wait_for(settled.wait(), 20)

    assert runner.notices(session) == [f"[System: PR acme/app#7 merged (merged) \u2014 {PR}]"]
    assert _store(db_uri).list_deliveries(session, state="pending") == []


@pytest.mark.parametrize("spec", [AgentSpec(spec_version=1), None])
async def test_native_harnesses_see_the_pr_watch_tools(spec: AgentSpec | None) -> None:
    names = {schema["name"] for schema in build_native_relay_tool_schemas(spec)}

    assert names >= {"sys_pr_watch", "sys_pr_unwatch", "sys_pr_watches"}


# ── F10 ─────────────────────────────────────────────────────────────────


async def test_a_long_etag_round_trips(client: httpx.AsyncClient, db_uri: str) -> None:
    import sqlalchemy as sa

    from omnigent.db.db_models import SqlPrWatch

    assert isinstance(SqlPrWatch.__table__.c.etag.type, sa.Text)
    session = (await create_test_session(client))["id"]
    await _watch(client, session, ["merged"])
    long_etag = '{"pr":"' + "x" * 600 + '"}'

    _store(db_uri).update_watch_snapshot(session, PR, snapshot={}, etag=long_etag)

    stored = _store(db_uri).get_watch(session, PR)
    assert stored is not None and stored.etag == long_etag


# ── Pass-2 regression coverage (F3, F5, F6, F7, F8, F9) ─────────────────


async def test_failed_settle_after_lease_expiry_deduplicates_via_stable_id(
    client: httpx.AsyncClient,
    runner: _Runner,
    fetcher: _Fetcher,
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even after lease expiry following a failed settle, durable stable_id stops a second post."""
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    assert (await _watch(client, session, ["merged"])).status_code == 200
    store = pr_watches.get_store()
    assert store is not None
    real_settle = store.mark_delivery_delivered
    failed_once = {"done": False}

    def fail_first_settle(*args: Any, **kwargs: Any) -> bool:
        if not failed_once["done"]:
            failed_once["done"] = True
            raise RuntimeError("commit unavailable")
        return real_settle(*args, **kwargs)

    monkeypatch.setattr(store, "mark_delivery_delivered", fail_first_settle)
    fetcher.push(PR, _snap(state="MERGED", merged=True))
    assert await pr_watches.poll_once() == 1
    await _settle()
    assert len(runner.notices(session)) == 1

    # Reopen store past lease_until: retry finds the durable item and settles without re-posting.
    reopened = PrWatchStore(db_uri)
    row = reopened.get_delivery(session, PR, "merged")
    assert row is not None and row.state == "pending" and row.lease_until is not None
    expired = row.lease_until + 1
    pr_watches._store = reopened
    monkeypatch.setattr(time, "time", lambda: float(expired))
    monkeypatch.setattr("omnigent.stores.pr_watch_store.now_epoch", lambda: expired)

    assert await pr_watches.retry_due_deliveries() == 1
    await _settle()
    assert len(runner.notices(session)) == 1
    settled = reopened.get_delivery(session, PR, "merged")
    assert settled is not None and settled.state == "delivered"


async def test_unlabeled_webhook_allows_subsequent_labeled_wake(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, secret: None
) -> None:
    """labeled -> unlabeled -> labeled on the same commit between polls wakes twice."""
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["label_added"])
    for action, expected_recorded in (("labeled", 1), ("unlabeled", 0), ("labeled", 1)):
        res = await _hook(
            client,
            "pull_request",
            _pr_payload(action, label={"name": "ready"}, pull_request={"head": {"sha": "abc"}}),
        )
        assert res.status_code == 200
        assert res.json() == {"recorded": expected_recorded}
        if expected_recorded:
            await _settle()
            await client.post(
                f"/v1/sessions/{session}/events",
                json={
                    "type": "external_session_status",
                    "data": {"status": "idle", "turn_completed": True, "response_id": "t"},
                },
            )
    await _settle()
    expected = f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]"
    assert runner.notices(session) == [expected, expected]


async def test_label_and_merge_in_same_poll_delivers_both_wakes(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher, db_uri: str
) -> None:
    """Terminal cleanup must not drop co-events recorded in the same poll as the merge."""
    session = (await create_test_session(client))["id"]
    fetcher.push(PR, _snap(head_sha="abc"))
    await _watch(client, session, ["label_added", "merged"])
    fetcher.push(PR, _snap(head_sha="abc", labels=("ready",), state="MERGED", merged=True))

    assert await pr_watches.poll_once() == 2
    await _settle()

    rows = _store(db_uri).list_deliveries(session)
    assert sorted((r.event_type, r.state) for r in rows) == [
        ("label_added", "delivered"),
        ("merged", "delivered"),
    ]
    assert _store(db_uri).get_watch(session, PR) is None


async def test_reregistering_after_unwatch_wakes_again_on_same_commit(
    client: httpx.AsyncClient, runner: _Runner, fetcher: _Fetcher
) -> None:
    """Unwatching and registering again on the same commit must not be suppressed by old rows."""
    session = (await create_test_session(client))["id"]
    for _ in range(2):
        fetcher.push(PR, _snap(head_sha="abc"))
        assert (await _watch(client, session, ["label_added"])).status_code == 200
        fetcher.push(PR, _snap(head_sha="abc", labels=("ready",)))
        assert await pr_watches.poll_once() == 1
        await _settle()
        assert (
            await client.delete(f"/v1/sessions/{session}/pr-watches", params={"pr_url": PR})
        ).status_code == 204
        await client.post(
            f"/v1/sessions/{session}/events",
            json={
                "type": "external_session_status",
                "data": {"status": "idle", "turn_completed": True, "response_id": "t"},
            },
        )
    expected = f"[System: PR acme/app#7 label_added (label ready) \u2014 {PR}]"
    assert runner.notices(session) == [expected, expected]


async def test_failed_status_with_pending_context_does_not_settle(
    client: httpx.AsyncClient, runner: _Runner
) -> None:
    """Aggregate status=failure stays unsettled while any individual context is still pending."""
    assert pr_watches._settle(
        {},
        {
            "total_count": 2,
            "state": "failure",
            "statuses": [{"state": "failure"}, {"state": "pending"}],
        },
    ) == (False, None)

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path.endswith("/pulls/7"):
            return httpx.Response(
                200,
                json={"state": "open", "merged": False, "labels": [], "head": {"sha": "abc"}},
            )
        if path.endswith("/check-runs"):
            return httpx.Response(200, json={"total_count": 0, "check_runs": []})
        if path.endswith("/status"):
            if request.url.params.get("page") == "2":
                return httpx.Response(
                    200,
                    json={
                        "total_count": 2,
                        "state": "failure",
                        "statuses": [{"state": "pending"}],
                    },
                )
            return httpx.Response(
                200,
                headers={"Link": f'<{request.url}&page=2>; rel="next"'},
                json={"total_count": 2, "state": "failure", "statuses": [{"state": "failure"}]},
            )
        return httpx.Response(404)

    pr_watches._fetcher = pr_watches.GitHubFetcher(
        token="tok", transport=httpx.MockTransport(handler)
    )
    snap = await pr_watches._fetcher.fetch(
        pr_watches.parse_pr_url(PR),
        None,
        wanted_events=frozenset({"checks_settled"}),  # type: ignore[arg-type]
    )
    assert isinstance(snap, Fetched)
    assert snap.snapshot.checks_settled is False
    assert snap.snapshot.checks_conclusion is None


async def test_deliver_skips_row_already_claimed_at_same_deadline(
    client: httpx.AsyncClient, db_uri: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """When another store holds the row at the exact same lease deadline, _deliver skips it."""
    session = (await create_test_session(client))["id"]
    store_a = _store(db_uri)
    store_b = _store(db_uri)
    store_a.record_delivery(
        session, PR, event_key="merged", event_type="merged", payload={}, message_text="wake"
    )
    fixed_now = 1_800_000_000
    monkeypatch.setattr(time, "time", lambda: float(fixed_now))
    monkeypatch.setattr("omnigent.stores.pr_watch_store.now_epoch", lambda: fixed_now)
    # Second worker claims the row with the exact same lease_until deadline.
    assert (
        store_b.claim_delivery(
            session, PR, "merged", now=fixed_now, lease_until=fixed_now + pr_watches._LEASE_S
        )
        is True
    )
    row = store_a.get_delivery(session, PR, "merged")
    assert row is not None
    posted: list[str] = []

    async def fake_post(*args: Any, **_kwargs: Any) -> None:
        posted.append(str(args[-1]))

    monkeypatch.setattr(pr_watches, "_post_on_idle", fake_post)
    await pr_watches._deliver(row)
    assert posted == []
