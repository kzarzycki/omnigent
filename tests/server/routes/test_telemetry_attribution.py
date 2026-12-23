"""Role, repo and active-PR attribution that telemetry reads off a session row."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.runtime import _globals, usage_metrics
from omnigent.server.routes import _host_worktree
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY


@pytest.fixture(autouse=True)
def _forget_learned_repos() -> None:
    _host_worktree._workspace_repos.clear()
    _host_worktree._project_repos.clear()


def _projects(monkeypatch: pytest.MonkeyPatch, *, workspace: str | None = None) -> None:
    """Every project is named ``Example Repo``, with *workspace* as its default."""
    store = SimpleNamespace(
        get_workspace=lambda _id: workspace, get_name=lambda _id: "Example Repo"
    )
    monkeypatch.setattr(_globals, "_project_store", store)


def _conv(labels: dict[str, str] | None = None, **kw: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": "conv_x",
        "labels": labels or {},
        "parent_conversation_id": None,
        "workspace": None,
    }
    return SimpleNamespace(**{**base, **kw})


@pytest.mark.parametrize(
    ("labels", "parent", "role"),
    [
        ({"omni.role": "lead"}, None, "lead"),
        ({"omni.role": "verifier"}, "p", "verifier"),
        ({"omni.role": "pm"}, None, "pm"),
        ({"omni.role": "cos"}, None, "cos"),
        ({SCHEDULED_TASK_RUN_LABEL_KEY: "run_1"}, None, "cron"),
        ({}, "conv_parent", "subagent"),
        ({}, None, "interactive"),
        ({"omni.role": "  "}, None, "interactive"),
    ],
)
def test_role_is_never_other(labels: dict[str, str], parent: str | None, role: str) -> None:
    conv = _conv(labels, parent_conversation_id=parent)
    assert orchestration._resolve_role(conv) == role  # type: ignore[arg-type]
    assert orchestration._activity_labels_from_names({"role": role})["omnigent.role"] == role


def test_repo_falls_back_label_then_pr_then_workspace_then_git_origin(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(usage_metrics, "repo_from_git_origin", lambda ws: "git/origin")
    resolve = orchestration._resolve_repo
    assert resolve(_conv({"omni.repo": "a/b", "omni.pr": "c/d#1"})) == "a/b"  # type: ignore[arg-type]
    assert resolve(_conv({"omni.pr": "c/d#1,c/d#2"})) == "c/d"  # type: ignore[arg-type]
    assert resolve(_conv({"omni.pr": "7"}, workspace="/w")) == "git/origin"  # type: ignore[arg-type]
    assert resolve(_conv()) == "git/origin"  # type: ignore[arg-type]


def test_repo_is_empty_when_nothing_names_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(usage_metrics, "repo_from_git_origin", lambda ws: "")
    assert orchestration._resolve_repo(_conv()) == ""  # type: ignore[arg-type]


class _Store:
    def __init__(self, convs: dict[str, SimpleNamespace]) -> None:
        self._convs = convs

    def get_conversation(self, sid: str) -> SimpleNamespace | None:
        return self._convs.get(sid)

    def set_labels(self, sid: str, updates: dict[str, str]) -> None:
        self._convs[sid].labels.update(updates)


@pytest.mark.parametrize(
    ("labels", "workspace", "repo"),
    [
        # A remote host's path doesn't exist here: only what the row carries can name it.
        ({}, "https://github.com/o/ws.git#main", "o/ws"),
        ({"omnigent.git.repo": "o/host"}, "/remote/checkout", "o/host"),
        ({"omni.active_pr": "o/active#3", "omnigent.git.repo": "o/host"}, None, "o/active"),
        ({"omni.pr": "o/pr#1", "omni.active_pr": "o/active#3"}, None, "o/pr"),
        ({"omni.repo": "o/label", "omnigent.git.repo": "o/host"}, None, "o/label"),
        ({"omnigent.git.repo": "o/host"}, "git@github.com:o/ws.git", "o/ws"),
    ],
)
def test_repo_of_a_session_whose_workspace_is_not_on_the_server(
    labels: dict[str, str], workspace: str | None, repo: str
) -> None:
    assert orchestration._resolve_repo(_conv(labels, workspace=workspace)) == repo  # type: ignore[arg-type]


def test_repo_is_inherited_from_the_nearest_ancestor_then_the_root(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = _conv({"omni.repo": "o/root"}, id="root")
    parent = _conv({"omni.pr": "o/parent#1"}, id="parent", parent_conversation_id="root")
    bare = _conv({}, id="bare", parent_conversation_id="root")
    monkeypatch.setattr(
        _globals, "_conversation_store", _Store({"root": root, "parent": parent, "bare": bare})
    )
    resolve = orchestration._resolve_repo
    assert resolve(_conv(parent_conversation_id="parent")) == "o/parent"  # type: ignore[arg-type]
    assert resolve(_conv(parent_conversation_id="bare")) == "o/root"  # type: ignore[arg-type]
    # A deleted parent leaves the root.
    orphan = _conv(parent_conversation_id="gone", root_conversation_id="root")
    assert resolve(orphan) == "o/root"  # type: ignore[arg-type]
    own = _conv({"omni.repo": "o/own"}, parent_conversation_id="parent")
    assert resolve(own) == "o/own"  # type: ignore[arg-type]


def test_repo_inheritance_stops_on_a_parent_cycle(monkeypatch: pytest.MonkeyPatch) -> None:
    a = _conv({}, id="a", parent_conversation_id="b", root_conversation_id="a")
    b = _conv({}, id="b", parent_conversation_id="a")
    monkeypatch.setattr(_globals, "_conversation_store", _Store({"a": a, "b": b}))
    assert orchestration._resolve_repo(a) == ""  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("before", "origin", "after"),
    [
        (None, "git@github.com:o/r.git", "o/r"),
        ("o/old", "https://github.com/o/r", "o/r"),
        # Moved to a checkout with no hosted origin: the earlier answer goes.
        ("o/old", None, ""),
        (None, None, None),
    ],
)
async def test_the_hosts_origin_is_recorded_on_the_session(
    monkeypatch: pytest.MonkeyPatch,
    before: str | None,
    origin: str | None,
    after: str | None,
) -> None:
    async def listing(**_: object) -> _host_worktree.WorktreeListResult:
        return _host_worktree.WorktreeListResult(worktrees=[], origin_url=origin)

    monkeypatch.setattr(_host_worktree, "list_worktrees_with_metadata_on_host", listing)
    conv = _conv({"omnigent.git.repo": before} if before else {})
    await _host_worktree._record_workspace_repo(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _Store({"conv_x": conv}),  # type: ignore[arg-type]
        "conv_x",
        "/remote/checkout",
    )
    assert conv.labels.get("omnigent.git.repo") == after


async def test_an_unreadable_workspace_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def listing(**_: object) -> None:
        raise _host_worktree.WorktreeProxyError("not a git repository")

    monkeypatch.setattr(_host_worktree, "list_worktrees_with_metadata_on_host", listing)
    conv = _conv({"omnigent.git.repo": "o/kept"})
    await _host_worktree._record_workspace_repo(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _Store({"conv_x": conv}),  # type: ignore[arg-type]
        "conv_x",
        "/remote/dir",
    )
    assert conv.labels == {"omnigent.git.repo": "o/kept"}


def test_active_pr_is_one_pr_even_when_the_pr_list_is_long(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_csv = ",".join(f"o/r#{n}" for n in range(1, 80))  # well past 255 characters
    parent = _conv({"omni.pr": long_csv, "omni.active_pr": "o/r#77"}, id="conv_parent")
    monkeypatch.setattr(_globals, "_conversation_store", _Store({"conv_parent": parent}))
    resolve = orchestration._resolve_active_pr
    assert resolve(parent) == "o/r#77"  # type: ignore[arg-type]
    child = _conv({}, parent_conversation_id="conv_parent")
    assert resolve(child) == "o/r#77"  # type: ignore[arg-type]
    assert resolve(_conv({"omni.pr": "o/r#5"})) == "o/r#5"  # type: ignore[arg-type]
    assert resolve(_conv({"omni.pr": long_csv})) == "o/r#79"  # type: ignore[arg-type]
    assert resolve(_conv()) == ""  # type: ignore[arg-type]


def test_active_pr_reaches_the_span_attributes(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_globals, "_conversation_store", _Store({}))
    conv = _conv({"omni.active_pr": "o/r#9", "omni.pr": "o/r#1,o/r#9"})
    attrs = orchestration._activity_span_attrs(conv, {})  # type: ignore[arg-type]
    assert attrs["omnigent.active_pr"] == "o/r#9"
    assert attrs["omnigent.pr"] == "o/r#1,o/r#9"


def test_a_bare_project_name_yields_to_an_ancestors_or_the_roots_owner_and_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _projects(monkeypatch)
    root = _conv({"omni.repo": "o/root"}, id="root")
    bare = _conv(id="bare", parent_conversation_id="root", project_id="p")
    labelled = _conv({"omni.repo": "o/parent"}, id="labelled", parent_conversation_id="root")
    monkeypatch.setattr(
        _globals, "_conversation_store", _Store({"root": root, "bare": bare, "l": labelled})
    )
    resolve = orchestration._resolve_repo
    assert resolve(_conv(parent_conversation_id="bare", project_id="p")) == "o/root"  # type: ignore[arg-type]
    assert resolve(_conv(parent_conversation_id="l", project_id="p")) == "o/parent"  # type: ignore[arg-type]
    # A guess from the project's other sessions doesn't outrank the parent's own repo.
    _host_worktree.learn_repo(host_id="h", workspace="/w", project_id="p", repo="o/guess")
    assert resolve(_conv(parent_conversation_id="l", project_id="p")) == "o/parent"  # type: ignore[arg-type]


def test_a_bare_name_stands_when_nothing_knows_owner_and_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _projects(monkeypatch)
    root = _conv(id="root", project_id="p")
    monkeypatch.setattr(_globals, "_conversation_store", _Store({"root": root}))
    child = _conv(parent_conversation_id="root", project_id="p")
    assert orchestration._resolve_repo(child) == "example-repo"  # type: ignore[arg-type]


@pytest.mark.parametrize("project_workspace", [None, "/remote/checkout"])
async def test_a_host_lookup_names_the_repo_of_later_sessions_before_their_own(
    monkeypatch: pytest.MonkeyPatch, project_workspace: str | None
) -> None:
    async def listing(**_: object) -> _host_worktree.WorktreeListResult:
        return _host_worktree.WorktreeListResult(worktrees=[], origin_url="git@github.com:o/r.git")

    monkeypatch.setattr(_host_worktree, "list_worktrees_with_metadata_on_host", listing)
    _projects(monkeypatch, workspace=project_workspace)
    first = _conv(host_id="h", workspace="/remote/checkout", project_id="p")
    monkeypatch.setattr(_globals, "_conversation_store", _Store({"conv_x": first}))
    await _host_worktree._record_workspace_repo(
        None,  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        _Store({"conv_x": first}),  # type: ignore[arg-type]
        "conv_x",
        "/remote/checkout",
    )
    resolve = orchestration._resolve_repo
    same_workspace = _conv(host_id="h", workspace="/remote/checkout")
    same_project = _conv(host_id="other", workspace="/elsewhere", project_id="p")
    assert resolve(same_workspace) == "o/r"  # type: ignore[arg-type]
    assert resolve(same_project) == "o/r"  # type: ignore[arg-type]
    # The same path on another host is another checkout.
    assert resolve(_conv(host_id="other", workspace="/remote/checkout")) == ""  # type: ignore[arg-type]


def test_an_origin_read_off_a_row_is_learned(monkeypatch: pytest.MonkeyPatch) -> None:
    _projects(monkeypatch)
    resolve = orchestration._resolve_repo
    seen = _conv({"omnigent.git.repo": "o/r"}, host_id="h", workspace="/w", project_id="p")
    assert resolve(seen) == "o/r"  # type: ignore[arg-type]
    assert resolve(_conv(project_id="p")) == "o/r"  # type: ignore[arg-type]


def test_a_project_seen_with_two_repos_is_not_guessed(monkeypatch: pytest.MonkeyPatch) -> None:
    _projects(monkeypatch)
    learn = _host_worktree.learn_repo
    learn(host_id="h", workspace="/a", project_id="p", repo="o/a")
    learn(host_id="h", workspace="/b", project_id="p", repo="o/b")
    learn(host_id="h", workspace="/a", project_id="p", repo="o/a")
    resolve = orchestration._resolve_repo
    assert resolve(_conv(project_id="p")) == "example-repo"  # type: ignore[arg-type]
    assert resolve(_conv(host_id="h", workspace="/b", project_id="p")) == "o/b"  # type: ignore[arg-type]


def test_a_workspace_that_lost_its_origin_is_forgotten() -> None:
    learn = _host_worktree.learn_repo
    learn(host_id="h", workspace="/w", project_id=None, repo="o/r")
    learn(host_id="h", workspace="/w", project_id=None, repo="")
    assert _host_worktree.learned_workspace_repo("h", "/w") == ""
