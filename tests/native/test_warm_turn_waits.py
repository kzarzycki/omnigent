"""A pane that reacts at once costs a warm turn no fixed wait; a slow one keeps its guards.

Every sleep goes through a fake clock, so these count waits instead of timing them.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path
from types import SimpleNamespace

import pytest

from omnigent.harnesses.antigravity_native import bridge as agy_bridge
from omnigent.harnesses.claude_native import bridge as claude_bridge
from omnigent.native.pane_poll import pane_poll_steps

_RULE = "\u2500" * 40
_PROMPT = "summarize the failing build"
_NATIVE_SESSION = "11111111-2222-4333-8444-555555555555"


@dataclass
class _Clock:
    """Stands in for the bridge module's ``time``; sleeping only advances it."""

    now: float = 1000.0
    sleeps: list[float] = field(default_factory=list)

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _claude_pane(draft: str = "", above: str = "") -> str:
    return f"{above}\n{_RULE}\n\u276f {draft}\n{_RULE}\n  ? for shortcuts\n"


@dataclass
class _ClaudePane:
    """Claude Code's input box behind a fake tmux; *lag* captures pass before it reacts."""

    transcript: Path
    lag: int = 0
    swallow_enters: int = 0
    enters: int = 0
    pane: str = _claude_pane()
    _pending: list[str] = field(default_factory=list)

    def tmux(self, _socket: str, *args: str, **_kwargs: object) -> None:
        if args[0] == "paste-buffer":
            self._pending = [self.pane] * self.lag + [_claude_pane(_PROMPT)]
        elif args[-1] == "Enter":
            self.enters += 1
            if self.enters > self.swallow_enters:
                echoed = _claude_pane(above=f"\u276f {_PROMPT}")
                self._pending = [self.pane] * self.lag + [echoed]
                self._record()

    def capture(self, *_args: object, **_kwargs: object) -> str:
        if self._pending:
            self.pane = self._pending.pop(0)
        return self.pane

    def _record(self) -> None:
        record = {
            "type": "user",
            "sessionId": _NATIVE_SESSION,
            "isSidechain": False,
            "promptSource": "typed",
            "message": {"role": "user", "content": _PROMPT},
        }
        with self.transcript.open("a") as handle:
            handle.write(json.dumps(record) + "\n")


@pytest.fixture()
def claude(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_ClaudePane, _Clock]:
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    transcript = tmp_path / "native.jsonl"
    transcript.write_text('{"type":"system","content":"prefix"}\n')
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "/tmp/ex/tmux.sock", "tmux_target": "main"})
    )
    pane, clock = _ClaudePane(transcript), _Clock()
    monkeypatch.setattr(claude_bridge, "time", clock)
    monkeypatch.setattr(claude_bridge, "_run_tmux", pane.tmux)
    monkeypatch.setattr(claude_bridge, "_capture_pane", pane.capture)
    monkeypatch.setattr(claude_bridge, "read_transcript_path", lambda _dir: transcript)
    monkeypatch.setattr(claude_bridge, "read_claude_session_id", lambda _dir: _NATIVE_SESSION)
    return pane, clock


def test_a_claude_turn_never_sleeps_when_the_pane_keeps_up(
    claude: tuple[_ClaudePane, _Clock], tmp_path: Path
) -> None:
    pane, clock = claude
    claude_bridge.inject_user_message(tmp_path / "bridge", content=_PROMPT)
    assert clock.sleeps == []
    assert pane.enters == 1


def test_a_slow_claude_pane_is_waited_for_and_sent_one_enter(
    claude: tuple[_ClaudePane, _Clock], tmp_path: Path
) -> None:
    pane, clock = claude
    pane.lag = 3
    claude_bridge.inject_user_message(tmp_path / "bridge", content=_PROMPT)
    assert clock.sleeps and max(clock.sleeps) <= claude_bridge._CLAUDE_READY_POLL_INTERVAL_S
    assert pane.enters == 1


def test_a_swallowed_claude_enter_is_resent_no_sooner_than_before(
    claude: tuple[_ClaudePane, _Clock], tmp_path: Path
) -> None:
    pane, clock = claude
    pane.swallow_enters = 1
    claude_bridge.inject_user_message(tmp_path / "bridge", content=_PROMPT)
    assert pane.enters == 2
    assert sum(clock.sleeps) >= claude_bridge._SUBMIT_RETRY_INTERVAL_S


def test_a_claude_prompt_shown_before_the_enter_stops_it(
    claude: tuple[_ClaudePane, _Clock], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The question is checked after the draft shows, so the shorter wait never submits to one."""
    pane, _clock = claude
    asked = iter([False, True])
    monkeypatch.setattr(claude_bridge, "has_pending_user_prompt", lambda _dir: next(asked))
    with pytest.raises(claude_bridge.ClaudeUserPromptPending):
        claude_bridge.inject_user_message(tmp_path / "bridge", content=_PROMPT)
    assert pane.enters == 0


@pytest.mark.parametrize("draft_returns", [True, False])
def test_one_boxless_claude_frame_does_not_prove_the_submit(
    monkeypatch: pytest.MonkeyPatch, draft_returns: bool
) -> None:
    """A half-drawn frame has no input box; the draft can still be in the next one."""
    clock = _Clock()
    settled = _claude_pane(_PROMPT) if draft_returns else "torn"
    frames = iter(["torn", settled])
    monkeypatch.setattr(claude_bridge, "time", clock)
    monkeypatch.setattr(claude_bridge, "_run_tmux", lambda *_a, **_k: None)
    monkeypatch.setattr(claude_bridge, "_capture_pane", lambda *_a: next(frames, settled))
    accepted = claude_bridge._verify_submit_accepted(
        "socket", "main", needle=_PROMPT, what="submitted message"
    )
    assert accepted is not draft_returns


def test_an_unseen_claude_draft_keeps_the_settle_pause(
    claude: tuple[_ClaudePane, _Clock], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No rendered draft, no proof the paste landed: the pause before Enter stays."""
    pane, clock = claude
    monkeypatch.setattr(
        claude_bridge,
        "_paste_and_await_draft",
        lambda *_a, **_k: (False, _claude_pane("something else"), 1, 0, clock.now),
    )
    claude_bridge.inject_user_message(tmp_path / "bridge", content=_PROMPT)
    assert clock.sleeps[0] == claude_bridge._PASTE_SETTLE_S
    assert pane.enters == 1


def _agy_pane(draft: str = "", footer: str = "? for shortcuts") -> str:
    return f"{_RULE}\n> {draft}\n{_RULE}\n{footer}\n"


@dataclass
class _AgyPane:
    """agy's composer behind a fake tmux; *lag* captures pass before it reacts."""

    lag: int = 0
    renders: bool = True
    keys: list[str] = field(default_factory=list)
    pane: str = _agy_pane()
    _pending: list[str] = field(default_factory=list)

    def tmux(self, _socket: str, *args: str) -> None:
        if args[0] == "paste-buffer" and self.renders:
            footer = "esc to cancel" if "esc to cancel" in self.pane else "? for shortcuts"
            self._pending = [self.pane] * self.lag + [_agy_pane(_PROMPT, footer)]
        elif args[0] == "send-keys":
            self.keys.append(args[-1])
            if args[-1] in ("Enter", "M-m"):
                self._pending = [self.pane] * self.lag + [_agy_pane(footer="esc to cancel")]

    def capture(self, *_args: object) -> str:
        if self._pending:
            self.pane = self._pending.pop(0)
        return self.pane


@pytest.fixture()
def agy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_AgyPane, _Clock]:
    agy_bridge.write_tmux_target(
        tmp_path, socket_path=Path("/tmp/ex/tmux.sock"), tmux_target="main"
    )
    pane, clock = _AgyPane(), _Clock()
    monkeypatch.setattr(agy_bridge, "time", clock)
    monkeypatch.setattr(agy_bridge, "_run_tmux", pane.tmux)
    monkeypatch.setattr(agy_bridge, "_capture_pane", pane.capture)
    monkeypatch.setattr(agy_bridge, "_session_alive", lambda *_a: True)
    monkeypatch.setattr(agy_bridge, "_pane_in_mode", lambda *_a: False)
    return pane, clock


def test_an_agy_turn_never_sleeps_when_the_pane_keeps_up(
    agy: tuple[_AgyPane, _Clock], tmp_path: Path
) -> None:
    pane, clock = agy
    agy_bridge.inject_user_message_via_tui(tmp_path, content=_PROMPT)
    assert clock.sleeps == []
    assert pane.keys == ["Enter"]


def test_a_slow_agy_pane_is_waited_for_and_sent_one_enter(
    agy: tuple[_AgyPane, _Clock], tmp_path: Path
) -> None:
    pane, clock = agy
    pane.lag = 3
    agy_bridge.inject_user_message_via_tui(tmp_path, content=_PROMPT)
    assert clock.sleeps and max(clock.sleeps) <= agy_bridge._TMUX_POLL_INTERVAL_S
    assert pane.keys == ["Enter"]


def test_an_unrendered_agy_steer_keeps_the_settle_pause(
    agy: tuple[_AgyPane, _Clock], tmp_path: Path
) -> None:
    """A steer into a running turn may never show its draft, so its paste gets the pause."""
    pane, clock = agy
    pane.renders = False
    pane.pane = _agy_pane(footer="esc to cancel")
    agy_bridge.inject_user_message_via_tui(tmp_path, content=_PROMPT)
    assert clock.sleeps[-1] == agy_bridge._PASTE_SETTLE_S
    assert pane.keys == ["M-m"]


def test_an_agy_draft_that_never_renders_is_still_refused(
    agy: tuple[_AgyPane, _Clock], tmp_path: Path
) -> None:
    pane, _clock = agy
    pane.renders = False
    with pytest.raises(RuntimeError, match="did not render"):
        agy_bridge.inject_user_message_via_tui(tmp_path, content=_PROMPT)
    assert pane.keys == []


@pytest.mark.parametrize("draft_returns", [True, False])
def test_one_composerless_agy_frame_does_not_prove_the_submit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, draft_returns: bool
) -> None:
    clock = _Clock()
    drafted = _agy_pane(_PROMPT)
    settled = drafted if draft_returns else "torn"
    # The mid-turn check and the pre-Enter capture come first.
    frames: Iterator[str] = iter([drafted, drafted, "torn", settled])
    monkeypatch.setattr(agy_bridge, "time", clock)
    monkeypatch.setattr(agy_bridge, "_run_tmux", lambda *_a: None)
    monkeypatch.setattr(agy_bridge, "_session_alive", lambda *_a: True)
    monkeypatch.setattr(agy_bridge, "_capture_pane", lambda *_a: next(frames, settled))
    submit = SimpleNamespace(needle=_PROMPT, baseline_region="> ", draft_seen=True)
    if draft_returns:
        with pytest.raises(RuntimeError, match="did not accept"):
            agy_bridge._submit_and_verify(tmp_path, "socket", "main", **vars(submit))
    else:
        agy_bridge._submit_and_verify(tmp_path, "socket", "main", **vars(submit))


def test_poll_steps_start_short_and_stop_at_the_cap() -> None:
    assert list(islice(pane_poll_steps(0.15), 6)) == [0.01, 0.02, 0.04, 0.08, 0.15, 0.15]
    assert list(islice(pane_poll_steps(0.001), 2)) == [0.001, 0.001]
