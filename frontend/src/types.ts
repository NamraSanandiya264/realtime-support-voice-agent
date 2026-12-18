export type FlowNodeName =
  | "greet_and_identify"
  | "verify_otp"
  | "authenticated_support"
  | "confirm_action"
  | "human_handoff";

export type OtpStatus =
  | "not_started"
  | "pending"
  | "verified"
  | "failed_lockout"
  | "account_locked";

export type CallUiState =
  | "ready"
  | "connecting"
  | "listening"
  | "speaking"
  | "ended"
  | "error";

export type ToolStatus = "ok" | "blocked" | "error" | "pending";

export interface TranscriptItem {
  id: string;
  kind: "message" | "tool";
  role?: "user" | "assistant" | "tool";
  text?: string;
  node?: string;
  toolName?: string;
  toolStatus?: ToolStatus;
  label?: string;
  timestamp: string;
}

export interface SnapshotTranscriptEntry {
  role: "user" | "assistant" | "tool";
  text: string;
  node: string;
  timestamp: string;
}

export interface SnapshotToolEntry {
  tool_name: string;
  status: ToolStatus;
  label: string;
  timestamp: string;
}

export interface ActiveCallSnapshot {
  active: boolean;
  session_id?: string;
  started_at?: string;
  mock_sms_enabled?: boolean;
  node?: FlowNodeName;
  otp_status?: OtpStatus;
  customer_name?: string | null;
  awaiting_confirmation?: boolean;
  transcript?: SnapshotTranscriptEntry[];
  tool_events?: SnapshotToolEntry[];
}

export interface MockSmsOtp {
  code: string;
  customerName: string;
  maskedPhone: string;
  ttlSeconds: number;
}

export type HandoffDbStatus = "OPEN" | "ASSIGNED" | "RESOLVED" | "CLOSED";
export type DeskStatusTab = "all" | "waiting" | "in_progress" | "resolved";

export interface HandoffTicket {
  id: string;
  ticket_reference: string;
  session_id: string;
  call_session_id: string | null;
  customer_id: string | null;
  customer_name: string;
  masked_phone: string | null;
  otp_status: OtpStatus;
  order_id: string | null;
  reason: string;
  summary: string;
  summary_bullets: string[];
  transcript_snapshot: SnapshotTranscriptEntry[];
  attempted_actions: string[];
  priority: "low" | "normal" | "high" | "urgent";
  status: HandoffDbStatus;
  desk_status: "waiting" | "in_progress" | "resolved";
  created_at: string | null;
  updated_at: string | null;
}

export interface AgentDeskEnvelope {
  type:
    | "call_started"
    | "call_snapshot"
    | "node_changed"
    | "transcript_turn"
    | "tool_event"
    | "handoff_created"
    | "handoff_updated"
    | "call_ended";
  session_id: string | null;
  timestamp: string;
  payload: Record<string, unknown>;
}
