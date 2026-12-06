import { useEffect, useRef, useState } from "react";
import { AudioLinesIcon } from "lucide-react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";

type VoiceState = "idle" | "connecting" | "live" | "muted" | "ended" | "error";

const RAW_AUDIO_CONSTRAINTS: MediaStreamConstraints = {
  audio: {
    echoCancellation: false,
    noiseSuppression: false,
    autoGainControl: false,
  },
};

function isPermissionDeniedError(cause: unknown): boolean {
  return (
    typeof cause === "object" &&
    cause !== null &&
    "name" in cause &&
    (cause.name === "NotAllowedError" || cause.name === "SecurityError")
  );
}

function errorMessageFromCause(cause: unknown): string {
  if (isPermissionDeniedError(cause)) {
    return "Microphone permission denied.";
  }
  if (
    typeof cause === "object" &&
    cause !== null &&
    "message" in cause &&
    typeof cause.message === "string" &&
    cause.message.length > 0
  ) {
    return cause.message;
  }
  return "Could not connect the voice call.";
}

function isAudioSourceStartError(cause: unknown): boolean {
  if (isPermissionDeniedError(cause) || typeof cause !== "object" || cause === null) {
    return false;
  }
  if ("name" in cause && cause.name === "NotReadableError") {
    return true;
  }
  return (
    "message" in cause &&
    typeof cause.message === "string" &&
    /could not start audio source/i.test(cause.message)
  );
}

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
      if (!navigator.mediaDevices?.getUserMedia) {
        throw new Error("Microphone capture is unavailable in this browser.");
      }
      let stream: MediaStream;
      try {
        stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      } catch (cause) {
        if (call.closed) return;
        if (!isAudioSourceStartError(cause)) throw cause;
        // Older Android WebView builds without MODIFY_AUDIO_SETTINGS reject
        // MODE_IN_COMMUNICATION audio processing; retry with raw audio capture.
        stream = await navigator.mediaDevices.getUserMedia(RAW_AUDIO_CONSTRAINTS);
      }
      call.stream = stream;
      if (call.closed) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      if (typeof RTCPeerConnection === "undefined") {
        throw new Error("Voice calls are not supported in this browser.");
      }
      const peer = new RTCPeerConnection();
      call.peer = peer;
      stream.getTracks().forEach((track) => peer.addTrack(track, stream));
      peer.createDataChannel("oai-events");
      peer.ontrack = (event) => {
        if (audio.current && !call.closed) {
          audio.current.srcObject = event.streams[0] ?? new MediaStream([event.track]);
          try {
            void audio.current.play?.()?.catch?.(() => {});
          } catch {
            // Autoplay playback nudges are best-effort across mobile browsers.
          }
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
      setError(errorMessageFromCause(cause));
      setState("error");
    }
  }

  if (info === "loading" || !info.voice_conversation_available) return null;
  const ongoing = state === "connecting" || state === "live" || state === "muted";
  const keepExpanded = ongoing || state === "error";
  return (
    <div
      data-composer-voice
      data-voice-state={state}
      data-composer-voice-active={keepExpanded ? "true" : undefined}
      className="flex min-w-0 max-w-full flex-wrap items-center justify-end gap-1"
    >
      <audio ref={audio} autoPlay playsInline />
      <span
        role="status"
        className={cn(
          "min-w-0 max-w-full break-words text-xs",
          state === "error" ? "text-destructive" : "text-muted-foreground",
          state === "idle" && "empty:hidden",
        )}
      >
        {state === "error" ? error : state === "idle" ? "" : state}
      </span>
      {(state === "live" || state === "muted") && (
        <button
          type="button"
          className="inline-flex h-8 shrink-0 items-center justify-center rounded-md px-2 text-xs text-muted-foreground transition-colors hover:bg-accent hover:text-foreground max-md:min-h-[44px] max-md:px-3 md:h-7"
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
      <button
        type="button"
        data-composer-action="talk"
        data-voice-ongoing={ongoing ? "true" : undefined}
        title={ongoing ? "End talk" : "Talk"}
        className={cn(
          "inline-flex shrink-0 items-center justify-center gap-1 rounded-md px-2 text-xs transition-colors",
          "text-muted-foreground hover:bg-accent hover:text-foreground disabled:pointer-events-none disabled:opacity-50",
          ongoing
            ? "h-8 bg-destructive/10 text-destructive hover:bg-destructive/15 hover:text-destructive max-md:min-h-[44px] max-md:px-3"
            : "h-8 md:h-7",
        )}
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
        {!ongoing && <AudioLinesIcon className="size-4 shrink-0" aria-hidden />}
        <span className={ongoing ? undefined : "max-md:sr-only"}>
          {ongoing ? "End talk" : "Talk"}
        </span>
      </button>
    </div>
  );
}
