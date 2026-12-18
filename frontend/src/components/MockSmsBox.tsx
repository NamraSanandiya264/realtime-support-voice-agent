import { useState } from "react";
import { Check, Copy, MessageSquare, ShieldAlert } from "lucide-react";
import type { MockSmsConnectionStatus } from "../hooks/useMockSms";
import type { MockSmsOtp, OtpStatus } from "../types";

interface MockSmsBoxProps {
  mockSmsEnabled: boolean;
  wsStatus: MockSmsConnectionStatus;
  latestOtp: MockSmsOtp | null;
  secondsLeft: number;
  callOtpStatus: OtpStatus;
}

function formatOtpDigits(code: string): string {
  const digits = code.replace(/\D/g, "");
  if (digits.length === 6) {
    return `${digits.slice(0, 3)} ${digits.slice(3)}`;
  }
  return code;
}

function formatMmSs(totalSeconds: number): string {
  const mins = Math.floor(totalSeconds / 60);
  const secs = totalSeconds % 60;
  return `${mins}:${secs.toString().padStart(2, "0")}`;
}

export function MockSmsBox({
  mockSmsEnabled,
  wsStatus,
  latestOtp,
  secondsLeft,
  callOtpStatus,
}: MockSmsBoxProps) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    if (!latestOtp?.code) return;
    try {
      await navigator.clipboard.writeText(latestOtp.code);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    } catch {
      // Clipboard unavailable
    }
  };

  if (!mockSmsEnabled) {
    return (
      <div className="rounded-xl border border-slate-200 bg-slate-50 p-3.5 text-sm">
        <div className="flex items-center gap-2 font-medium text-slate-700">
          <ShieldAlert className="h-4 w-4 text-slate-500" />
          Mock SMS disabled (<code className="text-xs">ENABLE_MOCK_SMS=false</code>)
        </div>
        <p className="mt-1 text-xs text-slate-500">
          Enable <code>ENABLE_MOCK_SMS=true</code> and <code>ENABLE_DEBUG_ENDPOINTS=true</code> in{" "}
          <code>backend/.env</code> to display test OTPs live in this panel.
        </p>
      </div>
    );
  }

  const isVerified = callOtpStatus === "verified";
  const isExpired = latestOtp !== null && secondsLeft === 0 && !isVerified;

  return (
    <div className="rounded-xl border border-slate-200 bg-white p-3.5 shadow-xs">
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <MessageSquare className="h-4 w-4 text-indigo-600" />
          <span className="text-xs font-semibold uppercase tracking-wide text-slate-600">
            Live Mock SMS Inbox
          </span>
        </div>
        <span
          className={`inline-flex items-center rounded-full px-2 py-0.5 text-[11px] font-medium ${
            wsStatus === "connected"
              ? "bg-emerald-50 text-emerald-700"
              : "bg-amber-50 text-amber-700"
          }`}
        >
          {wsStatus === "connected" ? "Live WS" : wsStatus}
        </span>
      </div>

      {!latestOtp ? (
        <p className="mt-2.5 text-xs text-slate-500">
          Waiting for caller identification… OTPs sent during the call appear here instantly.
        </p>
      ) : (
        <div className="mt-2.5 flex flex-wrap items-center justify-between gap-3 rounded-lg border border-slate-100 bg-slate-50 px-3 py-2.5">
          <div>
            <div className="flex items-center gap-2">
              <span
                className={`font-mono text-2xl font-bold tracking-wider ${
                  isExpired ? "text-slate-400 line-through" : "text-slate-900"
                }`}
              >
                {formatOtpDigits(latestOtp.code)}
              </span>
              {isVerified && (
                <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-[11px] font-semibold text-emerald-800">
                  Verified
                </span>
              )}
              {isExpired && (
                <span className="rounded-full bg-rose-100 px-2 py-0.5 text-[11px] font-semibold text-rose-700">
                  Expired
                </span>
              )}
            </div>
            <p className="mt-0.5 text-xs text-slate-600">
              To <span className="font-medium text-slate-800">{latestOtp.customerName}</span>{" "}
              <span className="font-mono text-slate-500">({latestOtp.maskedPhone})</span>
            </p>
          </div>

          <div className="flex items-center gap-2">
            {!isVerified && (
              <span className="font-mono text-xs font-medium text-slate-600">
                TTL {formatMmSs(secondsLeft)}
              </span>
            )}
            <button
              type="button"
              onClick={handleCopy}
              className="inline-flex items-center gap-1 rounded-md border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-700 transition hover:bg-slate-100"
            >
              {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
              {copied ? "Copied" : "Copy"}
            </button>
          </div>
        </div>
      )}
    </div>
  );
}
