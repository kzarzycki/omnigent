"""Composer voice signaling against a mocked browser transport and backend."""

from pathlib import Path

import pytest
from playwright.sync_api import Page, expect

from tests.browser_ui.chat._geometry_helpers import assert_no_overlap, assert_within_viewport, box
from tests.browser_ui.chat.session_contract import ChatSessionContract

_VOICE_MOCK_SCRIPT = """
window.voiceMock = { stopped: false, playCalls: 0, track: { enabled: true,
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
HTMLMediaElement.prototype.play = function () {
  window.voiceMock.playCalls += 1;
  return Promise.resolve();
};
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

_ANDROID_SHELL_SCRIPT = """
window.omnigentNative = {
  kind: "android",
  setBadgeCount: function () {},
  notify: function () { return Promise.resolve(false); },
  onNotificationActivated: function () { return function () {}; },
  onNativeInsets: function () { return function () {}; },
};
"""

_ANDROID_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)


def _wire_voice_routes(
    chat: ChatSessionContract,
) -> tuple[str, list[dict], list[str]]:
    path = f"/v1/sessions/{chat.session_id}/voice"
    offers: list[dict] = []
    stops: list[str] = []

    def start(request):
        offers.append(request.post_data_json)
        return {"voice_id": "call", "sdp": "answer"}

    def stop(request):
        stops.append(request.method)
        return {}

    chat.contract.json(path, start, method="POST")
    chat.contract.json(f"{path}/call", stop, method="DELETE")
    return path, offers, stops


def test_voice_conversation_in_session_composer(
    page: Page, chat_session_contract: ChatSessionContract, tmp_path: Path
) -> None:
    chat = chat_session_contract
    chat.voice_conversation_available = True
    path, offers, stops = _wire_voice_routes(chat)
    page.set_viewport_size({"width": 1500, "height": 900})
    page.add_init_script(_VOICE_MOCK_SCRIPT)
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
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject instanceof MediaStream"
    )
    assert page.evaluate("window.voiceMock.playCalls") >= 1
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


@pytest.mark.parametrize(
    "viewport",
    [{"width": 360, "height": 800}, {"width": 390, "height": 844}],
    ids=["phone-360", "phone-390"],
)
@pytest.mark.browser_context_args(user_agent=_ANDROID_MOBILE_UA, has_touch=True)
def test_voice_conversation_on_mobile_and_android_shell(
    page: Page,
    chat_session_contract: ChatSessionContract,
    viewport: dict[str, int],
) -> None:
    """Talk is visible in the collapsed Android composer and runs the full call lifecycle."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    path, offers, stops = _wire_voice_routes(chat)

    page.set_viewport_size(viewport)
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
    page.add_init_script(_VOICE_MOCK_SCRIPT)
    page.goto(chat.url)
    chat.wait_for_stream()

    expect(page.locator(".app-shell")).to_have_attribute("data-android-native", "true")
    card = page.locator("[data-composer-card]")
    expect(card).to_have_attribute("data-mobile-composer", "collapsed")

    talk = page.get_by_role("button", name="Talk", exact=True)
    expect(talk).to_be_visible()
    expect(talk).to_be_enabled()
    talk_box = box(talk)
    send_box = box(page.locator('[data-composer-action="send"]'))
    assert talk_box["width"] >= 44 and talk_box["height"] >= 44
    assert_within_viewport(talk_box, viewport["width"])
    assert_no_overlap(talk_box, send_box)
    mic = page.locator('[data-composer-action="microphone"]')
    if mic.count() > 0:
        expect(mic).to_be_visible()
        assert_no_overlap(talk_box, box(mic))
    input_box = box(page.get_by_label("Message the agent"))
    assert input_box["width"] > 40
    assert_no_overlap(input_box, talk_box)
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]

    talk.click()
    expect(page.get_by_text("connecting", exact=True)).to_be_visible()
    end_talk = page.get_by_role("button", name="End talk", exact=True)
    expect(end_talk).to_be_visible()
    assert_within_viewport(box(end_talk), viewport["width"])
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]

    page.evaluate("window.voiceMock.grantMic()")
    mute = page.get_by_role("button", name="Mute", exact=True)
    expect(mute).to_be_visible()
    expect(page.get_by_text("live", exact=True)).to_be_visible()
    assert offers == [{"sdp": "offer"}]
    assert page.evaluate("window.voiceMock.answer") == "answer"
    assert page.evaluate("window.voiceMock.channel") == "oai-events"
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject instanceof MediaStream"
    )
    assert page.evaluate("window.voiceMock.playCalls") >= 1

    # Blurring the composer must keep active voice controls visible and within the phone width.
    page.evaluate("() => document.activeElement?.blur?.()")
    expect(end_talk).to_be_visible()
    expect(mute).to_be_visible()
    assert_within_viewport(box(end_talk), viewport["width"])
    assert_within_viewport(box(mute), viewport["width"])
    assert_no_overlap(box(end_talk), box(mute))
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]

    mute.click()
    unmute = page.get_by_role("button", name="Unmute", exact=True)
    expect(unmute).to_be_visible()
    expect(page.get_by_text("muted", exact=True)).to_be_visible()
    assert page.evaluate("window.voiceMock.track.enabled") is False
    assert_within_viewport(box(unmute), viewport["width"])
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]

    unmute.click()
    expect(mute).to_be_visible()
    assert page.evaluate("window.voiceMock.track.enabled") is True

    with page.expect_request_finished(lambda request: request.url.endswith("/voice/call")):
        end_talk.click()
    expect(talk).to_be_visible()
    page.wait_for_function("window.voiceMock.stopped && window.voiceMock.closed")
    assert stops == ["DELETE"]

    # Long server errors stay visible and wrap cleanly without horizontal overflow.
    error_detail = "Voice conversation requires a Codex ChatGPT login on an online host."
    chat.contract.json(path, {"detail": error_detail}, method="POST", status=503)
    talk.click()
    page.evaluate("window.voiceMock.grantMic()")
    status = page.get_by_text(error_detail, exact=True)
    expect(status).to_be_visible()
    page.evaluate("() => document.activeElement?.blur?.()")
    expect(status).to_be_visible()
    assert_within_viewport(box(status), viewport["width"])
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]


@pytest.mark.browser_context_args(user_agent=_ANDROID_MOBILE_UA, has_touch=True)
def test_voice_button_hidden_on_mobile_when_unavailable(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    chat = chat_session_contract
    chat.voice_conversation_available = False
    page.set_viewport_size({"width": 390, "height": 844})
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
    page.goto(chat.url)
    chat.wait_for_stream()

    expect(page.locator("[data-composer-action='send']")).to_be_visible()
    assert page.get_by_role("button", name="Talk", exact=True).count() == 0
