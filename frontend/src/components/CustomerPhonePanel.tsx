import { useEffect, useRef } from "react";
import {
  AlertCircle,
  CheckCircle2,
  Mic,
  MicOff,
  Phone,
  PhoneOff,
  Volume2,
  Wrench,
} from "lucide-react";
import type { MockSmsConnectionStatus } from "../hooks/useMockSms";
import type {
  CallUiState,
  FlowNodeName,
  MockSmsOtp,
  OtpStatus,
  ToolStatus,
  TranscriptItem,
} from "../types";
import { MockSmsBox } from "./MockSmsBox";
import { TestCheatSheet } from "./TestCheatSheet";

interface CustomerPhonePanelProps {
  callState: CallUiState;
  isMuted: boolean;
  durationSeconds: number;
  errorMessage: string | null;
  audioRef: React.RefObject<HTMLAudioElement | null>;
  onStartCall: () => void;
  onEndCall: () => void;
  onToggleMute: () => void;
  currentNode: FlowNodeName;
  otpStatus: OtpStatus;
  verifiedCustomerName: string | null;
  awaitingConfirmation: boolean;
  timeline: TranscriptItem[];
  mockSmsEnabled: boolean;
  mockSmsWsStatus: MockSmsConnectionStatus;
  latestOtp: MockSmsOtp | null;
  otpSecondsLeft: number;
}

const FLOW_STEPS: Array<{ key: FlowNodeName; num: string; label: string }> = [
  { key: "greet_and_identify", num: "1", label: "Identify" },
  { key: "verify_otp", num: "2", label: "Verify OTP" },
  { key: "authenticated_support", num: "3", label: "Support" },
  { key: "confirm_action", num: "4", label: "Confirm" },
  { key: "human_handoff", num: "5", label: "Handoff" },
];

const CALL_STATE_BADGE: Record<CallUiState, { label: string; cls: string }> = {
  ready: { label: "Ready", cls: "bg-slate-100 text-slate-700" },
  connecting: { label: "Connecting…", cls: "bg-amber-100 text-amber-800" },
  listening: { label: "Listening", cls: "bg-emerald-100 text-emerald-800" },
  speaking: { label: "Maya Speaking", cls: "bg-indigo-100 text-indigo-800" },
  ended: { label: "Call Ended", cls: "bg-slate-200 text-slate-700" },
  error: { label: "Error", cls: "bg-rose-100 text-rose-800" },
};

const TOOL_CHIP_CLS: Record<ToolStatus, string> = {
  ok: "border-emerald-200 bg-emerald-50 text-emerald-800",
  pending: "border-amber-200 bg-amber-50 text-amber-800",
  blocked: "border-rose-200 bg-rose-50 text-rose-700",
  error: "border-slate-200 bg-slate-100 text-slate-700",
};

function formatDuration(secs: number): string {
  const m = Math.floor(secs / 60);
  const s = secs % 60;
  return `${m.toString().padStart(2, "0")}:${s.toString().padStart(2, "0")}`;
}

export function CustomerPhonePanel({
  callState,
  isMuted,
  durationSeconds,
  errorMessage,
  audioRef,
  onStartCall,
  onEndCall,
  onToggleMute,
  currentNode,
  otpStatus,
  verifiedCustomerName,
  awaitingConfirmation,
  timeline,
  mockSmsEnabled,
  mockSmsWsStatus,
  latestOtp,
  otpSecondsLeft,
}: CustomerPhonePanelProps) {
  const scrollEndRef = useRef<HTMLDivElement | null>(null);
  const isInCall =
    callState === "connecting" || callState === "listening" || callState === "speaking";

  useEffect(() => {
    scrollEndRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [timeline.length]);

  const badge = CALL_STATE_BADGE[callState];

  return (
    <section className="flex min-h-0 flex-col gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-xs">
      <audio ref={audioRef} autoPlay playsInline className="hidden" />

      {/* Top Call Bar */}
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-slate-100 pb-3">
        <div>
          <div className="flex items-center gap-2">
            <h2 className="text-base font-semibold text-slate-900">Customer Phone</h2>
            <span className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${badge.cls}`}>
              {callState === "speaking" && <Volume2 className="mr-1 inline h-3 w-3" />}
              {badge.label}
            </span>
            {verifiedCustomerName && (
              <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-0.5 text-xs font-medium text-emerald-800">
                <CheckCircle2 className="h-3 w-3" />
                {verifiedCustomerName}
              </span>
            )}
          </div>
          <p className="mt-0.5 text-xs text-slate-500">
            WebRTC Audio · Duration <span className="font-mono">{formatDuration(durationSeconds)}</span>
          </p>
        </div>

        <div className="flex items-center gap-2">
          <button
            type="button"
            disabled={!isInCall}
            onClick={onToggleMute}
            className={`inline-flex items-center gap-1.5 rounded-lg border px-3 py-2 text-xs font-medium transition ${
              !isInCall
                ? "cursor-not-allowed border-slate-100 bg-slate-50 text-slate-400"
                : isMuted
                  ? "border-amber-300 bg-amber-50 text-amber-800 hover:bg-amber-100"
                  : "border-slate-200 bg-white text-slate-700 hover:bg-slate-50"
            }`}
          >
            {isMuted ? <MicOff className="h-3.5 w-3.5" /> : <Mic className="h-3.5 w-3.5" />}
            {isMuted ? "Unmute" : "Mute"}
          </button>

          {!isInCall ? (
            <button
              type="button"
              onClick={onStartCall}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3.5 py-2 text-xs font-semibold text-white shadow-xs transition hover:bg-indigo-700"
            >
              <Phone className="h-3.5 w-3.5" />
              Call Support
            </button>
          ) : (
            <button
              type="button"
              onClick={onEndCall}
              className="inline-flex items-center gap-1.5 rounded-lg bg-rose-600 px-3.5 py-2 text-xs font-semibold text-white shadow-xs transition hover:bg-rose-700"
            >
              <PhoneOff className="h-3.5 w-3.5" />
              Hang Up
            </button>
          )}
        </div>
      </div>

      {errorMessage && (
        <div className="flex items-start gap-2 rounded-lg border border-rose-200 bg-rose-50 px-3 py-2 text-xs text-rose-800">
          <AlertCircle className="mt-0.5 h-4 w-4 shrink-0" />
          <span>{errorMessage}</span>
        </div>
      )}

      {/* 5-Stage Flow Stepper */}
      <div className="rounded-xl border border-slate-100 bg-slate-50 p-2.5">
        <div className="grid grid-cols-5 gap-1.5">
          {FLOW_STEPS.map((step) => {
            const active = currentNode === step.key;
            const confirmLoopHighlight = step.key === "confirm_action" && awaitingConfirmation;
            return (
              <div
                key={step.key}
                className={`rounded-lg border px-2 py-1.5 text-center transition ${
                  active
                    ? step.key === "human_handoff"
                      ? "border-rose-300 bg-rose-50 text-rose-800 shadow-xs"
                      : confirmLoopHighlight
                        ? "border-amber-300 bg-amber-50 text-amber-900 shadow-xs"
                        : "border-indigo-300 bg-indigo-50 text-indigo-800 shadow-xs"
                    : "border-slate-200 bg-white text-slate-500"
                }`}
              >
                <div className="font-mono text-[10px] font-semibold opacity-75">
                  {step.num}
                  {step.key === "confirm_action" ? " ↺" : ""}
                </div>
                <div className="truncate text-[11px] font-semibold">{step.label}</div>
              </div>
            );
          })}
        </div>
        {awaitingConfirmation && (
          <p className="mt-1.5 text-center text-[11px] font-medium text-amber-800">
            Spoken confirmation read-back pending — waiting for clear yes / no
          </p>
        )}
      </div>

      {/* Live Mock SMS OTP Box */}
      <MockSmsBox
        mockSmsEnabled={mockSmsEnabled}
        wsStatus={mockSmsWsStatus}
        latestOtp={latestOtp}
        secondsLeft={otpSecondsLeft}
        callOtpStatus={otpStatus}
      />

      {/* Live Transcript + Inline Tool Events */}
      <div className="flex min-h-[240px] flex-1 flex-col overflow-hidden rounded-xl border border-slate-200 bg-slate-50/70">
        <div className="flex items-center justify-between border-b border-slate-200 bg-white px-3 py-2">
          <span className="text-xs font-semibold uppercase tracking-wide text-slate-600">
            Live Call Transcript
          </span>
          <span className="font-mono text-[11px] text-slate-400">{timeline.length} events</span>
        </div>

        <div className="flex-1 space-y-2.5 overflow-y-auto p-3">
          {timeline.length === 0 ? (
            <p className="py-8 text-center text-xs text-slate-400">
              Click <span className="font-semibold text-slate-600">Call Support</span> to start a
              voice conversation with Maya.
            </p>
          ) : (
            timeline.map((item) => {
              if (item.kind === "tool") {
                const status = item.toolStatus ?? "ok";
                return (
                  <div key={item.id} className="flex justify-center">
                    <span
                      className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium ${TOOL_CHIP_CLS[status]}`}
                    >
                      <Wrench className="h-3 w-3" />
                      {item.label || item.toolName}
                    </span>
                  </div>
                );
              }
              const isUser = item.role === "user";
              return (
                <div
                  key={item.id}
                  className={`flex flex-col ${isUser ? "items-end" : "items-start"}`}
                >
                  <span className="mb-0.5 px-1 text-[10px] font-medium text-slate-400">
                    {isUser ? "Caller" : "Maya"}
                  </span>
                  <div
                    className={`max-w-[85%] rounded-2xl px-3 py-2 text-xs leading-relaxed ${
                      isUser
                        ? "rounded-br-sm bg-indigo-600 text-white"
                        : "rounded-bl-sm border border-slate-200 bg-white text-slate-800"
                    }`}
                  >
                    {item.text}
                  </div>
                </div>
              );
            })
          )}
          <div ref={scrollEndRef} />
        </div>
      </div>

      {/* Collapsible Test Cheat Sheet */}
      <TestCheatSheet />
    </section>
  );
}
