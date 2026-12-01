"""The host runs the updater its owner configured, and only that."""

from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from omnigent.host.frames import (
    HostUpdateFrame,
    HostUpdateResultFrame,
    decode_host_frame,
    encode_host_frame,
)
from omnigent.host.self_update import (
    HOST_UPDATER_ENV_VAR,
    configured_updater_argv,
    run_updater,
)


def _updater(tmp_path: Path, body: str) -> Path:
    """Write an executable updater script that runs *body* under sh."""
    script = tmp_path / "update-host.sh"
    script.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return script


def test_update_frames_round_trip() -> None:
    """The request carries only a target; the result keeps exit status and tail."""
    request = HostUpdateFrame(request_id="u1", target="c25ddceb8")
    assert decode_host_frame(encode_host_frame(request)) == request
    result = HostUpdateResultFrame(
        request_id="u1", status="failed", exit_code=3, output_tail="boom", error="exit 3"
    )
    assert decode_host_frame(encode_host_frame(result)) == result


def test_update_result_decoder_ignores_garbled_fields() -> None:
    """A non-integer exit code or non-string tail never reaches the banner."""
    decoded = decode_host_frame(
        '{"kind": "host.update_result", "request_id": "u1", "status": "finished",'
        ' "exit_code": "0", "output_tail": 7}'
    )
    assert decoded == HostUpdateResultFrame(
        request_id="u1", status="finished", exit_code=None, output_tail="", error=None
    )


def test_no_updater_is_configured_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the variable (or with a blank or unparsable one) there is no updater."""
    monkeypatch.delenv(HOST_UPDATER_ENV_VAR, raising=False)
    assert configured_updater_argv() is None
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, "   ")
    assert configured_updater_argv() is None
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, "'unterminated")
    assert configured_updater_argv() is None


def test_updater_is_split_like_a_shell_word_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Arguments the owner wrote after the program stay arguments."""
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, "/bin/update --quiet 'my team'")
    assert configured_updater_argv() == ["/bin/update", "--quiet", "my team"]


async def test_updater_gets_the_target_and_its_exit_status_is_reported(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The updater receives the target as its last argument and in its environment."""
    script = _updater(tmp_path, 'echo "updating to $1 ($OMNIGENT_UPDATE_TARGET)"')
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, str(script))

    result = await run_updater(HostUpdateFrame(request_id="u1", target="c25ddceb8"))

    assert result == HostUpdateResultFrame(
        request_id="u1",
        status="finished",
        exit_code=0,
        output_tail="updating to c25ddceb8 (c25ddceb8)",
    )


async def test_updater_runs_in_its_own_session(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The updater is a session leader, so restarting this host does not kill it."""
    script = _updater(tmp_path, 'python3 -c "import os; print(os.getsid(0))"')
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, str(script))

    result = await run_updater(HostUpdateFrame(request_id="u-sid", target="c25ddceb8"))

    assert result.status == "finished"
    assert int(result.output_tail) != os.getsid(0)


async def test_updater_that_exits_without_updating_leaves_its_message(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Exit 0 with a "deferred" message is reported as finished, message intact."""
    script = _updater(tmp_path, 'echo "deferred: 1 session mid-turn" >&2')
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, str(script))

    result = await run_updater(HostUpdateFrame(request_id="u2", target="c25ddceb8"))

    assert result.status == "finished"
    assert result.exit_code == 0
    assert result.output_tail == "deferred: 1 session mid-turn"


async def test_failing_updater_reports_status_and_only_the_last_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A non-zero exit is a failure carrying its code and a bounded output tail."""
    script = _updater(
        tmp_path, "i=1; while [ $i -le 50 ]; do echo line$i; i=$((i+1)); done; exit 3"
    )
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, str(script))

    result = await run_updater(HostUpdateFrame(request_id="u3", target="c25ddceb8"))

    assert result.status == "failed"
    assert result.exit_code == 3
    assert result.error == "the updater exited with status 3"
    lines = result.output_tail.splitlines()
    assert lines[0] == "line31"
    assert lines[-1] == "line50"
    assert len(lines) == 20


@pytest.mark.parametrize("target", ["--evil", "a b", "$(id)", "../x", "", "a" * 65])
async def test_target_that_is_not_a_commit_is_refused_before_anything_runs(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, target: str
) -> None:
    """Nothing but a commit-like token becomes an argument of the updater."""
    marker = tmp_path / "ran"
    script = _updater(tmp_path, f"touch {marker}")
    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, str(script))

    result = await run_updater(HostUpdateFrame(request_id="u4", target=target))

    assert result.status == "failed"
    assert not marker.exists()


async def test_missing_updater_reports_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    """With no updater configured, or one that cannot start, the result says so."""
    monkeypatch.delenv(HOST_UPDATER_ENV_VAR, raising=False)
    result = await run_updater(HostUpdateFrame(request_id="u5", target="c25ddceb8"))
    assert result.status == "failed"
    assert "no updater" in (result.error or "")

    monkeypatch.setenv(HOST_UPDATER_ENV_VAR, "/nonexistent/updater")
    result = await run_updater(HostUpdateFrame(request_id="u6", target="c25ddceb8"))
    assert result.status == "failed"
    assert "could not start" in (result.error or "")
