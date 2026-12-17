"""4-node Pipecat Flows state machine enforcing an OTP security gate before order access."""

import re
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

from app.pipeline.prompts import (
    GREET_AND_IDENTIFY_TASK,
    SUPPORT_ROLE_MESSAGE,
    VERIFY_OTP_TASK,
    WELCOME_GREETING,
    build_authenticated_support_task,
    build_human_handoff_task,
)
from app.services.otp_service import create_and_send_otp, verify_otp
from app.tools.orders import (
    find_customer_by_order_id,
    find_customer_by_phone,
    get_orders_for_customer,
    normalize_phone,
)


def _update_caller_reason(flow_manager: FlowManager, raw_reason: Any) -> str | None:
    """Store the latest non-empty stated reason in flow_manager.state."""
    if raw_reason is not None:
        cleaned = str(raw_reason).strip()
        if cleaned:
            flow_manager.state["caller_reason"] = cleaned
    return flow_manager.state.get("caller_reason")


async def _handle_identify_caller(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Validate 10-digit phone or order ID, locate customer, and trigger mock SMS OTP."""
    _update_caller_reason(flow_manager, args.get("reason"))

    raw_identifier = str(args.get("identifier", "")).strip()
    if not raw_identifier:
        return (
            {
                "status": "invalid_input",
                "message": "Ask the caller for their 10-digit phone number or order ID.",
            },
            None,
        )

    compact = re.sub(r"\s+", "", raw_identifier.upper())
    is_order_id = compact.startswith("ORD")

    if is_order_id:
        customer = await find_customer_by_order_id(raw_identifier)
        if customer is None:
            return (
                {
                    "status": "not_found",
                    "message": (
                        "No order matched that order ID. Politely ask the caller to repeat "
                        "their order ID or share their 10-digit phone number."
                    ),
                },
                None,
            )
    else:
        phone_10 = normalize_phone(raw_identifier)
        if phone_10 is None:
            logger.info(f"Rejected non-10-digit phone input: {raw_identifier!r}")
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
    flow_manager.state["verified"] = False
    matched_order_id = customer.get("matched_order_id")
    flow_manager.state["requested_order_id"] = matched_order_id
    if matched_order_id and not flow_manager.state.get("caller_reason"):
        flow_manager.state["caller_reason"] = f"Check order {matched_order_id}"

    await create_and_send_otp(
        customer_id=customer["id"],
        phone=customer["phone"],
        customer_name=customer["full_name"],
    )

    return (
        {
            "status": "otp_sent",
            "customer_name": customer["full_name"],
            "phone_last4": customer["phone"][-4:],
        },
        create_verify_otp_node(),
    )


async def _handle_verify_otp_code(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Check the caller's spoken 6-digit OTP against Redis with a 2-attempt limit."""
    _update_caller_reason(flow_manager, args.get("reason"))

    spoken_code = str(args.get("code", ""))
    customer_id = flow_manager.state.get("customer_id")
    customer_name = flow_manager.state.get("customer_name", "there")
    customer_phone = flow_manager.state.get("customer_phone", "")

    if not customer_id:
        return (
            {
                "status": "error",
                "message": "Customer session was lost. Ask for their 10-digit phone number again.",
            },
            create_greet_and_identify_node(include_greeting=False),
        )

    outcome = await verify_otp(customer_id, spoken_code)
    status = outcome["status"]

    if status == "verified":
        flow_manager.state["verified"] = True
        caller_reason = flow_manager.state.get("caller_reason")

        prefetched_orders: list[dict[str, Any]] | None = None
        try:
            prefetched_orders = await get_orders_for_customer(customer_id=customer_id)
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
            ),
        )

    if status == "retry":
        logger.info(f"OTP mismatch for {customer_name}; 1 attempt remaining.")
        return (
            {
                "status": "retry",
                "attempts_left": outcome["attempts_left"],
                "message": (
                    "That code did not match. Ask the caller to carefully repeat the 6-digit code; "
                    "they have 1 attempt remaining."
                ),
            },
            None,
        )

    if status == "expired":
        await create_and_send_otp(
            customer_id=customer_id,
            phone=customer_phone,
            customer_name=customer_name,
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

    reason = "Verification locked out after 2 failed OTP attempts."
    flow_manager.state["handoff_reason"] = reason
    logger.warning(f"[WARM HANDOFF] {customer_name} ({customer_id}): {reason}")
    return (
        {
            "status": "locked_out",
            "reason": reason,
            "message": "Transfer to a human specialist is already underway. Do not call any tools; speak the handoff message.",
        },
        create_human_handoff_node(reason),
    )


async def _handle_get_order_status(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Fetch live order details for an OTP-verified customer."""
    if not flow_manager.state.get("verified"):
        return (
            {
                "status": "unauthorized",
                "message": "Identity must be verified before accessing order details.",
            },
            create_verify_otp_node(),
        )

    customer_id = flow_manager.state.get("customer_id")
    if not customer_id:
        return (
            {
                "status": "error",
                "message": "Customer session missing. Identify the caller first.",
            },
            create_greet_and_identify_node(include_greeting=False),
        )

    order_id = args.get("order_id")
    orders = await get_orders_for_customer(
        customer_id=customer_id,
        order_id=str(order_id) if order_id else None,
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


async def _handle_escalate_to_human(
    args: FlowArgs,
    flow_manager: FlowManager,
) -> ConsolidatedFunctionResult:
    """Transfer the caller to a human specialist with full logged context."""
    reason = str(args.get("reason") or "Caller requested human support.").strip()
    customer_name = flow_manager.state.get("customer_name", "Unidentified caller")
    customer_id = flow_manager.state.get("customer_id", "unknown")

    flow_manager.state["handoff_reason"] = reason
    logger.warning(
        f"[WARM HANDOFF] Escalating {customer_name} ({customer_id}) to human specialist. "
        f"Reason: {reason}"
    )
    return (
        {
            "status": "escalated",
            "reason": reason,
        },
        create_human_handoff_node(reason),
    )


_identify_caller_schema = FlowsFunctionSchema(
    name="identify_caller",
    description=(
        "Look up a customer by their strictly 10-digit phone number or order ID (e.g. ORD-1001) "
        "and send a 6-digit OTP."
    ),
    properties={
        "identifier": {
            "type": "string",
            "description": "The caller's 10-digit phone number or order ID such as ORD-1001.",
        },
        "reason": {
            "type": "string",
            "description": "Optional brief summary of why the caller is calling, if they stated it.",
        },
    },
    required=["identifier"],
    handler=_handle_identify_caller,
)

_verify_otp_code_schema = FlowsFunctionSchema(
    name="verify_otp_code",
    description="Verify the 6-digit one-time passcode spoken by the caller.",
    properties={
        "code": {
            "type": "string",
            "description": "The 6-digit numeric verification code provided by the caller.",
        },
        "reason": {
            "type": "string",
            "description": "Optional brief summary of why the caller is calling, if stated.",
        },
    },
    required=["code"],
    handler=_handle_verify_otp_code,
)

_get_order_status_schema = FlowsFunctionSchema(
    name="get_order_status",
    description=(
        "Retrieve live order status and delivery timing from PostgreSQL for the verified caller. "
        "Omit order_id to list all orders on the verified account."
    ),
    properties={
        "order_id": {
            "type": "string",
            "description": "Optional specific order ID such as ORD-1001.",
        }
    },
    required=[],
    handler=_handle_get_order_status,
)

_escalate_to_human_schema = FlowsFunctionSchema(
    name="escalate_to_human",
    description="Transfer the call to a human support specialist for refunds, returns, or complex issues.",
    properties={
        "reason": {
            "type": "string",
            "description": "Short summary of why the caller needs a human specialist.",
        }
    },
    required=["reason"],
    handler=_handle_escalate_to_human,
)


def create_greet_and_identify_node(*, include_greeting: bool = True) -> NodeConfig:
    """Node 1: Greet caller once on connect and require a valid 10-digit phone or order ID."""
    node: NodeConfig = {
        "name": "greet_and_identify",
        "role_message": SUPPORT_ROLE_MESSAGE,
        "task_messages": [{"role": "developer", "content": GREET_AND_IDENTIFY_TASK}],
        "functions": [_identify_caller_schema, _escalate_to_human_schema],
        "respond_immediately": not include_greeting,
    }
    if include_greeting:
        node["pre_actions"] = [{"type": "tts_say", "text": WELCOME_GREETING}]
    return node


def create_verify_otp_node() -> NodeConfig:
    """Node 2: Verify 6-digit OTP before unlocking private order tools."""
    return NodeConfig(
        name="verify_otp",
        task_messages=[{"role": "developer", "content": VERIFY_OTP_TASK}],
        functions=[_verify_otp_code_schema, _escalate_to_human_schema],
    )


def create_authenticated_support_node(
    *,
    customer_name: str = "there",
    caller_reason: str | None = None,
    prefetched_orders: list[dict[str, Any]] | None = None,
) -> NodeConfig:
    """Node 3: Reset context, retain system instruction, and inject verified orders."""
    return NodeConfig(
        name="authenticated_support",
        role_message=SUPPORT_ROLE_MESSAGE,
        context_strategy=ContextStrategyConfig(strategy=ContextStrategy.RESET),
        task_messages=[
            {
                "role": "developer",
                "content": build_authenticated_support_task(
                    customer_name=customer_name,
                    caller_reason=caller_reason,
                    prefetched_orders=prefetched_orders,
                ),
            }
        ],
        functions=[_get_order_status_schema, _escalate_to_human_schema],
    )


def create_human_handoff_node(reason: str) -> NodeConfig:
    """Node 4: Terminal node with zero tools for warm handoff announcement."""
    return NodeConfig(
        name="human_handoff",
        task_messages=[{"role": "developer", "content": build_human_handoff_task(reason)}],
        functions=[],
    )
