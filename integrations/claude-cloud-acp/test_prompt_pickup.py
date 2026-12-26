"""A prompt Omnigent sends again after a bridge died is mirrored from its start, not posted again.

Each bridge here is a fresh ``Session`` over the same state file and the same fake cloud log.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp_pickup", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp_pickup"] = bridge
_spec.loader.exec_module(bridge)

_REPLAY = "Conversation so far:\nuser: {first}\nassistant: {marker}\n\nuser-less\n\n{tail}{latest}"


class Cloud:
    """The cloud's side: one event log per session, and what the bridges posted."""

    def __init__(self) -> None:
        self.logs: dict[str, list[dict]] = {}
        self.created: list[str] = []
        self.sent: list[dict] = []
        self.changed = threading.Condition()
        self.after_post: Callable[[], None] = lambda: None

    def hear(self, message: dict) -> None:
        self.sent.append(message)
        if acp_id := (message.get("params") or {}).get("sessionId"):
            bridge._last_sent[acp_id] = time.monotonic()  # or its keepalive never rests

    def add(self, cloud_id: str, payload: dict, source: str = "worker") -> int:
        with self.changed:
            log = self.logs.setdefault(cloud_id, [])
            log.append({"sequence_num": len(log) + 1, "source": source, "payload": payload})
            self.changed.notify_all()
            return len(log)

    def create(self, text: str, *_: object, **__: object) -> str:
        cloud_id = f"cse_{len(self.created):020d}"
        self.created.append(text)
        self.message(cloud_id, text)
        self.after_post()
        return cloud_id

    def message(self, cloud_id: str, text: str) -> tuple[int, bool]:
        number = self.add(cloud_id, {"type": "user", "message": {"content": text}}, "client")
        return number, False

    def post(self, cloud_id: str, text: str) -> tuple[int, bool]:
        posted = self.message(cloud_id, text)
        self.after_post()
        return posted

    def say(self, cloud_id: str, text: str, tokens: int = 0) -> None:
        message = {"id": f"m{len(self.logs[cloud_id])}", "usage": {"input_tokens": tokens}}
        message["content"] = [{"type": "text", "text": text}]
        self.add(cloud_id, {"type": "assistant", "message": message})

    def end(self, cloud_id: str, tokens: int = 0, **result: object) -> None:
        self.add(cloud_id, {"type": "result", "usage": {"input_tokens": tokens}, **result})

    def stream(self, cloud_id: str, after: int) -> Iterator[dict]:
        while True:
            with self.changed:
                while len(self.logs[cloud_id]) <= after:
                    self.changed.wait()
                event = self.logs[cloud_id][after]
            after += 1
            yield event

    def posts(self, cloud_id: str) -> list[str]:
        return [
            event["payload"]["message"]["content"]
            for event in self.logs[cloud_id]
            if event["source"] == "client" and event["payload"]["type"] == "user"
        ]


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[Cloud]:
    fake = Cloud()
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "state" / "sessions.json")
    monkeypatch.setattr(bridge, "_posting_file", None)
    monkeypatch.setattr(bridge, "send", fake.hear)
    monkeypatch.setattr(bridge, "create_cloud_session", fake.create)
    monkeypatch.setattr(bridge, "send_message", fake.post)
    monkeypatch.setattr(bridge, "stream_events", fake.stream)
    monkeypatch.setattr(bridge, "fetch_events", lambda s, _: (list(fake.logs[s]), None))
    monkeypatch.setattr(bridge, "interrupt", lambda s: fake.end(s))
    bridge.SESSIONS.clear()
    bridge._let_go.clear()
    bridge._leaving = False
    yield fake
    for session in bridge.SESSIONS.values():
        session.detached.set()
    bridge.SESSIONS.clear()


class Turn:
    """One ``session/prompt``, and what the bridge sent about it."""

    def __init__(
        self, cloud: Cloud, acp_id: str, text: str, item: str | None, conversation: str = ""
    ) -> None:
        if acp_id not in bridge.SESSIONS:
            bridge.SESSIONS[acp_id] = bridge.Session("/repo", acp_id)
        self._cloud, self._acp_id, self._from = cloud, acp_id, len(cloud.sent)
        meta = {"ai.omnigent/inputItemId": item, "ai.omnigent/sessionId": conversation or None}
        params = {"sessionId": acp_id, "prompt": [{"type": "text", "text": text}], "_meta": meta}
        message = {"id": acp_id, "params": params}
        self.thread = threading.Thread(target=bridge.handle_prompt, args=(message,), daemon=True)
        self.thread.start()

    @property
    def _messages(self) -> list[dict]:
        sent = self._cloud.sent[self._from :]
        return [
            m for m in sent if self._acp_id in (m.get("id"), m.get("params", {}).get("sessionId"))
        ]

    @property
    def text(self) -> str:
        updates = [m["params"]["update"] for m in self._messages if "params" in m]
        return "".join(
            u["content"]["text"]
            for u in updates
            if u.get("sessionUpdate") == "agent_message_chunk"
        )

    def shows(self, text: str) -> None:
        _until(lambda: self.text.endswith(text), lambda: self.text)

    def answer(self) -> dict:
        self.thread.join(10)
        assert not self.thread.is_alive(), self.text
        (answer,) = [m for m in self._messages if "id" in m]
        return answer


def _until(done: Callable[[], object], why: Callable[[], object] = lambda: "") -> None:
    deadline = time.monotonic() + 10
    while not done():
        assert time.monotonic() < deadline, why()
        time.sleep(0.005)


def _dies(*acp_ids: str) -> None:
    """The bridge holding these is gone: nothing it knew but the state file is left."""
    for acp_id in acp_ids:
        bridge.SESSIONS.pop(acp_id).detached.set()


def _marker(cloud_id: str) -> str:
    return f"{bridge.MARKER}{cloud_id}\n\n"


def _replay(cloud_id: str, latest: str) -> str:
    return _REPLAY.format(
        first="go", marker=_marker(cloud_id), tail=bridge.REPLAY_TAIL, latest=latest
    )


def test_a_first_turn_is_picked_up_from_its_start_by_the_next_bridge(cloud: Cloud) -> None:
    first = Turn(cloud, "a", "go", "item-1")
    first.shows("\n\n")
    (cloud_id,) = cloud.logs
    cloud.say(cloud_id, "one ", 100)
    first.shows("one ")
    _dies("a")
    cloud.say(cloud_id, "two ", 50)

    again = Turn(cloud, "b", "go", "item-1")

    again.shows("two ")
    cloud.end(cloud_id, 150)
    answer = again.answer()["result"]
    assert again.text == f"{_marker(cloud_id)}one two "
    assert answer["stopReason"] == "end_turn" and answer["usage"]["inputTokens"] == 150
    assert cloud.created == ["go"] and cloud.posts(cloud_id) == ["go"]


@pytest.mark.parametrize("delivered", [False, True])
def test_a_first_turn_recorded_without_its_session_is_picked_up(
    cloud: Cloud, delivered: bool
) -> None:
    """An older Omnigent named no session, and a prompt of the server's own has no item id."""
    Turn(cloud, "a", "go", None).shows("\n\n")
    (cloud_id,) = cloud.logs
    _dies("a")
    cloud.say(cloud_id, "one ")
    cloud.end(cloud_id)
    if delivered:
        bridge.remember(f"seen:{cloud_id}", str(len(cloud.logs[cloud_id])))
    replay = f"{bridge.REPLAY_HEAD}go\n\n{bridge.REPLAY_TAIL}continue"

    again = Turn(cloud, "b", replay, None, "conv_a")

    if delivered:  # its transcript would name it, so this is another session that starts alike
        _until(lambda: len(cloud.created) == 2)
        assert cloud.posts(cloud_id) == ["go"]
    else:
        _until(lambda: len(cloud.posts(cloud_id)) == 2)
        assert cloud.created == ["go"] and cloud.posts(cloud_id) == ["go", "continue"]
        again.shows("one ")
    cloud.end(list(cloud.logs)[-1])
    assert "result" in again.answer()


@pytest.mark.parametrize("named", [True, False])
def test_a_first_turn_that_came_after_other_messages_is_picked_up(
    cloud: Cloud, named: bool
) -> None:
    """A model picked before the first message is a message too, the same in each session."""
    picked = f"{bridge.REPLAY_HEAD}[System: model changed to opus]"
    for conversation, text in (("conv_a", "go"), ("conv_b", "go elsewhere")):
        prompt = f"{picked}\n\n{bridge.REPLAY_TAIL}{text}"
        Turn(cloud, conversation, prompt, None, conversation if named else "").shows("\n\n")
    first, second = cloud.logs
    _dies("conv_a", "conv_b")

    replay = f"{picked}\nuser: go\nuser: a lost one\n\n{bridge.REPLAY_TAIL}continue"
    again = Turn(cloud, "a-again", replay, None, "conv_a")

    cloud.say(first, "one ")
    again.shows("one ")
    cloud.end(first)
    _until(lambda: len(cloud.posts(first)) == 2)
    cloud.end(first)
    assert "result" in again.answer()
    assert list(cloud.logs) == [first, second] and len(cloud.posts(second)) == 1


def _finished_first_turn(cloud: Cloud, acp_id: str = "a") -> str:
    turn = Turn(cloud, acp_id, "go", "item-1")
    turn.shows("\n\n")
    cloud_id = list(cloud.logs)[-1]
    cloud.say(cloud_id, "first", 100)
    cloud.end(cloud_id, 100)
    turn.answer()
    _until(lambda: bridge.recall().get(f"seen:{cloud_id}") not in (None, "0"))
    return cloud_id


@pytest.mark.parametrize("over", [True, False])
def test_a_later_turn_is_picked_up_without_a_second_marker(cloud: Cloud, over: bool) -> None:
    cloud_id = _finished_first_turn(cloud)
    turn = Turn(cloud, "a", "more", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    cloud.say(cloud_id, "one ", 40)
    turn.shows("one ")
    _dies("a")
    if over:
        cloud.end(cloud_id, 140)

    again = Turn(cloud, "b", _replay(cloud_id, "more"), "item-2")

    again.shows("one ")
    if not over:
        cloud.end(cloud_id, 140)
    assert again.answer()["result"]["usage"]["inputTokens"] == 40
    assert again.text == turn.text == "one "
    assert cloud.posts(cloud_id) == ["go", "more"]


def test_usage_a_dying_bridge_already_booked_is_reported_again(cloud: Cloud) -> None:
    """Its answer never reached Omnigent, which counts what the picked-up turn reports."""
    cloud_id = _finished_first_turn(cloud)
    turn = Turn(cloud, "a", "more", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    cloud.end(cloud_id, 130)
    assert turn.answer()["result"]["usage"]["inputTokens"] == 30
    _until(lambda: bridge.recall()[f"seen:{cloud_id}"] == str(len(cloud.logs[cloud_id])))
    _dies("a")

    again = Turn(cloud, "b", _replay(cloud_id, "more"), "item-2")

    assert again.answer()["result"]["usage"]["inputTokens"] == 30
    assert cloud.posts(cloud_id) == ["go", "more"]


def test_the_same_words_in_a_new_message_are_posted(cloud: Cloud) -> None:
    cloud_id = _finished_first_turn(cloud)
    for text, item in ((_replay(cloud_id, "go"), "item-2"), ("go", "item-3")):
        posts = len(cloud.posts(cloud_id))
        turn = Turn(cloud, "b", text, item)
        _until(lambda posts=posts: len(cloud.posts(cloud_id)) == posts + 1)
        cloud.end(cloud_id)
        turn.answer()
    assert cloud.posts(cloud_id) == ["go", "go", "go"]


def test_a_continued_turn_is_picked_up_from_its_own_message(cloud: Cloud) -> None:
    first = Turn(cloud, "a", "go", "item-1")
    first.shows("\n\n")
    (cloud_id,) = cloud.logs
    cloud.say(cloud_id, "one ")
    cloud.message(cloud_id, bridge.CONTINUE_PROMPT)  # as after the sandbox cut the turn off
    cloud.say(cloud_id, "two")
    first.shows("two")
    _dies("a")
    again = Turn(cloud, "b", "go", "item-1")
    cloud.end(cloud_id)
    again.answer()
    assert again.text == first.text == f"{_marker(cloud_id)}one two"


@pytest.mark.parametrize("stage", ["behind", "posted", "answered"])
def test_a_prompt_that_showed_an_earlier_turn_first_shows_both_again(
    cloud: Cloud, stage: str
) -> None:
    turn = Turn(cloud, "a", "go", "item-1")
    turn.shows("\n\n")
    (cloud_id,) = cloud.logs
    _dies("a")
    cloud.say(cloud_id, "earlier ")

    first = Turn(cloud, "b", f"{_marker(cloud_id)}next", "item-2")  # a person did not wait
    first.shows("earlier ")
    if stage != "behind":
        cloud.end(cloud_id)
        _until(lambda: len(cloud.posts(cloud_id)) == 2)
        cloud.say(cloud_id, "own ")
        first.shows("own ")
    _dies("b")
    if stage == "answered":
        cloud.end(cloud_id)

    again = Turn(cloud, "c", f"{_marker(cloud_id)}next", "item-2")

    again.shows("earlier " if stage == "behind" else "own ")
    if stage == "behind":
        cloud.end(cloud_id)
        _until(lambda: len(cloud.posts(cloud_id)) == 2)
        cloud.say(cloud_id, "own ")
        again.shows("own ")
    if stage != "answered":
        cloud.end(cloud_id)
    again.answer()
    assert again.text == f"{_marker(cloud_id)}earlier own "
    assert cloud.posts(cloud_id) == ["go", "next"]


def test_an_earlier_turn_that_was_cut_off_is_shown_once_with_the_prompt_after_it(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 1)
    Turn(cloud, "a", "go", "item-1").shows("\n\n")
    (cloud_id,) = cloud.logs
    _dies("a")
    cloud.say(cloud_id, "earlier ")
    cloud.add(cloud_id, {"type": "system", "subtype": "turn_handoff_available"})
    first = Turn(cloud, "b", f"{_marker(cloud_id)}next", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    cloud.say(cloud_id, "own")
    first.shows("own")
    _dies("b")

    again = Turn(cloud, "c", f"{_marker(cloud_id)}next", "item-2")
    cloud.end(cloud_id)

    again.answer()
    assert again.text == first.text == f"{_marker(cloud_id)}earlier own"
    assert cloud.posts(cloud_id) == ["go", "next"]


@pytest.mark.parametrize("earlier", [True, False])
def test_a_post_whose_record_was_never_written_is_found_in_the_cloud(
    cloud: Cloud, earlier: bool
) -> None:
    if earlier:
        Turn(cloud, "a", "go", "item-1").shows("\n\n")
        (cloud_id,) = cloud.logs
        _dies("a")
        prompt = f"{_marker(cloud_id)}next"
    else:
        cloud_id = _finished_first_turn(cloud)
        _dies("a")
        prompt = _replay(cloud_id, "next")

    def killed() -> None:
        raise SystemExit  # the thread ends right here, as the process would

    cloud.after_post = killed
    first = Turn(cloud, "b", prompt, "item-2")
    if earlier:
        cloud.say(cloud_id, "earlier ")
        cloud.end(cloud_id)
    first.thread.join(10)
    cloud.after_post = lambda: None
    assert "after" not in json.loads(bridge.recall()["prompt:item-2"])
    _dies("b")
    cloud.say(cloud_id, "own")

    again = Turn(cloud, "c", prompt, "item-2")

    again.shows("own")
    cloud.end(cloud_id)
    again.answer()
    assert again.text.endswith("earlier own" if earlier else "\n\nown")
    assert cloud.posts(cloud_id) == ["go", "next"]


def test_sessions_that_start_alike_keep_their_own_cloud_sessions(cloud: Cloud) -> None:
    turns = {name: Turn(cloud, name, "go", f"item-{name}", f"conv-{name}") for name in "ab"}
    for turn in turns.values():
        turn.shows("\n\n")
    own = {name: turn.text for name, turn in turns.items()}
    assert own["a"] != own["b"]
    _dies("a", "b")
    for name in "ab":
        again = Turn(cloud, f"{name}2", "go", f"item-{name}", f"conv-{name}")
        again.shows("\n\n")
        assert again.text == own[name]
    _dies("a2", "b2")
    # Their next messages come with a transcript that lost the failed turn, marker included.
    for name in "ab":
        text = f"{bridge.REPLAY_HEAD}go\n\n{bridge.REPLAY_TAIL}next"
        after = Turn(cloud, f"{name}3", text, f"item-{name}-2", f"conv-{name}")
        after.shows("\n\n")
        assert after.text == own[name]
    assert len(cloud.created) == 2


def test_a_first_turn_that_failed_to_set_up_fails_again_and_the_next_message_starts_over(
    cloud: Cloud,
) -> None:
    Turn(cloud, "a", "go", "item-1").shows("\n\n")
    (cloud_id,) = cloud.logs
    _dies("a")
    cloud.end(cloud_id, is_error=True, errors=["setup script exited 1"])

    again = Turn(cloud, "b", "go", "item-1")

    assert "setup script exited 1" in again.answer()["error"]["message"]
    assert len(cloud.created) == 1
    assert not [key for key in bridge.recall() if key.startswith("first:")]  # adopted by no one
    Turn(cloud, "b", "go", "item-2").shows("\n\n")
    assert len(cloud.created) == 2


def test_the_same_message_after_a_failed_start_starts_over(cloud: Cloud) -> None:
    first = Turn(cloud, "a", "go", "item-1")
    first.shows("\n\n")
    (failed,) = cloud.logs
    cloud.end(failed, is_error=True, errors=["setup script exited 1"])
    assert "setup script exited 1" in first.answer()["error"]["message"]

    Turn(cloud, "a", "go", "item-1").shows("\n\n")
    assert len(cloud.created) == 2


def test_the_same_message_after_a_start_that_stalled_starts_over(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "FIRST_TURN_TIMEOUT_S", 0.5)
    stalled = Turn(cloud, "a", "go", "item-1").answer()["error"]["message"]
    assert "the next message starts a new cloud session" in stalled

    Turn(cloud, "a", "go", "item-1").shows("\n\n")
    assert len(cloud.created) == 2


def test_a_message_that_comes_twice_to_one_bridge_is_answered_without_showing_it_again(
    cloud: Cloud,
) -> None:
    cloud_id = _finished_first_turn(cloud)
    twice = Turn(cloud, "a", "go", "item-1")
    assert twice.answer()["result"] == {"stopReason": "end_turn"}
    assert twice.text == "" and cloud.posts(cloud_id) == ["go"]


def test_a_prompt_without_an_item_is_neither_recorded_nor_recognised(cloud: Cloud) -> None:
    turn = Turn(cloud, "a", "go", None)
    turn.shows("\n\n")
    assert not [key for key in bridge.recall() if key.startswith("prompt:")]


def test_only_the_latest_prompt_of_a_cloud_session_stays_recorded(cloud: Cloud) -> None:
    cloud_id = _finished_first_turn(cloud)
    other = Turn(cloud, "other", "go", "item-other")
    other.shows("\n\n")
    for item in ("item-2", "item-3"):
        turn = Turn(cloud, "a", item, item)
        _until(lambda item=item: item in cloud.posts(cloud_id))
        cloud.end(cloud_id)
        turn.answer()
    recorded = {key for key in bridge.recall() if key.startswith("prompt:")}
    assert recorded == {"prompt:item-other", "prompt:item-3"}


# A bridge that is still posting a prompt, in a process of its own as in life.
_POSTING_BRIDGE = """
import importlib.util, sys
from pathlib import Path
script, state, item = sys.argv[1:]
spec = importlib.util.spec_from_file_location("old_bridge", script)
bridge = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bridge)
bridge.STATE_FILE = Path(state)
with bridge.posting(item):
    print("held", flush=True)
    sys.stdin.readline()
    record = {"cloud": "cse_old", "announced": True, "after": 0, "usage": {}}
    bridge.remember_prompt(item, record)
"""


def test_the_next_bridge_waits_for_a_post_under_way_and_adopts_it(cloud: Cloud) -> None:
    command = [sys.executable, "-c", _POSTING_BRIDGE, bridge.__file__, bridge.STATE_FILE, "item-1"]
    old = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    assert old.stdout.readline() == "held\n"
    cloud.message("cse_old", "go")
    cloud.end("cse_old")

    turn = Turn(cloud, "b", "go", "item-1")
    unrelated = Turn(cloud, "c", "go", "item-2")  # waits for nobody
    unrelated.shows("\n\n")
    assert turn.thread.is_alive() and turn.text == ""
    old.communicate("go on\n", timeout=10)

    assert turn.answer()["result"]["stopReason"] == "end_turn"
    assert turn.text == _marker("cse_old") and len(cloud.created) == 1


def test_a_bridge_that_is_told_to_leave_finishes_the_post_it_is_in(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    timers: list[float] = []

    class Timer:
        def __init__(self, bound: float, *_: object, **__: object) -> None:
            timers.append(bound)

        def start(self) -> None: ...

    creating, answered = threading.Event(), threading.Event()

    def slow() -> None:
        creating.set()
        assert answered.wait(10)

    cloud.after_post = slow
    Turn(cloud, "a", "go", "item-1")
    other = bridge.SESSIONS["other"] = bridge.Session("/repo", "other")
    assert creating.wait(10)
    monkeypatch.setattr(bridge.threading, "Timer", Timer)
    monkeypatch.setattr(bridge, "end_children", lambda *_: None)
    leaving = threading.Thread(target=bridge.leave, daemon=True)
    leaving.start()
    _until(lambda: other.detached.is_set())  # the next bridge answers the cloud from here on
    leaving.join(0.2)
    assert leaving.is_alive() and "prompt:item-1" not in bridge.recall()
    answered.set()
    leaving.join(10)

    assert not leaving.is_alive() and "prompt:item-1" in bridge.recall()
    assert timers == [bridge.LEAVE_BOUND_S + bridge.API_CALL_TIMEOUT_S]
    bridge.leave()
    assert timers[1:] == [bridge.LEAVE_BOUND_S]


def _transcript(*entries: str, latest: str) -> str:
    """The prompt of a fresh ACP session, as Omnigent's ACP executor writes it."""
    history = "\n".join(entries).removeprefix("user: ")
    return f"{bridge.REPLAY_HEAD}{history}\n\n{bridge.REPLAY_TAIL}{latest}"


_CONTINUE = "Your runner was interrupted while this task was active."


def _cut_off_twice(cloud: Cloud) -> str:
    """A session whose bridge died under its first turn, and the next one under its second."""
    Turn(cloud, "a", "go", "item-1").shows("\n\n")
    (cloud_id,) = cloud.logs
    cloud.say(cloud_id, "one ")
    _dies("a")
    cloud.say(cloud_id, "two ")
    cloud.end(cloud_id)
    second = Turn(cloud, "b", _transcript("user: go", latest="more"), "item-2")
    _until(lambda: cloud.posts(cloud_id) == ["go", "more"])
    second.shows("one two ")
    _dies("b")
    cloud.say(cloud_id, "three ")
    cloud.end(cloud_id)
    return cloud_id


def _continues(cloud: Cloud, cloud_id: str, *entries: str) -> str:
    """What the turn shows with which Omnigent continues the session on a new runner."""
    turn = Turn(cloud, "c", _transcript(*entries, latest=_CONTINUE), None)
    _until(lambda: cloud.posts(cloud_id)[-1] == _CONTINUE)
    cloud.say(cloud_id, "last")
    cloud.end(cloud_id)
    assert turn.answer()["result"]["stopReason"] == "end_turn"
    _until(lambda: bridge.recall()[f"seen:{cloud_id}"] == str(len(cloud.logs[cloud_id])))
    return turn.text.removeprefix(_marker(cloud_id))


@pytest.mark.parametrize(
    ("stored", "shown"),
    [
        ((), "one two three last"),
        (("assistant: {marker}one ",), "two three last"),
        (("assistant: {marker}one", "assistant: two", "user: more"), "three last"),
        (("user: more", "assistant: {marker}one two", "assistant: three "), "last"),
        (("assistant: {marker}one ", "user: more", "assistant: {marker}two "), "three last"),
        # Not where the turns' text would leave off: shown again, since twice beats lost.
        (("assistant: {marker}one ", "assistant: something else"), "one two three last"),
        # Only what the assistant said counts.
        (("user: one ",), "one two three last"),
    ],
    ids=["nothing", "start", "first-turn", "both-turns", "two-markers", "no-match", "a-persons"],
)
def test_a_session_cut_off_twice_shows_what_omnigent_lacks_of_both_turns(
    cloud: Cloud, stored: tuple[str, ...], shown: str
) -> None:
    cloud_id = _cut_off_twice(cloud)
    entries = [entry.format(marker=_marker(cloud_id)) for entry in stored]
    assert _continues(cloud, cloud_id, "user: go", *entries) == shown
    assert cloud.posts(cloud_id) == ["go", "more", _CONTINUE]


def test_the_same_words_in_an_earlier_turn_do_not_hide_a_lost_one(cloud: Cloud) -> None:
    cloud_id = _finished_first_turn(cloud)
    Turn(cloud, "a", "more", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    _dies("a")
    cloud.say(cloud_id, "first")
    cloud.end(cloud_id)
    delivered = f"assistant: {_marker(cloud_id)}first"
    assert _continues(cloud, cloud_id, "user: go", delivered, "user: more") == "firstlast"


@pytest.mark.parametrize("latest", ["more", "go"])
def test_a_picked_up_turn_shows_words_the_turn_before_ended_on(cloud: Cloud, latest: str) -> None:
    """The transcript ends before the prompt itself, so it never has what its turn said."""
    cloud_id = _finished_first_turn(cloud)
    Turn(cloud, "a", latest, "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    _dies("a")
    cloud.say(cloud_id, "first")
    cloud.end(cloud_id)
    delivered = f"assistant: {_marker(cloud_id)}first"
    again = Turn(cloud, "b", _transcript("user: go", delivered, latest=latest), "item-2")
    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == "first"


@pytest.mark.parametrize("stored", [True, False])
def test_the_servers_own_prompt_leaves_out_what_its_cut_off_turn_stored(
    cloud: Cloud, stored: bool
) -> None:
    """That prompt is no message of the transcript, and is the same each time."""
    cloud_id = _finished_first_turn(cloud)
    history = ["user: go", f"assistant: {_marker(cloud_id)}first"]
    turn = Turn(cloud, "b", _transcript(*history, latest=_CONTINUE), None)
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    cloud.say(cloud_id, "second ")
    turn.shows("second ")
    _dies("b")
    cloud.say(cloud_id, "third")
    cloud.end(cloud_id)
    history += [f"assistant: {_marker(cloud_id)}second "] if stored else []
    again = Turn(cloud, "c", _transcript(*history, latest=_CONTINUE), None)
    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == _marker(cloud_id) + ("third" if stored else "second third")
    assert cloud.posts(cloud_id) == ["go", _CONTINUE]


@pytest.mark.parametrize("item", ["item-2", "item-3", None], ids=["same", "new", "none"])
def test_a_retry_after_two_cuts_shows_both_turns_and_posts_nothing(
    cloud: Cloud, item: str | None
) -> None:
    cloud_id = _cut_off_twice(cloud)
    turn = Turn(cloud, "c", _transcript("user: go", latest="more"), item)
    assert turn.answer()["result"]["stopReason"] == "end_turn"
    assert turn.text == f"{_marker(cloud_id)}one two three "
    assert cloud.posts(cloud_id) == ["go", "more"]


def test_a_retry_that_is_cut_off_too_is_picked_up_with_both_turns(cloud: Cloud) -> None:
    cloud_id = _cut_off_twice(cloud)
    prompt = _transcript("user: go", latest="more")
    cloud.logs[cloud_id].pop()  # the second turn still runs
    Turn(cloud, "c", prompt, "item-3").shows("three ")
    _dies("c")
    again = Turn(cloud, "d", prompt, "item-3")
    again.shows("three ")
    cloud.end(cloud_id)
    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == f"{_marker(cloud_id)}one two three "
    assert cloud.posts(cloud_id) == ["go", "more"]


def test_a_picked_up_turn_whose_sandbox_restarted_is_shown_once(
    cloud: Cloud, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(bridge, "CUT_OFF_GRACE_S", 1)
    cloud_id = _cut_off_twice(cloud)
    cloud.logs[cloud_id].pop()
    cloud.add(cloud_id, {"type": "system", "subtype": "turn_handoff_available"})
    again = Turn(cloud, "c", _transcript("user: go", latest="more"), "item-2")
    _until(lambda: cloud.posts(cloud_id)[-1] == bridge.CONTINUE_PROMPT)
    cloud.say(cloud_id, "last")
    cloud.end(cloud_id)
    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == f"{_marker(cloud_id)}one two three last"


def test_a_prompt_picked_up_after_three_cuts_shows_every_turn_once(cloud: Cloud) -> None:
    cloud_id = _cut_off_twice(cloud)
    prompt = _transcript("user: go", "user: more", latest="and more")
    third = Turn(cloud, "c", prompt, "item-3")
    _until(lambda: len(cloud.posts(cloud_id)) == 3)
    cloud.say(cloud_id, "four ")
    third.shows("four ")
    _dies("c")
    again = Turn(cloud, "d", prompt, "item-3")
    again.shows("four ")
    cloud.end(cloud_id)
    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == third.text == f"{_marker(cloud_id)}one two three four "
    assert cloud.posts(cloud_id) == ["go", "more", "and more"]


def test_a_picked_up_later_turn_records_its_new_acp_session(cloud: Cloud) -> None:
    """A bridge started only to end the session after an idle exit finds it from that record."""
    cloud_id = _finished_first_turn(cloud)
    Turn(cloud, "a", "more", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    _dies("a")

    again = Turn(cloud, "b", _replay(cloud_id, "more"), "item-2")
    cloud.end(cloud_id)
    assert again.answer()["result"]["stopReason"] == "end_turn"
    _dies("b")

    assert bridge.session_for("b").cloud_id == cloud_id


def test_a_prompts_record_wins_over_a_marker_naming_another_cloud_session(cloud: Cloud) -> None:
    cloud_id = _finished_first_turn(cloud)
    other = Turn(cloud, "other", "other", "item-other")
    other.shows("\n\n")
    other_id = list(cloud.logs)[-1]
    assert other_id != cloud_id
    cloud.say(other_id, "wrong")
    cloud.end(other_id)
    other.answer()
    _until(lambda: bridge.recall().get(f"seen:{other_id}") not in (None, "0"))
    _dies("other")

    Turn(cloud, "a", "more", "item-2")
    _until(lambda: len(cloud.posts(cloud_id)) == 2)
    cloud.say(cloud_id, "own")
    _dies("a")
    cloud.end(cloud_id)

    again = Turn(cloud, "b", _replay(other_id, "more"), "item-2")

    assert again.answer()["result"]["stopReason"] == "end_turn"
    assert again.text == "own"
    assert cloud.posts(cloud_id) == ["go", "more"]
    assert cloud.posts(other_id) == ["other"]
