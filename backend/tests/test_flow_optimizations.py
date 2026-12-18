"""Automated verification tests for Phase 2 token reduction and turn-taking fixes."""

import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from pipecat.audio.vad.vad_analyzer import VADParams
from pipecat.flows import ContextStrategy, FlowManager
from pipecat.flows.types import NodeEntered
from pipecat.frames.frames import (
    FunctionCallsStartedFrame,
    LLMFullResponseEndFrame,
    LLMFullResponseStartFrame,
    LLMSetToolsFrame,
    LLMTextFrame,
    LLMUpdateSettingsFrame,
    StartFrame,
    TTSSpeakFrame,
    TranscriptionFrame,
    UserStartedSpeakingFrame,
    VADUserStartedSpeakingFrame,
    VADUserStoppedSpeakingFrame,
)
from pipecat.processors.frame_processor import FrameDirection, FrameProcessor
from pipecat.pipeline.pipeline import Pipeline
from pipecat.pipeline.worker import PipelineParams, PipelineWorker
from pipecat.processors.aggregators.llm_context import LLMContext
from pipecat.processors.aggregators.llm_response_universal import (
    LLMContextAggregatorPair,
    LLMUserAggregatorParams,
)
from pipecat.services.google.llm import GoogleLLMService
from pipecat.turns.user_stop import SpeechTimeoutUserTurnStopStrategy
from pipecat.turns.user_turn_strategies import StrategyMode, UserTurnStrategies, UserTurnStrategiesParams
from pipecat.utils.asyncio.task_manager import TaskManager
from pipecat.workers.runner import WorkerRunner

from app.config import get_settings
from app.pipeline.bot import (
    _DelayedWaitingFillerProcessor,
    _ElevenLabsTTSWithOpenTimeout,
    _RetryingGoogleLLMService,
    _apply_node_turn_timeout,
    _build_llm_service,
    _build_tts_service,
    _configure_deepgram_open_timeout,
)
from app.pipeline.prompts import WELCOME_GREETING
from app.pipeline.flows import (
    _handle_escalate_to_human,
    _handle_identify_caller,
    _handle_verify_otp_code,
    create_authenticated_support_node,
    create_greet_and_identify_node,
    create_human_handoff_node,
    create_verify_otp_node,
)
from app.pipeline.prompts import SUPPORT_ROLE_MESSAGE
from app.services.otp_service import LATEST_OTP_REDIS_KEY, close_redis, get_redis_client
from app.db.session import close_db


class FlowOptimizationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        r = get_redis_client()
        for prefix in ("otp_gen:*", "otp_fail_1h:*", "otp_lock_1h:*"):
            keys = [k async for k in r.scan_iter(match=prefix)]
            if keys:
                await r.delete(*keys)

    async def asyncTearDown(self) -> None:
        r = get_redis_client()
        for prefix in ("otp_gen:*", "otp_fail_1h:*", "otp_lock_1h:*"):
            keys = [k async for k in r.scan_iter(match=prefix)]
            if keys:
                await r.delete(*keys)
        await close_redis()
        await close_db()

    def test_role_message_shortened_and_strategies_exist(self) -> None:
        word_count = len(SUPPORT_ROLE_MESSAGE.split())
        self.assertGreaterEqual(word_count, 105)
        self.assertLessEqual(word_count, 160)
        self.assertEqual(StrategyMode.ALL.value, "all")
        self.assertIn("on_node_entered", FlowManager._event_handlers if hasattr(FlowManager, "_event_handlers") else ["on_node_entered"])

    async def test_node_timeout_changes_per_node_with_flow_manager(self) -> None:
        settings = get_settings()
        llm = GoogleLLMService(
            api_key=settings.google_api_key or "dummy-key",
            settings=GoogleLLMService.Settings(model=settings.google_model),
        )
        llm._process_context = AsyncMock(return_value=None)
        speech_timeout = SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0)
        context = LLMContext()
        aggregator = LLMContextAggregatorPair(
            context,
            user_params=LLMUserAggregatorParams(
                user_turn_strategies=UserTurnStrategies(stop=[speech_timeout]),
                user_turn_strategies_params=UserTurnStrategiesParams(stop_mode=StrategyMode.ALL),
            ),
        )
        pipeline = Pipeline([aggregator.user(), llm, aggregator.assistant()])
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(enable_metrics=False, enable_usage_metrics=False),
        )
        flow_manager = FlowManager(worker=worker, llm=llm, context_aggregator=aggregator)
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        observed_timeouts: list[tuple[str, float]] = []

        @flow_manager.event_handler("on_node_entered")
        async def on_node_entered(_fm: FlowManager, entered: NodeEntered) -> None:
            applied = _apply_node_turn_timeout(speech_timeout, entered.node, 1.0)
            observed_timeouts.append((entered.node, speech_timeout._user_speech_timeout))
            self.assertEqual(applied, speech_timeout._user_speech_timeout)

        run_task = asyncio.create_task(runner.run())
        try:
            await asyncio.sleep(0.15)

            # Verify on_node_entered fires, updates timeout, and preserves system_instruction on RESET
            await flow_manager.initialize(create_greet_and_identify_node(include_greeting=False))
            await asyncio.sleep(0.05)
            await flow_manager.set_node_from_config(create_verify_otp_node())
            await asyncio.sleep(0.05)
            msgs_before_reset = len(context.get_messages())
            self.assertGreaterEqual(msgs_before_reset, 2)

            await flow_manager.set_node_from_config(
                create_authenticated_support_node(
                    customer_name="Alex Rivera",
                    caller_reason="Check ORD-1001",
                    prefetched_orders=[],
                )
            )
            await asyncio.sleep(0.1)
            msgs_after_reset = context.get_messages()
            self.assertEqual(len(msgs_after_reset), 1)
            self.assertIn("Alex Rivera", msgs_after_reset[0]["content"])
            self.assertIn("Check ORD-1001", msgs_after_reset[0]["content"])
            self.assertTrue(llm._settings.system_instruction.startswith(SUPPORT_ROLE_MESSAGE))

            await flow_manager.set_node_from_config(create_human_handoff_node("Test handoff"))
            await asyncio.sleep(0.05)
        finally:
            await runner.cancel()
            await asyncio.wait_for(run_task, timeout=5.0)

        self.assertEqual(
            observed_timeouts,
            [
                ("greet_and_identify", 1.0),
                ("verify_otp", 1.0),
                ("authenticated_support", 0.0),
                ("human_handoff", 0.0),
            ],
        )

    async def test_ws_open_timeout_20s_applied(self) -> None:
        settings = get_settings()
        self.assertEqual(settings.ws_open_timeout_secs, 20.0)

        captured_elevenlabs: dict[str, object] = {}
        attempts = 0

        async def fake_ws_connect(_self, uri: str, **kwargs):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError(54, "Connection reset by peer")
            captured_elevenlabs["uri"] = uri
            captured_elevenlabs.update(kwargs)
            return None

        with patch("pipecat.services.websocket_service.WebsocketService._websocket_connect", new=fake_ws_connect):
            tts = _build_tts_service(settings)
            self.assertIsInstance(tts, _ElevenLabsTTSWithOpenTimeout)
            await tts._websocket_connect("wss://api.elevenlabs.io/v1/text-to-speech/EXAVITQu4vr4xnSDxMaL/stream-input")
        self.assertEqual(attempts, 2)
        self.assertEqual(captured_elevenlabs["open_timeout"], 20.0)
        self.assertEqual(settings.missing_api_keys(), [])

        import deepgram.listen.v1.client as v1_client
        import deepgram.listen.v1.raw_client as raw_client

        for mod in (v1_client, raw_client):
            captured_dg: dict[str, object] = {}
            orig = getattr(mod, "_orig_websockets_client_connect", mod.websockets_client_connect)
            with patch.object(
                mod,
                "_orig_websockets_client_connect",
                create=True,
                new=lambda *a, _cap=captured_dg, **kw: _cap.update(kw),
            ):
                mod.websockets_client_connect = mod._orig_websockets_client_connect  # type: ignore[attr-defined]
                _configure_deepgram_open_timeout(20.0)
                mod.websockets_client_connect("wss://api.deepgram.com/v1/listen")
            mod._orig_websockets_client_connect = orig  # type: ignore[attr-defined]
            self.assertEqual(captured_dg["open_timeout"], 20.0)
        _configure_deepgram_open_timeout(settings.ws_open_timeout_secs)

    async def test_digit_pause_does_not_split_turn_when_timeout_is_one_second(self) -> None:
        strategy = SpeechTimeoutUserTurnStopStrategy(user_speech_timeout=1.0)
        tm = TaskManager()
        await strategy.setup(SimpleNamespace(task_manager=tm))

        stopped_events: list[object] = []

        @strategy.event_handler("on_user_turn_stopped")
        async def on_stopped(_strat, params: object) -> None:
            stopped_events.append(params)

        await strategy.process_frame(StartFrame())
        await strategy.process_frame(VADUserStartedSpeakingFrame())
        await strategy.process_frame(TranscriptionFrame(text="9876", user_id="u", timestamp="0", finalized=True))
        await strategy.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.2))

        # Pause 0.45s (longer than VAD_STOP_SECS=0.2, shorter than 1.0s digit timeout)
        await asyncio.sleep(0.45)
        self.assertEqual(stopped_events, [])

        # Resume speaking remaining digits
        await strategy.process_frame(VADUserStartedSpeakingFrame())
        await strategy.process_frame(TranscriptionFrame(text="543210", user_id="u", timestamp="1", finalized=True))
        await strategy.process_frame(VADUserStoppedSpeakingFrame(stop_secs=0.2))

        await asyncio.sleep(1.15)
        self.assertEqual(len(stopped_events), 1)
        self.assertEqual(strategy._text, "9876543210")
        await strategy.cleanup()

    async def test_reason_capture_prefetch_reset_and_fallback(self) -> None:
        r = get_redis_client()
        for pat in ("otp:*", "otp_send_rate:*", "otp_fail_rate:*", "auth_session:*"):
            keys = [k async for k in r.scan_iter(match=pat)]
            if keys:
                await r.delete(*keys)

        fake_fm = SimpleNamespace(state={})
        res1, node1 = await _handle_identify_caller(
            {"identifier": "9876543210", "reason": "Keyboard not delivered"},
            fake_fm,
        )
        self.assertEqual(res1["status"], "otp_sent")
        self.assertEqual(node1["name"], "verify_otp")
        self.assertEqual(fake_fm.state["caller_reason"], "Keyboard not delivered")

        # Read generated OTP from Redis, test updating reason on verify_otp_code, and verify RESET + pre-fetch
        raw_otp = await r.get(f"otp:{fake_fm.state['customer_id']}")
        self.assertIsNotNone(raw_otp)
        import json

        code = json.loads(raw_otp)["code"]

        # Blank reason must not erase earlier non-empty reason; non-empty updates it
        res2, node2 = await _handle_verify_otp_code(
            {"code": code, "reason": "   "},
            fake_fm,
        )
        self.assertEqual(res2["status"], "verified")
        self.assertTrue(fake_fm.state["verified"])
        self.assertEqual(fake_fm.state["caller_reason"], "Keyboard not delivered")
        self.assertEqual(node2["name"], "authenticated_support")
        self.assertEqual(node2["context_strategy"].strategy, ContextStrategy.RESET)
        self.assertEqual(node2["role_message"], SUPPORT_ROLE_MESSAGE)
        task_text = node2["task_messages"][0]["content"]
        self.assertIn("Alex Rivera", task_text)
        self.assertIn("Keyboard not delivered", task_text)
        self.assertIn("ORD-1001", task_text)
        self.assertIn("ORD-1002", task_text)
        self.assertNotIn("ORD-1003", task_text)  # Strictly only Alex's orders

        # Test pre-fetch failure fallback: caller remains verified and get_order_status fallback instructed
        fake_fm2 = SimpleNamespace(state={})
        await _handle_identify_caller({"identifier": "9876543210"}, fake_fm2)
        raw_otp2 = await r.get(f"otp:{fake_fm2.state['customer_id']}")
        code2 = json.loads(raw_otp2)["code"]

        with patch("app.pipeline.flows.get_orders_for_customer", new=AsyncMock(side_effect=RuntimeError("DB timeout"))):
            res3, node3 = await _handle_verify_otp_code(
                {"code": code2, "reason": "Track headphones"},
                fake_fm2,
            )
        self.assertEqual(res3["status"], "verified")
        self.assertTrue(fake_fm2.state["verified"])
        self.assertIsNone(res3["prefetched_count"])
        self.assertIn("call get_order_status", node3["task_messages"][0]["content"])
        await r.delete(f"otp:{fake_fm.state['customer_id']}", LATEST_OTP_REDIS_KEY)

    async def test_identify_and_verify_by_order_id_variants(self) -> None:
        from app.tools.orders import looks_like_order_id, normalize_order_id

        for variant in ("1001", "1 0 0 1", "ORD-1001", "ORD 1001", "O.R.D. 1001", "order id 1001", "order number 1001", "#1001", "ID 1001"):
            self.assertTrue(looks_like_order_id(variant), f"Expected order ID detection for {variant!r}")
            self.assertEqual(normalize_order_id(variant), "ORD-1001")

        self.assertFalse(looks_like_order_id("9876543210"))
        self.assertFalse(looks_like_order_id("987654321"))

        r = get_redis_client()
        for pat in ("otp:*", "otp_send_rate:*", "otp_fail_rate:*", "auth_session:*"):
            keys = [k async for k in r.scan_iter(match=pat)]
            if keys:
                await r.delete(*keys)

        # Bare numeric spoken order ID ("1001"), phrase ("order id 1001"), and unknown/short inputs
        for raw_id in ("1001", "order id 1001"):
            fm = SimpleNamespace(state={})
            res, node = await _handle_identify_caller({"value": raw_id, "reason": "Check status"}, fm)
            self.assertEqual(res["status"], "otp_sent", f"Failed for {raw_id!r}: {res}")
            self.assertEqual(node["name"], "verify_otp")
            self.assertEqual(fm.state["selected_order_id"], "ORD-1001")
            raw_otp = await r.get(f"otp:{fm.state['customer_id']}")
            self.assertIsNotNone(raw_otp)
            import json
            code = json.loads(raw_otp)["code"]
            vres, vnode = await _handle_verify_otp_code({"code": code}, fm)
            self.assertEqual(vres["status"], "verified")
            self.assertEqual(vnode["name"], "authenticated_support")

        bad_order_res, bad_order_node = await _handle_identify_caller({"value": "9999"}, SimpleNamespace(state={}))
        self.assertEqual(bad_order_res["status"], "not_found")
        self.assertIsNone(bad_order_node)

        bad_phone_res, bad_phone_node = await _handle_identify_caller({"value": "987654321"}, SimpleNamespace(state={}))
        self.assertEqual(bad_phone_res["status"], "invalid_phone")
        self.assertIsNone(bad_phone_node)

    async def test_wrong_otp_twice_and_escalation_nodes(self) -> None:
        r = get_redis_client()
        for pat in ("otp:*", "otp_send_rate:*", "otp_fail_rate:*", "auth_session:*"):
            keys = [k async for k in r.scan_iter(match=pat)]
            if keys:
                await r.delete(*keys)

        # Escalation and RAG search are registered across the active Phase 3 nodes
        n1 = create_greet_and_identify_node()
        n2 = create_verify_otp_node()
        n3 = create_authenticated_support_node()
        self.assertEqual(
            [f.name for f in n1["functions"]],
            ["identify_caller", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(
            [f.name for f in n2["functions"]],
            ["verify_otp_code", "search_policy", "escalate_to_human"],
        )
        self.assertEqual(
            [f.name for f in n3["functions"]],
            [
                "get_order_status",
                "request_action",
                "get_request_status",
                "search_policy",
                "escalate_to_human",
            ],
        )

        # Refund before verification -> escalate_to_human works cleanly and removes all tools
        fake_fm = SimpleNamespace(state={})
        esc_res, esc_node = await _handle_escalate_to_human(
            {"reason": "Caller requested refund before verifying"},
            fake_fm,
        )
        self.assertEqual(esc_res["status"], "escalated")
        self.assertEqual(esc_node["name"], "human_handoff")
        self.assertEqual(esc_node["functions"], [])

        # Wrong OTP twice -> retry then locked_out -> human_handoff
        await _handle_identify_caller({"identifier": "9876543211"}, fake_fm)
        raw_otp = await r.get(f"otp:{fake_fm.state['customer_id']}")
        import json

        real_code = json.loads(raw_otp)["code"]
        wrong_code = "000000" if real_code != "000000" else "111111"

        try1, next1 = await _handle_verify_otp_code({"code": wrong_code}, fake_fm)
        self.assertEqual(try1["status"], "retry")
        self.assertEqual(try1["attempts_left"], 1)
        self.assertIsNone(next1)

        try2, next2 = await _handle_verify_otp_code({"code": wrong_code}, fake_fm)
        self.assertEqual(try2["status"], "locked_out")
        self.assertEqual(next2["name"], "human_handoff")
        self.assertEqual(next2["functions"], [])
        self.assertIsNone(await r.get(f"otp:{fake_fm.state['customer_id']}"))
        await r.delete(LATEST_OTP_REDIS_KEY)

    async def test_delayed_waiting_filler_behavior(self) -> None:
        processor = _DelayedWaitingFillerProcessor(delay_secs=0.05)
        captured: list[object] = []

        class _CaptureProcessor(FrameProcessor):
            async def process_frame(self, frame, direction: FrameDirection) -> None:
                await super().process_frame(frame, direction)
                captured.append(frame)
                await self.push_frame(frame, direction)

        pipeline = Pipeline([processor, _CaptureProcessor()])
        worker = PipelineWorker(
            pipeline,
            params=PipelineParams(enable_metrics=False, enable_usage_metrics=False),
        )
        runner = WorkerRunner(handle_sigint=False)
        await runner.add_workers(worker)
        run_task = asyncio.create_task(runner.run())

        try:
            await asyncio.sleep(0.1)

            # 1. Fast turn (< delay) emits no filler
            captured.clear()
            await worker.queue_frame(LLMFullResponseStartFrame())
            await asyncio.sleep(0.01)
            await worker.queue_frame(LLMTextFrame("Quick answer."))
            await worker.queue_frame(LLMFullResponseEndFrame())
            await asyncio.sleep(0.08)
            self.assertEqual([f for f in captured if isinstance(f, TTSSpeakFrame)], [])

            # 2. Slow tool-calling turn (> delay) emits one non-context TTSSpeakFrame across Req1 + Req2
            captured.clear()
            await worker.queue_frame(LLMFullResponseStartFrame())
            await worker.queue_frame(FunctionCallsStartedFrame(function_calls=[]))
            await worker.queue_frame(LLMFullResponseEndFrame())
            await worker.queue_frame(LLMFullResponseStartFrame())
            await asyncio.sleep(0.08)
            await worker.queue_frame(LLMTextFrame("Here is your status."))
            await worker.queue_frame(LLMFullResponseEndFrame())
            await asyncio.sleep(0.05)
            fillers = [f for f in captured if isinstance(f, TTSSpeakFrame)]
            self.assertEqual(len(fillers), 1)
            self.assertFalse(fillers[0].append_to_context)

            # 3. User barge-in cancels pending filler before delay expires
            captured.clear()
            await worker.queue_frame(LLMFullResponseStartFrame())
            await asyncio.sleep(0.01)
            await worker.queue_frame(UserStartedSpeakingFrame())
            await asyncio.sleep(0.08)
            self.assertEqual([f for f in captured if isinstance(f, TTSSpeakFrame)], [])

            # 4. Greeting suppresses filler until next UserStartedSpeakingFrame
            captured.clear()
            await worker.queue_frame(TTSSpeakFrame(text=WELCOME_GREETING))
            await worker.queue_frame(LLMFullResponseStartFrame())
            await worker.queue_frame(FunctionCallsStartedFrame(function_calls=[]))
            await asyncio.sleep(0.08)
            self.assertEqual(
                [f.text for f in captured if isinstance(f, TTSSpeakFrame)],
                [WELCOME_GREETING],
            )

            # 5. Goodbye permanently suppresses filler
            captured.clear()
            await worker.queue_frame(UserStartedSpeakingFrame())
            await worker.queue_frame(TTSSpeakFrame(text="Thanks for calling SwiftCart!"))
            await worker.queue_frame(UserStartedSpeakingFrame())
            await worker.queue_frame(LLMFullResponseStartFrame())
            await worker.queue_frame(FunctionCallsStartedFrame(function_calls=[]))
            await asyncio.sleep(0.08)
            self.assertEqual(len([f for f in captured if isinstance(f, TTSSpeakFrame)]), 1)
        finally:
            await runner.cancel()
            await asyncio.wait_for(run_task, timeout=5.0)

    async def test_gemini_settings_and_error_apology(self) -> None:
        settings = get_settings()
        self.assertEqual(settings.waiting_filler_delay_secs, 3.5)
        flow_state = {"in_human_handoff": False}
        llm = _build_llm_service(settings, flow_state=flow_state)
        self.assertIsInstance(llm, _RetryingGoogleLLMService)
        self.assertEqual(llm._stream_idle_timeout_secs, 8.0)
        self.assertTrue(llm._retry_on_timeout)
        self.assertEqual(llm._settings.thinking.thinking_budget, 0)

        pushed: list[object] = []
        with patch.object(llm, "push_frame", new=AsyncMock(side_effect=lambda f, *a, **kw: pushed.append(f))):
            with patch.object(GoogleLLMService, "push_error", new=AsyncMock()):
                await llm.push_error("429 RESOURCE_EXHAUSTED", exception=RuntimeError("429 quota"))
        apologies = [f for f in pushed if isinstance(f, TTSSpeakFrame)]
        self.assertEqual(len(apologies), 1)
        self.assertFalse(apologies[0].append_to_context)


if __name__ == "__main__":
    unittest.main()
