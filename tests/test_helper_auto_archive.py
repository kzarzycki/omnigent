"""Finished helpers are archived after their parent or their PRs end; any doubt keeps them.

The workspace check runs for real: the fake connection hands each frame to the host's own
handler, which runs Git on a temporary repository.
"""

from __future__ import annotations

import asyncio
import functools
import subprocess
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostFsRequestFrame, HostFsResultFrame, decode_host_frame
from omnigent.host.identity import HostIdentity
from omnigent.runtime import pending_elicitations
from omnigent.server import helper_auto_archive, pr_watches
from omnigent.server.host_registry import canonical_host_id
from omnigent.server.machine_access import CLOUD_SESSION_HARNESSES
from omnigent.server.routes._sessions import orchestration
from omnigent.server.routes._sessions.common import _session_status_cache
from omnigent.stores.conversation_store import (
    ARCHIVED_AT_LABEL_KEY,
    AUTO_ARCHIVED_AT_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import HostStore
from omnigent.util.session_lifecycle import CLOSED_LABEL_KEY, CLOSED_LABEL_VALUE

_MINUTE = 60


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(root), *args], check=True, capture_output=True)


class _Host:
    """A connected host: each request frame is answered by the real host handler."""

    def __init__(self, host_id: str) -> None:
        self.host_id = host_id
        self.pending_fs_requests: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self.process = HostProcess(
            identity=HostIdentity(host_id=host_id, name="test"), server_url="http://localhost:1"
        )
        self.before_reply = lambda: None
        self.reply: HostFsResultFrame | None = None


class _Registry:
    def __init__(self, host: _Host) -> None:
        self.host: _Host | None = host
        self.asked: list[str] = []
        self._replies: set[asyncio.Task[None]] = set()

    def get(self, host_id: str) -> _Host | None:
        if self.host is None or canonical_host_id(host_id) != canonical_host_id(self.host.host_id):
            return None
        return self.host

    def send_text(self, host: _Host, text: str) -> None:
        frame = decode_host_frame(text)
        assert isinstance(frame, HostFsRequestFrame)
        self.asked.append(frame.workspace)

        async def answer() -> None:
            result = host.reply or await asyncio.to_thread(host.process._handle_fs_request, frame)
            host.before_reply()
            host.pending_fs_requests[frame.request_id].set_result(vars(result))

        task = asyncio.ensure_future(answer())
        self._replies.add(task)
        task.add_done_callback(self._replies.discard)


class _Fleet:
    """A parent that ended, and its finished helper in a clean, pushed repository."""

    def __init__(self, db_uri: str, workspace: Path) -> None:
        self.store = SqlAlchemyConversationStore(db_uri)
        self.workspace = workspace
        host_id = "host_" + "a" * 32
        HostStore(db_uri).upsert_on_connect(host_id=host_id, name="test", user_id="local")
        self.host = _Host(host_id)
        self.registry = _Registry(self.host)
        self.app_state = SimpleNamespace(host_registry=self.registry)
        self.parent_id = self.store.create_conversation().id
        self.helper_id = self.new_helper(self.parent_id)
        self.store.update_conversation(self.parent_id, archived=True)
        self.ended_at = int(self.row(self.parent_id).labels[ARCHIVED_AT_LABEL_KEY])

    def new_helper(self, parent_id: str, **fields: Any) -> str:
        helper = self.store.create_conversation(
            **{
                "labels": {CREATED_BY_SESSION_LABEL_KEY: parent_id},
                "host_id": self.host.host_id,
                "workspace": str(self.workspace),
                **fields,
            }
        )
        self.say(helper.id)
        self.store.set_session_live_status(helper.id, "idle")
        return helper.id

    def say(self, session_id: str) -> None:
        self.store.append(
            session_id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_1",
                    data=MessageData(
                        role="user", content=[{"type": "input_text", "text": "work"}]
                    ),
                )
            ],
        )

    def row(self, session_id: str):
        conv = self.store.get_conversation(session_id, use_cache=False)
        assert conv is not None
        return conv

    def end_parent_at(self, epoch: int) -> None:
        self.store.set_labels(self.parent_id, {ARCHIVED_AT_LABEL_KEY: str(epoch)})
        self.ended_at = epoch

    async def sweep(self, *, minutes_after: float = 31) -> list[str]:
        return await helper_auto_archive.sweep_once(
            self.app_state, self.store, now=self.ended_at + minutes_after * _MINUTE
        )

    async def assert_stays(self) -> None:
        assert await self.sweep() == []
        row = self.row(self.helper_id)
        assert row.archived is False
        assert AUTO_ARCHIVED_AT_LABEL_KEY not in row.labels


@pytest.fixture
def workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home / ".config"))
    root = (tmp_path / "repo").resolve()
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "user.email", "dev@example.com")
    _git(root, "config", "user.name", "Dev")
    (root / "a.txt").write_text("a\n")
    _git(root, "add", "a.txt")
    _git(root, "commit", "-q", "-m", "first")
    # The tracking ref a push would leave, without a network.
    _git(root, "update-ref", "refs/remotes/origin/main", "HEAD")
    return root


@pytest.fixture
def stops(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, dict[str, Any]]]:
    """The teardowns archiving scheduled."""
    seen: list[tuple[str, dict[str, Any]]] = []
    monkeypatch.setattr(
        orchestration,
        "_spawn_archive_stop",
        lambda session_id, *_args, **kwargs: seen.append((session_id, kwargs)),
    )
    return seen


@pytest.fixture
def fleet(
    db_uri: str, workspace: Path, stops: list[Any], monkeypatch: pytest.MonkeyPatch
) -> _Fleet:
    monkeypatch.setattr(
        helper_auto_archive, "resolve_ended_harness", lambda *_a, **_k: "claude-native"
    )
    pending_elicitations.reset_for_tests()
    return _Fleet(db_uri, workspace)


async def test_a_clean_finished_helper_is_archived_and_keeps_its_worktree(fleet, stops) -> None:
    assert await fleet.sweep() == [fleet.helper_id]
    row = fleet.row(fleet.helper_id)
    assert row.archived is True
    assert AUTO_ARCHIVED_AT_LABEL_KEY in row.labels
    [(session_id, options)] = stops
    assert session_id == fleet.helper_id
    assert options["delete_worktree"] is False
    assert (fleet.workspace / "a.txt").exists()


async def test_a_helper_someone_unarchives_is_left_alone(fleet) -> None:
    await fleet.sweep()
    fleet.store.update_conversation(fleet.helper_id, archived=False)
    assert await fleet.sweep(minutes_after=600) == []
    assert fleet.row(fleet.helper_id).archived is False


async def test_a_closed_parent_counts_as_ended(fleet) -> None:
    fleet.store.update_conversation(fleet.parent_id, archived=False)
    assert await fleet.sweep() == []
    fleet.store.set_labels(fleet.parent_id, {CLOSED_LABEL_KEY: CLOSED_LABEL_VALUE})
    # Nothing says when it ended.
    assert await fleet.sweep() == []
    fleet.say(fleet.parent_id)
    assert await fleet.sweep() == [fleet.helper_id]


async def test_a_deleted_parent_keeps_its_helper(fleet) -> None:
    await fleet.store.delete_conversation(fleet.parent_id)
    await fleet.assert_stays()


async def test_a_session_nobody_launched_is_never_touched(fleet) -> None:
    fleet.new_helper(fleet.parent_id, labels={})
    assert await fleet.sweep() == [fleet.helper_id]


async def test_the_window_after_the_parent_ends_passes_first(fleet) -> None:
    assert await fleet.sweep(minutes_after=29) == []
    assert await fleet.sweep(minutes_after=30) == [fleet.helper_id]


@pytest.mark.parametrize(("minutes", "stays"), [(29, False), (31, True)])
async def test_a_helper_active_past_the_window_is_its_own_session(fleet, minutes, stays) -> None:
    # The helper's last item is from now, so the parent ended ``minutes`` before it.
    fleet.end_parent_at(int(time.time()) - minutes * _MINUTE)
    assert await fleet.sweep(minutes_after=600) == ([] if stays else [fleet.helper_id])


async def test_a_rename_is_not_activity(fleet) -> None:
    before = fleet.row(fleet.helper_id)
    fleet.store.update_conversation(fleet.helper_id, title="renamed")
    assert fleet.row(fleet.helper_id).updated_at >= before.updated_at
    assert helper_auto_archive._last_item_at(fleet.store, fleet.helper_id) is not None
    assert await fleet.sweep() == [fleet.helper_id]


async def test_an_open_question_keeps_it(fleet) -> None:
    fleet.store.add_open_question(fleet.helper_id, "ask_1", {"params": {}})
    await fleet.assert_stays()


async def test_a_stored_pending_prompt_keeps_it(fleet) -> None:
    fleet.store.set_pending_elicitation_count(fleet.helper_id, 1)
    await fleet.assert_stays()


async def test_a_live_pending_prompt_keeps_it(fleet, monkeypatch) -> None:
    monkeypatch.setattr(pending_elicitations, "count_for", lambda sid: int(sid == fleet.helper_id))
    await fleet.assert_stays()


@pytest.mark.parametrize("value", ["worth reading", ""])
async def test_the_keep_label_keeps_it(fleet, value) -> None:
    fleet.store.set_labels(fleet.helper_id, {"omnigent.keep": value})
    await fleet.assert_stays()


async def test_a_pin_keeps_it(fleet) -> None:
    fleet.store.set_labels(fleet.helper_id, {pinned_label_key("local"): "1"})
    await fleet.assert_stays()


@pytest.mark.parametrize("status", ["running", "waiting", "failed"])
async def test_a_helper_that_is_not_idle_stays(fleet, status) -> None:
    fleet.store.set_session_live_status(fleet.helper_id, status)
    await fleet.assert_stays()


async def test_a_status_nobody_reported_is_not_idle(fleet) -> None:
    helper = fleet.store.create_conversation(
        labels={CREATED_BY_SESSION_LABEL_KEY: fleet.parent_id},
        host_id=fleet.host.host_id,
        workspace=str(fleet.workspace),
    )
    fleet.say(helper.id)
    assert await fleet.sweep() == [fleet.helper_id]


async def test_a_running_helper_of_the_helper_keeps_it(fleet) -> None:
    child = fleet.new_helper(fleet.helper_id)
    fleet.store.set_session_live_status(child, "running")
    await fleet.assert_stays()


@pytest.mark.parametrize("change", ["modified", "staged", "untracked"])
async def test_uncommitted_changes_keep_it(fleet, change) -> None:
    if change == "untracked":
        (fleet.workspace / "new.txt").write_text("new\n")
        # The repository's own setting must not hide it.
        _git(fleet.workspace, "config", "status.showUntrackedFiles", "no")
    else:
        (fleet.workspace / "a.txt").write_text("changed\n")
        if change == "staged":
            _git(fleet.workspace, "add", "a.txt")
    await fleet.assert_stays()


async def test_unpushed_commits_keep_it(fleet) -> None:
    _git(fleet.workspace, "commit", "-q", "--allow-empty", "-m", "second")
    await fleet.assert_stays()


async def test_an_offline_host_keeps_it(fleet) -> None:
    fleet.registry.host = None
    await fleet.assert_stays()


async def test_a_dropped_host_connection_keeps_it(fleet, monkeypatch) -> None:
    def dropped(*_args: object) -> None:
        raise ConnectionError

    monkeypatch.setattr(fleet.registry, "send_text", dropped)
    await fleet.assert_stays()


async def test_a_host_that_does_not_answer_keeps_it(fleet, monkeypatch) -> None:
    monkeypatch.setattr("omnigent.server.routes._host_filesystem._FS_TIMEOUT_S", 0.01)
    monkeypatch.setattr(fleet.registry, "send_text", lambda *_args: None)
    await fleet.assert_stays()


@pytest.mark.parametrize("payload", [{}, {"dirty": False}, {"dirty": None, "unpushed": False}])
async def test_an_incomplete_answer_keeps_it(fleet, payload) -> None:
    fleet.host.reply = HostFsResultFrame(request_id="r", status="ok", payload=payload)
    await fleet.assert_stays()


async def test_a_host_without_the_check_keeps_it(fleet) -> None:
    fleet.host.reply = HostFsResultFrame(
        request_id="r",
        status="error",
        error_status=400,
        error_code="invalid_request",
        error="unknown fs op: 'saved_state'",
    )
    await fleet.assert_stays()


@pytest.mark.parametrize("broken", ["missing", "not_a_repository", "no_commits", "corrupt"])
async def test_a_workspace_git_cannot_read_keeps_it(fleet, tmp_path, broken) -> None:
    root = tmp_path / broken
    if broken != "missing":
        root.mkdir()
    if broken in ("no_commits", "corrupt"):
        _git(root, "init", "-q", "-b", "main")
    if broken == "corrupt":
        (root / ".git" / "index").write_bytes(b"not an index")
    fleet.store.update_conversation(fleet.helper_id, archived=True)
    fleet.helper_id = fleet.new_helper(fleet.parent_id, workspace=str(root))
    await fleet.assert_stays()
    assert fleet.registry.asked == [str(root)]


@pytest.mark.parametrize("harness", ["acp:claude-cloud", None])
async def test_a_sandbox_the_host_cannot_see_into_keeps_it(fleet, monkeypatch, harness) -> None:
    monkeypatch.setattr(helper_auto_archive, "resolve_ended_harness", lambda *_a, **_k: harness)
    await fleet.assert_stays()
    # The host's own checkout must not be taken for the sandbox's.
    assert fleet.registry.asked == []


async def test_work_that_starts_during_the_workspace_check_keeps_it(fleet) -> None:
    fleet.host.before_reply = lambda: _session_status_cache.__setitem__(fleet.helper_id, "running")
    try:
        await fleet.assert_stays()
    finally:
        _session_status_cache.pop(fleet.helper_id, None)


async def test_one_failing_check_does_not_stop_the_sweep(fleet, monkeypatch) -> None:
    other = fleet.new_helper(fleet.parent_id)
    first = min(other, fleet.helper_id)
    second = max(other, fleet.helper_id)
    real = helper_auto_archive.keep_reason

    def failing(store, helper, **kwargs):
        if helper.id == first:
            raise RuntimeError("boom")
        return real(store, helper, **kwargs)

    monkeypatch.setattr(helper_auto_archive, "keep_reason", failing)
    assert await fleet.sweep() == [second]
    assert fleet.row(first).archived is False


class _PullRequests:
    """GitHub's answers by ``owner/name#n``, and the reads made."""

    def __init__(self, base: int) -> None:
        self.base = base
        self.answers: dict[str, httpx.Response | dict[str, Any]] = {}
        self.read: list[str] = []

    def closed(self, ref: str, minutes: float = 0, *, merged: bool = True) -> None:
        """Close ``ref`` this many minutes after the helper's last item."""
        at = datetime.fromtimestamp(self.base + minutes * _MINUTE, UTC)
        stamp = at.strftime("%Y-%m-%dT%H:%M:%SZ")
        self.answers[ref] = {
            "state": "closed",
            "merged": merged,
            "closed_at": stamp,
            "merged_at": stamp if merged else None,
        }

    def open(self, ref: str) -> None:
        self.answers[ref] = {"state": "open", "merged": False, "closed_at": None}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.github.com"
        _, _, owner, name, _, number = request.url.path.split("/")
        ref = f"{owner}/{name}#{number}"
        self.read.append(ref)
        answer = self.answers.get(ref, httpx.Response(404))
        return httpx.Response(200, json=answer) if isinstance(answer, dict) else answer


class _PrFleet:
    """A worker on a PR whose parent is still at work."""

    def __init__(self, fleet: _Fleet, pull_requests: _PullRequests) -> None:
        self.fleet = fleet
        self.prs = pull_requests
        fleet.store.update_conversation(fleet.parent_id, archived=False)
        self.label("o/r#1")

    def label(self, value: str, *, role: str = "worker", **labels: str) -> None:
        self.fleet.store.set_labels(
            self.fleet.helper_id, {"omni.role": role, "omni.pr": value, **labels}
        )

    async def sweep(self, minutes: float) -> bool:
        """Sweep this many minutes after the helper's last item; whether it was archived."""
        found = await helper_auto_archive.sweep_once(
            self.fleet.app_state, self.fleet.store, now=self.prs.base + minutes * _MINUTE
        )
        assert self.fleet.row(self.fleet.helper_id).archived is bool(found)
        return bool(found)


@pytest.fixture
def pr_fleet(fleet: _Fleet, monkeypatch: pytest.MonkeyPatch) -> _PrFleet:
    last_item_at = helper_auto_archive._last_item_at(fleet.store, fleet.helper_id)
    assert last_item_at is not None
    pull_requests = _PullRequests(last_item_at)
    monkeypatch.setattr(
        helper_auto_archive,
        "GitHubFetcher",
        functools.partial(pr_watches.GitHubFetcher, transport=httpx.MockTransport(pull_requests)),
    )
    return _PrFleet(fleet, pull_requests)


@pytest.mark.parametrize("role", ["worker", "verifier"])
@pytest.mark.parametrize("merged", [True, False])
async def test_a_helper_goes_30_minutes_after_its_pr_ended(pr_fleet, stops, role, merged) -> None:
    pr_fleet.label("o/r#1", role=role)
    pr_fleet.prs.closed("o/r#1", 10, merged=merged)
    assert await pr_fleet.sweep(39) is False
    assert await pr_fleet.sweep(40) is True
    assert AUTO_ARCHIVED_AT_LABEL_KEY in pr_fleet.fleet.row(pr_fleet.fleet.helper_id).labels
    assert stops[0][1]["delete_worktree"] is False


async def test_an_open_pr_keeps_it(pr_fleet) -> None:
    pr_fleet.prs.open("o/r#1")
    assert await pr_fleet.sweep(600) is False


@pytest.mark.parametrize("role", ["lead", ""])
async def test_another_role_stays_and_its_pr_is_not_read(pr_fleet, role) -> None:
    pr_fleet.label("o/r#1", role=role)
    pr_fleet.prs.closed("o/r#1")
    assert await pr_fleet.sweep(600) is False
    assert pr_fleet.prs.read == []


async def test_a_worker_nobody_launched_stays(pr_fleet) -> None:
    pr_fleet.prs.closed("o/r#1")
    alone = pr_fleet.fleet.new_helper(
        pr_fleet.fleet.parent_id, labels={"omni.role": "worker", "omni.pr": "o/r#1"}
    )
    assert await pr_fleet.sweep(600) is True
    assert pr_fleet.fleet.row(alone).archived is False


@pytest.mark.parametrize("order", ["o/r#1,o/r#2", "o/r#2,o/r#1"])
async def test_one_open_pr_of_several_keeps_it(pr_fleet, order) -> None:
    pr_fleet.label(order)
    pr_fleet.prs.closed("o/r#1")
    pr_fleet.prs.open("o/r#2")
    assert await pr_fleet.sweep(600) is False


@pytest.mark.parametrize("separator", [",", ", ", " "])
@pytest.mark.parametrize("late", ["o/r#1", "o/other#2"])
async def test_the_window_counts_from_the_last_pr_to_end(pr_fleet, separator, late) -> None:
    pr_fleet.label(separator.join(["o/r#1", "o/other#2"]))
    pr_fleet.prs.closed("o/r#1", 5)
    pr_fleet.prs.closed("o/other#2", 5, merged=False)
    pr_fleet.prs.closed(late, 100)
    assert await pr_fleet.sweep(129) is False
    assert await pr_fleet.sweep(130) is True


@pytest.mark.parametrize(
    "answer",
    [
        httpx.Response(404),
        httpx.Response(403, headers={"X-RateLimit-Remaining": "0"}),
        httpx.Response(429),
        httpx.Response(500),
        httpx.Response(301, headers={"Location": "https://api.github.com/repositories/1/pulls/2"}),
        httpx.Response(200, text="not json"),
        httpx.Response(200, json=[]),
        {},
        {"state": "closed", "closed_at": None},
        {"state": "closed", "closed_at": "yesterday"},
        {"state": "unheard of", "closed_at": "2020-01-01T00:00:00Z"},
    ],
)
async def test_a_pr_that_cannot_be_read_keeps_it(pr_fleet, answer) -> None:
    pr_fleet.label("o/r#1,o/r#2")
    pr_fleet.prs.closed("o/r#1")
    pr_fleet.prs.answers["o/r#2"] = answer
    assert await pr_fleet.sweep(600) is False
    assert pr_fleet.prs.read == ["o/r#1", "o/r#2"]


async def test_a_dropped_github_connection_keeps_it(pr_fleet, monkeypatch) -> None:
    def dropped(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(_PullRequests, "__call__", lambda _self, request: dropped(request))
    assert await pr_fleet.sweep(600) is False


@pytest.mark.parametrize(
    "value",
    [
        "o/r#1,later",
        "o/r#1,7",
        "o/r#1,...",
        "o/r#1,https://ghe.example.com/o/r/pull/2",
        "o/r#1,https://gitlab.com/o/r/-/merge_requests/2",
        # As long as a label can be, so it may have been cut inside the last number.
        ("o/r#1," * 60)[: 256 - 5] + "o/r#1",
    ],
)
async def test_a_reference_that_names_no_known_pr_keeps_it(pr_fleet, value) -> None:
    pr_fleet.label(value)
    pr_fleet.prs.closed("o/r#1")
    assert await pr_fleet.sweep(600) is False


@pytest.mark.parametrize("value", ["1", "#1"])
@pytest.mark.parametrize("repo_label", ["omni.repo", "omnigent.git.repo"])
async def test_a_bare_number_is_in_the_sessions_repository(pr_fleet, value, repo_label) -> None:
    pr_fleet.label(value, **{repo_label: "o/r"})
    pr_fleet.prs.closed("o/r#1")
    assert await pr_fleet.sweep(30) is True


async def test_activity_after_the_pr_ended_keeps_it(pr_fleet) -> None:
    pr_fleet.prs.closed("o/r#1", -1)
    assert await pr_fleet.sweep(600) is False


@pytest.mark.parametrize("role", ["worker", "verifier"])
async def test_uncommitted_changes_keep_a_helper_whose_pr_ended(pr_fleet, role) -> None:
    pr_fleet.label("o/r#1", role=role)
    pr_fleet.prs.closed("o/r#1")
    (pr_fleet.fleet.workspace / "new.txt").write_text("new\n")
    assert await pr_fleet.sweep(600) is False


def _in_the_cloud(monkeypatch: pytest.MonkeyPatch, harness: str) -> None:
    monkeypatch.setattr(helper_auto_archive, "resolve_ended_harness", lambda *_a, **_k: harness)


@pytest.fixture(params=sorted(CLOUD_SESSION_HARNESSES))
def cloud_fleet(
    pr_fleet: _PrFleet, monkeypatch: pytest.MonkeyPatch, request: pytest.FixtureRequest
) -> _PrFleet:
    _in_the_cloud(monkeypatch, request.param)
    # Nothing on the host may decide it: a dirty launch folder is not the cloud VM.
    (pr_fleet.fleet.workspace / "new.txt").write_text("new\n")
    pr_fleet.label("o/r#1", role="verifier")
    return pr_fleet


@pytest.mark.parametrize("merged", [True, False])
async def test_a_cloud_verifier_goes_after_its_prs_ended(cloud_fleet, merged) -> None:
    cloud_fleet.label("o/r#1,o/r#2", role="verifier")
    cloud_fleet.prs.closed("o/r#1", 5, merged=merged)
    cloud_fleet.prs.closed("o/r#2", 10, merged=merged)
    assert await cloud_fleet.sweep(39) is False
    assert await cloud_fleet.sweep(40) is True
    assert cloud_fleet.fleet.registry.asked == []


@pytest.mark.parametrize("role", ["worker", "lead", ""])
@pytest.mark.parametrize("parent_ended", [False, True])
async def test_another_cloud_helper_stays_after_its_pr_ended(
    cloud_fleet, role, parent_ended
) -> None:
    cloud_fleet.label("o/r#1", role=role)
    cloud_fleet.fleet.store.update_conversation(cloud_fleet.fleet.parent_id, archived=parent_ended)
    cloud_fleet.prs.closed("o/r#1")
    assert await cloud_fleet.sweep(600) is False
    row = cloud_fleet.fleet.row(cloud_fleet.fleet.helper_id)
    reason = await helper_auto_archive.workspace_keep_reason(cloud_fleet.fleet.app_state, row)
    assert reason == "its workspace can't be read from here"


@pytest.mark.parametrize("guard", ["keep", "active_after", "open_pr", "unarchived"])
@pytest.mark.parametrize("parent_ended", [False, True])
async def test_a_guard_keeps_a_cloud_verifier(cloud_fleet, guard, parent_ended) -> None:
    cloud_fleet.fleet.store.update_conversation(cloud_fleet.fleet.parent_id, archived=parent_ended)
    cloud_fleet.prs.closed("o/r#1", -1 if guard == "active_after" else 1)
    if guard == "keep":
        cloud_fleet.label("o/r#1", role="verifier", **{"omnigent.keep": ""})
    elif guard == "open_pr":
        cloud_fleet.prs.open("o/r#1")
    elif guard == "unarchived":
        cloud_fleet.label("o/r#1", role="verifier", **{AUTO_ARCHIVED_AT_LABEL_KEY: "1"})
    assert await cloud_fleet.sweep(600) is False


async def test_an_ended_parent_and_ended_pr_finish_a_cloud_verifier(cloud_fleet) -> None:
    cloud_fleet.fleet.store.update_conversation(cloud_fleet.fleet.parent_id, archived=True)
    cloud_fleet.prs.closed("o/r#1")
    assert await cloud_fleet.sweep(600) is True
    assert cloud_fleet.prs.read == ["o/r#1"]


@pytest.mark.parametrize("change", ["new_pr", "keep"])
@pytest.mark.parametrize("parent_ended", [False, True])
async def test_a_change_during_the_pr_read_keeps_a_cloud_verifier(
    cloud_fleet, monkeypatch, change, parent_ended
) -> None:
    fleet = cloud_fleet.fleet
    fleet.store.update_conversation(fleet.parent_id, archived=parent_ended)
    cloud_fleet.prs.closed("o/r#1")
    read = helper_auto_archive.ClosedPullRequests.read

    async def read_then_change(self, pull_requests):
        await read(self, pull_requests)
        extra = {"omnigent.keep": ""} if change == "keep" else {}
        value = "o/r#1,o/r#2" if change == "new_pr" else "o/r#1"
        cloud_fleet.label(value, role="verifier", **extra)

    monkeypatch.setattr(helper_auto_archive.ClosedPullRequests, "read", read_then_change)
    assert await cloud_fleet.sweep(600) is False


@pytest.mark.parametrize("guard", ["running", "question", "keep", "child", "recent"])
async def test_a_helper_kept_by_a_local_check_costs_no_github_read(pr_fleet, guard) -> None:
    fleet = pr_fleet.fleet
    pr_fleet.prs.closed("o/r#1")
    if guard == "running":
        fleet.store.set_session_live_status(fleet.helper_id, "running")
    elif guard == "question":
        fleet.store.add_open_question(fleet.helper_id, "ask_1", {"params": {}})
    elif guard == "keep":
        fleet.store.set_labels(fleet.helper_id, {"omnigent.keep": ""})
    elif guard == "child":
        child = fleet.new_helper(fleet.helper_id)
        fleet.store.set_session_live_status(child, "running")
    assert await pr_fleet.sweep(29 if guard == "recent" else 600) is False
    assert pr_fleet.prs.read == []


async def test_a_pr_added_during_the_workspace_check_keeps_it(pr_fleet) -> None:
    pr_fleet.prs.closed("o/r#1")
    pr_fleet.fleet.host.before_reply = lambda: pr_fleet.label("o/r#1,o/r#2")
    assert await pr_fleet.sweep(600) is False


async def test_helpers_on_one_pr_share_one_read(pr_fleet) -> None:
    pr_fleet.prs.open("o/r#1")
    labels = {**pr_fleet.fleet.row(pr_fleet.fleet.helper_id).labels}
    pr_fleet.fleet.new_helper(pr_fleet.fleet.parent_id, labels=labels)
    assert await pr_fleet.sweep(600) is False
    assert pr_fleet.prs.read == ["o/r#1"]


async def test_lists_that_overlap_read_the_shared_pr_once(pr_fleet) -> None:
    pr_fleet.prs.closed("o/r#1")
    pr_fleet.prs.open("o/r#2")
    pr_fleet.prs.open("o/r#3")
    pr_fleet.label("o/r#1,o/r#2")
    labels = {**pr_fleet.fleet.row(pr_fleet.fleet.helper_id).labels, "omni.pr": "o/r#1,o/r#3"}
    pr_fleet.fleet.new_helper(pr_fleet.fleet.parent_id, labels=labels)
    assert await pr_fleet.sweep(600) is False
    assert sorted(pr_fleet.prs.read) == ["o/r#1", "o/r#2", "o/r#3"]


@pytest.mark.parametrize(
    ("status", "headers"),
    [(429, {}), (403, {"X-RateLimit-Remaining": "0"}), (403, {"Retry-After": "60"})],
)
async def test_a_rate_limit_ends_the_reads_of_a_sweep(pr_fleet, status, headers) -> None:
    labels = {**pr_fleet.fleet.row(pr_fleet.fleet.helper_id).labels}
    pr_fleet.fleet.new_helper(pr_fleet.fleet.parent_id, labels={**labels, "omni.pr": "o/r#2"})
    for ref in ("o/r#1", "o/r#2"):
        pr_fleet.prs.answers[ref] = httpx.Response(status, headers=headers)
    assert await pr_fleet.sweep(600) is False
    assert len(pr_fleet.prs.read) == 1


async def test_an_ended_parent_still_finishes_a_helper_on_an_open_pr(pr_fleet) -> None:
    pr_fleet.prs.open("o/r#1")
    pr_fleet.fleet.store.update_conversation(pr_fleet.fleet.parent_id, archived=True)
    assert await pr_fleet.sweep(60) is True
    assert pr_fleet.prs.read == []


async def test_the_loop_survives_a_failed_sweep(monkeypatch) -> None:
    calls: list[int] = []
    done = asyncio.Event()

    async def sweep(*_args: object) -> list[str]:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        done.set()
        return []

    monkeypatch.setattr(helper_auto_archive, "SWEEP_INTERVAL_S", 0)
    monkeypatch.setattr(helper_auto_archive, "sweep_once", sweep)
    task = asyncio.create_task(helper_auto_archive.run_loop(None, None))
    await asyncio.wait_for(done.wait(), 5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
