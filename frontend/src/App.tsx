import { ExternalLink, Headphones } from "lucide-react";
import { AgentDeskPanel } from "./components/AgentDeskPanel";
import { CustomerPhonePanel } from "./components/CustomerPhonePanel";
import { useAgentDesk } from "./hooks/useAgentDesk";
import { useMockSms } from "./hooks/useMockSms";
import { useVoiceCall } from "./hooks/useVoiceCall";

export default function App() {
  const voice = useVoiceCall();
  const desk = useAgentDesk();
  const sms = useMockSms(desk.mockSmsEnabled);

  return (
    <div className="flex min-h-screen flex-col bg-slate-100/80 text-slate-900">
      {/* Top Header */}
      <header className="border-b border-slate-200 bg-white px-5 py-3">
        <div className="mx-auto flex max-w-7xl flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2.5">
            <div className="flex h-8 w-8 items-center justify-center rounded-lg bg-indigo-600 text-white">
              <Headphones className="h-4 w-4" />
            </div>
            <div>
              <h1 className="text-sm font-bold tracking-tight text-slate-900">
                SwiftCart Voice Ops
              </h1>
              <p className="text-[11px] text-slate-500">
                Maya Inbound Support · Real-Time Handoff Desk
              </p>
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-2">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
                !desk.mockSmsEnabled
                  ? "border-slate-200 bg-slate-50 text-slate-600"
                  : sms.wsStatus === "connected"
                    ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                    : "border-amber-200 bg-amber-50 text-amber-700"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  !desk.mockSmsEnabled
                    ? "bg-slate-400"
                    : sms.wsStatus === "connected"
                      ? "bg-emerald-500"
                      : "bg-amber-500"
                }`}
              />
              SMS Feed: {desk.mockSmsEnabled ? sms.wsStatus : "Off"}
            </span>

            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2.5 py-1 text-xs font-medium ${
                desk.wsStatus === "connected"
                  ? "border-emerald-200 bg-emerald-50 text-emerald-700"
                  : "border-amber-200 bg-amber-50 text-amber-700"
              }`}
            >
              <span
                className={`h-1.5 w-1.5 rounded-full ${
                  desk.wsStatus === "connected" ? "bg-emerald-500" : "bg-amber-500"
                }`}
              />
              Agent Desk: {desk.wsStatus}
            </span>

            <a
              href="/prebuilt/"
              target="_blank"
              rel="noreferrer"
              className="inline-flex items-center gap-1 rounded-lg border border-slate-200 bg-slate-50 px-2.5 py-1 text-xs font-medium text-slate-600 transition hover:bg-slate-100"
            >
              /prebuilt/
              <ExternalLink className="h-3 w-3" />
            </a>
          </div>
        </div>
      </header>

      {/* Split-Screen Workspace */}
      <main className="mx-auto grid w-full max-w-7xl flex-1 grid-cols-1 gap-4 p-4 lg:grid-cols-2">
        <CustomerPhonePanel
          callState={voice.callState}
          isMuted={voice.isMuted}
          durationSeconds={voice.durationSeconds}
          errorMessage={voice.errorMessage}
          audioRef={voice.audioRef}
          onStartCall={() => void voice.startCall()}
          onEndCall={voice.endCall}
          onToggleMute={voice.toggleMute}
          currentNode={desk.currentNode}
          otpStatus={desk.otpStatus}
          verifiedCustomerName={desk.verifiedCustomerName}
          awaitingConfirmation={desk.awaitingConfirmation}
          timeline={desk.timeline}
          mockSmsEnabled={desk.mockSmsEnabled}
          mockSmsWsStatus={sms.wsStatus}
          latestOtp={sms.latestOtp}
          otpSecondsLeft={sms.secondsLeft}
        />

        <AgentDeskPanel
          isCallActive={desk.isCallActive}
          activeSessionId={desk.activeSessionId}
          currentNode={desk.currentNode}
          otpStatus={desk.otpStatus}
          verifiedCustomerName={desk.verifiedCustomerName}
          handoffs={desk.handoffs}
          updatingTicketId={desk.updatingTicketId}
          onUpdateStatus={(id, status) => void desk.updateTicketStatus(id, status)}
          onRefresh={() => void desk.refreshDesk()}
        />
      </main>
    </div>
  );
}
