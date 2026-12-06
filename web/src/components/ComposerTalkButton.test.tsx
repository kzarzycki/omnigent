import { act, cleanup, fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { CapabilitiesContext } from "@/lib/CapabilitiesContext";
import type { ServerInfo } from "@/lib/capabilities";
import type * as Identity from "@/lib/identity";
import { ComposerTalkButton } from "./ComposerTalkButton";

const fetcher = vi.hoisted(() => vi.fn());
vi.mock("@/lib/identity", async (importOriginal) => ({
  ...(await importOriginal<typeof Identity>()),
  authenticatedFetch: fetcher,
}));

const availableCapabilities = { voice_conversation_available: true } as ServerInfo;
const unavailableCapabilities = { voice_conversation_available: false } as ServerInfo;

function mount(available = true) {
  const capabilities = available ? availableCapabilities : unavailableCapabilities;
  return render(
    <CapabilitiesContext.Provider value={capabilities}>
      <ComposerTalkButton sessionId="session" />
    </CapabilitiesContext.Provider>,
  );
}

function installPeer() {
  const track = { enabled: true, stop: vi.fn() };
  const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
  vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: vi.fn(async () => stream) } });
  const peer = {
    connectionState: "new",
    iceGatheringState: "complete",
    createDataChannel: vi.fn(),
    addTrack: vi.fn(),
    createOffer: vi.fn(async () => ({ type: "offer", sdp: "offer" })),
    setLocalDescription: vi.fn(),
    localDescription: { sdp: "offer" },
    setRemoteDescription: vi.fn(),
    close: vi.fn(),
    onconnectionstatechange: () => {},
  };
  vi.stubGlobal(
    "RTCPeerConnection",
    vi.fn(function () {
      return peer;
    }),
  );
  return { track, peer };
}

afterEach(() => {
  cleanup();
  vi.unstubAllGlobals();
  vi.resetAllMocks();
});

describe("ComposerTalkButton", () => {
  it("waits for ICE candidates before posting the non-trickle offer", async () => {
    const { peer } = installPeer();
    peer.iceGatheringState = "gathering";
    const listeners = new Map<string, () => void>();
    Object.assign(peer, {
      addEventListener: (name: string, fn: () => void) => listeners.set(name, fn),
      removeEventListener: (name: string) => listeners.delete(name),
    });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(listeners.has("icegatheringstatechange")).toBe(true));
    expect(fetcher).not.toHaveBeenCalled();
    peer.localDescription.sdp = "offer with candidates";
    peer.iceGatheringState = "complete";
    act(() => listeners.get("icegatheringstatechange")?.());
    await waitFor(() => expect(fetcher).toHaveBeenCalledTimes(1));
    expect(JSON.parse(fetcher.mock.calls[0][1].body)).toEqual({ sdp: "offer with candidates" });
  });

  it("is hidden when the server does not support voice", () => {
    mount(false);
    expect(screen.queryByRole("button", { name: "Talk" })).toBeNull();
  });

  it("shows connecting, live and muted, and releases the microphone on end", async () => {
    const { track, peer } = installPeer();
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    fetcher.mockResolvedValueOnce({ ok: true });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    expect(screen.getByRole("status").textContent).toBe("connecting");
    await waitFor(() =>
      expect(peer.setRemoteDescription).toHaveBeenCalledWith({
        type: "answer",
        sdp: "answer",
      }),
    );
    act(() => {
      peer.connectionState = "connected";
      peer.onconnectionstatechange();
    });
    expect(screen.getByRole("status").textContent).toBe("live");
    fireEvent.click(screen.getByRole("button", { name: "Mute" }));
    expect(track.enabled).toBe(false);
    expect(screen.getByRole("status").textContent).toBe("muted");
    fireEvent.click(screen.getByRole("button", { name: "Unmute" }));
    expect(track.enabled).toBe(true);
    fireEvent.click(screen.getByRole("button", { name: "End talk" }));
    expect(track.stop).toHaveBeenCalledOnce();
    expect(peer.close).toHaveBeenCalledOnce();
    expect(fetcher).toHaveBeenLastCalledWith("/v1/sessions/session/voice/call", {
      method: "DELETE",
    });
    expect(screen.getByRole("button", { name: "Talk" })).toBeTruthy();
  });

  it("preserves a connection failure reason when closing the peer", async () => {
    const { track, peer } = installPeer();
    peer.close.mockImplementation(() => {
      peer.connectionState = "closed";
    });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    fetcher.mockResolvedValueOnce({ ok: true });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    act(() => {
      peer.connectionState = "failed";
      peer.onconnectionstatechange();
    });
    expect(screen.getByRole("status").textContent).toBe("The voice connection failed.");
    expect(track.stop).toHaveBeenCalledOnce();
  });

  it("shows the server refusal and releases the microphone", async () => {
    const { track, peer } = installPeer();
    fetcher.mockResolvedValueOnce({
      ok: false,
      json: async () => ({ detail: "Voice conversation requires a Codex ChatGPT login." }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(
        "Voice conversation requires a Codex ChatGPT login.",
      ),
    );
    expect(track.stop).toHaveBeenCalledOnce();
    expect(peer.close).toHaveBeenCalledOnce();
  });

  it("shows a plain error when microphone permission is denied", async () => {
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => {
          throw new DOMException("Denied", "NotAllowedError");
        }),
      },
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe("Microphone permission denied."),
    );
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("treats SecurityError as microphone permission denied and marks voice active on error", async () => {
    vi.stubGlobal("navigator", {
      mediaDevices: {
        getUserMedia: vi.fn(async () => {
          throw new DOMException("Insecure", "SecurityError");
        }),
      },
    });
    const { container } = mount();
    const wrapper = container.querySelector("[data-composer-voice]")!;
    expect(wrapper.getAttribute("data-composer-voice-active")).toBeNull();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe("Microphone permission denied."),
    );
    expect(wrapper.getAttribute("data-composer-voice-active")).toBe("true");
  });

  it("shows a clear error when mediaDevices is unavailable", async () => {
    vi.stubGlobal("navigator", {});
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(
        "Microphone capture is unavailable in this browser.",
      ),
    );
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("shows a clear error and releases the mic when RTCPeerConnection is unavailable", async () => {
    const track = { enabled: true, stop: vi.fn() };
    const stream = { getTracks: () => [track], getAudioTracks: () => [track] };
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia: vi.fn(async () => stream) } });
    vi.stubGlobal("RTCPeerConnection", undefined);
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe(
        "Voice calls are not supported in this browser.",
      ),
    );
    expect(track.stop).toHaveBeenCalledOnce();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("renders playsInline audio and nudges play() when remote audio arrives", async () => {
    const { peer } = installPeer();
    let ontrack: ((event: { streams: MediaStream[]; track: MediaStreamTrack }) => void) | undefined;
    Object.defineProperty(peer, "ontrack", {
      set(fn) {
        ontrack = fn;
      },
      get() {
        return ontrack;
      },
    });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    const { container } = mount();
    const audioEl = container.querySelector("audio")!;
    expect(audioEl.hasAttribute("playsinline")).toBe(true);
    const playSpy = vi.fn(() => Promise.resolve());
    Object.defineProperty(audioEl, "play", { value: playSpy, configurable: true });
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    const remoteStream = {} as MediaStream;
    act(() => {
      ontrack?.({ streams: [remoteStream], track: {} as MediaStreamTrack });
    });
    expect(audioEl.srcObject).toBe(remoteStream);
    expect(playSpy).toHaveBeenCalledOnce();
  });

  it("retries getUserMedia without audio processing on NotReadableError and reaches live", async () => {
    const { track, peer } = installPeer();
    const fallbackStream = { getTracks: () => [track], getAudioTracks: () => [track] };
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Could not start audio source", "NotReadableError"))
      .mockResolvedValueOnce(fallbackStream);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    expect(getUserMedia).toHaveBeenNthCalledWith(1, { audio: true });
    expect(getUserMedia).toHaveBeenNthCalledWith(2, {
      audio: {
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    act(() => {
      peer.connectionState = "connected";
      peer.onconnectionstatechange();
    });
    expect(screen.getByRole("status").textContent).toBe("live");
  });

  it("retries getUserMedia when an error message says Could not start audio source", async () => {
    const { track, peer } = installPeer();
    const fallbackStream = { getTracks: () => [track], getAudioTracks: () => [track] };
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new Error("Could not start audio source"))
      .mockResolvedValueOnce(fallbackStream);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call", sdp: "answer" }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    expect(getUserMedia).toHaveBeenCalledTimes(2);
  });

  it("surfaces the fallback error when raw audio retry also fails", async () => {
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Could not start audio source", "NotReadableError"))
      .mockRejectedValueOnce(new DOMException("Hardware audio busy", "NotReadableError"));
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(screen.getByRole("status").textContent).toBe("Hardware audio busy"));
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("does not retry on NotAllowedError even if message mentions audio source", async () => {
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Could not start audio source", "NotAllowedError"));
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() =>
      expect(screen.getByRole("status").textContent).toBe("Microphone permission denied."),
    );
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("does not retry when the call was ended before the first getUserMedia rejected", async () => {
    let rejectFirst!: (reason?: unknown) => void;
    const getUserMedia = vi.fn(
      () =>
        new Promise<MediaStream>((_resolve, reject) => {
          rejectFirst = reject;
        }),
    );
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    fireEvent.click(screen.getByRole("button", { name: "End talk" }));
    await act(async () => {
      rejectFirst(new DOMException("Could not start audio source", "NotReadableError"));
      await Promise.resolve();
    });
    expect(getUserMedia).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("status").textContent).toBe("ended");
  });

  it("stops fallback audio tracks immediately if ended while retry is pending", async () => {
    const track = { enabled: true, stop: vi.fn() };
    const fallbackStream = { getTracks: () => [track], getAudioTracks: () => [track] };
    let resolveRetry!: (value: MediaStream) => void;
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Could not start audio source", "NotReadableError"))
      .mockImplementationOnce(
        () =>
          new Promise<MediaStream>((resolve) => {
            resolveRetry = resolve;
          }),
      );
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(getUserMedia).toHaveBeenCalledTimes(2));
    fireEvent.click(screen.getByRole("button", { name: "End talk" }));
    await act(async () => {
      resolveRetry(fallbackStream as unknown as MediaStream);
      await Promise.resolve();
    });
    expect(track.stop).toHaveBeenCalledOnce();
    expect(fetcher).not.toHaveBeenCalled();
  });

  it("retries getUserMedia on NotReadableError even with a different error message", async () => {
    const { track, peer } = installPeer();
    const fallbackStream = { getTracks: () => [track], getAudioTracks: () => [track] };
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("Device in use", "NotReadableError"))
      .mockResolvedValueOnce(fallbackStream);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call_name_only", sdp: "answer" }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(getUserMedia).toHaveBeenNthCalledWith(1, { audio: true });
    expect(getUserMedia).toHaveBeenNthCalledWith(2, {
      audio: {
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
    expect(track.stop).not.toHaveBeenCalled();
  });

  it("retries getUserMedia on NotReadableError with an empty message", async () => {
    const { track, peer } = installPeer();
    const fallbackStream = { getTracks: () => [track], getAudioTracks: () => [track] };
    const getUserMedia = vi
      .fn()
      .mockRejectedValueOnce(new DOMException("", "NotReadableError"))
      .mockResolvedValueOnce(fallbackStream);
    vi.stubGlobal("navigator", { mediaDevices: { getUserMedia } });
    fetcher.mockResolvedValueOnce({
      ok: true,
      json: async () => ({ voice_id: "call_empty_msg", sdp: "answer" }),
    });
    mount();
    fireEvent.click(screen.getByRole("button", { name: "Talk" }));
    await waitFor(() => expect(peer.setRemoteDescription).toHaveBeenCalled());
    expect(getUserMedia).toHaveBeenCalledTimes(2);
    expect(getUserMedia).toHaveBeenNthCalledWith(2, {
      audio: {
        echoCancellation: false,
        noiseSuppression: false,
        autoGainControl: false,
      },
    });
  });
});
