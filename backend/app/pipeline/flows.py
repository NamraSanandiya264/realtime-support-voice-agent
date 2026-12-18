"""5-node Pipecat Flows state machine integrating RAG, eligibility, confirmation, and handoff."""

import asyncio
import secrets
import time
from typing import Any

from loguru import logger
from pipecat.flows import (
    ConsolidatedFunctionResult,
    ContextStrategy,
    ContextStrategyConfig,
    FlowArgs,
    FlowManager,
    FlowsFunctionSchema,
    NodeConfig,
)

from app.db.session import async_session_factory
from app.integrations.mock_logistics import MockLogisticsGateway
from app.integrations.mock_payment import MockPaymentGateway
from app.pipeline.prompts import (
    GREET_AND_IDENTIFY_TASK,
    SUPPORT_ROLE_MESSAGE,
    VERIFY_OTP_TASK,
    WELCOME_GREETING,
    build_action_cancelled_tts,
    build_action_success_tts,
    build_authenticated_support_task,
    build_confirm_action_task,
    build_confirmation_readback,
    build_human_handoff_tts,
)
from app.rules.eligibility import OrderNotOwnedError
from app.schemas.transactions import (
    CancellationRequest,
    HandoffRequest,
    RefundInitiateRequest,
    ReturnInitiateRequest,
)
from app.services.cancellation_service import (
    ConfirmationError,
    UnauthorizedSessionError,
    confirm_and_cancel_order,
    prepare_cancellation,
)
from app.services.confirmation_service import (
    cancel_confirmation,
    invalidate_pending_for_session,
)
from app.services.event_bus import agent_desk_bus
from app.services.handoff_service import (
    create_handoff_ticket,
    refine_handoff_summary_and_broadcast,
    serialize_handoff_ticket,
)
from app.services.otp_service import (
    create_and_send_otp,
    create_auth_session,
    mask_phone,
    validate_auth_session,
    verify_otp,
)
from app.services.refund_service import confirm_and_initiate_refund, prepare_refund
from app.services.return_service import confirm_and_initiate_return, prepare_return
from app.services.tracking_service import get_refund_status, get_return_status
from app.tools.orders import (
    find_customer_by_order_id,
    find_customer_by_phone,
    get_orders_for_customer,
    looks_like_order_id,
    normalize_order_id,
    normalize_phone,
)
from app.tools.policies import search_policy as run_policy_search

_PAYMENT_GATEWAY = MockPaymentGateway()
_LOGISTICS_GATEWAY = MockLogisticsGateway()


def _get_session_id(flow_manager: FlowManager) -> str:
    sess = flow_manager.state.get("session_id")
    if not sess:
        sess = f"flow-{secrets.token_hex(4)}"
        flow_manager.state["session_id"] = sess
    return str(sess)


def _record_attempted_action(flow_manager: FlowManager, action: str) -> list[str]:
    actions = list(flow_manager.state.get("attempted_actions") or [])
    if action not in actions:
        actions.append(action)
    flow_manager.state["attempted_actions"] = actions
    return actions


def _record_latency(flow_manager: FlowManager, bucket_key: str, elapsed_ms: float) -> None:
    samples = list(flow_manager.state.get(bucket_key) or [])
    samples.append(round(elapsed_ms, 2))
    flow_manager.state[bucket_key] = samples


def _update_caller_reason(flow_manager: FlowManager, raw_reason: Any) -> str | None:
    """Store the latest non-empty stated reason in flow_manager.state."""
    if raw_reason is not None:
        cleaned = str(raw_reason).strip()
        if cleaned:
            flow_manager.state["caller_reason"] = cleaned
    return flow_manager.state.get("caller_reason")


def _normalize_action_name(raw_action: Any) -> str | None:
    cleaned = str(raw_action or "").strip().lower()
    if cleaned in ("cancel", "cancellation", "cancel_order"):
        return "cancellation"
    if cleaned in ("return", "return_order", "return_request"):
        return "return"
    if cleaned in ("refund", "refund_order"):
        return "refund"
    return None


def _build_deterministic_handoff_summary(
    *,
    customer_name: str | None,
    verified: bool,
    order_id: str | None,
    reason: str,
    attempted_actions: list[str],
) -> str:
    name_label = customer_name or "Unidentified caller"
    attempted = ", ".join(attempted_actions) if attempted_actions else "none"
    return (
        f"Caller {name_label} (verified={verified}, order={order_id or 'none'}) "
        f"escalated: {reason}. Attempted actions: {attempted}."
    )


def _emit_tool_event(
    flow_manager: FlowManager,
    tool_name: str,
    status: str,
    label: str,
) -> None:
    """Schedule a non-blocking tool_event broadcast without leaking secrets."""
    session_id = str(flow_manager.state.get("session_id") or "")
    if not session_id:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return

    async def _send() -> None:
        try:
            await agent_desk_bus.append_tool_event(
                session_id=session_id,
                tool_name=tool_name,
                status=status,
                label=label,
            )
        except Exception as exc:
            logger.debug(f"tool_event broadcast skipped: {exc}")

    loop.create_task(_send())


def _schedule_background(coro) -> None:
    """Fire-and-forget async task that logs errors instead of leaking unhandled tasks."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        coro.close()
        return

    task = loop.create_task(coro)

    def _done(t: asyncio.Task) -> None:
        if not t.cancelled():
            exc = t.exception()
            if exc is not None:
                logger.debug(f"Background desk task finished with error: {exc}")

    task.add_done_callback(_done)


async def _persist_handoff_and_build_node(
    flow_manager: FlowManager,
    *,
    reason: str,
    priority: str = "normal",
) -> tuple[str | None, NodeConfig]:
    """Invalidate pending confirmations, save HandoffTicket in Postgres, and return terminal node."""
    session_id = _get_session_id(flow_manager)
    customer_id = flow_manager.state.get("customer_id")
    customer_name = flow_manager.state.get("customer_name")
    verified = bool(flow_manager.state.get("verified", False))
    otp_status = str(flow_manager.state.get("otp_status") or ("verified" if verified else "not_started"))
    masked_phone = flow_manager.state.get("masked_phone")
    caller_reason = flow_manager.state.get("caller_reason")
    order_id = (
        (flow_manager.state.get("selected_order_id") or flow_manager.state.get("requested_order_id"))
        if verified
        else None
    )
    attempted = list(flow_manager.state.get("attempted_actions") or [])
    transcript_snapshot = list(flow_manager.state.get("transcript") or [])

    order_meta: dict[str, Any] | None = None
    if verified and order_id:
        for o in (flow_manager.state.get("prefetched_orders") or []):
            if str(o.get("order_id", "")).upper() == str(order_id).upper():
                order_meta = {
                    "item_name": o.get("item_name"),
                    "status": o.get("status"),
                    "total_amount": o.get("total_amount"),
                    "currency": o.get("currency", "INR"),
                }
                break

    flow_manager.state["handoff_reason"] = reason
    flow_manager.state["pending_action_id"] = None
    flow_manager.state["pending_action_meta"] = None
    flow_manager.state["in_human_handoff"] = True
    flow_manager.state["suppress_filler"] = True
    flow_manager.state["escalations_count"] = int(flow_manager.state.get("escalations_count", 0)) + 1

    try:
        await invalidate_pending_for_session(session_id)
    except Exception as exc:
        logger.debug(f"Session confirmation cleanup skipped on handoff: {type(exc).__name__}")

    summary = _build_deterministic_handoff_summary(
        customer_name=(customer_name if verified else "Unverified Caller"),
        verified=verified,
        order_id=order_id,
        reason=reason,
        attempted_actions=attempted,
    )

    ticket_ref: str | None = None
    try:
        async with async_session_factory() as db:
            ticket = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=session_id,
                    customer_id=str(customer_id) if (verified and customer_id) else None,
                    order_id=order_id,
                    reason=reason,
                    summary=summary,
                    attempted_actions=attempted,
                    priority=priority if priority in ("low", "normal", "high", "urgent") else "normal",
                ),
                otp_status=otp_status,
                customer_name=(customer_name if verified else None),
                masked_phone=masked_phone,
                caller_reason=caller_reason,
                order_summary_meta=order_meta,
                transcript_snapshot=transcript_snapshot,
                link_call_session=True,
            )
            await db.commit()
            await db.refresh(ticket)
            ticket_ref = ticket.ticket_reference
            ticket_uuid = ticket.id
            serialized_ticket = serialize_handoff_ticket(ticket)
            flow_manager.state["handoff_ticket_reference"] = ticket_ref

        _emit_tool_event(flow_manager, "human_handoff", "pending", f"Handoff ticket {ticket_ref}")
        _schedule_background(
            agent_desk_bus.emit(
                "handoff_created",
                session_id=session_id,
                payload=serialized_ticket,
            )
        )
        _schedule_background(
            refine_handoff_summary_and_broadcast(
                ticket_id=ticket_uuid,
                session_id=session_id,
                otp_status=otp_status,
                customer_name=(customer_name if verified else None),
                masked_phone=masked_phone,
                reason=reason,
                caller_reason=caller_reason,
                order_id=order_id,
                order_summary_meta=order_meta,
                transcript_snapshot=transcript_snapshot,
            )
        )
    except Exception as exc:
        logger.warning(f"Failed to persist HandoffTicket cleanly: {type(exc).__name__}: {exc}")

    spoken_ref = ticket_ref or session_id[-4:].upper()
    return ticket_ref, create_human_handoff_node(reason=reason, ticket_reference=spoken_ref)


async def _call_otp_with_single_retry(op_name: str, fn, *args, **kwargs) -> dict[str, Any] | None:
    """Call an OTP/Redis helper once, retrying once on transient error; never escalate on failure."""
    for attempt in range(2):
        try:
            return await fn(*args, **kwargs)
        except Exception as exc:
            if attempt == 0:
                logger.warning(f"{op_name} failed ({type(exc).__name__}: {exc}); retrying once...")
            else:
                logger.error(f"{op_name} failed after retry ({type(exc).__name__}: {exc}).")
    return None


async def _refresh_prefetched_orders(flow_manager: FlowManager, customer_id: str) -> list[dict[str, Any]] | None:
    try:
        orders = await get_orders_for_customer(customer_id=customer_id)
        flow_manager.state["prefetched_orders"] = orders
        return orders
    except Exception as exc:
        logger.warning(f"Could not refresh pre-fetched orders for {customer_id}: {exc}")
        return flow_manager.state.get("prefetched_orders")


async def _ensure_verified_session(flow_manager: FlowManager) -> tuple[bool, str | None, str]:
    session_id = _get_session_id(flow_manager)
    customer_id = flow_manager.state.get("customer_id")
    if not flow_manager.state.get("verified") or not customer_id:
        return False, None, session_id
    if not await validate_auth_session(session_id=session_id, customer_id=str(customer_id)):
        flow_manager.state["verified"] = False
        return False, None, session_id
    return True, str(customer_id), session_id


# ---------------------------------------------------------------------------
# Tool Handlers
# ---------------------------------------------------------------------------


async def _handle_search_policy(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Retrieve bounded public SwiftCart policy excerpts off the event loop."""
    t0 = time.perf_counter()
    query = str(args.get("query") or "").strip()
    category = args.get("category")
    category_str = str(category).strip() if category else None

    flow_manager.state["active_intent"] = flow_manager.state.get("active_intent") or "policy_search"
    _record_attempted_action(flow_manager, "policy_searched")

    result = await run_policy_search(query=query, category=category_str)
    _record_latency(flow_manager, "retrieval_latencies_ms", (time.perf_counter() - t0) * 1000)

    if not result.found:
        _emit_tool_event(flow_manager, "search_policy", "error", "No policy match")
        already_offered = bool(flow_manager.state.get("policy_handoff_offered"))
        flow_manager.state["policy_handoff_offered"] = True
        msg = (
            "No matching policy excerpt was found. Tell the caller you still do not have that policy detail without repeating the specialist offer."
            if already_offered
            else "No matching policy excerpt was found. Tell the caller you do not have that policy detail and offer once to create a specialist ticket (escalate only if they say yes)."
        )
        return (
            {
                "status": "not_found",
                "timed_out": result.timed_out,
                "message": msg,
            },
            None,
        )

    _emit_tool_event(flow_manager, "search_policy", "ok", "Policy matched")
    excerpts = [
        {
            "policy": m.title,
            "section": m.heading,
            "version": m.version,
            "text": m.content,
        }
        for m in result.matches
    ]
    return (
        {
            "status": "found",
            "reference_notice": result.reference_notice,
            "message": "Answer in 1-2 short sentences using only these retrieved excerpts.",
            "excerpts": excerpts,
        },
        None,
    )


async def _handle_identify_caller(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Validate 10-digit phone or order ID, locate customer, and trigger mock SMS OTP."""
    t0 = time.perf_counter()
    _update_caller_reason(flow_manager, args.get("reason"))

    raw_identifier = str(args.get("value") or args.get("identifier") or "").strip()
    if not raw_identifier:
        return (
            {
                "status": "invalid_input",
                "message": "Ask the caller for their 10-digit phone number or order ID.",
            },
            None,
        )

    is_order_id = looks_like_order_id(raw_identifier)

    if is_order_id:
        customer = await find_customer_by_order_id(raw_identifier)
        if customer is None:
            _emit_tool_event(flow_manager, "identify_caller", "error", "Order ID not found")
            return (
                {
                    "status": "not_found",
                    "message": (
                        "No order matched that ID, and phone numbers require 10 digits. "
                        "Politely ask the caller to repeat their order ID or share their full 10-digit phone number."
                    ),
                },
                None,
            )
    else:
        phone_10 = normalize_phone(raw_identifier)
        if phone_10 is None:
            logger.info(f"Rejected non-10-digit phone input (len={len(raw_identifier)})")
            _emit_tool_event(flow_manager, "identify_caller", "error", "Invalid 10-digit phone")
            return (
                {
                    "status": "invalid_phone",
                    "message": (
                        "That phone number did not have exactly 10 digits. Stay in this step "
                        "and politely ask the caller to repeat their full 10-digit phone number."
                    ),
                },
                None,
            )

        customer = await find_customer_by_phone(phone_10)
        if customer is None:
            _emit_tool_event(flow_manager, "identify_caller", "error", "Phone not found")
            return (
                {
                    "status": "not_found",
                    "message": (
                        "No customer account matched that 10-digit phone number. Ask them to "
                        "double-check the number or provide an order ID."
                    ),
                },
                None,
            )

    flow_manager.state["customer_id"] = customer["id"]
    flow_manager.state["customer_name"] = customer["full_name"]
    flow_manager.state["customer_phone"] = customer["phone"]
    flow_manager.state["masked_phone"] = mask_phone(customer["phone"])
    flow_manager.state["verified"] = False
    matched_order_id = customer.get("matched_order_id")
    flow_manager.state["requested_order_id"] = matched_order_id
    if matched_order_id:
        flow_manager.state["selected_order_id"] = matched_order_id
        if not flow_manager.state.get("caller_reason"):
            flow_manager.state["caller_reason"] = f"Check order {matched_order_id}"

    _record_attempted_action(flow_manager, "caller_identified")
    otp_res = await _call_otp_with_single_retry(
        "create_and_send_otp",
        create_and_send_otp,
        customer_id=customer["id"],
        phone=customer["phone"],
        customer_name=customer["full_name"],
    )
    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)

    if otp_res is None:
        _emit_tool_event(flow_manager, "identify_caller", "error", "OTP dispatch error")
        return (
            {
                "status": "verification_error",
                "message": "Apologise briefly for a temporary verification issue and ask the caller to repeat their phone number or order ID.",
            },
            None,
        )

    otp_status = otp_res.get("status")
    if otp_status == "locked_out":
        flow_manager.state["otp_status"] = "account_locked"
        _emit_tool_event(flow_manager, "identify_caller", "blocked", "Account OTP locked (5x/hr)")
        reason = "Verification locked out after failed OTP attempts."
        ticket_ref, handoff_node = await _persist_handoff_and_build_node(
            flow_manager, reason=reason, priority="high"
        )
        return (
            {
                "status": "locked_out",
                "ticket_reference": ticket_ref,
                "message": "Handoff line is spoken; end call cleanly.",
            },
            handoff_node,
        )

    if otp_status != "sent":
        logger.warning(f"Unexpected OTP issue status {otp_status!r} for {customer['id']}")
        _emit_tool_event(flow_manager, "identify_caller", "error", "OTP temporarily delayed")
        return (
            {
                "status": "verification_error",
                "message": "Apologise briefly and ask the caller to wait a moment or repeat their phone number or order ID.",
            },
            None,
        )

    flow_manager.state["otp_status"] = "pending"
    _emit_tool_event(flow_manager, "identify_caller", "pending", "OTP sent (pending)")
    return (
        {
            "status": "otp_sent",
            "message": "A 6-digit verification code was sent to the phone on file. Ask the caller to read it back without naming their account.",
        },
        create_verify_otp_node(),
    )


async def _handle_verify_otp_code(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Check the caller's spoken 6-digit OTP against Redis with 2/call & 5/hour limits."""
    t0 = time.perf_counter()
    _update_caller_reason(flow_manager, args.get("reason"))

    spoken_code = str(args.get("code", ""))
    customer_id = flow_manager.state.get("customer_id")
    customer_name = flow_manager.state.get("customer_name", "there")
    customer_phone = flow_manager.state.get("customer_phone", "")
    session_id = _get_session_id(flow_manager)

    if not customer_id:
        return (
            {
                "status": "error",
                "message": "Customer session was lost. Ask for their 10-digit phone number again.",
            },
            create_greet_and_identify_node(include_greeting=False),
        )

    outcome = await _call_otp_with_single_retry("verify_otp", verify_otp, customer_id, spoken_code)
    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)

    if outcome is None:
        return (
            {
                "status": "verification_error",
                "message": "Apologise briefly for a temporary verification issue and ask the caller to repeat the 6-digit code.",
            },
            None,
        )

    status = outcome.get("status")

    if status == "verified":
        auth_res = await _call_otp_with_single_retry(
            "create_auth_session",
            create_auth_session,
            session_id=session_id,
            customer_id=str(customer_id),
        )
        if auth_res is None:
            return (
                {
                    "status": "verification_error",
                    "message": "Apologise briefly for a temporary session issue and ask the caller to repeat the 6-digit code.",
                },
                None,
            )

        flow_manager.state["verified"] = True
        flow_manager.state["otp_status"] = "verified"
        _record_attempted_action(flow_manager, "identity_verified")
        _emit_tool_event(flow_manager, "verify_otp_code", "ok", "OTP verified")

        caller_reason = flow_manager.state.get("caller_reason")
        prefetched_orders: list[dict[str, Any]] | None = None
        try:
            prefetched_orders = await get_orders_for_customer(customer_id=customer_id)
            flow_manager.state["prefetched_orders"] = prefetched_orders
        except Exception as exc:
            logger.warning(
                f"Order pre-fetch failed for {customer_name} ({customer_id}); "
                f"falling back to get_order_status: {exc}"
            )

        logger.info(
            f"Caller {customer_name} ({customer_id}) verified via OTP; "
            f"resetting context for authenticated_support."
        )
        return (
            {
                "status": "verified",
                "customer_name": customer_name,
                "caller_reason": caller_reason,
                "prefetched_count": len(prefetched_orders) if prefetched_orders is not None else None,
            },
            create_authenticated_support_node(
                customer_name=customer_name,
                caller_reason=caller_reason,
                prefetched_orders=prefetched_orders,
                active_intent=flow_manager.state.get("active_intent"),
                last_transaction_id=flow_manager.state.get("last_transaction_id"),
            ),
        )

    if status == "retry":
        logger.info(f"OTP mismatch for {customer_id}; {outcome.get('attempts_left')} attempt remaining.")
        _emit_tool_event(flow_manager, "verify_otp_code", "error", "Wrong OTP (1 try left)")
        return (
            {
                "status": "retry",
                "attempts_left": outcome.get("attempts_left"),
                "message": (
                    "That code did not match. Ask the caller to carefully repeat the 6-digit code; "
                    "they have 1 attempt remaining."
                ),
            },
            None,
        )

    if status == "expired":
        resend = await _call_otp_with_single_retry(
            "create_and_send_otp",
            create_and_send_otp,
            customer_id=customer_id,
            phone=customer_phone,
            customer_name=customer_name,
        )
        if resend is None:
            return (
                {
                    "status": "verification_error",
                    "message": "Apologise briefly for a temporary verification issue and ask the caller to repeat.",
                },
                None,
            )
        if resend.get("status") == "locked_out":
            flow_manager.state["otp_status"] = (
                "account_locked" if resend.get("lock_scope") == "account_hourly" else "failed_lockout"
            )
            _emit_tool_event(flow_manager, "verify_otp_code", "blocked", "OTP verification locked out")
            reason = "Verification locked out after expired/failed OTP attempts."
            ticket_ref, handoff_node = await _persist_handoff_and_build_node(
                flow_manager, reason=reason, priority="high"
            )
            return (
                {"status": "locked_out", "ticket_reference": ticket_ref},
                handoff_node,
            )
        if resend.get("status") != "sent":
            return (
                {
                    "status": "verification_error",
                    "message": "Apologise briefly and ask the caller to repeat their request in a moment.",
                },
                None,
            )
        return (
            {
                "status": "expired_resent",
                "message": (
                    "The previous code expired, so a fresh 6-digit code was sent. "
                    "Ask the caller to read the new 6-digit code."
                ),
            },
            None,
        )

    if status == "locked_out":
        lock_scope = outcome.get("lock_scope")
        flow_manager.state["otp_status"] = (
            "account_locked" if lock_scope == "account_hourly" else "failed_lockout"
        )
        _emit_tool_event(flow_manager, "verify_otp_code", "blocked", "OTP failed (locked out)")
        reason = "Verification locked out after repeated failed OTP attempts."
        ticket_ref, handoff_node = await _persist_handoff_and_build_node(
            flow_manager, reason=reason, priority="high"
        )
        logger.warning(f"[WARM HANDOFF] {customer_id}: {reason}")
        return (
            {
                "status": "locked_out",
                "reason": reason,
                "ticket_reference": ticket_ref,
                "message": "Handoff line is spoken; end call cleanly.",
            },
            handoff_node,
        )

    logger.error(f"Unexpected OTP verify status {status!r} for {customer_id}; asking caller to repeat.")
    return (
        {
            "status": "verification_error",
            "message": "Apologise briefly for a temporary verification issue and ask the caller to repeat the 6-digit code.",
        },
        None,
    )


async def _handle_get_order_status(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Fetch live order details strictly scoped to the verified customer session."""
    t0 = time.perf_counter()
    ok, customer_id, _sess = await _ensure_verified_session(flow_manager)
    if not ok or not customer_id:
        return (
            {
                "status": "unauthorized",
                "message": "Identity must be verified before accessing order details.",
            },
            create_verify_otp_node()
            if flow_manager.state.get("customer_id")
            else create_greet_and_identify_node(include_greeting=False),
        )

    flow_manager.state["active_intent"] = "order_status"
    order_id = args.get("order_id")
    if order_id:
        flow_manager.state["selected_order_id"] = normalize_order_id(str(order_id))
    _record_attempted_action(flow_manager, "order_status_checked")

    orders = await get_orders_for_customer(
        customer_id=customer_id,
        order_id=str(order_id) if order_id else None,
    )
    if not order_id:
        flow_manager.state["prefetched_orders"] = orders
    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)
    flow_manager.state["had_support_response"] = True
    _emit_tool_event(
        flow_manager,
        "get_order_status",
        "ok" if orders else "error",
        f"Order {str(order_id).upper()}" if (order_id and orders) else ("Orders fetched" if orders else "Order not found"),
    )

    if not orders:
        return (
            {
                "status": "not_found",
                "message": (
                    f"No order matching {order_id} was found on this verified account."
                    if order_id
                    else "No orders were found on this account."
                ),
            },
            None,
        )

    return (
        {
            "status": "ok",
            "customer_name": flow_manager.state.get("customer_name"),
            "orders": orders,
        },
        None,
    )


async def _handle_request_action(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Evaluate cancellation, return, or refund eligibility and stage 120s confirmation."""
    t0 = time.perf_counter()
    ok, customer_id, session_id = await _ensure_verified_session(flow_manager)
    if not ok or not customer_id:
        return (
            {
                "status": "unauthorized",
                "message": "Verify the caller via OTP before checking or initiating account actions.",
            },
            create_verify_otp_node()
            if flow_manager.state.get("customer_id")
            else create_greet_and_identify_node(include_greeting=False),
        )

    action = _normalize_action_name(args.get("action"))
    order_id = str(args.get("order_id") or flow_manager.state.get("selected_order_id") or "").strip()
    reason = str(args.get("reason") or flow_manager.state.get("caller_reason") or "Customer request").strip()

    if not action:
        return (
            {
                "status": "invalid_action",
                "message": "Specify whether the caller wants a refund, return, or cancellation.",
            },
            None,
        )
    if not order_id:
        return (
            {
                "status": "missing_order_id",
                "message": "Ask which order ID or item the caller wants to act on.",
            },
            None,
        )

    flow_manager.state["active_intent"] = action
    flow_manager.state["selected_order_id"] = normalize_order_id(order_id)
    if action == "return":
        flow_manager.state["return_reason"] = reason
    _record_attempted_action(flow_manager, f"checked_{action}_eligibility")

    try:
        async with async_session_factory() as db:
            if action == "cancellation":
                eligibility, confirmation = await prepare_cancellation(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    request=CancellationRequest(order_id=order_id, reason=reason),
                )
            elif action == "return":
                eligibility, confirmation = await prepare_return(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    request=ReturnInitiateRequest(order_id=order_id, reason=reason),
                )
            else:
                eligibility, confirmation = await prepare_refund(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    request=RefundInitiateRequest(order_id=order_id, reason=reason),
                )
    except OrderNotOwnedError:
        _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)
        _emit_tool_event(flow_manager, "request_action", "blocked", "Order not found on account")
        return (
            {
                "status": "not_found",
                "message": "That order could not be found on this verified account. Do not reveal other account records.",
            },
            None,
        )
    except UnauthorizedSessionError:
        flow_manager.state["verified"] = False
        return (
            {"status": "unauthorized", "message": "Session expired. Verify OTP again."},
            create_verify_otp_node(),
        )

    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)

    if eligibility.requires_human_review:
        flow_manager.state["selected_order_id"] = eligibility.order_id
        flow_manager.state["pending_review_reason"] = eligibility.reason
        _emit_tool_event(
            flow_manager,
            "request_action",
            "pending",
            f"Human review flagged ({eligibility.order_id})",
        )
        return (
            {
                "status": "human_review_required",
                "order_id": eligibility.order_id,
                "reason_code": eligibility.reason_code,
                "reason": eligibility.reason,
                "message": (
                    "Explain briefly why specialist review is required and ask once if they want you "
                    "to create a specialist ticket. Call escalate_to_human only if they say yes."
                ),
            },
            None,
        )

    if not eligibility.eligible or confirmation is None:
        offers = list(flow_manager.state.get("ineligible_offers") or [])
        offer_key = f"{eligibility.order_id}:{eligibility.operation}"
        already_offered = offer_key in offers
        if not already_offered:
            offers.append(offer_key)
            flow_manager.state["ineligible_offers"] = offers

        offer_guidance = (
            "do not repeat the specialist offer."
            if already_offered
            else "offer a human specialist once if they want an exception (escalate only if they say yes)."
        )
        _emit_tool_event(
            flow_manager,
            "request_action",
            "blocked",
            f"{action.title()} ineligible ({eligibility.order_id})",
        )
        return (
            {
                "status": "ineligible",
                "order_id": eligibility.order_id,
                "operation": eligibility.operation,
                "reason_code": eligibility.reason_code,
                "reason": eligibility.reason,
                "message": (
                    f"Explain why it is not eligible in 1-2 short sentences, offer the next valid step "
                    f"(such as return instead of cancellation/direct refund), and {offer_guidance}"
                ),
            },
            None,
        )

    amount_str = f"{confirmation.amount:.2f}" if confirmation.amount is not None else None
    flow_manager.state["selected_order_id"] = confirmation.order_id
    flow_manager.state["pending_action_id"] = confirmation.confirmation_id
    flow_manager.state["pending_action_meta"] = {
        "action": confirmation.action,
        "order_id": confirmation.order_id,
        "item_name": confirmation.item_name,
        "amount": amount_str,
        "currency": confirmation.currency,
        "reason": confirmation.reason,
    }
    if flow_manager.state.get("track_readback_events"):
        flow_manager.state["confirm_readback_complete"] = False
    else:
        flow_manager.state["confirm_readback_complete"] = True
    flow_manager.state["confirm_readback_turn_seq"] = int(flow_manager.state.get("user_turn_seq", 0))

    readback_tts = build_confirmation_readback(
        action=confirmation.action,
        order_id=confirmation.order_id,
        item_name=confirmation.item_name,
        amount=amount_str,
        currency=confirmation.currency,
    )
    amount_desc = f", {confirmation.currency} {amount_str}" if amount_str else ""
    _emit_tool_event(
        flow_manager,
        "request_action",
        "pending",
        f"Confirm {confirmation.action} ({confirmation.order_id})",
    )

    return (
        {
            "status": "confirmation_pending",
            "order_id": confirmation.order_id,
            "action": confirmation.action,
            "expires_in_seconds": confirmation.expires_in_seconds,
        },
        create_confirm_action_node(
            action=confirmation.action,
            order_id=confirmation.order_id,
            item_name=confirmation.item_name,
            amount_text=amount_desc,
            readback_tts=readback_tts,
        ),
    )


async def _handle_confirm_action(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Execute or discard a staged confirmation only after read-back completion."""
    t0 = time.perf_counter()
    ok, customer_id, session_id = await _ensure_verified_session(flow_manager)
    if not ok or not customer_id:
        flow_manager.state["pending_action_id"] = None
        flow_manager.state["pending_action_meta"] = None
        return (
            {"status": "unauthorized", "message": "Session expired. Please verify identity again."},
            create_greet_and_identify_node(include_greeting=False),
        )

    decision = str(args.get("decision") or "").strip().lower()
    pending_id = flow_manager.state.get("pending_action_id")
    pending_meta = flow_manager.state.get("pending_action_meta") or {}
    customer_name = flow_manager.state.get("customer_name", "there")

    if not pending_id:
        flow_manager.state["duplicates_blocked"] = int(flow_manager.state.get("duplicates_blocked", 0)) + 1
        return (
            {
                "status": "no_pending_action",
                "message": "There is no pending action left to confirm.",
            },
            create_authenticated_support_node(
                customer_name=customer_name,
                caller_reason=flow_manager.state.get("caller_reason"),
                prefetched_orders=flow_manager.state.get("prefetched_orders"),
                active_intent=flow_manager.state.get("active_intent"),
                last_transaction_id=flow_manager.state.get("last_transaction_id"),
                pre_action_tts=build_action_cancelled_tts("There is no pending request right now."),
            ),
        )

    if decision == "unclear":
        return (
            {
                "status": "clarify",
                "message": "Ask once clearly whether they want you to go ahead (yes or no).",
            },
            None,
        )

    if decision == "no":
        await cancel_confirmation(
            confirmation_id=str(pending_id),
            session_id=session_id,
            customer_id=customer_id,
        )
        flow_manager.state["pending_action_id"] = None
        flow_manager.state["pending_action_meta"] = None
        _record_attempted_action(flow_manager, "action_cancelled_by_caller")
        _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)
        _emit_tool_event(flow_manager, "confirm_action", "blocked", "Confirmation cancelled")

        return (
            {"status": "cancelled"},
            create_authenticated_support_node(
                customer_name=customer_name,
                caller_reason=flow_manager.state.get("caller_reason"),
                prefetched_orders=flow_manager.state.get("prefetched_orders"),
                active_intent=flow_manager.state.get("active_intent"),
                last_transaction_id=flow_manager.state.get("last_transaction_id"),
                pre_action_tts=build_action_cancelled_tts(),
            ),
        )

    if decision != "yes":
        return (
            {
                "status": "clarify",
                "message": "Only yes, no, or unclear are valid. Ask clearly to confirm yes or no.",
            },
            None,
        )

    # Code-enforced check: read-back must have completed and user must have spoken after it
    if flow_manager.state.get("track_readback_events"):
        readback_done = bool(flow_manager.state.get("confirm_readback_complete", False))
        turn_after = int(flow_manager.state.get("user_turn_seq", 0)) > int(
            flow_manager.state.get("confirm_readback_turn_seq", -1)
        )
        if not (readback_done and turn_after):
            return (
                {
                    "status": "re_readback",
                    "message": (
                        "The read-back was interrupted before finishing. Briefly state the action, "
                        "item, and amount again and wait for a fresh yes."
                    ),
                },
                None,
            )

    action = str(pending_meta.get("action") or "")
    _record_attempted_action(flow_manager, f"confirmed_{action}")

    try:
        async with async_session_factory() as db:
            if action == "cancellation":
                result = await confirm_and_cancel_order(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    confirmation_id=str(pending_id),
                    payment_gateway=_PAYMENT_GATEWAY,
                )
            elif action == "return":
                result = await confirm_and_initiate_return(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    confirmation_id=str(pending_id),
                    logistics_gateway=_LOGISTICS_GATEWAY,
                )
            else:
                result = await confirm_and_initiate_refund(
                    db,
                    session_id=session_id,
                    customer_id=customer_id,
                    confirmation_id=str(pending_id),
                    payment_gateway=_PAYMENT_GATEWAY,
                )
    except ConfirmationError:
        flow_manager.state["pending_action_id"] = None
        flow_manager.state["pending_action_meta"] = None
        flow_manager.state["duplicates_blocked"] = int(flow_manager.state.get("duplicates_blocked", 0)) + 1
        _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)
        _emit_tool_event(flow_manager, "confirm_action", "blocked", "Confirmation expired or used")
        return (
            {"status": "expired_or_reused"},
            create_authenticated_support_node(
                customer_name=customer_name,
                caller_reason=flow_manager.state.get("caller_reason"),
                prefetched_orders=flow_manager.state.get("prefetched_orders"),
                active_intent=flow_manager.state.get("active_intent"),
                last_transaction_id=flow_manager.state.get("last_transaction_id"),
                pre_action_tts=build_action_cancelled_tts(
                    "That confirmation expired or was already used."
                ),
            ),
        )
    except Exception as exc:
        logger.error(f"Transaction execution error for {action}: {type(exc).__name__}: {exc}")
        ticket_ref, handoff_node = await _persist_handoff_and_build_node(
            flow_manager,
            reason=f"System failure while completing {action}",
            priority="high",
        )
        return (
            {"status": "system_error", "ticket_reference": ticket_ref},
            handoff_node,
        )

    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)

    flow_manager.state["pending_action_id"] = None
    flow_manager.state["pending_action_meta"] = None

    if result.get("idempotent_replay"):
        flow_manager.state["duplicates_blocked"] = int(flow_manager.state.get("duplicates_blocked", 0)) + 1

    if result.get("status") == "rejected":
        refreshed = await _refresh_prefetched_orders(flow_manager, customer_id)
        return (
            {"status": "rejected", "reason": result.get("reason")},
            create_authenticated_support_node(
                customer_name=customer_name,
                caller_reason=flow_manager.state.get("caller_reason"),
                prefetched_orders=refreshed,
                active_intent=flow_manager.state.get("active_intent"),
                last_transaction_id=flow_manager.state.get("last_transaction_id"),
                pre_action_tts=build_action_cancelled_tts(str(result.get("reason") or "")),
            ),
        )

    tx_ref = (
        result.get("return_reference")
        or result.get("refund_reference")
        or result.get("order_id")
    )
    flow_manager.state["last_transaction_id"] = tx_ref
    flow_manager.state["had_support_response"] = True
    refreshed = await _refresh_prefetched_orders(flow_manager, customer_id)
    success_tts = build_action_success_tts(action=action, result=result)
    _emit_tool_event(flow_manager, "confirm_action", "ok", f"{action.title()} processed ({tx_ref})")

    return (
        {
            "status": "completed",
            "action": action,
            "reference": tx_ref,
        },
        create_authenticated_support_node(
            customer_name=customer_name,
            caller_reason=flow_manager.state.get("caller_reason"),
            prefetched_orders=refreshed,
            active_intent=flow_manager.state.get("active_intent"),
            last_transaction_id=tx_ref,
            pre_action_tts=success_tts,
        ),
    )


async def _handle_get_request_status(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Track refund and return status strictly for the verified customer session."""
    t0 = time.perf_counter()
    ok, customer_id, session_id = await _ensure_verified_session(flow_manager)
    if not ok or not customer_id:
        return (
            {
                "status": "unauthorized",
                "message": "Verify identity before tracking refund or return requests.",
            },
            create_verify_otp_node()
            if flow_manager.state.get("customer_id")
            else create_greet_and_identify_node(include_greeting=False),
        )

    order_id = args.get("order_id")
    order_str = str(order_id).strip() if order_id else None
    flow_manager.state["active_intent"] = "tracking"
    if order_str:
        flow_manager.state["selected_order_id"] = normalize_order_id(order_str)
    _record_attempted_action(flow_manager, "request_status_checked")

    async with async_session_factory() as db:
        refunds = await get_refund_status(
            db, session_id=session_id, customer_id=customer_id, order_id=order_str
        )
        returns = await get_return_status(
            db, session_id=session_id, customer_id=customer_id, order_id=order_str
        )

    _record_latency(flow_manager, "tool_latencies_ms", (time.perf_counter() - t0) * 1000)
    flow_manager.state["had_support_response"] = True

    if not refunds and not returns:
        _emit_tool_event(flow_manager, "get_request_status", "error", "No refund/return found")
        return (
            {
                "status": "not_found",
                "message": (
                    f"No refund or return requests were found for {order_str} on this account."
                    if order_str
                    else "No refund or return requests were found on this account."
                ),
            },
            None,
        )

    _emit_tool_event(flow_manager, "get_request_status", "ok", "Tracking status fetched")
    return (
        {
            "status": "ok",
            "refunds": refunds,
            "returns": returns,
        },
        None,
    )


async def _handle_escalate_to_human(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Persist structured HandoffTicket (no extra LLM call) and transfer cleanly."""
    reason = str(args.get("reason") or "Caller requested human support.").strip()
    priority = str(args.get("priority") or "normal").strip().lower()
    _record_attempted_action(flow_manager, "escalated_to_human")

    ticket_ref, handoff_node = await _persist_handoff_and_build_node(
        flow_manager, reason=reason, priority=priority
    )
    return (
        {
            "status": "escalated",
            "reason": reason,
            "ticket_reference": ticket_ref,
            "message": "Escalation ticket logged and spoken; do not call any more tools.",
        },
        handoff_node,
    )


# ---------------------------------------------------------------------------
# Compact One-Line Tool Schemas
# ---------------------------------------------------------------------------

_search_policy_schema = FlowsFunctionSchema(
    name="search_policy",
    description="Retrieve SwiftCart policy excerpts for general store policy questions.",
    properties={
        "query": {"type": "string", "description": "The caller's policy question."},
        "category": {
            "type": "string",
            "description": "Optional category (refund, return, cancellation, shipping, payment, damaged_product, privacy, faq).",
        },
    },
    required=["query"],
    handler=_handle_search_policy,
)

_identify_caller_schema = FlowsFunctionSchema(
    name="identify_caller",
    description="Look up a customer by 10-digit phone or order ID and send an OTP.",
    properties={
        "value": {
            "type": "string",
            "description": "Caller's 10-digit phone number or order ID (e.g. ORD-1001 or 1001).",
        },
        "reason": {"type": "string", "description": "Optional brief reason for calling."},
    },
    required=["value"],
    handler=_handle_identify_caller,
)

_verify_otp_code_schema = FlowsFunctionSchema(
    name="verify_otp_code",
    description="Verify the 6-digit one-time passcode spoken by the caller.",
    properties={
        "code": {"type": "string", "description": "The 6-digit code provided by the caller."},
        "reason": {"type": "string", "description": "Optional brief reason for calling."},
    },
    required=["code"],
    handler=_handle_verify_otp_code,
)

_get_order_status_schema = FlowsFunctionSchema(
    name="get_order_status",
    description="Fetch live order status for the verified caller.",
    properties={
        "order_id": {"type": "string", "description": "Optional order ID such as ORD-1001."},
    },
    required=[],
    handler=_handle_get_order_status,
)

_request_action_schema = FlowsFunctionSchema(
    name="request_action",
    description="Check eligibility and prepare confirmation for refund, return, or cancel.",
    properties={
        "action": {
            "type": "string",
            "enum": ["refund", "return", "cancel"],
            "description": "Requested action: refund, return, or cancel.",
        },
        "order_id": {"type": "string", "description": "Target order ID such as ORD-1002."},
        "reason": {
            "type": "string",
            "description": "Caller's reason (e.g. change of mind, not needed, wrong, damaged, defective, not as described, other).",
        },
    },
    required=["action", "order_id", "reason"],
    handler=_handle_request_action,
)

_confirm_action_schema = FlowsFunctionSchema(
    name="confirm_action",
    description="Execute or discard the pending action from explicit caller confirmation.",
    properties={
        "decision": {
            "type": "string",
            "enum": ["yes", "no", "unclear"],
            "description": "Caller's response after read-back: yes, no, or unclear.",
        }
    },
    required=["decision"],
    handler=_handle_confirm_action,
)

_get_request_status_schema = FlowsFunctionSchema(
    name="get_request_status",
    description="Check status of refunds and returns for the verified caller.",
    properties={
        "order_id": {"type": "string", "description": "Optional order ID such as ORD-1002."},
    },
    required=[],
    handler=_handle_get_request_status,
)

_escalate_to_human_schema = FlowsFunctionSchema(
    name="escalate_to_human",
    description="Log a human support ticket for escalations, disputes, or unsupported requests.",
    properties={
        "reason": {"type": "string", "description": "Short reason for specialist review."},
        "priority": {
            "type": "string",
            "enum": ["low", "normal", "high", "urgent"],
            "description": "Optional urgency level.",
        },
    },
    required=["reason"],
    handler=_handle_escalate_to_human,
)


# ---------------------------------------------------------------------------
# 5-Node Constructors
# ---------------------------------------------------------------------------


def create_greet_and_identify_node(*, include_greeting: bool = True) -> NodeConfig:
    """Node 1: Public policy Q&A or caller identification."""
    node: NodeConfig = {
        "name": "greet_and_identify",
        "role_message": SUPPORT_ROLE_MESSAGE,
        "task_messages": [{"role": "developer", "content": GREET_AND_IDENTIFY_TASK}],
        "functions": [_identify_caller_schema, _search_policy_schema, _escalate_to_human_schema],
        "respond_immediately": not include_greeting,
    }
    if include_greeting:
        node["pre_actions"] = [{"type": "tts_say", "text": WELCOME_GREETING}]
    return node


def create_verify_otp_node() -> NodeConfig:
    """Node 2: Verify 6-digit OTP (plus public policy Q&A) before unlocking account tools."""
    return NodeConfig(
        name="verify_otp",
        task_messages=[{"role": "developer", "content": VERIFY_OTP_TASK}],
        functions=[_verify_otp_code_schema, _search_policy_schema, _escalate_to_human_schema],
    )


def create_authenticated_support_node(
    *,
    customer_name: str = "there",
    caller_reason: str | None = None,
    prefetched_orders: list[dict[str, Any]] | None = None,
    active_intent: str | None = None,
    last_transaction_id: str | None = None,
    pre_action_tts: str | None = None,
) -> NodeConfig:
    """Node 3: Verified account support with RESET context and refreshed orders."""
    node: NodeConfig = {
        "name": "authenticated_support",
        "role_message": SUPPORT_ROLE_MESSAGE,
        "context_strategy": ContextStrategyConfig(strategy=ContextStrategy.RESET),
        "task_messages": [
            {
                "role": "developer",
                "content": build_authenticated_support_task(
                    customer_name=customer_name,
                    caller_reason=caller_reason,
                    prefetched_orders=prefetched_orders,
                    active_intent=active_intent,
                    last_transaction_id=last_transaction_id,
                ),
            }
        ],
        "functions": [
            _get_order_status_schema,
            _request_action_schema,
            _get_request_status_schema,
            _search_policy_schema,
            _escalate_to_human_schema,
        ],
    }
    if pre_action_tts:
        node["pre_actions"] = [{"type": "tts_say", "text": pre_action_tts}]
        node["respond_immediately"] = False
    return node


def create_confirm_action_node(
    *,
    action: str,
    order_id: str,
    item_name: str,
    amount_text: str,
    readback_tts: str,
) -> NodeConfig:
    """Node 4: Speak fixed confirmation read-back (0 LLM calls) and wait for yes/no/unclear."""
    return NodeConfig(
        name="confirm_action",
        task_messages=[
            {
                "role": "developer",
                "content": build_confirm_action_task(
                    action=action,
                    order_id=order_id,
                    item_name=item_name,
                    amount_text=amount_text,
                ),
            }
        ],
        pre_actions=[{"type": "tts_say", "text": readback_tts}],
        respond_immediately=False,
        functions=[_confirm_action_schema, _search_policy_schema, _escalate_to_human_schema],
    )


def create_human_handoff_node(
    reason: str,
    *,
    ticket_reference: str | None = None,
) -> NodeConfig:
    """Node 5: Terminal warm handoff using one fixed TTS line, 0 LLM turns, and 0 tools."""
    return NodeConfig(
        name="human_handoff",
        task_messages=[
            {
                "role": "developer",
                "content": "Terminal handoff line is spoken; end the call with no further replies or tools.",
            }
        ],
        pre_actions=[
            {
                "type": "tts_say",
                "text": build_human_handoff_tts(
                    reason=reason, ticket_reference=ticket_reference
                ),
            }
        ],
        respond_immediately=False,
        functions=[],
    )
