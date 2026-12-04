"""Composer voice signaling against a mocked browser transport and backend."""

from pathlib import Path

from playwright.sync_api import Page, expect

from tests.browser_ui.chat.session_contract import ChatSessionContract


def test_voice_conversation_in_session_composer(
    page: Page, chat_session_contract: ChatSessionContract, tmp_path: Path
) -> None:
    chat = chat_session_contract
    chat.voice_conversation_available = True
    path = f"/v1/sessions/{chat.session_id}/voice"
    offers = []
    stops = []

    def start(request):
        offers.append(request.post_data_json)
        return {"voice_id": "call", "sdp": "answer"}

    def stop(request):
        stops.append(request.method)
        return {}

    chat.contract.json(path, start, method="POST")
    chat.contract.json(f"{path}/call", stop, method="DELETE")
    page.set_viewport_size({"width": 1500, "height": 900})
    page.add_init_script(
        """
        window.voiceMock = { stopped: false, track: { enabled: true,
          stop() { window.voiceMock.stopped = true; } } };
        const stream = {
          getTracks: () => [window.voiceMock.track],
          getAudioTracks: () => [window.voiceMock.track],
        };
        Object.defineProperty(navigator, "mediaDevices", {
          value: { getUserMedia: () => new Promise(resolve => {
            window.voiceMock.grantMic = () => resolve(stream);
          }) },
        });
        window.RTCPeerConnection = class {
          iceGatheringState = "complete";
          addTrack() {}
          createDataChannel(name) { window.voiceMock.channel = name; }
          async createOffer() { return { type: "offer", sdp: "offer" }; }
          async setLocalDescription(offer) { this.localDescription = offer; }
          async setRemoteDescription(answer) {
            window.voiceMock.answer = answer.sdp;
            this.ontrack({ streams: [new MediaStream()] });
            this.connectionState = "connected";
            this.onconnectionstatechange();
          }
          close() { window.voiceMock.closed = true; }
        };
        """
    )
    page.goto(chat.url)
    talk = page.get_by_role("button", name="Talk", exact=True)
    expect(talk).to_be_visible()
    talk.click()
    expect(page.get_by_text("connecting", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "voice-connecting.png")
    page.evaluate("window.voiceMock.grantMic()")
    expect(page.get_by_role("button", name="Mute", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "voice-live.png")
    assert offers == [{"sdp": "offer"}]
    assert page.evaluate("window.voiceMock.answer") == "answer"
    assert page.evaluate("window.voiceMock.channel") == "oai-events"
    assert page.locator("audio[autoplay]").evaluate(
        "audio => audio.srcObject instanceof MediaStream"
    )
    page.get_by_role("button", name="Mute", exact=True).click()
    expect(page.get_by_role("button", name="Unmute", exact=True)).to_be_visible()
    assert page.evaluate("window.voiceMock.track.enabled") is False
    page.screenshot(path=tmp_path / "voice-muted.png")
    with page.expect_request_finished(lambda request: request.url.endswith("/voice/call")):
        page.get_by_role("button", name="End talk").click()
    expect(talk).to_be_visible()
    page.wait_for_function("window.voiceMock.stopped && window.voiceMock.closed")
    assert stops == ["DELETE"]
    page.screenshot(path=tmp_path / "voice-ended.png")

    chat.contract.json(path, {"detail": "Voice service unavailable."}, method="POST", status=503)
    talk.click()
    page.evaluate("window.voiceMock.grantMic()")
    expect(page.get_by_text("Voice service unavailable.", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "voice-error.png")
