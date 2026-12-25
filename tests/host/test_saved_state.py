"""The host answers whether a workspace holds unsaved work with Git's own exit status."""

from __future__ import annotations

from pathlib import Path

import pytest

from omnigent.host.connect import HostProcess
from omnigent.host.frames import HostFsRequestFrame, HostFsResultFrame, decode_host_frame
from omnigent.host.identity import HostIdentity


async def test_the_orphan_reaper_waits_for_the_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stolen exit status reads as success, which could report unsaved work as saved."""
    host = HostProcess(
        identity=HostIdentity(host_id="host_test", name="test"), server_url="http://localhost:1"
    )
    paused: list[bool] = []
    sent: list[object] = []

    async def read(_root: Path) -> dict[str, object]:
        paused.append(host._owned_subprocess_ops > 0)
        return {"dirty": False, "unpushed": False}

    async def send(_ws: object, payload: str) -> None:
        sent.append(decode_host_frame(payload))

    monkeypatch.setattr("omnigent.host.workspace_git.saved_state.read_saved_state", read)
    monkeypatch.setattr(host, "_send_text", send)
    await host._dispatch_host_frame(
        None,  # type: ignore[arg-type]
        HostFsRequestFrame(
            request_id="saved", op="saved_state", workspace=str(tmp_path), session_id="s"
        ),
    )
    assert paused == [True]
    [reply] = sent
    assert isinstance(reply, HostFsResultFrame)
    assert reply.payload == {"dirty": False, "unpushed": False}
