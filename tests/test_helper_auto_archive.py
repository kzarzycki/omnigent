"""Finished helpers are archived after their parent ends; anything in doubt keeps them.

The workspace check runs for real: the fake connection hands each frame to the host's own
handler, which runs Git on a temporary repository.
"""

from __future__ import annotations

import asyncio
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from omnigent.entities import MessageData, NewConversationItem
from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostFsRequestFrame, HostFsResultFrame, decode_host_frame
from omnigent.host.identity import HostIdentity
from omnigent.runtime import pending_elicitations
from omnigent.server import helper_auto_archive
from omnigent.server.host_registry import canonical_host_id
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

    def failing(store, helper, *, now):
        if helper.id == first:
            raise RuntimeError("boom")
        return real(store, helper, now=now)

    monkeypatch.setattr(helper_auto_archive, "keep_reason", failing)
    assert await fleet.sweep() == [second]
    assert fleet.row(first).archived is False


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
