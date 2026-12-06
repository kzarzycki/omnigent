"""Composer voice signaling against Chromium's real media/WebRTC stack and a mocked backend."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from playwright.sync_api import Browser, Page, expect

from tests.browser_ui.chat._geometry_helpers import assert_no_overlap, assert_within_viewport, box
from tests.browser_ui.chat.session_contract import (
    ChatSessionContract,
    message_item,
    tool_call_items,
    transcript_items,
)

_ANDROID_SHELL_SCRIPT = """
window.omnigentNative = {
  kind: "android",
  setBadgeCount: function () {},
  notify: function () { return Promise.resolve(false); },
  onNotificationActivated: function () { return function () {}; },
  onNativeInsets: function () { return function () {}; },
};
"""

_NO_WEB_SPEECH_SCRIPT = """
delete window.webkitSpeechRecognition;
delete window.SpeechRecognition;
"""

_ANDROID_MOBILE_UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Mobile Safari/537.36"
)


class _LoopbackVoicePeer:
    """Real WebRTC answerer running in a sibling browser context.

    Replaces only the upstream voice signaling endpoint so the page under test
    exercises Chromium's real getUserMedia, RTCPeerConnection, ICE, DTLS, and
    remote audio track delivery.
    """

    def __init__(self, browser: Browser, base_url: str) -> None:
        self._context = browser.new_context()
        self._page = self._context.new_page()
        self._page.goto(base_url)
        self._page.evaluate(
            """() => {
              window.__voicePeer = {
                peer: null,
                stream: null,
                receivedChannels: [],
                receivedTracks: 0,
              };
            }"""
        )

    def answer_offer(self, offer_sdp: str) -> str:
        return self._page.evaluate(
            """async (offerSdp) => {
              const state = window.__voicePeer;
              if (state.peer) state.peer.close();
              if (state.stream) state.stream.getTracks().forEach((t) => t.stop());
              const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
              const peer = new RTCPeerConnection();
              state.peer = peer;
              state.stream = stream;
              state.receivedChannels = [];
              state.receivedTracks = 0;
              stream.getTracks().forEach((track) => peer.addTrack(track, stream));
              peer.ondatachannel = (event) => {
                state.receivedChannels.push(event.channel.label);
              };
              peer.ontrack = () => {
                state.receivedTracks += 1;
              };
              await peer.setRemoteDescription({ type: "offer", sdp: offerSdp });
              const answer = await peer.createAnswer();
              await peer.setLocalDescription(answer);
              if (peer.iceGatheringState !== "complete") {
                await new Promise((resolve) => {
                  const finish = () => {
                    clearTimeout(timeout);
                    peer.removeEventListener("icegatheringstatechange", changed);
                    resolve();
                  };
                  const changed = () => {
                    if (peer.iceGatheringState === "complete") finish();
                  };
                  const timeout = setTimeout(finish, 3000);
                  peer.addEventListener("icegatheringstatechange", changed);
                  changed();
                });
              }
              return peer.localDescription.sdp;
            }""",
            offer_sdp,
        )

    def received_channels(self) -> list[str]:
        return self._page.evaluate("() => window.__voicePeer.receivedChannels")

    def received_tracks(self) -> int:
        return self._page.evaluate("() => window.__voicePeer.receivedTracks")

    def close(self) -> None:
        self._page.evaluate(
            """() => {
              const state = window.__voicePeer;
              if (state?.peer) state.peer.close();
              if (state?.stream) state.stream.getTracks().forEach((t) => t.stop());
            }"""
        )
        self._context.close()


@pytest.fixture
def loopback_voice_peer(browser: Browser, browser_base_url: str) -> Iterator[_LoopbackVoicePeer]:
    peer = _LoopbackVoicePeer(browser, browser_base_url)
    try:
        yield peer
    finally:
        peer.close()


def _assert_no_card_overflow(page: Page, viewport_width: int) -> None:
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport_width
    for selector in (
        "[data-composer-card]",
        '[data-composer-action-group="right"]',
        "[data-composer-voice]",
    ):
        locator = page.locator(selector)
        overflow = locator.evaluate("el => el.scrollWidth - el.clientWidth")
        assert overflow <= 1, f"{selector} overflowed horizontally by {overflow}px"
    card_box = box(page.locator("[data-composer-card]"))
    assert_within_viewport(card_box, viewport_width)
    status = page.locator("[data-composer-voice] [role='status']")
    if status.is_visible():
        status_overflow = status.evaluate("el => el.scrollWidth - el.clientWidth")
        assert status_overflow <= 1, f"voice status overflowed by {status_overflow}px"
        status_box = box(status)
        assert status_box["x"] >= card_box["x"] - 1
        assert status_box["x"] + status_box["width"] <= card_box["x"] + card_box["width"] + 1


def _wire_voice_routes(
    chat: ChatSessionContract,
    remote_peer: _LoopbackVoicePeer,
    *,
    on_offer: Callable[[], None] | None = None,
) -> tuple[str, list[dict], list[str]]:
    path = f"/v1/sessions/{chat.session_id}/voice"
    offers: list[dict] = []
    stops: list[str] = []

    def start(request):
        body = request.post_data_json
        offers.append(body)
        if on_offer is not None:
            on_offer()
        answer_sdp = remote_peer.answer_offer(body["sdp"])
        return {"voice_id": "call", "sdp": answer_sdp}

    def stop(request):
        stops.append(request.method)
        return {}

    chat.contract.json(path, start, method="POST")
    chat.contract.json(f"{path}/call", stop, method="DELETE")
    return path, offers, stops


def test_voice_conversation_in_session_composer(
    page: Page,
    chat_session_contract: ChatSessionContract,
    loopback_voice_peer: _LoopbackVoicePeer,
    tmp_path: Path,
) -> None:
    """Desktop composer drives Chromium's real getUserMedia + RTCPeerConnection lifecycle."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    saw_connecting: list[bool] = []

    def assert_connecting() -> None:
        expect(page.get_by_text("connecting", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="End talk", exact=True)).to_be_visible()
        page.screenshot(path=tmp_path / "voice-connecting.png")
        saw_connecting.append(True)

    path, offers, stops = _wire_voice_routes(chat, loopback_voice_peer, on_offer=assert_connecting)
    page.set_viewport_size({"width": 1500, "height": 900})
    page.goto(chat.url)
    chat.wait_for_stream()

    talk = page.get_by_role("button", name="Talk", exact=True)
    expect(talk).to_be_visible()
    talk.click()

    mute = page.get_by_role("button", name="Mute", exact=True)
    expect(mute).to_be_visible(timeout=10_000)
    assert saw_connecting == [True]
    expect(page.get_by_text("live", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "voice-live.png")

    assert len(offers) == 1
    assert offers[0]["sdp"].startswith("v=0")
    assert "m=audio" in offers[0]["sdp"]
    assert "oai-events" in loopback_voice_peer.received_channels()
    assert loopback_voice_peer.received_tracks() >= 1
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject instanceof MediaStream"
        " && audio.srcObject.getAudioTracks().length >= 1"
    )

    mute.click()
    unmute = page.get_by_role("button", name="Unmute", exact=True)
    expect(unmute).to_be_visible()
    expect(page.get_by_text("muted", exact=True)).to_be_visible()
    page.screenshot(path=tmp_path / "voice-muted.png")

    unmute.click()
    expect(mute).to_be_visible()
    expect(page.get_by_text("live", exact=True)).to_be_visible()

    with page.expect_request_finished(lambda request: request.url.endswith("/voice/call")):
        page.get_by_role("button", name="End talk").click()
    expect(talk).to_be_visible()
    assert stops == ["DELETE"]
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject === null"
    )
    page.screenshot(path=tmp_path / "voice-ended.png")

    chat.contract.json(path, {"detail": "Voice service unavailable."}, method="POST", status=503)
    talk.click()
    expect(page.get_by_text("Voice service unavailable.", exact=True)).to_be_visible(
        timeout=10_000
    )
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
    loopback_voice_peer: _LoopbackVoicePeer,
    viewport: dict[str, int],
) -> None:
    """Mobile Android shell exercises Chromium's real media stack and stays free of overflow."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    saw_connecting: list[bool] = []

    def assert_connecting() -> None:
        expect(page.get_by_text("connecting", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="End talk", exact=True)).to_be_visible()
        saw_connecting.append(True)

    path, offers, stops = _wire_voice_routes(chat, loopback_voice_peer, on_offer=assert_connecting)

    page.set_viewport_size(viewport)
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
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
    assert talk_box["width"] == pytest.approx(44, abs=1)
    assert talk_box["height"] == pytest.approx(44, abs=1)
    assert talk.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert talk.evaluate(
        "el => getComputedStyle(el).paddingLeft === '0px'"
        " && getComputedStyle(el).paddingRight === '0px'"
    )
    assert talk.locator("span").evaluate("el => el.getBoundingClientRect().width <= 1")
    assert_within_viewport(talk_box, viewport["width"])
    assert_no_overlap(talk_box, send_box)
    mic = page.locator('[data-composer-action="microphone"]')
    expect(mic).to_be_visible()
    assert_no_overlap(talk_box, box(mic))
    assert (
        card.evaluate(
            "el => getComputedStyle(el).getPropertyValue('--composer-compact-end').trim()"
        )
        == "152px"
    )
    input_box = box(page.get_by_label("Message the agent"))
    assert input_box["width"] > 40
    assert_no_overlap(input_box, talk_box)
    _assert_no_card_overflow(page, viewport["width"])

    talk.click()
    mute = page.get_by_role("button", name="Mute", exact=True)
    expect(mute).to_be_visible(timeout=10_000)
    assert saw_connecting == [True]
    expect(page.get_by_text("live", exact=True)).to_be_visible()
    end_talk = page.get_by_role("button", name="End talk", exact=True)
    expect(end_talk).to_be_visible()

    assert len(offers) == 1
    assert offers[0]["sdp"].startswith("v=0")
    assert "m=audio" in offers[0]["sdp"]
    assert "oai-events" in loopback_voice_peer.received_channels()
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject instanceof MediaStream"
        " && audio.srcObject.getAudioTracks().length >= 1"
    )

    # Blurring the composer must keep active voice controls visible and within the phone width.
    page.evaluate("() => document.activeElement?.blur?.()")
    expect(end_talk).to_be_visible()
    expect(mute).to_be_visible()
    assert box(end_talk)["width"] > 44
    assert end_talk.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_within_viewport(box(end_talk), viewport["width"])
    assert_within_viewport(box(mute), viewport["width"])
    assert_no_overlap(box(end_talk), box(mute))
    _assert_no_card_overflow(page, viewport["width"])

    mute.click()
    unmute = page.get_by_role("button", name="Unmute", exact=True)
    expect(unmute).to_be_visible()
    expect(page.get_by_text("muted", exact=True)).to_be_visible()
    assert_within_viewport(box(unmute), viewport["width"])
    _assert_no_card_overflow(page, viewport["width"])

    unmute.click()
    expect(mute).to_be_visible()
    expect(page.get_by_text("live", exact=True)).to_be_visible()

    with page.expect_request_finished(lambda request: request.url.endswith("/voice/call")):
        end_talk.click()
    expect(talk).to_be_visible()
    assert stops == ["DELETE"]
    assert page.locator("audio[autoplay][playsinline]").evaluate(
        "audio => audio.srcObject === null"
    )

    # Blurring after End talk collapses the pill and hides the ended status text.
    page.evaluate("() => document.activeElement?.blur?.()")
    expect(card).to_have_attribute("data-mobile-composer", "collapsed")
    expect(page.locator("[data-composer-voice] [role='status']")).to_be_hidden()

    # Long unbroken server errors stay visible and wrap cleanly without horizontal overflow.
    error_detail = (
        "Voice error: "
        "https://voice.example.test/sessions/unbroken_token_123456789012345678901234567890"
    )
    chat.contract.json(path, {"detail": error_detail}, method="POST", status=503)
    talk.click()
    status = page.get_by_text(error_detail, exact=True)
    expect(status).to_be_visible(timeout=10_000)
    page.evaluate("() => document.activeElement?.blur?.()")
    expect(status).to_be_visible()
    assert_within_viewport(box(status), viewport["width"])
    _assert_no_card_overflow(page, viewport["width"])
    # Right action group wraps Mic/Send onto their own row so long errors aren't crushed.
    send_after = box(page.locator('[data-composer-action="send"]'))
    voice_box = box(page.locator("[data-composer-voice]"))
    assert voice_box["y"] + voice_box["height"] <= send_after["y"] + 1


@pytest.mark.browser_context_args(user_agent=_ANDROID_MOBILE_UA, has_touch=True)
def test_voice_not_readable_error_falls_back_to_raw_real_media(
    page: Page,
    chat_session_contract: ChatSessionContract,
    loopback_voice_peer: _LoopbackVoicePeer,
) -> None:
    """When audio:true fails with NotReadableError, retry delegates raw constraints to real gUM."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    _wire_voice_routes(chat, loopback_voice_peer)

    page.set_viewport_size({"width": 390, "height": 844})
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
    page.add_init_script(
        """(() => {
          const original = navigator.mediaDevices.getUserMedia.bind(navigator.mediaDevices);
          window.__gumConstraints = [];
          navigator.mediaDevices.getUserMedia = async (constraints) => {
            window.__gumConstraints.push(constraints);
            if (window.__gumConstraints.length === 1) {
              throw new DOMException("Could not start audio source", "NotReadableError");
            }
            return original(constraints);
          };
        })();"""
    )
    page.goto(chat.url)
    chat.wait_for_stream()

    page.get_by_role("button", name="Talk", exact=True).click()
    expect(page.get_by_role("button", name="Mute", exact=True)).to_be_visible(timeout=10_000)
    expect(page.get_by_text("live", exact=True)).to_be_visible()
    assert page.evaluate("() => window.__gumConstraints") == [
        {"audio": True},
        {
            "audio": {
                "echoCancellation": False,
                "noiseSuppression": False,
                "autoGainControl": False,
            }
        },
    ]

    with page.expect_request_finished(lambda request: request.url.endswith("/voice/call")):
        page.get_by_role("button", name="End talk", exact=True).click()
    expect(page.get_by_role("button", name="Talk", exact=True)).to_be_visible()


@pytest.mark.browser_context_args(user_agent=_ANDROID_MOBILE_UA, has_touch=True)
def test_mobile_burn_rate_bar_does_not_overlap_bottom_run_command_row(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    """On a 390px phone screen, Set burn-rate budget clears the bottom Run command row."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    chat.circuit_breaker_available = True

    # Seed enough transcript turns to fill the viewport, ending with a Run command tool call row.
    history = list(reversed(transcript_items(10)))
    history.extend(
        [
            message_item(
                "user-run-cmd",
                "user",
                "Check the repository status.",
                response_id="resp-run-cmd",
            ),
            *tool_call_items(
                "call-run-cmd",
                "run_command",
                {"command": "git status --short && uv run pytest -q"},
                "On branch mine\nnothing to commit",
                response_id="resp-run-cmd",
            ),
        ]
    )
    chat.set_items(list(reversed(history)))

    viewport = {"width": 390, "height": 844}
    page.set_viewport_size(viewport)
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
    page.goto(chat.url)
    chat.wait_for_stream()

    budget_button = page.get_by_role("button", name="Set burn-rate budget")
    expect(budget_button).to_be_visible()

    transcript = page.locator(".session-chat-transcript")
    slot = page.locator("[data-circuit-breaker-slot]")
    card = page.locator("[data-composer-card]")
    tool_toggle = page.get_by_role("button", name="Called 1 tool")
    expect(tool_toggle).to_be_visible()
    assert_no_overlap(box(tool_toggle), box(budget_button))

    tool_toggle.click()
    command_row = page.get_by_text("git status --short", exact=False).last
    expect(command_row).to_be_visible()

    scroll_log = page.locator(".session-chat-transcript > [role='log']")
    scroller = scroll_log.evaluate_handle(
        """el => {
          if (el.scrollHeight > el.clientHeight) return el;
          return [...el.querySelectorAll('*')].find(
            node => node.scrollHeight > node.clientHeight + 4
          ) || el;
        }"""
    )
    scroller.evaluate("el => { el.scrollTop = el.scrollHeight; }")

    transcript_box = box(transcript)
    slot_box = box(slot)
    budget_box = box(budget_button)
    command_box = box(command_row)
    card_box = box(card)

    assert transcript_box["y"] + transcript_box["height"] <= slot_box["y"] + 1
    assert_no_overlap(command_box, budget_box)
    assert_no_overlap(command_box, slot_box)
    assert_no_overlap(slot_box, card_box)
    assert_within_viewport(budget_box, viewport["width"])
    assert page.evaluate("() => document.documentElement.scrollWidth") <= viewport["width"]

    # Content padding must track --session-transcript-overlap (0px + 1.5rem), not leave a blank
    # composer-height band between the last transcript child and the burn-rate bar.
    content = page.locator(".chat-conversation-content")
    content_padding_bottom = content.evaluate(
        "el => parseFloat(getComputedStyle(el).paddingBottom)"
    )
    assert content_padding_bottom == pytest.approx(24.0, abs=2.0)
    trailing_padding_gap = content.evaluate(
        """el => {
          const rect = el.getBoundingClientRect();
          const last = el.lastElementChild?.getBoundingClientRect();
          return last ? rect.bottom - last.bottom : rect.height;
        }"""
    )
    assert trailing_padding_gap == pytest.approx(24.0, abs=4.0)

    # Bottom edge fade must use the tighter 24px ramp so bottom rows stay crisp above the bar.
    mask_image = scroll_log.evaluate(
        "el => getComputedStyle(el).maskImage || getComputedStyle(el).webkitMaskImage || ''"
    )
    assert "calc(100% - 24px)" in mask_image

    # Scrolling up reveals ConversationScrollButton anchored ~1rem (16px) above the slot, not
    # floating a full composer height higher.
    scroller.evaluate("el => { el.scrollTop = 0; el.dispatchEvent(new Event('scroll')); }")
    scroll_button = scroll_log.locator("> button.rounded-full")
    expect(scroll_button).to_be_visible()
    scroll_btn_box = box(scroll_button)
    scroll_btn_gap = slot_box["y"] - (scroll_btn_box["y"] + scroll_btn_box["height"])
    assert 8 <= scroll_btn_gap <= 24, f"scroll button drifted above slot by {scroll_btn_gap}px"
    scroll_button.click()

    # Clicking Set burn-rate budget must work cleanly (not blocked by transcript stacking)
    # and the opened form must also stay clear of both the transcript and the composer.
    budget_button.click()
    budget_form = page.get_by_test_id("tree-budget-form")
    expect(budget_form).to_be_visible()
    assert box(transcript)["y"] + box(transcript)["height"] <= box(slot)["y"] + 1
    assert_no_overlap(box(budget_form), box(card))
    assert_within_viewport(box(budget_form), viewport["width"])


@pytest.mark.browser_context_args(user_agent=_ANDROID_MOBILE_UA, has_touch=True)
def test_voice_conversation_on_mobile_without_mic_button(
    page: Page,
    chat_session_contract: ChatSessionContract,
) -> None:
    """Without dictation on mobile, Talk + Send reserves 104px and Talk-only reserves 56px."""
    chat = chat_session_contract
    chat.voice_conversation_available = True
    viewport = {"width": 360, "height": 800}

    page.set_viewport_size(viewport)
    page.add_init_script(_ANDROID_SHELL_SCRIPT)
    page.add_init_script(_NO_WEB_SPEECH_SCRIPT)
    page.goto(chat.url)
    chat.wait_for_stream()

    card = page.locator("[data-composer-card]")
    expect(card).to_have_attribute("data-mobile-composer", "collapsed")
    assert page.locator('[data-composer-action="microphone"]').count() == 0

    talk = page.get_by_role("button", name="Talk", exact=True)
    expect(talk).to_be_visible()
    assert (
        card.evaluate(
            "el => getComputedStyle(el).getPropertyValue('--composer-compact-end').trim()"
        )
        == "104px"
    )
    talk_box = box(talk)
    send_box = box(page.locator('[data-composer-action="send"]'))
    input_box = box(page.get_by_label("Message the agent"))
    assert_no_overlap(input_box, talk_box)
    assert_no_overlap(talk_box, send_box)
    _assert_no_card_overflow(page, viewport["width"])

    # Verify the 1-action 56px CSS rule when only Talk is present inside a mobile composer.
    single_action_end = page.evaluate(
        """() => {
          const probe = document.createElement('div');
          probe.setAttribute('data-mobile-composer', 'collapsed');
          const btn = document.createElement('button');
          btn.setAttribute('data-composer-action', 'talk');
          probe.appendChild(btn);
          document.body.appendChild(probe);
          const value = getComputedStyle(probe).getPropertyValue('--composer-compact-end').trim();
          probe.remove();
          return value;
        }"""
    )
    assert single_action_end == "56px"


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
