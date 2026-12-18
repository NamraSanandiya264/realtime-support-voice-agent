"""Autonomous refund initiation, state machine enforcement, and gateway reconciliation."""

import secrets
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, Refund, ReturnRequest
from app.integrations.mock_payment import MockPaymentGateway
from app.integrations.payment_gateway import PaymentGateway
from app.rules.eligibility import check_refund_eligibility
from app.rules.policy_config import (
    RefundStatus,
    ReturnStatus,
    get_policy_config,
    validate_refund_transition,
)
from app.schemas.eligibility import EligibilityResult
from app.schemas.transactions import ConfirmationPayload, HandoffRequest, RefundInitiateRequest
from app.services.audit_service import record_audit_log
from app.services.cancellation_service import ConfirmationError, UnauthorizedSessionError
from app.services.confirmation_service import consume_confirmation, create_pending_confirmation
from app.services.handoff_service import create_handoff_ticket
from app.services.otp_service import validate_auth_session
from app.tools.orders import normalize_order_id


def _generate_idempotency_key(customer_id: str, order_id: str) -> str:
    return f"idem:refund:{customer_id}:{order_id}:{secrets.token_hex(6)}"


def _serialize_refund(
    ref: Refund,
    *,
    idempotent_replay: bool,
    ticket_ref: str | None = None,
) -> dict[str, Any]:
    return {
        "status": "initiated" if not idempotent_replay else "replay",
        "idempotent_replay": idempotent_replay,
        "refund_id": str(ref.id),
        "refund_reference": ref.refund_reference,
        "order_id": ref.order_id,
        "refund_status": ref.status,
        "amount": str(ref.amount),
        "currency": ref.currency,
        "payment_reference": ref.payment_reference,
        "failure_reason": ref.failure_reason,
        "expected_completion_at": (
            ref.expected_completion_at.isoformat() if ref.expected_completion_at else None
        ),
        "handoff_ticket_reference": ticket_ref,
        "idempotency_key": ref.idempotency_key,
        "policy_version": ref.policy_version,
    }


async def prepare_refund(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    request: RefundInitiateRequest,
    now: datetime | None = None,
) -> tuple[EligibilityResult, ConfirmationPayload | None]:
    """Validate ownership/session, run deterministic refund rules, and create confirmation."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    normalized_id = normalize_order_id(request.order_id)
    eligibility = await check_refund_eligibility(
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
        action="refund",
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


async def execute_refund_by_key(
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
    """Execute a refund transactionally with row lock, server amount, and gateway handling."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cfg = get_policy_config()
    gateway = payment_gateway or MockPaymentGateway()
    normalized_id = normalize_order_id(order_id)
    customer_uuid = uuid.UUID(str(customer_id))

    logger.info(f"[TRANSACTION STARTED] action=refund order={normalized_id} session={session_id}")

    try:
        existing = await db.scalar(
            select(Refund).where(Refund.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return _serialize_refund(existing, idempotent_replay=True)

        eligibility = await check_refund_eligibility(
            db,
            customer_id=str(customer_uuid),
            order_id=normalized_id,
            reason=reason,
            now=current_time,
            for_update=True,
        )
        if not eligibility.eligible or eligibility.refund_amount is None:
            logger.info(
                f"[TRANSACTION FAILED] action=refund order={normalized_id} "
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

        linked_return = await db.scalar(
            select(ReturnRequest).where(
                ReturnRequest.order_id == order.id,
                ReturnRequest.customer_id == customer_uuid,
                ReturnRequest.inspection_status == "passed",
            )
        )

        refund_ref = f"REF-{secrets.token_hex(4).upper()}"
        refund = Refund(
            refund_reference=refund_ref,
            customer_id=customer_uuid,
            order_id=order.id,
            return_id=linked_return.id if linked_return else None,
            amount=eligibility.refund_amount,
            currency=order.currency,
            reason=reason,
            status=RefundStatus.REQUESTED.value,
            idempotency_key=idempotency_key,
            policy_version=cfg.policy_version,
            requested_at=current_time,
        )
        db.add(refund)
        await db.flush()

        ticket_ref: str | None = None
        if eligibility.requires_human_review:
            validate_refund_transition(refund.status, RefundStatus.PENDING_REVIEW.value)
            refund.status = RefundStatus.PENDING_REVIEW.value
            ticket = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=session_id,
                    customer_id=str(customer_uuid),
                    order_id=order.id,
                    reason=eligibility.reason,
                    summary=(
                        f"Refund {refund_ref} ({order.currency} {refund.amount}) "
                        f"requires human specialist review."
                    ),
                    attempted_actions=["refund_eligibility_checked", "refund_requested"],
                    priority="high",
                ),
            )
            ticket_ref = ticket.ticket_reference
        else:
            validate_refund_transition(refund.status, RefundStatus.APPROVED.value)
            refund.status = RefundStatus.APPROVED.value
            refund.approved_at = current_time

            validate_refund_transition(refund.status, RefundStatus.PROCESSING.value)
            refund.status = RefundStatus.PROCESSING.value
            refund.expected_completion_at = current_time + timedelta(
                days=cfg.refund_processing_max_days
            )

            gw_outcome = await gateway.initiate_refund(
                idempotency_key=idempotency_key,
                amount=refund.amount,
                currency=refund.currency,
                payment_method=order.payment_method,
                reason=reason,
            )
            refund.payment_reference = gw_outcome.payment_reference

            if gw_outcome.outcome == "completed":
                validate_refund_transition(refund.status, RefundStatus.COMPLETED.value)
                refund.status = RefundStatus.COMPLETED.value
                refund.processed_at = current_time
                order.status = "refunded"
                order.payment_status = "refunded"
                order.version += 1
            elif gw_outcome.outcome == "failed":
                validate_refund_transition(refund.status, RefundStatus.FAILED.value)
                refund.status = RefundStatus.FAILED.value
                refund.failure_reason = gw_outcome.failure_reason
            elif gw_outcome.outcome == "unknown":
                # Keep status PROCESSING and record uncertain state for idempotency-key reconciliation.
                refund.failure_reason = (
                    gw_outcome.failure_reason or "Unknown gateway outcome; reconciliation pending."
                )

            if linked_return is not None and linked_return.status == ReturnStatus.APPROVED.value:
                linked_return.status = ReturnStatus.REFUND_INITIATED.value

        await record_audit_log(
            db,
            session_id=session_id,
            customer_id=customer_uuid,
            action="REFUND_INITIATED",
            resource_type="refund",
            resource_id=refund_ref,
            previous_state=None,
            new_state={
                "order_id": order.id,
                "status": refund.status,
                "amount": str(refund.amount),
                "currency": refund.currency,
            },
            policy_version=cfg.policy_version,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(Refund).where(Refund.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return _serialize_refund(existing, idempotent_replay=True)
        return {
            "status": "rejected",
            "order_id": normalized_id,
            "reason_code": "DUPLICATE_ACTIVE_REFUND",
            "reason": "There is already an active refund for this order.",
        }
    except Exception:
        await db.rollback()
        raise

    logger.info(
        f"[REFUND INITIATED] refund={refund_ref} order={order.id} status={refund.status}"
    )
    logger.info(f"[TRANSACTION COMPLETED] action=refund order={order.id} session={session_id}")
    return _serialize_refund(refund, idempotent_replay=False, ticket_ref=ticket_ref)


async def confirm_and_initiate_refund(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    payment_gateway: PaymentGateway | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Consume single-use confirmation token and execute refund transactionally."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    status, payload = await consume_confirmation(
        confirmation_id=confirmation_id,
        session_id=session_id,
        customer_id=customer_id,
        expected_action="refund",
    )
    if status != "ok" or payload is None:
        raise ConfirmationError(f"Confirmation token rejected ({status}).")

    idem_key = str(
        payload.metadata.get("idempotency_key")
        or f"idem:refund:{customer_id}:{payload.order_id}:{payload.confirmation_id}"
    )
    return await execute_refund_by_key(
        db,
        session_id=session_id,
        customer_id=customer_id,
        order_id=payload.order_id,
        reason=payload.reason,
        idempotency_key=idem_key,
        payment_gateway=payment_gateway,
        now=now,
    )


async def reconcile_refund_by_idempotency_key(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    refund_reference: str,
    payment_gateway: PaymentGateway,
    now: datetime | None = None,
) -> Refund:
    """Query payment gateway by idempotency_key before retrying an uncertain payout."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    customer_uuid = uuid.UUID(str(customer_id))
    refund = await db.scalar(
        select(Refund)
        .where(
            Refund.refund_reference == refund_reference,
            Refund.customer_id == customer_uuid,
        )
        .with_for_update()
    )
    if refund is None:
        raise PermissionError("Refund record not found for verified customer.")

    gw_outcome = await payment_gateway.get_refund_status_by_idempotency_key(
        refund.idempotency_key
    )
    if gw_outcome is None:
        gw_outcome = await payment_gateway.initiate_refund(
            idempotency_key=refund.idempotency_key,
            amount=refund.amount,
            currency=refund.currency,
            payment_method="upi",
            reason=refund.reason,
        )

    prev_status = refund.status
    if gw_outcome.outcome == "completed" and prev_status != RefundStatus.COMPLETED.value:
        validate_refund_transition(prev_status, RefundStatus.COMPLETED.value)
        refund.status = RefundStatus.COMPLETED.value
        refund.payment_reference = gw_outcome.payment_reference or refund.payment_reference
        refund.processed_at = current_time
        refund.failure_reason = None
    elif gw_outcome.outcome == "processing":
        refund.payment_reference = gw_outcome.payment_reference or refund.payment_reference
        refund.failure_reason = None
    elif gw_outcome.outcome == "failed" and prev_status != RefundStatus.FAILED.value:
        validate_refund_transition(prev_status, RefundStatus.FAILED.value)
        refund.status = RefundStatus.FAILED.value
        refund.failure_reason = gw_outcome.failure_reason

    await record_audit_log(
        db,
        session_id=session_id,
        customer_id=customer_uuid,
        action="REFUND_RECONCILED",
        resource_type="refund",
        resource_id=refund.refund_reference,
        previous_state={"status": prev_status},
        new_state={"status": refund.status, "payment_reference": refund.payment_reference},
        policy_version=refund.policy_version,
    )
    await db.commit()
    return refund


async def transition_refund_status(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    refund_reference: str,
    next_status: str,
    failure_reason: str | None = None,
) -> Refund:
    """Enforce allowed refund status transitions under a row lock."""
    customer_uuid = uuid.UUID(str(customer_id))
    refund = await db.scalar(
        select(Refund)
        .where(
            Refund.refund_reference == refund_reference,
            Refund.customer_id == customer_uuid,
        )
        .with_for_update()
    )
    if refund is None:
        raise PermissionError("Refund record not found for verified customer.")

    prev_status = refund.status
    validate_refund_transition(prev_status, next_status)
    refund.status = next_status
    if failure_reason is not None:
        refund.failure_reason = failure_reason

    await record_audit_log(
        db,
        session_id=session_id,
        customer_id=customer_uuid,
        action="REFUND_STATUS_UPDATED",
        resource_type="refund",
        resource_id=refund.refund_reference,
        previous_state={"status": prev_status},
        new_state={"status": next_status},
        policy_version=refund.policy_version,
    )
    await db.commit()
    return refund
