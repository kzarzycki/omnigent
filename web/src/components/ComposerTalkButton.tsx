import { useEffect, useRef, useState } from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";

type VoiceState = "idle" | "connecting" | "live" | "muted" | "ended" | "error";

interface Call {
  peer?: RTCPeerConnection;
  stream?: MediaStream;
  voiceId?: string;
  closed: boolean;
}

export function ComposerTalkButton({
  sessionId,
  disabled,
}: {
  sessionId: string;
  disabled?: boolean;
}) {
  const info = useServerInfo();
  const [state, setState] = useState<VoiceState>("idle");
  const [error, setError] = useState("");
  const active = useRef<Call | null>(null);
  const audio = useRef<HTMLAudioElement>(null);
  const path = `/v1/sessions/${encodeURIComponent(sessionId)}/voice`;

  async function close(call: Call) {
    if (!call.closed) {
      call.closed = true;
      call.peer?.close();
      call.stream?.getTracks().forEach((track) => track.stop());
    }
    if (active.current === call) {
      active.current = null;
      if (audio.current) audio.current.srcObject = null;
    }
    if (call.voiceId) {
      const id = call.voiceId;
      call.voiceId = undefined;
      await authenticatedFetch(`${path}/${encodeURIComponent(id)}`, { method: "DELETE" });
    }
  }

  useEffect(() => {
    return () => {
      if (active.current) void close(active.current).catch(() => {});
    };
    // Each call belongs to the session that opened it.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [sessionId]);

  async function start() {
    const call: Call = { closed: false };
    active.current = call;
    setState("connecting");
    setError("");
    try {
      const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      call.stream = stream;
      if (call.closed) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      const peer = new RTCPeerConnection();
      call.peer = peer;
      stream.getTracks().forEach((track) => peer.addTrack(track, stream));
      peer.createDataChannel("oai-events");
      peer.ontrack = (event) => {
        if (audio.current && !call.closed) {
          audio.current.srcObject = event.streams[0] ?? new MediaStream([event.track]);
        }
      };
      peer.onconnectionstatechange = () => {
        if (call.closed) return;
        if (peer.connectionState === "connected") {
          setState(
            call.stream?.getAudioTracks().every((track) => !track.enabled) ? "muted" : "live",
          );
        }
        const connectionState = peer.connectionState;
        if (["failed", "closed", "disconnected"].includes(connectionState)) {
          void close(call).catch(() => {});
          if (connectionState === "failed") {
            setError("The voice connection failed.");
            setState("error");
          } else {
            setState("ended");
          }
        }
      };
      const offer = await peer.createOffer();
      await peer.setLocalDescription(offer);
      // Signaling carries one SDP offer, not trickled candidates.
      if (peer.iceGatheringState !== "complete") {
        await new Promise<void>((resolve) => {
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
      if (call.closed) return;
      const response = await authenticatedFetch(path, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ sdp: peer.localDescription?.sdp }),
      });
      if (!response.ok) throw await apiErrorFromResponse(response);
      const result = await response.json();
      call.voiceId = result.voice_id;
      if (call.closed) {
        await close(call);
        return;
      }
      await peer.setRemoteDescription({ type: "answer", sdp: result.sdp });
    } catch (cause) {
      if (call.closed) return;
      void close(call).catch(() => {});
      setError(
        typeof cause === "object" &&
          cause !== null &&
          "name" in cause &&
          cause.name === "NotAllowedError"
          ? "Microphone permission denied."
          : cause instanceof Error
            ? cause.message
            : "Could not connect the voice call.",
      );
      setState("error");
    }
  }

  if (info === "loading" || !info.voice_conversation_available) return null;
  const ongoing = state === "connecting" || state === "live" || state === "muted";
  return (
    <div className="flex items-center gap-1">
      <audio ref={audio} autoPlay />
      <button
        type="button"
        className="rounded-md px-2 text-xs"
        disabled={disabled && !ongoing}
        onClick={() => {
          if (active.current) {
            void close(active.current).catch(() => {});
            setState("ended");
          } else {
            void start();
          }
        }}
      >
        {ongoing ? "End talk" : "Talk"}
      </button>
      {(state === "live" || state === "muted") && (
        <button
          type="button"
          className="rounded-md px-2 text-xs"
          onClick={() => {
            const muted = state === "live";
            active.current?.stream?.getAudioTracks().forEach((track) => {
              track.enabled = !muted;
            });
            setState(muted ? "muted" : "live");
          }}
        >
          {state === "muted" ? "Unmute" : "Mute"}
        </button>
      )}
      <span role="status" className="text-xs">
        {state === "error" ? error : state === "idle" ? "" : state}
      </span>
    </div>
  );
}
