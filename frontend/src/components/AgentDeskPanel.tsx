import { useMemo, useState } from "react";
import { Headphones, Radio, RefreshCw } from "lucide-react";
import type { DeskStatusTab, FlowNodeName, HandoffTicket, OtpStatus } from "../types";
import { HandoffCard } from "./HandoffCard";

interface AgentDeskPanelProps {
  isCallActive: boolean;
  activeSessionId: string | null;
  currentNode: FlowNodeName;
  otpStatus: OtpStatus;
  verifiedCustomerName: string | null;
  handoffs: HandoffTicket[];
  updatingTicketId: string | null;
  onUpdateStatus: (ticketId: string, nextStatus: "ASSIGNED" | "RESOLVED") => void;
  onRefresh: () => void;
}

const NODE_LABEL: Record<FlowNodeName, string> = {
  greet_and_identify: "1. Identify",
  verify_otp: "2. Verify OTP",
  authenticated_support: "3. Support",
  confirm_action: "4. Confirm",
  human_handoff: "5. Handoff",
};

export function AgentDeskPanel({
  isCallActive,
  activeSessionId,
  currentNode,
  otpStatus,
  verifiedCustomerName,
  handoffs,
  updatingTicketId,
  onUpdateStatus,
  onRefresh,
}: AgentDeskPanelProps) {
  const [activeTab, setActiveTab] = useState<DeskStatusTab>("all");

  const counts = useMemo(() => {
    const waiting = handoffs.filter((t) => t.desk_status === "waiting").length;
    const inProgress = handoffs.filter((t) => t.desk_status === "in_progress").length;
    const resolved = handoffs.filter((t) => t.desk_status === "resolved").length;
    return { all: handoffs.length, waiting, in_progress: inProgress, resolved };
  }, [handoffs]);

  const filtered = useMemo(() => {
    if (activeTab === "all") return handoffs;
    return handoffs.filter((t) => t.desk_status === activeTab);
  }, [activeTab, handoffs]);

  const tabs: Array<{ key: DeskStatusTab; label: string; count: number }> = [
    { key: "all", label: "All", count: counts.all },
    { key: "waiting", label: "Waiting", count: counts.waiting },
    { key: "in_progress", label: "In Progress", count: counts.in_progress },
    { key: "resolved", label: "Resolved", count: counts.resolved },
  ];

  const callerDisplay =
    otpStatus === "verified" && verifiedCustomerName ? verifiedCustomerName : "Unverified Caller";

  return (
    <section className="flex min-h-0 flex-col gap-3 rounded-2xl border border-slate-200 bg-white p-4 shadow-xs">
      {/* Header */}
      <div className="flex items-center justify-between border-b border-slate-100 pb-3">
        <div className="flex items-center gap-2">
          <Headphones className="h-4 w-4 text-indigo-600" />
          <h2 className="text-base font-semibold text-slate-900">Human Support Agent Desk</h2>
        </div>
        <button
          type="button"
          onClick={onRefresh}
          className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-white px-2.5 py-1.5 text-xs font-medium text-slate-600 transition hover:bg-slate-50"
        >
          <RefreshCw className="h-3.5 w-3.5" />
          Refresh
        </button>
      </div>

      {/* Active Call Monitor */}
      <div className="rounded-xl border border-slate-200 bg-slate-50 p-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2">
            <Radio
              className={`h-4 w-4 ${isCallActive ? "animate-pulse text-emerald-600" : "text-slate-400"}`}
            />
            <span className="text-xs font-semibold uppercase tracking-wide text-slate-600">
              Active Call Monitor
            </span>
          </div>
          {isCallActive ? (
            <span className="rounded-full bg-emerald-100 px-2.5 py-0.5 text-xs font-semibold text-emerald-800">
              Live · {NODE_LABEL[currentNode]}
            </span>
          ) : (
            <span className="rounded-full bg-slate-200 px-2.5 py-0.5 text-xs font-medium text-slate-600">
              No active call
            </span>
          )}
        </div>
        {isCallActive && (
          <div className="mt-2 flex flex-wrap items-center gap-3 text-xs text-slate-600">
            <span>
              Caller: <span className="font-semibold text-slate-900">{callerDisplay}</span>
            </span>
            <span>
              OTP: <span className="font-mono font-medium text-slate-800">{otpStatus}</span>
            </span>
            {activeSessionId && (
              <span className="truncate font-mono text-[11px] text-slate-400">
                {activeSessionId}
              </span>
            )}
          </div>
        )}
      </div>

      {/* Status Filter Tabs */}
      <div className="flex flex-wrap items-center gap-1.5">
        {tabs.map((tab) => {
          const selected = activeTab === tab.key;
          return (
            <button
              key={tab.key}
              type="button"
              onClick={() => setActiveTab(tab.key)}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                selected
                  ? "bg-slate-900 text-white"
                  : "border border-slate-200 bg-white text-slate-600 hover:bg-slate-50"
              }`}
            >
              <span>{tab.label}</span>
              <span
                className={`rounded-full px-1.5 py-0.2 font-mono text-[10px] ${
                  selected ? "bg-white/20 text-white" : "bg-slate-100 text-slate-600"
                }`}
              >
                {tab.count}
              </span>
            </button>
          );
        })}
      </div>

      {/* Handoff Queue */}
      <div className="flex-1 space-y-3 overflow-y-auto pr-0.5">
        {filtered.length === 0 ? (
          <div className="rounded-xl border border-dashed border-slate-200 py-12 text-center text-xs text-slate-400">
            No handoff tickets in this view yet.
          </div>
        ) : (
          filtered.map((ticket) => (
            <HandoffCard
              key={ticket.id}
              ticket={ticket}
              isUpdating={updatingTicketId === ticket.id}
              onUpdateStatus={onUpdateStatus}
            />
          ))
        )}
      </div>
    </section>
  );
}
