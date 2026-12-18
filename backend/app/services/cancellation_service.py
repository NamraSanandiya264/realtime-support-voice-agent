"""Autonomous order cancellation service with confirmation, row lock, and idempotency."""

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, Refund
from app.integrations.mock_payment import MockPaymentGateway
from app.integrations.payment_gateway import PaymentGateway
from app.rules.eligibility import OrderNotOwnedError, check_cancellation_eligibility
from app.rules.policy_config import RefundStatus, get_policy_config
from app.schemas.eligibility import EligibilityResult
from app.schemas.transactions import CancellationRequest, ConfirmationPayload, HandoffRequest
from app.services.audit_service import record_audit_log
from app.services.confirmation_service import (
    consume_confirmation,
    create_pending_confirmation,
)
from app.services.handoff_service import create_handoff_ticket
from app.services.otp_service import validate_auth_session
from app.tools.orders import normalize_order_id


class UnauthorizedSessionError(PermissionError):
    """Raised when the Redis authenticated session is missing, expired, or mismatched."""


class ConfirmationError(ValueError):
    """Raised when a confirmation token is missing, expired, forged, or already consumed."""


def _generate_idempotency_key(customer_id: str, order_id: str) -> str:
    return f"idem:cancel:{customer_id}:{order_id}:{secrets.token_hex(6)}"


async def prepare_cancellation(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    request: CancellationRequest,
    now: datetime | None = None,
) -> tuple[EligibilityResult, ConfirmationPayload | None]:
    """Validate ownership/session, evaluate cancellation eligibility, and stage confirmation."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    normalized_id = normalize_order_id(request.order_id)
    eligibility = await check_cancellation_eligibility(
        db,
        customer_id=customer_id,
        order_id=normalized_id,
        reason=request.reason,
        now=now,
    )
    if not eligibility.eligible:
        return eligibility, None

    order = await db.scalar(
        select(Order).where(
            Order.id == normalized_id,
            Order.customer_id == uuid.UUID(str(customer_id)),
        )
    )
    assert order is not None
    server_idem_key = _generate_idempotency_key(str(customer_id), order.id)
    confirmation = await create_pending_confirmation(
        session_id=session_id,
        customer_id=str(customer_id),
        action="cancellation",
        order_id=order.id,
        item_name=order.item_name,
        reason=request.reason,
        amount=eligibility.refund_amount,
        currency=eligibility.currency,
        policy_version=eligibility.policy_version,
        metadata={
            "idempotency_key": server_idem_key,
            "requires_human_review": eligibility.requires_human_review,
        },
    )
    return eligibility, confirmation


async def execute_cancellation_by_key(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    order_id: str,
    reason: str,
    idempotency_key: str,
    payment_gateway: PaymentGateway | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Idempotently cancel an eligible Processing order under a DB row lock."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cfg = get_policy_config()
    gateway = payment_gateway or MockPaymentGateway()
    normalized_id = normalize_order_id(order_id)
    customer_uuid = uuid.UUID(str(customer_id))

    logger.info(
        f"[TRANSACTION STARTED] action=cancellation order={normalized_id} session={session_id}"
    )

    try:
        # Idempotency check before lock/mutation
        existing_refund = await db.scalar(
            select(Refund).where(Refund.idempotency_key == idempotency_key)
        )
        if existing_refund is not None:
            return {
                "status": "cancelled",
                "idempotent_replay": True,
                "order_id": existing_refund.order_id,
                "refund_reference": existing_refund.refund_reference,
                "refund_status": existing_refund.status,
                "refund_amount": str(existing_refund.amount),
                "currency": existing_refund.currency,
                "idempotency_key": idempotency_key,
            }

        eligibility = await check_cancellation_eligibility(
            db,
            customer_id=str(customer_uuid),
            order_id=normalized_id,
            reason=reason,
            now=current_time,
            for_update=True,
        )
        if not eligibility.eligible:
            logger.info(
                f"[TRANSACTION FAILED] action=cancellation order={normalized_id} "
                f"reason_code={eligibility.reason_code}"
            )
            await db.rollback()
            return {
                "status": "rejected",
                "order_id": normalized_id,
                "reason_code": eligibility.reason_code,
                "reason": eligibility.reason,
                "requires_human_review": eligibility.requires_human_review,
            }

        order = await db.scalar(
            select(Order).where(Order.id == normalized_id, Order.customer_id == customer_uuid)
        )
        assert order is not None

        prev_status = order.status
        order.status = "cancelled"
        order.cancelled_at = current_time
        order.cancellation_reason = reason
        order.version += 1

        refund_record: Refund | None = None
        handoff_ticket_ref: str | None = None

        if eligibility.refund_amount and eligibility.refund_amount > Decimal("0.00"):
            refund_ref = f"REF-{secrets.token_hex(4).upper()}"
            if eligibility.requires_human_review:
                refund_status = RefundStatus.PENDING_REVIEW.value
                payment_ref = None
                failure_reason = None
                approved_at = None
                processed_at = None
                expected_at = None
                ticket = await create_handoff_ticket(
                    db,
                    HandoffRequest(
                        session_id=session_id,
                        customer_id=str(customer_uuid),
                        order_id=order.id,
                        reason=eligibility.reason,
                        summary=f"Cancelled order {order.id} refund requires specialist review.",
                        attempted_actions=["cancellation_confirmed", "high_value_or_exception_flagged"],
                        priority="high",
                    ),
                )
                handoff_ticket_ref = ticket.ticket_reference
            else:
                gateway_res = await gateway.initiate_refund(
                    idempotency_key=idempotency_key,
                    amount=eligibility.refund_amount,
                    currency=order.currency,
                    payment_method=order.payment_method,
                    reason=reason,
                )
                payment_ref = gateway_res.payment_reference
                failure_reason = gateway_res.failure_reason
                approved_at = current_time
                expected_at = current_time + timedelta(days=cfg.refund_processing_max_days)
                if gateway_res.outcome == "completed":
                    refund_status = RefundStatus.COMPLETED.value
                    processed_at = current_time
                    order.payment_status = "refunded"
                elif gateway_res.outcome == "failed":
                    refund_status = RefundStatus.FAILED.value
                    processed_at = None
                else:
                    refund_status = RefundStatus.PROCESSING.value
                    processed_at = None

            refund_record = Refund(
                refund_reference=refund_ref,
                customer_id=customer_uuid,
                order_id=order.id,
                return_id=None,
                amount=eligibility.refund_amount,
                currency=order.currency,
                reason=reason,
                status=refund_status,
                payment_reference=payment_ref,
                idempotency_key=idempotency_key,
                policy_version=cfg.policy_version,
                requested_at=current_time,
                approved_at=approved_at,
                processed_at=processed_at,
                expected_completion_at=expected_at,
                failure_reason=failure_reason,
            )
            db.add(refund_record)
            await db.flush()

        await record_audit_log(
            db,
            session_id=session_id,
            customer_id=customer_uuid,
            action="ORDER_CANCELLED",
            resource_type="order",
            resource_id=order.id,
            previous_state={"status": prev_status},
            new_state={
                "status": "cancelled",
                "refund_reference": refund_record.refund_reference if refund_record else None,
                "refund_status": refund_record.status if refund_record else None,
            },
            policy_version=cfg.policy_version,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing_refund = await db.scalar(
            select(Refund).where(Refund.idempotency_key == idempotency_key)
        )
        if existing_refund is not None:
            return {
                "status": "cancelled",
                "idempotent_replay": True,
                "order_id": existing_refund.order_id,
                "refund_reference": existing_refund.refund_reference,
                "refund_status": existing_refund.status,
                "refund_amount": str(existing_refund.amount),
                "currency": existing_refund.currency,
                "idempotency_key": idempotency_key,
            }
        raise
    except Exception:
        await db.rollback()
        raise

    logger.info(
        f"[ORDER CANCELLED] order={order.id} refund={refund_record.refund_reference if refund_record else 'none'}"
    )
    logger.info(
        f"[TRANSACTION COMPLETED] action=cancellation order={order.id} session={session_id}"
    )

    return {
        "status": "cancelled",
        "idempotent_replay": False,
        "order_id": order.id,
        "item_name": order.item_name,
        "refund_reference": refund_record.refund_reference if refund_record else None,
        "refund_status": refund_record.status if refund_record else None,
        "refund_amount": str(refund_record.amount) if refund_record else "0.00",
        "currency": order.currency,
        "expected_completion_at": (
            refund_record.expected_completion_at.isoformat()
            if refund_record and refund_record.expected_completion_at
            else None
        ),
        "handoff_ticket_reference": handoff_ticket_ref,
        "idempotency_key": idempotency_key,
        "policy_version": cfg.policy_version,
    }


async def confirm_and_cancel_order(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    payment_gateway: PaymentGateway | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate session + single-use confirmation token and execute cancellation."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    status, payload = await consume_confirmation(
        confirmation_id=confirmation_id,
        session_id=session_id,
        customer_id=customer_id,
        expected_action="cancellation",
    )
    if status != "ok" or payload is None:
        raise ConfirmationError(f"Confirmation token rejected ({status}).")

    idem_key = str(
        payload.metadata.get("idempotency_key")
        or f"idem:cancel:{customer_id}:{payload.order_id}:{payload.confirmation_id}"
    )
    try:
        return await execute_cancellation_by_key(
            db,
            session_id=session_id,
            customer_id=customer_id,
            order_id=payload.order_id,
            reason=payload.reason,
            idempotency_key=idem_key,
            payment_gateway=payment_gateway,
            now=now,
        )
    except OrderNotOwnedError:
        raise
