import { useEffect, useState } from "react";
import type { MockSmsOtp } from "../types";

export type MockSmsConnectionStatus = "disabled" | "connecting" | "connected" | "disconnected";

interface UseMockSmsReturn {
  wsStatus: MockSmsConnectionStatus;
  latestOtp: MockSmsOtp | null;
  secondsLeft: number;
  clearOtp: () => void;
}

function maskPhone(phone: string): string {
  const digits = phone.replace(/\D/g, "");
  if (digits.length < 4) return "******";
  return `******${digits.slice(-4)}`;
}

export function useMockSms(enabled: boolean): UseMockSmsReturn {
  const [wsStatus, setWsStatus] = useState<MockSmsConnectionStatus>(
    enabled ? "connecting" : "disabled"
  );
  const [latestOtp, setLatestOtp] = useState<MockSmsOtp | null>(null);
  const [secondsLeft, setSecondsLeft] = useState<number>(0);

  useEffect(() => {
    if (!enabled) {
      setWsStatus("disabled");
      setLatestOtp(null);
      setSecondsLeft(0);
      return;
    }

    let cancelled = false;
    let ws: WebSocket | null = null;
    let reconnectTimer: number | null = null;

    const connect = () => {
      if (cancelled) return;
      setWsStatus("connecting");
      const proto = window.location.protocol === "https:" ? "wss:" : "ws:";
      ws = new WebSocket(`${proto}//${window.location.host}/ws/mock-sms`);

      ws.onopen = () => {
        if (!cancelled) setWsStatus("connected");
      };

      ws.onmessage = (event) => {
        if (cancelled) return;
        try {
          const data = JSON.parse(event.data) as {
            event?: string;
            code?: string;
            customer_name?: string;
            phone?: string;
            ttl_seconds?: number;
            remaining_ttl_seconds?: number;
          };
          if (data.event === "mock_sms_otp" && data.code) {
            const ttl = Number(data.remaining_ttl_seconds ?? data.ttl_seconds ?? 300);
            setLatestOtp({
              code: String(data.code),
              customerName: String(data.customer_name || "SwiftCart Caller"),
              maskedPhone: maskPhone(String(data.phone || "")),
              ttlSeconds: Number(data.ttl_seconds ?? 300),
            });
            setSecondsLeft(Math.max(0, Math.floor(ttl)));
          }
        } catch {
          // Ignore malformed frame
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
  }, [enabled]);

  useEffect(() => {
    if (secondsLeft <= 0) return;
    const id = window.setInterval(() => {
      setSecondsLeft((s) => (s > 0 ? s - 1 : 0));
    }, 1000);
    return () => window.clearInterval(id);
  }, [secondsLeft]);

  return {
    wsStatus,
    latestOtp,
    secondsLeft,
    clearOtp: () => {
      setLatestOtp(null);
      setSecondsLeft(0);
    },
  };
}
