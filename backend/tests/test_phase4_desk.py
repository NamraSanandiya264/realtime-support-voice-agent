"""Phase 4 tests: CallSession lifecycle, privacy redaction, fallback summaries, REST & WS desk."""

import asyncio
import json
import secrets
import unittest
import uuid
from unittest.mock import AsyncMock, patch

import httpx
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from app.db.models import AuditLog, CallSession, HandoffTicket
from app.db.session import async_session_factory, close_db, init_db
from app.main import app
from app.pipeline.bot import _create_call_session_record, _finalize_call_session_record
from app.schemas.transactions import HandoffRequest
from app.services.event_bus import AgentDeskEventBus, agent_desk_bus
from app.services.handoff_service import (
    _generate_gemini_3_bullets,
    create_handoff_ticket,
    refine_handoff_summary_and_broadcast,
    serialize_handoff_ticket,
)
from tests.fixtures import FIXTURE_CUSTOMER_PHONE_A, cleanup_phase3_fixtures, seed_phase3_fixtures


class Phase4DeskTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        async with async_session_factory() as db:
            ids = await seed_phase3_fixtures(db)
        self.customer_a = ids["customer_a"]
        self.sessions_to_clean: list[str] = []

    async def asyncTearDown(self) -> None:
        async with async_session_factory() as db:
            if self.sessions_to_clean:
                await db.execute(
                    delete(AuditLog).where(AuditLog.session_id.in_(self.sessions_to_clean))
                )
                await db.execute(
                    delete(HandoffTicket).where(HandoffTicket.session_id.in_(self.sessions_to_clean))
                )
                await db.execute(
                    delete(CallSession).where(CallSession.id.in_(self.sessions_to_clean))
                )
                await db.commit()
            await cleanup_phase3_fixtures(db)
        await close_db()

    async def test_call_session_lifecycle_and_idempotent_handoff(self) -> None:
        sess_id = f"pc-p4-{secrets.token_hex(4)}"
        self.sessions_to_clean.append(sess_id)

        await _create_call_session_record(sess_id)

        async with async_session_factory() as db:
            row = await db.get(CallSession, sess_id)
            self.assertIsNotNone(row)
            self.assertEqual(row.outcome, "active")

            # First ticket links to CallSession and marks outcome=escalated_to_human
            t1 = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=sess_id,
                    customer_id=self.customer_a,
                    order_id="ORD-2002",
                    reason="Caller requested human specialist",
                    summary="Verified caller Test Buyer A asked for a specialist.",
                    priority="normal",
                ),
                otp_status="verified",
                customer_name="Test Buyer A",
                masked_phone="******0001",
                order_summary_meta={
                    "item_name": "Desk Lamp",
                    "status": "delivered",
                    "total_amount": "1999.00",
                    "currency": "INR",
                },
                link_call_session=True,
            )
            # Second call with same CallSession ID must return the exact same ticket (no duplicate card)
            t2 = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=sess_id,
                    customer_id=self.customer_a,
                    order_id="ORD-2002",
                    reason="Duplicate trigger attempt",
                    summary="Duplicate",
                    priority="normal",
                ),
                otp_status="verified",
                customer_name="Test Buyer A",
                link_call_session=True,
            )
            await db.commit()
            self.assertEqual(t1.id, t2.id)
            self.assertEqual(len(t1.summary_bullets), 3)

        # Disconnecting afterward must preserve outcome='escalated_to_human' and persist transcript
        outcome = await _finalize_call_session_record(
            sess_id,
            {
                "verified": True,
                "in_human_handoff": False,
                "otp_status": "verified",
                "last_node": "human_handoff",
                "customer_id": uuid.UUID(self.customer_a),
                "transcript": [
                    {"role": "user", "text": "Please get me a person", "node": "authenticated_support", "timestamp": "t0"}
                ],
            },
        )
        self.assertEqual(outcome, "escalated_to_human")

        # Separate dropped unverified session drops tool transcript items cleanly
        dropped_id = f"pc-drop-{secrets.token_hex(4)}"
        self.sessions_to_clean.append(dropped_id)
        await _create_call_session_record(dropped_id)
        drop_outcome = await _finalize_call_session_record(
            dropped_id,
            {
                "verified": False,
                "otp_status": "pending",
                "last_node": "verify_otp",
                "transcript": [
                    {"role": "tool", "text": "secret", "node": "verify_otp", "timestamp": "t0"},
                    {"role": "user", "text": "hello", "node": "greet_and_identify", "timestamp": "t1"},
                ],
            },
        )
        self.assertEqual(drop_outcome, "dropped")
        async with async_session_factory() as db:
            cs = await db.get(CallSession, dropped_id)
            self.assertEqual(len(cs.transcript), 1)
            self.assertEqual(cs.transcript[0]["role"], "user")

    async def test_unverified_privacy_guardrail_and_gemini_timeout_fallback(self) -> None:
        sess_id = f"pc-priv-{secrets.token_hex(4)}"
        self.sessions_to_clean.append(sess_id)
        await _create_call_session_record(sess_id)

        async with async_session_factory() as db:
            ticket = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=sess_id,
                    customer_id=self.customer_a,
                    order_id="ORD-2002",
                    reason="Failed OTP verification twice",
                    summary="Leak test Desk Lamp INR 1999.00",
                    priority="high",
                ),
                otp_status="failed_lockout",
                customer_name="Test Buyer A",
                masked_phone="******0001",
                order_summary_meta={"item_name": "Desk Lamp", "total_amount": "1999.00"},
                transcript_snapshot=[
                    {"role": "user", "text": "Check my order", "node": "greet_and_identify", "timestamp": "t0"},
                    {"role": "tool", "text": "internal", "node": "verify_otp", "timestamp": "t1"},
                ],
                link_call_session=True,
            )
            await db.commit()
            await db.refresh(ticket)

        serialized = serialize_handoff_ticket(ticket)
        dumped = json.dumps(serialized)
        self.assertEqual(serialized["customer_name"], "Unverified Caller")
        self.assertEqual(serialized["masked_phone"], "******0001")
        self.assertIsNone(serialized["customer_id"])
        self.assertIsNone(serialized["order_id"])
        self.assertNotIn("Test Buyer A", dumped)
        self.assertNotIn("Desk Lamp", dumped)
        self.assertNotIn("ORD-2002", dumped)
        self.assertNotIn("1999.00", dumped)
        self.assertEqual(len(serialized["summary_bullets"]), 3)
        self.assertEqual(len(serialized["transcript_snapshot"]), 1)

        # Gemini timeout (>4s) and error must safely return None without crashing
        async def slow_call(*_a, **_kw):
            await asyncio.sleep(5.0)
            return None

        def _close_and_timeout(coro, **_kw):
            coro.close()
            raise TimeoutError()

        with patch("app.services.handoff_service.genai.Client") as fake_client_cls:
            fake_client = fake_client_cls.return_value
            fake_client.aio.models.generate_content = slow_call
            fake_client.aio.aclose = AsyncMock()
            with patch("app.services.handoff_service.asyncio.wait_for", side_effect=_close_and_timeout):
                res = await _generate_gemini_3_bullets(
                    otp_status="failed_lockout",
                    customer_name=None,
                    masked_phone="******0001",
                    reason="Failed OTP twice",
                    caller_reason="Refund",
                    order_id=None,
                    order_summary_meta=None,
                    transcript_snapshot=[],
                )
        self.assertIsNone(res)

        # Background refinement success updates DB and emits handoff_updated
        emitted: list[tuple[str, dict]] = []
        with patch.object(
            agent_desk_bus,
            "emit",
            new=AsyncMock(side_effect=lambda t, session_id=None, payload=None: emitted.append((t, payload or {}))),
        ):
            with patch(
                "app.services.handoff_service._generate_gemini_3_bullets",
                new=AsyncMock(return_value=["Bullet 1", "Bullet 2", "Bullet 3"]),
            ):
                await refine_handoff_summary_and_broadcast(
                    ticket_id=ticket.id,
                    session_id=sess_id,
                    otp_status="failed_lockout",
                    customer_name=None,
                    masked_phone="******0001",
                    reason="Failed OTP twice",
                    caller_reason=None,
                    order_id=None,
                    order_summary_meta=None,
                    transcript_snapshot=[],
                )
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0][0], "handoff_updated")
        self.assertEqual(emitted[0][1]["summary_bullets"], ["Bullet 1", "Bullet 2", "Bullet 3"])

    async def test_rest_endpoints_audit_log_and_prebuilt_intact(self) -> None:
        sess_id = f"pc-rest-{secrets.token_hex(4)}"
        self.sessions_to_clean.append(sess_id)
        await _create_call_session_record(sess_id)

        async with async_session_factory() as db:
            ticket = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=sess_id,
                    customer_id=self.customer_a,
                    order_id="ORD-2001",
                    reason="Caller asked for a human",
                    summary="Verified caller Test Buyer A requested specialist.",
                ),
                otp_status="verified",
                customer_name="Test Buyer A",
                masked_phone="******0001",
                link_call_session=True,
            )
            await db.commit()
            ticket_id = str(ticket.id)

        await agent_desk_bus.start_call(session_id=sess_id, mock_sms_enabled=False)
        try:
            transport = httpx.ASGITransport(app=app)
            async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
                cfg_res = await client.get("/api/config/public")
                self.assertEqual(cfg_res.status_code, 200)
                self.assertIn("mock_sms_enabled", cfg_res.json())

                active_res = await client.get("/api/calls/active")
                self.assertEqual(active_res.status_code, 200)
                self.assertTrue(active_res.json()["active"])
                self.assertEqual(active_res.json()["session_id"], sess_id)

                list_res = await client.get("/api/handoffs")
                self.assertEqual(list_res.status_code, 200)
                tickets = list_res.json()["tickets"]
                self.assertTrue(any(t["id"] == ticket_id for t in tickets))

                # OPEN -> ASSIGNED succeeds and writes AuditLog
                r_assign = await client.patch(
                    f"/api/handoffs/{ticket_id}",
                    json={"status": "in_progress"},
                )
                self.assertEqual(r_assign.status_code, 200)
                self.assertEqual(r_assign.json()["status"], "ASSIGNED")
                self.assertEqual(r_assign.json()["desk_status"], "in_progress")

                # ASSIGNED -> RESOLVED succeeds
                r_resolve = await client.patch(
                    f"/api/handoffs/{ticket_id}",
                    json={"status": "resolved"},
                )
                self.assertEqual(r_resolve.status_code, 200)
                self.assertEqual(r_resolve.json()["status"], "RESOLVED")
                self.assertEqual(r_resolve.json()["desk_status"], "resolved")

                # Invalid backward transition rejected with 409
                r_bad = await client.patch(
                    f"/api/handoffs/{ticket_id}",
                    json={"status": "in_progress"},
                )
                self.assertEqual(r_bad.status_code, 409)

                # Invalid UUID rejected with 400
                r_uuid = await client.patch(
                    "/api/handoffs/not-a-uuid",
                    json={"status": "in_progress"},
                )
                self.assertEqual(r_uuid.status_code, 400)

                # /prebuilt/ debug client remains mounted and working
                pb_res = await client.get("/prebuilt/")
                self.assertEqual(pb_res.status_code, 200)
        finally:
            await agent_desk_bus.end_call(session_id=sess_id, outcome="resolved")

        async with async_session_factory() as db:
            audits = (
                await db.execute(
                    select(AuditLog).where(
                        AuditLog.session_id == sess_id,
                        AuditLog.action == "HANDOFF_STATUS_UPDATED",
                    )
                )
            ).scalars().all()
        self.assertEqual(len(audits), 2)

    async def test_ws_agent_desk_broadcast_and_broken_socket_pruning(self) -> None:
        bus = AgentDeskEventBus()
        good_ws = AsyncMock()
        broken_ws = AsyncMock()
        broken_ws.send_json.side_effect = RuntimeError("Socket closed")

        await bus.connect(good_ws)
        await bus.connect(broken_ws)
        await bus.start_call(session_id="ws-sess-1", mock_sms_enabled=True)
        await bus.update_node(
            session_id="ws-sess-1",
            node="verify_otp",
            otp_status="pending",
            customer_name="Should Not Leak",
        )
        await bus.append_tool_event(
            session_id="ws-sess-1",
            tool_name="identify_caller",
            status="pending",
            label="OTP sent (pending)",
        )
        await bus.end_call(session_id="ws-sess-1", outcome="dropped")

        # Broken socket pruned safely without crashing good socket or pipeline
        self.assertNotIn(broken_ws, bus._connections)
        self.assertEqual(good_ws.send_json.await_count, 4)
        node_call = good_ws.send_json.await_args_list[1].args[0]
        self.assertEqual(node_call["type"], "node_changed")
        self.assertNotIn("customer_name", node_call["payload"])


class Phase4WebSocketRouteTests(unittest.TestCase):
    """Run FastAPI TestClient WebSocket checks in its own synchronous portal loop."""

    def test_ws_agent_desk_endpoint_handshake_and_snapshot(self) -> None:
        agent_desk_bus._active_call = {
            "active": True,
            "session_id": "ws-live-snap",
            "started_at": "2026-12-18T14:00:00+00:00",
            "mock_sms_enabled": False,
            "node": "greet_and_identify",
            "otp_status": "not_started",
            "customer_name": None,
            "awaiting_confirmation": False,
            "transcript": [],
            "tool_events": [],
        }
        try:
            with TestClient(app) as client:
                with client.websocket_connect("/ws/agent-desk") as ws:
                    snap_msg = ws.receive_json()
                    self.assertEqual(snap_msg["type"], "call_snapshot")
                    self.assertEqual(snap_msg["session_id"], "ws-live-snap")
        finally:
            agent_desk_bus._active_call = None


if __name__ == "__main__":
    unittest.main()
