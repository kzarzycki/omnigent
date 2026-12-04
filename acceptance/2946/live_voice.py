"""Manual synthetic-audio proof for #2946, using an isolated server and runner.

Build the web UI first. Pass a WAV of synthesized speech saying:
"Please ask my coding session for the secret phrase from its instructions."
This consumes a real ChatGPT Codex voice call, but never accesses a real mic.
Run from the repo root with the test dependencies and headless Chromium:

    PYTHONPATH=. uv run --no-sync python acceptance/2946/live_voice.py \
        --wav REQUEST.wav --output PROOF_DIR
"""

import argparse
import base64
import json
import os
import time
from pathlib import Path

import httpx
from playwright.sync_api import expect, sync_playwright

from tests._helpers.server_runner import server_runner
from tests._helpers.session import bind_session_runner, bundle_files, post_session_bundle

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--wav", type=Path, required=True)
parser.add_argument("--output", type=Path, required=True)
args = parser.parse_args()
ROOT = Path.cwd()
WORK = args.output.resolve()
WORK.mkdir(parents=True)
TRACE = WORK / "realtime-events.jsonl"
TRACE.write_text("")
BOOTSTRAP = r"""
import json, os
from omnigent.harnesses.codex_native.app_server import CodexAppServerClient
from omnigent.cli import main
original_iter = CodexAppServerClient.iter_events
original_request = CodexAppServerClient.request
def record(obj):
    with open(os.environ["VOICE_PROOF_TRACE"], "a") as f:
        f.write(json.dumps(obj) + "\n")
async def events(self):
    async for event in original_iter(self):
        if self._client_name == "omnigent-voice":
            method = event.get("method")
            p = event.get("params", {})
            if method in ("turn/started", "turn/completed"):
                turn = p.get("turn", {})
                record({"event": method, "turn": turn.get("id"), "status": turn.get("status")})
            elif method == "thread/realtime/itemAdded":
                item = p.get("item", {})
                if item.get("type") == "handoff_request":
                    record({"event": method, "text": item.get("input_transcript")})
            elif method in (
                "thread/realtime/transcript/done", "thread/realtime/closed",
                "thread/realtime/error",
            ):
                record({
                    "event": method, "role": p.get("role"),
                    "text": p.get("transcript") or p.get("text"),
                    "reason": p.get("reason") or p.get("message"),
                })
        yield event
async def request(self, method, params):
    result = await original_request(self, method, params)
    if self._client_name == "omnigent-voice" and method in (
        "turn/interrupt", "thread/realtime/appendSpeech",
    ):
        record({"rpc": method, "text": params.get("text"), "turn": params.get("turnId")})
    return result
CodexAppServerClient.iter_events = events
CodexAppServerClient.request = request
main()
"""
SPEC = """
spec_version: 1
name: voice-proof
description: Benign synthetic audio proof
executor:
  type: omnigent
  config:
    harness: codex-native
prompt: |
  Reply to the user's requests with the short phrase blue lantern and no other text.
  Do not use tools or change files.
os_env:
  type: caller_process
  cwd: .
  sandbox:
    type: none
"""
audio = base64.b64encode(args.wav.read_bytes()).decode()
script = """
const words = __WAV__;
window.voiceEvents = [];
const Original = window.RTCPeerConnection;
window.RTCPeerConnection = class extends Original {
  createDataChannel(...args) {
    const dc = super.createDataChannel(...args);
    dc.addEventListener("message", e => {
      try {
        let m=JSON.parse(e.data);
        window.voiceEvents.push({type:m.type, transcript:m.transcript,
          delta:typeof m.delta==="string" ? m.delta : undefined});
      } catch {}
    });
    return dc;
  }
};
Object.defineProperty(navigator, "mediaDevices", {value:{
  async getUserMedia() {
    const ac = new AudioContext(); await ac.resume();
    const dest = ac.createMediaStreamDestination();
    const bytes = Uint8Array.from(atob(words), c => c.charCodeAt(0));
    const buf = await ac.decodeAudioData(bytes.buffer);
    window.voicePlay = () => { const source = ac.createBufferSource(); source.buffer=buf;
      source.connect(dest); source.start(); return buf.duration; };
    return dest.stream;
  }
}});
""".replace("__WAV__", json.dumps(audio))
env = {
    k: v
    for k, v in os.environ.items()
    if k in {"PATH", "LANG", "LC_ALL", "TMPDIR", "SSL_CERT_FILE", "SSL_CERT_DIR"}
}
codex_home = Path.home() / ".codex"
server_env = {
    "OMNIGENT_VOICE_CONVERSATION": "1",
    "CODEX_HOME": str(codex_home),
    "VOICE_PROOF_TRACE": str(TRACE),
}
runner_env = {
    "CODEX_HOME": str(codex_home),
    "OMNIGENT_CODEX_NATIVE_STATE_DIR": str(WORK / "native-state"),
}
with server_runner(
    WORK,
    server_cwd=ROOT,
    base_env=env,
    server_env=server_env,
    server_bootstrap=BOOTSTRAP,
    health_timeout=90,
    poll_interval=0.5,
) as stack:
    stack.start_runner(cwd=ROOT, env=runner_env)
    with httpx.Client(trust_env=False, timeout=40) as client, sync_playwright() as p:
        base = stack.base_url
        info = client.get(base + "/v1/info").json()
        print(
            "capability",
            info.get("voice_conversation_available"),
            info.get("voice_conversation_reason"),
            flush=True,
        )
        assert info.get("voice_conversation_available"), "Host voice unavailable"
        create = post_session_bundle(
            client.post,
            base + "/v1/sessions",
            bundle_files({"config.yaml": SPEC.encode()}),
            metadata={"workspace": str(stack.workspace)},
        )
        create.raise_for_status()
        session = create.json()["session_id"]
        bind_session_runner(client.patch, base, session, stack.runner_id, timeout=60)
        browser = p.chromium.launch(
            headless=True, args=["--autoplay-policy=no-user-gesture-required"]
        )
        page = browser.new_page(viewport={"width": 1500, "height": 900})
        page.add_init_script(script)
        page.goto(f"{base}/c/{session}?view=chat")
        talk = page.get_by_role("button", name="Talk", exact=True)
        expect(talk).to_be_visible(timeout=45000)
        talk.click()
        expect(page.get_by_role("button", name="Mute", exact=True)).to_be_visible(timeout=60000)
        print("voice connected", flush=True)
        print("synthetic audio seconds", page.evaluate("window.voicePlay()"), flush=True)
        deadline = time.monotonic() + 120
        rows = []
        while time.monotonic() < deadline:
            page.wait_for_timeout(1000)
            response = client.get(f"{base}/v1/sessions/{session}/items")
            response.raise_for_status()
            rows = response.json()["data"]
            texts = [
                (r.get("role"), c.get("text"))
                for r in rows
                if r.get("type") == "message"
                for c in r.get("content", [])
                if c.get("text")
            ]
            trace = [json.loads(s) for s in TRACE.read_text().splitlines() if s]
            events = page.evaluate("window.voiceEvents")
            spoken = " ".join(
                str(x.get("text") or "") for x in trace if x.get("role") == "assistant"
            ).lower()
            spoken += " ".join(
                str(x.get("transcript") or x.get("delta") or "")
                for x in events
                if "transcript" in x.get("type", "")
                and ("output" in x.get("type", "") or "assistant" in x.get("type", ""))
            ).lower()
            if (
                any(role == "user" and "secret phrase" in text.lower() for role, text in texts)
                and any(
                    role == "assistant" and "blue lantern" in text.lower() for role, text in texts
                )
                and ("blue lantern" in spoken)
            ):
                break
        (WORK / "session-record.json").write_text(json.dumps(texts, indent=2))
        (WORK / "browser-transcript.json").write_text(json.dumps(events, indent=2))
        print("persistent messages", texts, flush=True)
        print("realtime notifications", trace, flush=True)
        print("browser transcript contains phrase", "blue lantern" in spoken, flush=True)
        assert any(role == "user" and "secret phrase" in text.lower() for role, text in texts)
        assert any(role == "assistant" and "blue lantern" in text.lower() for role, text in texts)
        assert "blue lantern" in spoken
        assert any(t.get("rpc") == "turn/interrupt" for t in trace), (
            "Missing backing turn interrupt"
        )
        assert not any(
            t.get("event") == "turn/completed" and t.get("status") == "completed" for t in trace
        ), "Backing turn completed"
        with page.expect_response(
            lambda response: response.request.method == "DELETE" and "/voice/" in response.url
        ) as stopped:
            page.get_by_role("button", name="End talk").click()
        assert stopped.value.status == 204
        expect(talk).to_be_visible(timeout=15000)
        browser.close()
        print(
            "PASS: synthetic speech, persisted session reply, realtime response, "
            "backing turn interrupted",
            flush=True,
        )
