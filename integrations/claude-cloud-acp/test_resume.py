"""A message to an idle session resumes its cloud session, or fails naming the cause."""

import importlib.util
import io
import json
import os
import subprocess
import sys
import threading
import urllib.error
from collections.abc import Iterator
from pathlib import Path

import pytest

_spec = importlib.util.spec_from_file_location(
    "claude_cloud_acp", Path(__file__).with_name("claude_cloud_acp.py")
)
bridge = importlib.util.module_from_spec(_spec)
sys.modules["claude_cloud_acp"] = bridge
_spec.loader.exec_module(bridge)

_memory_spec = importlib.util.spec_from_file_location(
    "cloud_memory", Path(__file__).with_name("memory.py")
)
memory = importlib.util.module_from_spec(_memory_spec)
sys.modules["cloud_memory"] = memory
_memory_spec.loader.exec_module(memory)

CLOUD_ID = "session_01ResumeTest"
REPLAY = (
    f"{bridge.REPLAY_HEAD}first\n\nassistant: {bridge.MARKER}{CLOUD_ID}\n\n"
    f"{bridge.REPLAY_TAIL}continue"
)


@pytest.fixture(autouse=True)
def cloud(monkeypatch, tmp_path):
    monkeypatch.setattr(bridge, "STATE_FILE", tmp_path / "sessions.json")
    monkeypatch.setattr(bridge, "send", lambda _message: None)
    monkeypatch.setattr(bridge, "fetch_events", lambda *_: ([], None))
    monkeypatch.setattr(bridge, "check_model", lambda *_: None)
    monkeypatch.setattr(bridge, "check_effort", lambda *_: None)
    bridge.SESSIONS.clear()


def idle_session() -> bridge.Session:
    """A fresh bridge for an idle Omnigent session; its cloud stream holds one result."""
    session = bridge.SESSIONS["acp-a"] = bridge.Session("/repo", "acp-a")
    session.reader = threading.current_thread()
    session.events.put({"sequence_num": "2", "payload": {"type": "result"}})
    return session


def http_error(code: int, body: dict | None = None) -> urllib.error.HTTPError:
    raw = io.BytesIO(json.dumps(body or {}).encode())
    return urllib.error.HTTPError("https://x", code, "err", {}, raw)  # type: ignore[arg-type]


def test_idle_session_resumes_the_same_cloud_session(monkeypatch):
    sent: list[tuple[str, str]] = []

    def record(session, text):
        sent.append((session.cloud_id, text))
        return 1, False

    monkeypatch.setattr(bridge, "_send", record)
    session = idle_session()
    assert bridge.run_turn("acp-a", REPLAY) == "end_turn"
    assert session.cloud_id == CLOUD_ID and sent == [(CLOUD_ID, "continue")]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (http_error(404), "no longer exists"),
        (http_error(401), "login expired"),
        (http_error(500, {"error": {"message": "upstream boom"}}), "upstream boom"),
        (urllib.error.URLError("no route to host"), "unreachable"),
    ],
)
def test_failed_resume_names_the_cause(monkeypatch, error, expected):
    def refuse(*_):
        raise error

    monkeypatch.setattr(bridge, "_send", refuse)
    idle_session()
    with pytest.raises(RuntimeError) as caught:
        bridge.run_turn("acp-a", REPLAY)
    assert expected in str(caught.value) and CLOUD_ID in str(caught.value)


def test_failed_lookup_of_a_resumed_session_names_the_cause(monkeypatch):
    def refuse(*_):
        raise http_error(404)

    monkeypatch.setattr(bridge, "fetch_events", refuse)
    idle_session()
    with pytest.raises(RuntimeError, match="could not reach the cloud session"):
        bridge.run_turn("acp-a", REPLAY)


def test_empty_exception_still_answers_with_a_message(monkeypatch):
    sent: list[dict] = []
    monkeypatch.setattr(bridge, "send", sent.append)

    def blank(*_):
        raise RuntimeError

    monkeypatch.setattr(bridge, "run_turn", blank)
    bridge.handle_prompt({"id": 1, "params": {"sessionId": "acp-a", "prompt": []}})
    assert sent[-1]["error"]["message"]


class BridgeProcess:
    """A real bridge on one host, whose state directory outlives it, driven over stdio."""

    def __init__(self, host: Path, cloud: memory.FakeCloud) -> None:
        host.mkdir(exist_ok=True)
        env = os.environ | {
            "CLAUDE_CLOUD_API_BASE": f"http://127.0.0.1:{cloud.server_address[1]}",
            "CLAUDE_CLOUD_TOKEN": "test",
            "CLAUDE_CLOUD_REMOTE_URL": "https://github.com/example/repo",
            "XDG_STATE_HOME": str(host),
        }
        self.cwd = str(host)
        self.process = subprocess.Popen(
            [sys.executable, str(Path(bridge.__file__))],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            env=env,
            cwd=self.cwd,
            text=True,
        )

    def request(self, method: str, params: dict) -> None:
        message = {"jsonrpc": "2.0", "id": method, "method": method, "params": params}
        self.process.stdin.write(json.dumps(message) + "\n")
        self.process.stdin.flush()

    def messages(self) -> Iterator[dict]:
        for line in self.process.stdout:
            yield json.loads(line)

    def prompt(self, text: str) -> None:
        self.request("session/new", {"cwd": self.cwd, "mcpServers": []})
        opened = next(m for m in self.messages() if m.get("id") == "session/new")
        params = {"sessionId": opened["result"]["sessionId"]}
        self.request("session/prompt", params | {"prompt": [{"type": "text", "text": text}]})

    def shown(self) -> list[str]:
        """The texts the running turn shows, up to its response."""
        texts = []
        for message in self.messages():
            if message.get("id") == "session/prompt":
                assert "result" in message, message
                return texts
            content = message.get("params", {}).get("update", {}).get("content")
            if isinstance(content, dict):
                texts.append(content.get("text", ""))
        raise AssertionError("the bridge exited mid-turn")

    def kill(self) -> None:
        self.process.kill()
        self.process.communicate()


@pytest.fixture
def fake_cloud() -> Iterator[memory.FakeCloud]:
    server = memory.FakeCloud()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.shutdown()
    server.server_close()


def finish(cloud: memory.FakeCloud, cloud_id: str, text: str) -> None:
    content = [{"type": "text", "text": text}]
    cloud.add(cloud_id, {"type": "assistant", "message": {"content": content}})
    cloud.add(cloud_id, {"type": "result", "subtype": "success", "is_error": False})


def posted_after_the_first(cloud: memory.FakeCloud, cloud_id: str) -> list[str]:
    users = [e["payload"] for e in cloud.events[cloud_id] if e["payload"].get("type") == "user"]
    return [user["message"]["content"] for user in users[1:]]


def test_first_turn_that_finished_without_its_bridge_is_shown_once(tmp_path, fake_cloud):
    first = f"{memory.WORK_MARK} on it"
    replay = f"{bridge.REPLAY_HEAD}{first}\n\n{bridge.REPLAY_TAIL}"
    killed = BridgeProcess(tmp_path / "host", fake_cloud)
    killed.prompt(first)
    for message in killed.messages():  # the cloud works on the turn: it said "ok"
        content = message.get("params", {}).get("update", {}).get("content")
        if isinstance(content, dict) and content.get("text") == "ok":
            break
    killed.kill()
    [cloud_id] = fake_cloud.events
    finish(fake_cloud, cloud_id, "the first turn's answer")

    after = BridgeProcess(tmp_path / "host", fake_cloud)
    after.prompt(f"{replay}and then")
    shown = after.shown()
    after.kill()
    assert shown.count("the first turn's answer") == 1, shown
    assert shown[-1] == "ok", shown  # the new message's own answer comes last

    # Delivered now: another bridge on this host shows only its own turn, also when the kill
    # came before the record of the delivery, since the transcript has the text.
    text = "".join(shown[shown.index(f"{bridge.MARKER}{cloud_id}\n\n") :])
    replay = (
        f"{bridge.REPLAY_HEAD}{first}\nuser: and then\nassistant: {text}\n\n{bridge.REPLAY_TAIL}"
    )
    later = BridgeProcess(tmp_path / "host", fake_cloud)
    later.prompt(f"{replay}and last")
    assert "the first turn's answer" not in later.shown()
    later.kill()
    assert list(fake_cloud.events) == [cloud_id]
    assert posted_after_the_first(fake_cloud, cloud_id) == ["and then", "and last"]


def test_adopting_a_session_made_on_another_host_replays_nothing(tmp_path, fake_cloud):
    elsewhere = BridgeProcess(tmp_path / "elsewhere", fake_cloud)
    elsewhere.prompt(memory.WORK_MARK)
    next(m for m in elsewhere.messages() if bridge.MARKER in json.dumps(m))
    elsewhere.kill()
    [cloud_id] = fake_cloud.events
    finish(fake_cloud, cloud_id, "answered elsewhere")

    here = BridgeProcess(tmp_path / "here", fake_cloud)
    here.prompt(f"{bridge.MARKER}{cloud_id}\n\ngo on")
    assert "answered elsewhere" not in here.shown()
    here.kill()
    assert posted_after_the_first(fake_cloud, cloud_id) == ["go on"]


def test_a_start_that_is_dropped_leaves_no_record(monkeypatch):
    monkeypatch.setattr(bridge, "create_cloud_session", lambda *_args, **_kwargs: CLOUD_ID)
    session = bridge.Session("/repo", "acp-a")
    bridge._create("acp-a", session, "first")
    assert bridge.recall()[f"seen:{CLOUD_ID}"] == "0"
    bridge.forget_unstarted(session)
    assert not bridge.recall()


@pytest.mark.parametrize("turn", ["first", "second"])
def test_cancelled_turn_is_not_replayed_when_bridge_leaves_before_result(
    tmp_path, fake_cloud, turn
):
    first = f"{memory.WORK_MARK} on it"
    bridge_proc = BridgeProcess(tmp_path / "host", fake_cloud)
    bridge_proc.request("session/new", {"cwd": bridge_proc.cwd, "mcpServers": []})
    opened = next(m for m in bridge_proc.messages() if m.get("id") == "session/new")
    acp_id = opened["result"]["sessionId"]
    if turn == "second":
        bridge_proc.request(
            "session/prompt",
            {"sessionId": acp_id, "prompt": [{"type": "text", "text": "setup"}]},
        )
        bridge_proc.shown()
        [cloud_id] = fake_cloud.events
        cancelled_prompt = f"{memory.WORK_MARK} second"
    else:
        cancelled_prompt = first
    bridge_proc.request(
        "session/prompt",
        {"sessionId": acp_id, "prompt": [{"type": "text", "text": cancelled_prompt}]},
    )
    for message in bridge_proc.messages():
        content = message.get("params", {}).get("update", {}).get("content")
        if isinstance(content, dict) and content.get("text") == "ok":
            break
    [cloud_id] = fake_cloud.events
    cancel = {"jsonrpc": "2.0", "method": "session/cancel", "params": {"sessionId": acp_id}}
    bridge_proc.process.stdin.write(json.dumps(cancel) + "\n")
    bridge_proc.process.stdin.flush()
    with fake_cloud.changed:
        assert fake_cloud.changed.wait_for(
            lambda: any(
                (e["payload"].get("request") or {}).get("subtype") == "interrupt"
                for e in fake_cloud.events[cloud_id]
            ),
            timeout=5,
        )
    bridge_proc.process.terminate()
    bridge_proc.process.communicate(timeout=5)
    finish(fake_cloud, cloud_id, "cancelled turn output")

    after = BridgeProcess(tmp_path / "host", fake_cloud)
    after.prompt(f"{bridge.MARKER}{cloud_id}\n\nand then")
    shown = after.shown()
    after.kill()
    joined = "".join(shown)
    assert "cancelled turn output" not in joined, shown
    assert "kept working without the bridge" not in joined, shown
    assert shown[-1] == "ok", shown
    expected = ["and then"] if turn == "first" else [cancelled_prompt, "and then"]
    assert posted_after_the_first(fake_cloud, cloud_id) == expected
