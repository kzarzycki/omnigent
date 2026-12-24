"""``memory.py`` puts each process in its role and session."""

from __future__ import annotations

import runpy
from pathlib import Path

_SESSION = "a" * 32
_ZYGOTE = "python -P -m omnigent.runner._zygote"


def _proc(pid: int, ppid: int, cmdline: str, *, pgrp: int = 1, **env: str) -> dict:
    return {"pid": pid, "ppid": ppid, "pgrp": pgrp, "cmdline": cmdline, "env": env, "kb": 1}


def test_forks_bridge_and_terminal_are_attributed_to_their_session() -> None:
    classify = runpy.run_path(str(Path(__file__).with_name("memory.py")))["classify"]
    tmux = f"tmux -S /tmp/omnigent-terminal-x/tmux.sock attach {_SESSION}"
    procs = [
        _proc(10, 1, _ZYGOTE),
        # pids far above any live one, so no real process's open files are read.
        _proc(2**30, 10, _ZYGOTE, pgrp=2**30),
        _proc(2**30 + 1, 10, _ZYGOTE),
        _proc(30, 2**30 + 1, "python claude_cloud_acp.py", OMNIGENT_SESSION_ID=_SESSION),
        _proc(40, 1, tmux),
        _proc(41, 1, "tmux wait-for go", TMUX="/tmp/omnigent-terminal-x/tmux.sock,1,0"),
        _proc(50, 1, "sshd"),
    ]

    found = {p["pid"]: (p["role"], p["session"]) for p in classify(procs)}

    assert found == {
        10: ("runner-zygote", None),
        2**30: ("runner", None),
        2**30 + 1: ("harness-worker", _SESSION),
        30: ("bridge", _SESSION),
        40: ("terminal-tmux", _SESSION),
        41: ("terminal-attach", _SESSION),
    }
