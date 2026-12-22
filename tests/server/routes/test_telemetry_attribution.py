"""Role, repo and active-PR attribution that telemetry reads off a session row."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from omnigent.runtime import _globals, usage_metrics
from omnigent.server.routes._sessions import orchestration
from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY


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
