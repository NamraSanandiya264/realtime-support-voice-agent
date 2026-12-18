import { useCallback, useEffect, useState } from "react";
import type {
  ActiveCallSnapshot,
  AgentDeskEnvelope,
  FlowNodeName,
  HandoffTicket,
  OtpStatus,
  ToolStatus,
  TranscriptItem,
} from "../types";

export type DeskWsStatus = "connecting" | "connected" | "disconnected";

interface UseAgentDeskReturn {
  wsStatus: DeskWsStatus;
  mockSmsEnabled: boolean;
  activeSessionId: string | null;
  isCallActive: boolean;
  currentNode: FlowNodeName;
  otpStatus: OtpStatus;
  verifiedCustomerName: string | null;
  awaitingConfirmation: boolean;
  timeline: TranscriptItem[];
  handoffs: HandoffTicket[];
  updatingTicketId: string | null;
  updateTicketStatus: (ticketId: string, nextStatus: "ASSIGNED" | "RESOLVED") => Promise<void>;
  refreshDesk: () => Promise<void>;
}

function buildTimelineFromSnapshot(snap: ActiveCallSnapshot): TranscriptItem[] {
  const merged: TranscriptItem[] = [];
  for (const t of snap.transcript ?? []) {
    merged.push({
      id: `t-${t.timestamp}-${merged.length}`,
      kind: "message",
      role: t.role,
      text: t.text,
      node: t.node,
      timestamp: t.timestamp,
    });
  }
  for (const tool of snap.tool_events ?? []) {
    merged.push({
      id: `tool-${tool.timestamp}-${merged.length}`,
      kind: "tool",
      toolName: tool.tool_name,
      toolStatus: tool.status,
      label: tool.label,
      timestamp: tool.timestamp,
    });
  }
  return merged.sort((a, b) => a.timestamp.localeCompare(b.timestamp));
}

export function useAgentDesk(): UseAgentDeskReturn {
  const [wsStatus, setWsStatus] = useState<DeskWsStatus>("connecting");
  const [mockSmsEnabled, setMockSmsEnabled] = useState(false);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [isCallActive, setIsCallActive] = useState(false);
  const [currentNode, setCurrentNode] = useState<FlowNodeName>("greet_and_identify");
  const [otpStatus, setOtpStatus] = useState<OtpStatus>("not_started");
  const [verifiedCustomerName, setVerifiedCustomerName] = useState<string | null>(null);
  const [awaitingConfirmation, setAwaitingConfirmation] = useState(false);
  const [timeline, setTimeline] = useState<TranscriptItem[]>([]);
  const [handoffs, setHandoffs] = useState<HandoffTicket[]>([]);
  const [updatingTicketId, setUpdatingTicketId] = useState<string | null>(null);

  const applySnapshot = useCallback((snap: ActiveCallSnapshot) => {
    if (!snap.active) {
      setIsCallActive(false);
      return;
    }
    setIsCallActive(true);
    setActiveSessionId(snap.session_id ?? null);
    setCurrentNode((snap.node as FlowNodeName) ?? "greet_and_identify");
    setOtpStatus((snap.otp_status as OtpStatus) ?? "not_started");
    setVerifiedCustomerName(snap.otp_status === "verified" ? snap.customer_name ?? null : null);
    setAwaitingConfirmation(Boolean(snap.awaiting_confirmation));
    setTimeline(buildTimelineFromSnapshot(snap));
  }, []);

  const refreshDesk = useCallback(async () => {
    try {
      const [cfgRes, activeRes, handoffsRes] = await Promise.all([
        fetch("/api/config/public"),
        fetch("/api/calls/active"),
        fetch("/api/handoffs"),
      ]);
      if (cfgRes.ok) {
        const cfg = (await cfgRes.json()) as { mock_sms_enabled?: boolean };
        setMockSmsEnabled(Boolean(cfg.mock_sms_enabled));
      }
      if (activeRes.ok) {
        const snap = (await activeRes.json()) as ActiveCallSnapshot;
        applySnapshot(snap);
      }
      if (handoffsRes.ok) {
        const data = (await handoffsRes.json()) as { tickets?: HandoffTicket[] };
        setHandoffs(data.tickets ?? []);
      }
    } catch {
      // Initial poll failure recovers on WS/manual refresh
    }
  }, [applySnapshot]);

  useEffect(() => {
    void refreshDesk();
  }, [refreshDesk]);

  useEffect(() => {
    let cancelled = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: number | null = null;

    const connect = () => {
      if (cancelled) return;
      setWsStatus("connecting");
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/agent-desk`);

      ws.onopen = () => {
        if (!cancelled) setWsStatus("connected");
      };

      ws.onmessage = (event) => {
        if (cancelled) return;
        try {
          const msg = JSON.parse(event.data) as AgentDeskEnvelope;
          const payload = msg.payload ?? {};

          if (msg.type === "call_snapshot") {
            applySnapshot(payload as unknown as ActiveCallSnapshot);
          } else if (msg.type === "call_started") {
            setIsCallActive(true);
            setActiveSessionId(msg.session_id);
            setCurrentNode("greet_and_identify");
            setOtpStatus("not_started");
            setVerifiedCustomerName(null);
            setAwaitingConfirmation(false);
            setTimeline([]);
            if (typeof payload.mock_sms_enabled === "boolean") {
              setMockSmsEnabled(payload.mock_sms_enabled);
            }
          } else if (msg.type === "node_changed") {
            if (payload.node) setCurrentNode(payload.node as FlowNodeName);
            if (payload.otp_status) setOtpStatus(payload.otp_status as OtpStatus);
            setAwaitingConfirmation(Boolean(payload.awaiting_confirmation));
            setVerifiedCustomerName(
              payload.otp_status === "verified" && typeof payload.customer_name === "string"
                ? payload.customer_name
                : null
            );
          } else if (msg.type === "transcript_turn") {
            const role = payload.role as "user" | "assistant" | "tool";
            const text = String(payload.text || "").trim();
            if (text) {
              setTimeline((prev) => [
                ...prev,
                {
                  id: `msg-${msg.timestamp}-${Math.random().toString(36).slice(2, 7)}`,
                  kind: "message",
                  role,
                  text,
                  node: String(payload.node || ""),
                  timestamp: msg.timestamp,
                },
              ]);
            }
          } else if (msg.type === "tool_event") {
            setTimeline((prev) => [
              ...prev,
              {
                id: `tool-${msg.timestamp}-${Math.random().toString(36).slice(2, 7)}`,
                kind: "tool",
                toolName: String(payload.tool_name || ""),
                toolStatus: (payload.status as ToolStatus) || "ok",
                label: String(payload.label || ""),
                timestamp: msg.timestamp,
              },
            ]);
          } else if (msg.type === "handoff_created") {
            const ticket = payload as unknown as HandoffTicket;
            setHandoffs((prev) => {
              const filtered = prev.filter((t) => t.id !== ticket.id);
              return [ticket, ...filtered];
            });
          } else if (msg.type === "handoff_updated") {
            const ticket = payload as unknown as HandoffTicket;
            setHandoffs((prev) => {
              const exists = prev.some((t) => t.id === ticket.id);
              if (!exists) return [ticket, ...prev];
              return prev.map((t) => (t.id === ticket.id ? ticket : t));
            });
          } else if (msg.type === "call_ended") {
            setIsCallActive(false);
            setAwaitingConfirmation(false);
          }
        } catch {
          // Ignore malformed WS message
        }
      };

      ws.onclose = () => {
        if (cancelled) return;
        setWsStatus("disconnected");
        reconnectTimer = window.setTimeout(connect, 2500);
      };

      ws.onerror = () => {
        ws?.close();
      };
    };

    connect();

    return () => {
      cancelled = true;
      if (reconnectTimer !== null) window.clearTimeout(reconnectTimer);
      ws?.close();
    };
  }, [applySnapshot]);

  const updateTicketStatus = useCallback(
    async (ticketId: string, nextStatus: "ASSIGNED" | "RESOLVED") => {
      setUpdatingTicketId(ticketId);
      try {
        const res = await fetch(`/api/handoffs/${ticketId}`, {
          method: "PATCH",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ status: nextStatus }),
        });
        if (res.ok) {
          const updated = (await res.json()) as HandoffTicket;
          setHandoffs((prev) => prev.map((t) => (t.id === updated.id ? updated : t)));
        }
      } finally {
        setUpdatingTicketId(null);
      }
    },
    []
  );

  return {
    wsStatus,
    mockSmsEnabled,
    activeSessionId,
    isCallActive,
    currentNode,
    otpStatus,
    verifiedCustomerName,
    awaitingConfirmation,
    timeline,
    handoffs,
    updatingTicketId,
    updateTicketStatus,
    refreshDesk,
  };
}
