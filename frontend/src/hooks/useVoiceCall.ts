import { useCallback, useEffect, useRef, useState } from "react";
import type { CallUiState } from "../types";

interface UseVoiceCallReturn {
  callState: CallUiState;
  isMuted: boolean;
  durationSeconds: number;
  errorMessage: string | null;
  audioRef: React.RefObject<HTMLAudioElement | null>;
  startCall: () => Promise<void>;
  endCall: () => void;
  toggleMute: () => void;
}

interface PendingCandidate {
  candidate: string;
  sdp_mid: string;
  sdp_mline_index: number;
}

export function useVoiceCall(): UseVoiceCallReturn {
  const [callState, setCallState] = useState<CallUiState>("ready");
  const [isMuted, setIsMuted] = useState(false);
  const [durationSeconds, setDurationSeconds] = useState(0);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  const audioRef = useRef<HTMLAudioElement | null>(null);
  const pcRef = useRef<RTCPeerConnection | null>(null);
  const micStreamRef = useRef<MediaStream | null>(null);
  const sessionIdRef = useRef<string | null>(null);
  const pcIdRef = useRef<string | null>(null);
  const pendingCandidatesRef = useRef<PendingCandidate[]>([]);
  const audioCtxRef = useRef<AudioContext | null>(null);
  const levelIntervalRef = useRef<number | null>(null);
  const timerIntervalRef = useRef<number | null>(null);

  const cleanupMedia = useCallback((nextState: CallUiState) => {
    if (levelIntervalRef.current !== null) {
      window.clearInterval(levelIntervalRef.current);
      levelIntervalRef.current = null;
    }
    if (timerIntervalRef.current !== null) {
      window.clearInterval(timerIntervalRef.current);
      timerIntervalRef.current = null;
    }
    if (audioCtxRef.current) {
      audioCtxRef.current.close().catch(() => {});
      audioCtxRef.current = null;
    }
    if (pcRef.current) {
      pcRef.current.ontrack = null;
      pcRef.current.onicecandidate = null;
      pcRef.current.onconnectionstatechange = null;
      pcRef.current.close();
      pcRef.current = null;
    }
    if (micStreamRef.current) {
      micStreamRef.current.getTracks().forEach((track) => track.stop());
      micStreamRef.current = null;
    }
    if (audioRef.current) {
      audioRef.current.srcObject = null;
    }
    sessionIdRef.current = null;
    pcIdRef.current = null;
    pendingCandidatesRef.current = [];
    setIsMuted(false);
    setCallState(nextState);
  }, []);

  const endCall = useCallback(() => {
    cleanupMedia("ended");
  }, [cleanupMedia]);

  const toggleMute = useCallback(() => {
    const stream = micStreamRef.current;
    if (!stream) return;
    setIsMuted((prev) => {
      const next = !prev;
      stream.getAudioTracks().forEach((t) => {
        t.enabled = !next;
      });
      return next;
    });
  }, []);

  const sendIcePatch = useCallback(async (candidates: PendingCandidate[]) => {
    const sessionId = sessionIdRef.current;
    const pcId = pcIdRef.current;
    if (!sessionId || !pcId || candidates.length === 0) return;

    await fetch(`/sessions/${sessionId}/api/offer`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ pc_id: pcId, candidates }),
    }).catch(() => {});
  }, []);

  const startCall = useCallback(async () => {
    setErrorMessage(null);
    setDurationSeconds(0);
    setCallState("connecting");

    try {
      const micStream = await navigator.mediaDevices.getUserMedia({
        audio: {
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      micStreamRef.current = micStream;

      const startRes = await fetch("/start", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ enableDefaultIceServers: true }),
      });
      if (!startRes.ok) {
        const detail = await startRes.text();
        throw new Error(`Signaling /start failed (${startRes.status}): ${detail}`);
      }
      const startData = (await startRes.json()) as {
        sessionId: string;
        iceConfig?: RTCConfiguration;
      };
      sessionIdRef.current = startData.sessionId;

      const pc = new RTCPeerConnection(startData.iceConfig ?? {});
      pcRef.current = pc;

      micStream.getTracks().forEach((track) => pc.addTrack(track, micStream));

      // Create data channel so Pipecat SmallWebRTC SCTP initializes cleanly alongside /prebuilt/
      pc.createDataChannel("rtvi-chat", { ordered: true });

      pc.onicecandidate = (event) => {
        if (!event.candidate || !event.candidate.candidate) return;
        const payload: PendingCandidate = {
          candidate: event.candidate.candidate,
          sdp_mid: event.candidate.sdpMid ?? "0",
          sdp_mline_index: event.candidate.sdpMLineIndex ?? 0,
        };
        if (pcIdRef.current) {
          void sendIcePatch([payload]);
        } else {
          pendingCandidatesRef.current.push(payload);
        }
      };

      pc.ontrack = (event) => {
        const [remoteStream] = event.streams;
        if (!remoteStream) return;
        if (audioRef.current) {
          audioRef.current.srcObject = remoteStream;
          audioRef.current.play().catch(() => {});
        }
        try {
          const ctx = new AudioContext();
          audioCtxRef.current = ctx;
          const source = ctx.createMediaStreamSource(remoteStream);
          const analyser = ctx.createAnalyser();
          analyser.fftSize = 256;
          source.connect(analyser);
          const buf = new Uint8Array(analyser.frequencyBinCount);
          let silentTicks = 0;

          levelIntervalRef.current = window.setInterval(() => {
            analyser.getByteTimeDomainData(buf);
            let peak = 0;
            for (let i = 0; i < buf.length; i += 1) {
              const delta = Math.abs(buf[i] - 128);
              if (delta > peak) peak = delta;
            }
            if (peak > 4) {
              silentTicks = 0;
              setCallState((prev) =>
                prev === "listening" || prev === "connecting" ? "speaking" : prev
              );
            } else {
              silentTicks += 1;
              if (silentTicks >= 4) {
                setCallState((prev) => (prev === "speaking" ? "listening" : prev));
              }
            }
          }, 120);
        } catch {
          // AudioContext analyser is purely cosmetic; playback continues via <audio>.
        }
      };

      pc.onconnectionstatechange = () => {
        if (pc.connectionState === "connected") {
          setCallState((prev) => (prev === "connecting" ? "listening" : prev));
          if (timerIntervalRef.current === null) {
            timerIntervalRef.current = window.setInterval(() => {
              setDurationSeconds((s) => s + 1);
            }, 1000);
          }
        } else if (
          pc.connectionState === "disconnected" ||
          pc.connectionState === "closed" ||
          pc.connectionState === "failed"
        ) {
          cleanupMedia(pc.connectionState === "failed" ? "error" : "ended");
        }
      };

      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);

      const offerRes = await fetch(`/sessions/${startData.sessionId}/api/offer`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          sdp: pc.localDescription?.sdp ?? offer.sdp,
          type: pc.localDescription?.type ?? offer.type,
        }),
      });
      if (!offerRes.ok) {
        const detail = await offerRes.text();
        throw new Error(`WebRTC offer failed (${offerRes.status}): ${detail}`);
      }
      const answer = (await offerRes.json()) as {
        sdp: string;
        type: RTCSdpType;
        pc_id?: string;
      };
      if (answer.pc_id) {
        pcIdRef.current = answer.pc_id;
      }

      await pc.setRemoteDescription({ sdp: answer.sdp, type: answer.type });
      if (pendingCandidatesRef.current.length > 0) {
        const flushed = [...pendingCandidatesRef.current];
        pendingCandidatesRef.current = [];
        await sendIcePatch(flushed);
      }
    } catch (err) {
      const msg =
        err instanceof Error ? err.message : "Could not connect microphone or WebRTC call.";
      setErrorMessage(msg);
      cleanupMedia("error");
    }
  }, [cleanupMedia, sendIcePatch]);

  useEffect(() => {
    return () => {
      cleanupMedia("ready");
    };
  }, [cleanupMedia]);

  return {
    callState,
    isMuted,
    durationSeconds,
    errorMessage,
    audioRef,
    startCall,
    endCall,
    toggleMute,
  };
}
