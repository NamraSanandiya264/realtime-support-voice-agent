"""End-to-end Phase 3 Part 2 voice-flow integration tests (state machine, guards, handoff, latency)."""

import asyncio
import json
import secrets
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from pipecat.flows import ContextStrategy
from pipecat.frames.frames import (
    BotStartedSpeakingFrame,
    BotStoppedSpeakingFrame,
    InterruptionFrame,
    UserStartedSpeakingFrame,
)
from pipecat.observers.base_observer import FramePushed
from pipecat.pipeline.pipeline import FrameDirection
from sqlalchemy import select, delete

from app.db.models import HandoffTicket, Order, Refund, ReturnRequest
from app.db.session import async_session_factory, close_db, init_db
from app.pipeline.bot import _LLMUsageObserver, _DelayedWaitingFillerProcessor, _RetryingGoogleLLMService
from app.pipeline.flows import (
    _handle_confirm_action,
    _handle_escalate_to_human,
    _handle_get_order_status,
    _handle_get_request_status,
    _handle_identify_caller,
    _handle_request_action,
    _handle_search_policy,
    _handle_verify_otp_code,
    create_authenticated_support_node,
    create_confirm_action_node,
    create_greet_and_identify_node,
    create_human_handoff_node,
    create_verify_otp_node,
)
from app.pipeline.prompts import SUPPORT_ROLE_MESSAGE, WELCOME_GREETING
from app.rag.embeddings import warmup_embeddings
from app.rag.ingest import ingest_directory
from app.services.confirmation_service import (
    _confirm_key,
    invalidate_pending_for_session,
)
from app.services.otp_service import (
    LATEST_OTP_REDIS_KEY,
    close_redis,
    get_redis_client,
    revoke_auth_session,
)
from tests.fixtures import (
    FIXTURE_CUSTOMER_PHONE_A,
    FIXTURE_CUSTOMER_PHONE_B,
    cleanup_phase3_fixtures,
    seed_phase3_fixtures,
)


async def _get_pending_confirmation(confirmation_id: str) -> str | None:
    return await get_redis_client().get(_confirm_key(confirmation_id))


def _new_flow_manager(session_id: str | None = None, *, track_readback: bool = True) -> SimpleNamespace:
    return SimpleNamespace(
        state={
            "session_id": session_id or f"flow-p3-{secrets.token_hex(4)}",
            "verified": False,
            "track_readback_events": track_readback,
            "confirm_readback_complete": True,
            "confirm_readback_turn_seq": 0,
            "user_turn_seq": 0,
            "in_confirm_action": False,
            "attempted_actions": [],
            "tool_latencies_ms": [],
            "retrieval_latencies_ms": [],
            "escalations_count": 0,
            "duplicates_blocked": 0,
        }
    )


class Phase3FlowIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        await init_db()
        await warmup_embeddings()
        await ingest_directory()
        async with async_session_factory() as db:
            ids = await seed_phase3_fixtures(db)
        self.customer_a = ids["customer_a"]
        self.customer_b = ids["customer_b"]
        self.sessions_to_clean: list[str] = []

    async def asyncTearDown(self) -> None:
        for sid in self.sessions_to_clean:
            await invalidate_pending_for_session(sid)
            await revoke_auth_session(sid)

        async with async_session_factory() as db:
            if self.sessions_to_clean:
                await db.execute(
                    delete(HandoffTicket).where(HandoffTicket.session_id.in_(self.sessions_to_clean))
                )
            await db.execute(
                delete(HandoffTicket).where(
                    HandoffTicket.customer_id.in_((self.customer_a, self.customer_b))
                )
            )
            await db.commit()
            await cleanup_phase3_fixtures(db)

        r = get_redis_client()
        for cid in (self.customer_a, self.customer_b):
            await r.delete(
                f"otp:{cid}",
                f"otp_gen:{cid}",
                f"otp_fail_1h:{cid}",
                f"otp_lock_1h:{cid}",
            )
        await r.delete(LATEST_OTP_REDIS_KEY)
        await close_redis()
        await close_db()

    async def _verify_customer(self, fm: SimpleNamespace, phone: str = FIXTURE_CUSTOMER_PHONE_A) -> None:
        self.sessions_to_clean.append(fm.state["session_id"])
        res1, node1 = await _handle_identify_caller({"value": phone, "reason": "Need order help"}, fm)
        self.assertEqual(res1["status"], "otp_sent")
        self.assertEqual(node1["name"], "verify_otp")
        r = get_redis_client()
        raw_otp = await r.get(f"otp:{fm.state['customer_id']}")
        self.assertIsNotNone(raw_otp)
        code = json.loads(raw_otp)["code"]
        res2, node2 = await _handle_verify_otp_code({"code": code}, fm)
        self.assertEqual(res2["status"], "verified")
        self.assertEqual(node2["name"], "authenticated_support")
        self.assertTrue(fm.state["verified"])

    async def test_node_tools_word_limit_and_fixed_tts_nodes(self) -> None:
        self.assertLessEqual(len(SUPPORT_ROLE_MESSAGE.split()), 160)

        n_greet = create_greet_and_identify_node()
        n_otp = create_verify_otp_node()
        n_auth = create_authenticated_support_node()
        n_conf = create_confirm_action_node(
            action="cancellation",
            order_id="ORD-2001",
            item_name="Wireless Mouse",
            amount_text=", INR 1499.00",
            readback_tts="Please confirm yes or no.",
        )
        n_handoff = create_human_handoff_node("Requested specialist", ticket_reference="TKT-DEMO")

        self.assertEqual(
            [f.name for f in n_greet["functions"]],
            ["identify_caller", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(
            [f.name for f in n_otp["functions"]],
            ["verify_otp_code", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(
            [f.name for f in n_auth["functions"]],
            ["get_order_status", "request_action", "get_request_status", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(
            WELCOME_GREETING,
            "Hi, you've reached SwiftCart Support. I'm Maya. How can I help you today?",
        )
        self.assertEqual(
            [f.name for f in n_conf["functions"]],
            ["confirm_action", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(n_handoff["functions"], [])

        # Confirm zero-LLM fixed TTS lines use tts_say + respond_immediately=False
        self.assertFalse(n_conf["respond_immediately"])
        self.assertEqual(n_conf["pre_actions"][0]["type"], "tts_say")
        self.assertEqual(n_conf["pre_actions"][0]["text"], "Please confirm yes or no.")

        n_auth_tts = create_authenticated_support_node(pre_action_tts="Done cancelling.")
        self.assertFalse(n_auth_tts["respond_immediately"])
        self.assertEqual(n_auth_tts["pre_actions"], [{"type": "tts_say", "text": "Done cancelling."}])

        self.assertFalse(n_handoff["respond_immediately"])
        self.assertEqual(n_handoff["pre_actions"][0]["type"], "tts_say")
        self.assertEqual(
            n_handoff["pre_actions"][0]["text"],
            "I've created a ticket ending in DEMO, and a specialist will follow up soon. Thanks for calling SwiftCart!",
        )

        # Validate tool schemas never accept customer_id, amount, or confirmation_id from LLM
        for node in (n_greet, n_otp, n_auth, n_conf):
            for fn in node["functions"]:
                props = set(fn.properties.keys())
                self.assertFalse({"customer_id", "amount", "confirmation_id"} & props)

    async def test_unverified_access_and_cross_customer_isolation(self) -> None:
        fm = _new_flow_manager()
        self.sessions_to_clean.append(fm.state["session_id"])

        # Pre-OTP: public policy search succeeds cleanly
        pol_res, pol_node = await _handle_search_policy({"query": "What is the return window?"}, fm)
        self.assertEqual(pol_res["status"], "found")
        self.assertIsNone(pol_node)
        self.assertEqual(len(fm.state["retrieval_latencies_ms"]), 1)

        # Pre-OTP: account tools are strictly rejected
        r_stat, r_node = await _handle_get_order_status({}, fm)
        self.assertEqual(r_stat["status"], "unauthorized")
        self.assertEqual(r_node["name"], "greet_and_identify")

        r_act, _ = await _handle_request_action(
            {"action": "cancel", "order_id": "ORD-2001", "reason": "changed mind"},
            fm,
        )
        self.assertEqual(r_act["status"], "unauthorized")

        r_trk, _ = await _handle_get_request_status({"order_id": "ORD-2001"}, fm)
        self.assertEqual(r_trk["status"], "unauthorized")

        # Verify Customer A, then attempt to access Customer B's order ORD-2011
        await self._verify_customer(fm, FIXTURE_CUSTOMER_PHONE_A)
        foreign_res, foreign_node = await _handle_request_action(
            {"action": "return", "order_id": "ORD-2011", "reason": "wrong"},
            fm,
        )
        self.assertEqual(foreign_res["status"], "not_found")
        self.assertIsNone(foreign_node)
        self.assertNotIn("Smartwatch", json.dumps(foreign_res))

        foreign_trk, _ = await _handle_get_request_status({"order_id": "ORD-2011"}, fm)
        self.assertEqual(foreign_trk["status"], "not_found")

    async def test_confirmation_guards_unclear_no_interruption_repeat_and_switch(self) -> None:
        fm = _new_flow_manager(track_readback=True)
        await self._verify_customer(fm, FIXTURE_CUSTOMER_PHONE_A)

        # Stage cancellation for ORD-2001
        req1, node_conf1 = await _handle_request_action(
            {"action": "cancel", "order_id": "ORD-2001", "reason": "Ordered by mistake"},
            fm,
        )
        self.assertEqual(req1["status"], "confirmation_pending")
        self.assertEqual(node_conf1["name"], "confirm_action")
        self.assertFalse(node_conf1["respond_immediately"])
        first_conf_id = fm.state["pending_action_id"]
        self.assertIsNotNone(first_conf_id)
        self.assertFalse(fm.state["confirm_readback_complete"])

        # Simulate interruption DURING read-back: user turn advances, but readback never completed
        fm.state["user_turn_seq"] = 1
        interrupted_res, interrupted_node = await _handle_confirm_action({"decision": "yes"}, fm)
        self.assertEqual(interrupted_res["status"], "re_readback")
        self.assertIsNone(interrupted_node)
        self.assertIsNotNone(await _get_pending_confirmation(first_conf_id))

        # Verify _LLMUsageObserver state transitions on BotStarted -> Interruption -> BotStopped -> re-readback
        obs = _LLMUsageObserver(pc_id=fm.state["session_id"], flow_state=fm.state)
        fm.state["in_confirm_action"] = True
        dummy = SimpleNamespace(name="dummy")
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStartedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=0, first_push=True))
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=InterruptionFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=1, first_push=True))
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStoppedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=2, first_push=True))
        self.assertFalse(fm.state["confirm_readback_complete"])

        # Bot completes re-readback without interruption
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStartedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=3, first_push=True))
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStoppedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=4, first_push=True))
        self.assertTrue(fm.state["confirm_readback_complete"])

        # Caller says "maybe" (unclear) after read-back -> stays on confirm_action, pending action kept
        fm.state["user_turn_seq"] += 1
        unclear_res, unclear_node = await _handle_confirm_action({"decision": "unclear"}, fm)
        self.assertEqual(unclear_res["status"], "clarify")
        self.assertIsNone(unclear_node)
        self.assertIsNotNone(await _get_pending_confirmation(first_conf_id))

        # Caller says "no" (change of mind) -> confirmation discarded, returns authenticated_support with fixed TTS
        fm.state["user_turn_seq"] += 1
        no_res, no_node = await _handle_confirm_action({"decision": "no"}, fm)
        self.assertEqual(no_res["status"], "cancelled")
        self.assertEqual(no_node["name"], "authenticated_support")
        self.assertFalse(no_node["respond_immediately"])
        self.assertEqual(no_node["context_strategy"].strategy, ContextStrategy.RESET)
        self.assertIsNone(await _get_pending_confirmation(first_conf_id))

        # Switch order before confirming: stage ORD-2001 then stage ORD-2002 -> first pending discarded
        await _handle_request_action({"action": "cancel", "order_id": "ORD-2001", "reason": "No longer needed"}, fm)
        pending_2001 = fm.state["pending_action_id"]
        self.assertIsNotNone(await _get_pending_confirmation(pending_2001))

        await _handle_request_action({"action": "return", "order_id": "ORD-2002", "reason": "change of mind"}, fm)
        pending_2002 = fm.state["pending_action_id"]
        self.assertNotEqual(pending_2001, pending_2002)
        self.assertIsNone(await _get_pending_confirmation(pending_2001))
        self.assertIsNotNone(await _get_pending_confirmation(pending_2002))

        # Complete readback & confirm ORD-2002 return
        fm.state["confirm_readback_complete"] = True
        fm.state["confirm_readback_turn_seq"] = fm.state["user_turn_seq"]
        fm.state["user_turn_seq"] += 1
        yes_res, yes_node = await _handle_confirm_action({"decision": "yes"}, fm)
        self.assertEqual(yes_res["status"], "completed")
        self.assertEqual(yes_res["action"], "return")
        self.assertTrue(yes_res["reference"].startswith("RET-"))
        self.assertEqual(yes_node["name"], "authenticated_support")
        self.assertFalse(yes_node["respond_immediately"])
        self.assertEqual(fm.state["last_transaction_id"], yes_res["reference"])

        # Repeated "yes" must be blocked cleanly without touching DB again
        dup_res, dup_node = await _handle_confirm_action({"decision": "yes"}, fm)
        self.assertEqual(dup_res["status"], "no_pending_action")
        self.assertEqual(fm.state["duplicates_blocked"], 1)
        self.assertEqual(dup_node["name"], "authenticated_support")

    async def test_two_requests_same_call_and_hangup_cleanup(self) -> None:
        fm = _new_flow_manager(track_readback=False)
        await self._verify_customer(fm, FIXTURE_CUSTOMER_PHONE_A)

        # Request 1: cancel ORD-2001 & commit
        await _handle_request_action({"action": "cancel", "order_id": "ORD-2001", "reason": "Changed mind"}, fm)
        fm.state["user_turn_seq"] += 1
        res1, node1 = await _handle_confirm_action({"decision": "yes"}, fm)
        self.assertEqual(res1["status"], "completed")
        self.assertEqual(node1["name"], "authenticated_support")

        # Verify pre-fetched orders in state already reflect ORD-2001 cancelled (without re-verifying OTP)
        orders_after = {o["order_id"]: o for o in fm.state["prefetched_orders"]}
        self.assertEqual(orders_after["ORD-2001"]["status"], "cancelled")
        self.assertTrue(orders_after["ORD-2001"]["active_refund_status"])

        # Request 2 in same verified session: track refund status + stage ORD-2002 return
        trk_res, trk_node = await _handle_get_request_status({"order_id": "ORD-2001"}, fm)
        self.assertEqual(trk_res["status"], "ok")
        self.assertIsNone(trk_node)
        self.assertGreaterEqual(len(trk_res["refunds"]), 1)

        await _handle_request_action({"action": "return", "order_id": "ORD-2002", "reason": "not needed"}, fm)
        pending_ret_id = fm.state["pending_action_id"]
        self.assertIsNotNone(await _get_pending_confirmation(pending_ret_id))

        # Simulate mid-confirmation hang-up: invalidates pending return, while committed ORD-2001 refund stays trackable
        await invalidate_pending_for_session(fm.state["session_id"])
        self.assertIsNone(await _get_pending_confirmation(pending_ret_id))

        async with async_session_factory() as db:
            ret_rows = (
                await db.execute(select(ReturnRequest).where(ReturnRequest.order_id == "ORD-2002"))
            ).scalars().all()
            ref_rows = (
                await db.execute(select(Refund).where(Refund.order_id == "ORD-2001"))
            ).scalars().all()
        self.assertEqual(ret_rows, [])
        self.assertEqual(len(ref_rows), 1)

    async def test_wrong_otp_twice_and_high_value_handoff_tickets(self) -> None:
        # Wrong OTP twice creates HandoffTicket with code-built summary
        fm1 = _new_flow_manager(track_readback=False)
        self.sessions_to_clean.append(fm1.state["session_id"])
        await _handle_identify_caller({"value": FIXTURE_CUSTOMER_PHONE_B, "reason": "Order status"}, fm1)
        r = get_redis_client()
        real_code = json.loads(await r.get(f"otp:{fm1.state['customer_id']}"))["code"]
        wrong_code = "999999" if real_code != "999999" else "888888"

        try1, _ = await _handle_verify_otp_code({"code": wrong_code}, fm1)
        self.assertEqual(try1["status"], "retry")
        try2, h_node = await _handle_verify_otp_code({"code": wrong_code}, fm1)
        self.assertEqual(try2["status"], "locked_out")
        self.assertEqual(h_node["name"], "human_handoff")
        self.assertEqual(h_node["functions"], [])
        self.assertFalse(h_node["respond_immediately"])
        self.assertEqual(h_node["pre_actions"][0]["type"], "tts_say")

        # Verify identify_caller leaks neither customer_name nor phone digits before OTP
        fm_privacy = _new_flow_manager(track_readback=False)
        self.sessions_to_clean.append(fm_privacy.state["session_id"])
        id_res, _ = await _handle_identify_caller({"value": FIXTURE_CUSTOMER_PHONE_B}, fm_privacy)
        self.assertEqual(id_res["status"], "otp_sent")
        self.assertNotIn("customer_name", id_res)
        self.assertNotIn("phone_last4", id_res)
        self.assertNotIn("Test Buyer", json.dumps(id_res))

        # Verify HandoffTicket exists in PostgreSQL
        async with async_session_factory() as db:
            tickets = (
                await db.execute(
                    select(HandoffTicket).where(HandoffTicket.session_id == fm1.state["session_id"])
                )
            ).scalars().all()
        self.assertEqual(len(tickets), 1)
        self.assertEqual(tickets[0].customer_name, "Unverified Caller")
        self.assertIsNone(tickets[0].customer_id)
        self.assertIsNone(tickets[0].order_id)
        self.assertIn("Unverified caller", tickets[0].summary)

        # High-value return (> INR 5000 on ORD-2007) asks caller first without auto-escalating
        fm2 = _new_flow_manager(track_readback=False)
        await self._verify_customer(fm2, FIXTURE_CUSTOMER_PHONE_A)
        before_escalations = fm2.state["escalations_count"]
        hv_res, hv_node = await _handle_request_action(
            {"action": "return", "order_id": "ORD-2007", "reason": "changed mind"},
            fm2,
        )
        self.assertEqual(hv_res["status"], "human_review_required")
        self.assertIsNone(hv_node)
        self.assertEqual(fm2.state["escalations_count"], before_escalations)

        # Only when caller says yes -> escalate_to_human creates ticket and enters human_handoff
        esc_res, esc_node = await _handle_escalate_to_human(
            {"reason": hv_res["reason"], "priority": "high"},
            fm2,
        )
        self.assertEqual(esc_res["status"], "escalated")
        self.assertEqual(esc_node["name"], "human_handoff")
        self.assertEqual(esc_node["functions"], [])
        self.assertTrue(fm2.state["in_human_handoff"])
        self.assertEqual(fm2.state["escalations_count"], 1)

    async def test_verification_errors_do_not_escalate_and_handoff_waits_for_speech_finish(self) -> None:
        fm = _new_flow_manager(track_readback=False)
        self.sessions_to_clean.append(fm.state["session_id"])

        # Redis failure retries once, then returns verification_error without escalating
        calls = 0

        async def broken_otp(**_kw):
            nonlocal calls
            calls += 1
            raise ConnectionError("Redis unavailable")

        with patch("app.pipeline.flows.create_and_send_otp", new=broken_otp):
            res_err, node_err = await _handle_identify_caller({"value": FIXTURE_CUSTOMER_PHONE_A}, fm)
        self.assertEqual(calls, 2)
        self.assertEqual(res_err["status"], "verification_error")
        self.assertIsNone(node_err)
        self.assertEqual(fm.state["escalations_count"], 0)

        # Unknown verify_otp status retries once? (returns unknown) -> does NOT escalate
        fm.state["customer_id"] = self.customer_a
        with patch("app.pipeline.flows.verify_otp", return_value={"status": "unexpected_state"}):
            res_unk, node_unk = await _handle_verify_otp_code({"code": "123456"}, fm)
        self.assertEqual(res_unk["status"], "verification_error")
        self.assertIsNone(node_unk)
        self.assertEqual(fm.state["escalations_count"], 0)

        # Missing policy & ineligible action offer specialist only once per call/order
        with patch("app.pipeline.flows.run_policy_search", return_value=SimpleNamespace(found=False, timed_out=False, matches=[])):
            miss1, _ = await _handle_search_policy({"query": "drone delivery"}, fm)
            miss2, _ = await _handle_search_policy({"query": "drone delivery"}, fm)
        self.assertIn("offer once", miss1["message"].lower())
        self.assertIn("without repeating", miss2["message"].lower())

        # Observer fires end callback ONLY after BotStoppedSpeakingFrame during human_handoff
        ended = False

        async def mark_ended() -> None:
            nonlocal ended
            ended = True

        handoff_state = {"in_human_handoff": True, "handoff_bot_started": False, "handoff_end_sent": False}
        obs = _LLMUsageObserver(pc_id="pc-handoff", flow_state=handoff_state, on_handoff_spoken=mark_ended)
        dummy = SimpleNamespace(name="d")
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStartedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=0, first_push=True))
        self.assertFalse(ended)
        await obs.on_push_frame(FramePushed(source=dummy, destination=dummy, frame=BotStoppedSpeakingFrame(), direction=FrameDirection.DOWNSTREAM, timestamp=1, first_push=True))
        self.assertTrue(ended)


if __name__ == "__main__":
    unittest.main()
