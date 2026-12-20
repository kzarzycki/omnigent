"""Tests for the minimum host build: banner notice and launch refusal."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi import HTTPException

from omnigent.entities import Conversation
from omnigent.host.frames import HostHelloFrame
from omnigent.host_capabilities import HostPlacement
from omnigent.server.routes._host_launch import resolve_host_launch
from omnigent.server.routes._host_min_build import (
    MIN_HOST_VERSION_ENV,
    MIN_HOST_VERSION_FROM_ENV,
    configured_min_host_build,
    min_build_notice,
    require_minimum_host_build,
)
from omnigent.server.routes.hosts import _host_update
from omnigent.stores.host_store import now_epoch

_UPDATE_COMMAND_ENV = "OMNIGENT_DEPLOY_UPDATE_COMMAND"
_COMMIT_ENV = "OMNIGENT_DEPLOY_COMMIT"
_BEFORE = datetime(2026, 12, 14, 23, 59, tzinfo=UTC)
_AFTER = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)


def _hello(version: str = "0.19.0", name: str = "old-laptop") -> HostHelloFrame:
    return HostHelloFrame(version=version, frame_protocol_version=1, name=name)


@dataclass
class _Conn:
    hello: HostHelloFrame
    closed: bool = False


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        MIN_HOST_VERSION_ENV,
        MIN_HOST_VERSION_FROM_ENV,
        _UPDATE_COMMAND_ENV,
        _COMMIT_ENV,
    ):
        monkeypatch.delenv(name, raising=False)


def _configure(
    monkeypatch: pytest.MonkeyPatch,
    minimum: str = "0.20.0",
    from_date: str | None = "2026-12-15",
    command: str | None = "omnigent update",
) -> None:
    monkeypatch.setenv(MIN_HOST_VERSION_ENV, minimum)
    for name, value in ((MIN_HOST_VERSION_FROM_ENV, from_date), (_UPDATE_COMMAND_ENV, command)):
        if value is not None:
            monkeypatch.setenv(name, value)


class TestRequireMinimumHostBuild:
    def test_no_minimum_configured_allows_any_host(self) -> None:
        require_minimum_host_build(_Conn(_hello("0.1.0")), _AFTER)  # type: ignore[arg-type]

    def test_before_the_date_old_host_launches(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch)
        require_minimum_host_build(_Conn(_hello()), _BEFORE)  # type: ignore[arg-type]

    def test_from_the_date_old_host_is_refused_with_the_update_command(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch)
        with pytest.raises(HTTPException) as exc:
            require_minimum_host_build(_Conn(_hello()), _AFTER)  # type: ignore[arg-type]
        assert exc.value.status_code == 409
        detail = str(exc.value.detail)
        assert "old-laptop" in detail
        assert "0.19.0" in detail
        assert "0.20.0" in detail
        assert "`omnigent update`" in detail
        assert "already running" in detail

    def test_refusal_without_a_deploy_command_still_says_to_update(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, command=None)
        with pytest.raises(HTTPException) as exc:
            require_minimum_host_build(_Conn(_hello()), _AFTER)  # type: ignore[arg-type]
        assert "update omnigent on it" in str(exc.value.detail)

    @pytest.mark.parametrize("version", ["0.20.0", "0.20.1", "0.21.0rc1", "1.0.0"])
    def test_current_host_launches_after_the_date(
        self, monkeypatch: pytest.MonkeyPatch, version: str
    ) -> None:
        _configure(monkeypatch)
        require_minimum_host_build(_Conn(_hello(version)), _AFTER)  # type: ignore[arg-type]

    def test_prerelease_of_an_old_version_is_below(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch)
        with pytest.raises(HTTPException):
            require_minimum_host_build(_Conn(_hello("0.19.0rc1")), _AFTER)  # type: ignore[arg-type]

    def test_unparseable_host_version_stays_permissive(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch)
        require_minimum_host_build(_Conn(_hello("not-a-version")), _AFTER)  # type: ignore[arg-type]

    def test_no_date_means_enforced_now(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch, from_date=None)
        with pytest.raises(HTTPException):
            require_minimum_host_build(_Conn(_hello()), _BEFORE)  # type: ignore[arg-type]

    def test_refusal_leaves_the_connection_and_its_sessions_alone(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # The check only reads the hello: a running session on the host has nothing
        # to be stopped by, and the tunnel stays up.
        _configure(monkeypatch, from_date=None)
        conn = _Conn(_hello())
        with pytest.raises(HTTPException):
            require_minimum_host_build(conn, _AFTER)  # type: ignore[arg-type]
        assert conn.closed is False


class TestConfiguration:
    def test_unset(self) -> None:
        assert configured_min_host_build() is None

    def test_malformed_version_is_ignored(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch, minimum="latest")
        assert configured_min_host_build() is None

    def test_malformed_date_disables_rather_than_enforcing_now(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="next tuesday")
        assert configured_min_host_build() is None

    def test_datetime_with_offset(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch, from_date="2026-12-15T09:00:00+01:00")
        policy = configured_min_host_build()
        assert policy is not None
        assert not policy.enforced(datetime(2026, 12, 15, 7, 59, tzinfo=UTC))
        assert policy.enforced(datetime(2026, 12, 15, 8, 0, tzinfo=UTC))


class TestBannerNotice:
    def test_before_the_date_banner_carries_the_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch)
        notice = min_build_notice(_hello(), _BEFORE)
        assert notice == {
            "minimum": "0.20.0",
            "required_from": "2026-12-15T00:00:00+00:00",
            "required": False,
        }

    def test_after_the_date_banner_says_required(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch)
        notice = min_build_notice(_hello(), _AFTER)
        assert notice is not None
        assert notice["required"] is True

    def test_current_host_has_no_notice(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _configure(monkeypatch)
        assert min_build_notice(_hello("0.20.0"), _BEFORE) is None

    def test_host_update_reports_the_minimum_without_a_deploy_commit(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="2999-01-01")
        update = _host_update(_hello())
        assert update is not None
        assert update["current"] == "0.19.0"
        assert update["target"] == "0.20.0"
        assert update["command"] == "omnigent update"
        assert update["minimum"] == "0.20.0"
        assert update["required_from"] == "2999-01-01T00:00:00+00:00"
        assert update["required"] is False

    def test_host_update_release_only_lists_changes_up_to_the_minimum(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        _configure(monkeypatch, from_date="2999-01-01")
        changelog = tmp_path / "changelog.json"
        changelog.write_text(
            json.dumps(
                {
                    "releases": [
                        {"version": "0.21.0", "changes": ["feat: future"]},
                        {"version": "0.20.0", "changes": ["feat: now", "chore: x"]},
                        {"version": "0.19.0", "changes": ["fix: had it"]},
                    ]
                }
            )
        )
        monkeypatch.setenv("OMNIGENT_DEPLOY_CHANGELOG", str(changelog))
        update = _host_update(_hello())
        assert update is not None
        assert update["changes"] == {"features": ["now"], "fixes": []}

    def test_host_update_adds_the_minimum_to_a_commit_update(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="2999-01-01")
        monkeypatch.setenv(_COMMIT_ENV, "c25ddceb8aaaa")
        update = _host_update(_hello())
        assert update is not None
        assert update["target"] == "c25ddceb8"
        assert update["required_from"] == "2999-01-01T00:00:00+00:00"

    def test_host_update_unchanged_without_a_minimum(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv(_COMMIT_ENV, "c25ddceb8aaaa")
        assert _host_update(_hello()) == {
            "current": "0.19.0 (unknown commit)",
            "target": "c25ddceb8",
            "command": None,
            "current_label": "0.19.0 (unknown commit)",
            "target_label": "c25ddceb8",
            "can_update": False,
            "keeps_runners": False,
            "progress": None,
        }


@dataclass
class _Host:
    host_id: str = "host_1"
    name: str = "old-laptop"
    user_id: str = "alice"
    status: str = "online"
    updated_at: int = field(default_factory=now_epoch)


@dataclass
class _HostStore:
    host: _Host

    def get_host(self, host_id: str) -> _Host | None:
        return self.host if host_id == self.host.host_id else None


@dataclass
class _Registry:
    conn: _Conn

    def get(self, host_id: str) -> _Conn | None:
        return self.conn

    def host_placement(self, host_id: str) -> HostPlacement:
        return HostPlacement()


class _ConvStore:
    def get_conversation(self, conversation_id: str) -> Conversation | None:
        return Conversation(
            id=conversation_id, created_at=1, updated_at=1, root_conversation_id=conversation_id
        )


def _launch(conn: _Conn) -> object:
    return resolve_host_launch(
        user_id="alice",
        host_id="host_1",
        session_id="s1",
        host_store=_HostStore(_Host()),  # type: ignore[arg-type]
        host_registry=_Registry(conn),  # type: ignore[arg-type]
        conversation_store=_ConvStore(),  # type: ignore[arg-type]
        permission_store=None,
    )


class TestLaunchPath:
    def test_launch_on_old_host_is_refused_once_enforced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="2000-01-01")
        with pytest.raises(HTTPException) as exc:
            _launch(_Conn(_hello()))
        assert exc.value.status_code == 409
        assert "omnigent update" in str(exc.value.detail)

    def test_launch_on_current_host_works_once_enforced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="2000-01-01")
        assert _launch(_Conn(_hello("0.20.0"))) is not None

    def test_launch_on_old_host_works_before_the_date(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _configure(monkeypatch, from_date="2999-01-01")
        assert _launch(_Conn(_hello())) is not None


def test_host_update_labels_builds_with_release_versions_from_the_changelog(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Tagged commits get their version as label; an untagged one keeps its short hash."""
    changelog = tmp_path / "changelog.json"
    changelog.write_text(
        json.dumps(
            {
                "commits": [
                    {"sha": "42a91b8015a0", "title": "fix: b", "version": "v0.24.0-mine.80"},
                    {"sha": "64ed30813bbb", "title": "fix: a"},
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIGENT_DEPLOY_CHANGELOG", str(changelog))
    monkeypatch.setenv(_COMMIT_ENV, "42a91b8015a0")
    hello = HostHelloFrame(
        version="0.24.0.dev0", frame_protocol_version=1, name="laptop", commit="64ed30813bbb"
    )
    update = _host_update(hello)
    assert update is not None
    assert (update["current"], update["target"]) == ("64ed30813", "42a91b801")
    assert (update["current_label"], update["target_label"]) == (
        "64ed30813",
        "v0.24.0-mine.80",
    )
    # A tagged host, behind the deploy commit.
    tagged = HostHelloFrame(
        version="0.24.0.dev0", frame_protocol_version=1, name="laptop", commit="42a91b8015a0"
    )
    monkeypatch.setenv(_COMMIT_ENV, "64ed30813bbb")
    update = _host_update(tagged)
    assert update is not None
    assert update["current_label"] == "v0.24.0-mine.80"
    assert update["current"] == "42a91b801"


@pytest.mark.parametrize("deploy_commit", [None, "42a91b8015a0"])
def test_minimum_notice_labels_a_tagged_host_with_its_release_version(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, deploy_commit: str | None
) -> None:
    """Below the minimum version, with or without a deploy commit, a tagged host keeps its tag."""
    changelog = tmp_path / "changelog.json"
    changelog.write_text(
        json.dumps(
            {"commits": [{"sha": "42a91b8015a0", "title": "fix: a", "version": "v0.24.0-mine.80"}]}
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIGENT_DEPLOY_CHANGELOG", str(changelog))
    monkeypatch.setenv(MIN_HOST_VERSION_ENV, "0.25.0")
    if deploy_commit:
        monkeypatch.setenv(_COMMIT_ENV, deploy_commit)
    hello = HostHelloFrame(
        version="0.24.0.dev0", frame_protocol_version=1, name="laptop", commit="42a91b8015a0"
    )
    update = _host_update(hello)
    assert update is not None
    assert update["current"] == "0.24.0.dev0"
    assert update["current_label"] == "v0.24.0-mine.80"
