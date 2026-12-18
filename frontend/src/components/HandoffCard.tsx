import { useState } from "react";
import {
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Clock,
  PhoneForwarded,
  ShieldAlert,
  ShieldCheck,
  Tag,
} from "lucide-react";
import type { HandoffTicket, OtpStatus } from "../types";

interface HandoffCardProps {
  ticket: HandoffTicket;
  isUpdating: boolean;
  onUpdateStatus: (ticketId: string, nextStatus: "ASSIGNED" | "RESOLVED") => void;
}

const OTP_BADGE_MAP: Record<OtpStatus, { label: string; cls: string }> = {
  verified: { label: "Verified", cls: "bg-emerald-100 text-emerald-800 border-emerald-200" },
  pending: { label: "Pending", cls: "bg-amber-100 text-amber-800 border-amber-200" },
  not_started: { label: "Not Started", cls: "bg-slate-100 text-slate-700 border-slate-200" },
  failed_lockout: {
    label: "Failed 2x (Call Lockout)",
    cls: "bg-rose-100 text-rose-800 border-rose-200",
  },
  account_locked: {
    label: "Account Locked (5x/hr)",
    cls: "bg-red-900 text-white border-red-950",
  },
};

function formatRelativeTime(iso: string | null): string {
  if (!iso) return "just now";
  const diffSec = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
  if (diffSec < 60) return `${diffSec}s ago`;
  const mins = Math.floor(diffSec / 60);
  if (mins < 60) return `${mins}m ago`;
  const hrs = Math.floor(mins / 60);
  return `${hrs}h ago`;
}

export function HandoffCard({ ticket, isUpdating, onUpdateStatus }: HandoffCardProps) {
  const [showTranscript, setShowTranscript] = useState(false);

  const otpBadge = OTP_BADGE_MAP[ticket.otp_status] ?? OTP_BADGE_MAP.not_started;
  const isVerified = ticket.otp_status === "verified";
  const bullets =
    ticket.summary_bullets.length > 0 ? ticket.summary_bullets : [ticket.summary];

  return (
    <article className="rounded-xl border border-slate-200 bg-white p-3.5 shadow-xs transition hover:border-slate-300">
      {/* Header row */}
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div>
          <div className="flex flex-wrap items-center gap-2">
            <span className="font-mono text-xs font-bold text-indigo-700">
              {ticket.ticket_reference}
            </span>
            <h3 className="text-sm font-semibold text-slate-900">{ticket.customer_name}</h3>
            {ticket.masked_phone && (
              <span className="font-mono text-xs text-slate-500">{ticket.masked_phone}</span>
            )}
          </div>
          <div className="mt-1 flex flex-wrap items-center gap-1.5">
            <span
              className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[11px] font-medium ${otpBadge.cls}`}
            >
              {isVerified ? (
                <ShieldCheck className="h-3 w-3" />
              ) : (
                <ShieldAlert className="h-3 w-3" />
              )}
              {otpBadge.label}
            </span>
            <span className="inline-flex items-center gap-1 rounded-full border border-slate-200 bg-slate-50 px-2 py-0.5 text-[11px] font-medium text-slate-700">
              <Tag className="h-3 w-3 text-slate-500" />
              {ticket.reason}
            </span>
            {isVerified && ticket.order_id && (
              <span className="rounded-full bg-indigo-50 px-2 py-0.5 font-mono text-[11px] font-medium text-indigo-700">
                {ticket.order_id}
              </span>
            )}
          </div>
        </div>

        <span className="inline-flex items-center gap-1 text-[11px] text-slate-400">
          <Clock className="h-3 w-3" />
          {formatRelativeTime(ticket.created_at)}
        </span>
      </div>

      {/* 3-Bullet Warm Summary */}
      <ul className="mt-3 space-y-1.5 rounded-lg border border-slate-100 bg-slate-50 p-2.5 text-xs text-slate-700">
        {bullets.map((bullet, idx) => (
          <li key={idx} className="flex items-start gap-2">
            <span className="mt-1 h-1.5 w-1.5 shrink-0 rounded-full bg-indigo-500" />
            <span>{bullet}</span>
          </li>
        ))}
      </ul>

      {/* Footer: Transcript toggle + Accept / Resolve actions */}
      <div className="mt-3 flex flex-wrap items-center justify-between gap-2">
        <button
          type="button"
          onClick={() => setShowTranscript((v) => !v)}
          className="inline-flex items-center gap-1 text-xs font-medium text-slate-600 hover:text-slate-900"
        >
          {showTranscript ? (
            <ChevronDown className="h-3.5 w-3.5" />
          ) : (
            <ChevronRight className="h-3.5 w-3.5" />
          )}
          Transcript Snapshot ({ticket.transcript_snapshot.length})
        </button>

        <div className="flex items-center gap-2">
          {ticket.status === "OPEN" && (
            <button
              type="button"
              disabled={isUpdating}
              onClick={() => onUpdateStatus(ticket.id, "ASSIGNED")}
              className="inline-flex items-center gap-1.5 rounded-lg bg-indigo-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-indigo-700 disabled:opacity-50"
            >
              <PhoneForwarded className="h-3.5 w-3.5" />
              Accept Call
            </button>
          )}
          {ticket.status === "ASSIGNED" && (
            <button
              type="button"
              disabled={isUpdating}
              onClick={() => onUpdateStatus(ticket.id, "RESOLVED")}
              className="inline-flex items-center gap-1.5 rounded-lg bg-emerald-600 px-3 py-1.5 text-xs font-semibold text-white transition hover:bg-emerald-700 disabled:opacity-50"
            >
              <CheckCircle2 className="h-3.5 w-3.5" />
              Mark Resolved
            </button>
          )}
          {(ticket.status === "RESOLVED" || ticket.status === "CLOSED") && (
            <span className="inline-flex items-center gap-1 rounded-full bg-emerald-50 px-2.5 py-1 text-xs font-semibold text-emerald-700">
              <CheckCircle2 className="h-3.5 w-3.5" />
              Resolved
            </span>
          )}
        </div>
      </div>

      {showTranscript && (
        <div className="mt-2.5 max-h-44 space-y-1.5 overflow-y-auto rounded-lg border border-slate-100 bg-slate-50 p-2.5 text-xs">
          {ticket.transcript_snapshot.length === 0 ? (
            <p className="text-slate-400">No spoken transcript recorded before transfer.</p>
          ) : (
            ticket.transcript_snapshot.map((entry, idx) => (
              <div key={idx} className="leading-relaxed text-slate-700">
                <span className="font-semibold text-slate-900">
                  {entry.role === "user" ? "Caller" : "Maya"}:
                </span>{" "}
                {entry.text}
              </div>
            ))
          )}
        </div>
      )}
    </article>
  );
}
