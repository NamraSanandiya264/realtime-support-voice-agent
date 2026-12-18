"""Autonomous return initiation and lifecycle service."""

import secrets
import uuid
from datetime import UTC, datetime
from typing import Any

from loguru import logger
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, ReturnRequest
from app.integrations.logistics_gateway import LogisticsGateway
from app.integrations.mock_logistics import MockLogisticsGateway
from app.rules.eligibility import check_return_eligibility
from app.rules.policy_config import (
    ReturnStatus,
    get_policy_config,
    validate_return_transition,
)
from app.schemas.eligibility import EligibilityResult
from app.schemas.transactions import ConfirmationPayload, HandoffRequest, ReturnInitiateRequest
from app.services.audit_service import record_audit_log
from app.services.cancellation_service import ConfirmationError, UnauthorizedSessionError
from app.services.confirmation_service import consume_confirmation, create_pending_confirmation
from app.services.handoff_service import create_handoff_ticket
from app.services.otp_service import validate_auth_session
from app.tools.orders import normalize_order_id


def _generate_idempotency_key(customer_id: str, order_id: str) -> str:
    return f"idem:return:{customer_id}:{order_id}:{secrets.token_hex(6)}"


async def prepare_return(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    request: ReturnInitiateRequest,
    now: datetime | None = None,
) -> tuple[EligibilityResult, ConfirmationPayload | None]:
    """Validate ownership/session, evaluate return rules, and issue 120s confirmation."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    normalized_id = normalize_order_id(request.order_id)
    eligibility = await check_return_eligibility(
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
        action="return",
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


def _serialize_return(ret: ReturnRequest, *, idempotent_replay: bool, ticket_ref: str | None = None) -> dict[str, Any]:
    return {
        "status": "created" if not idempotent_replay else "replay",
        "idempotent_replay": idempotent_replay,
        "return_id": str(ret.id),
        "return_reference": ret.return_reference,
        "order_id": ret.order_id,
        "return_status": ret.status,
        "pickup_reference": ret.pickup_reference,
        "pickup_scheduled_at": ret.pickup_scheduled_at.isoformat() if ret.pickup_scheduled_at else None,
        "inspection_status": ret.inspection_status,
        "handoff_ticket_reference": ticket_ref,
        "idempotency_key": ret.idempotency_key,
        "policy_version": ret.policy_version,
    }


async def execute_return_by_key(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    order_id: str,
    reason: str,
    idempotency_key: str,
    logistics_gateway: LogisticsGateway | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Idempotently create a return and schedule mock pickup under a DB row lock."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cfg = get_policy_config()
    gateway = logistics_gateway or MockLogisticsGateway()
    normalized_id = normalize_order_id(order_id)
    customer_uuid = uuid.UUID(str(customer_id))

    logger.info(f"[TRANSACTION STARTED] action=return order={normalized_id} session={session_id}")

    try:
        existing = await db.scalar(
            select(ReturnRequest).where(ReturnRequest.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return _serialize_return(existing, idempotent_replay=True)

        eligibility = await check_return_eligibility(
            db,
            customer_id=str(customer_uuid),
            order_id=normalized_id,
            reason=reason,
            now=current_time,
            for_update=True,
        )
        if not eligibility.eligible:
            logger.info(
                f"[TRANSACTION FAILED] action=return order={normalized_id} "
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

        ret_ref = f"RET-{secrets.token_hex(4).upper()}"
        ret = ReturnRequest(
            return_reference=ret_ref,
            customer_id=customer_uuid,
            order_id=normalized_id,
            reason=reason,
            status=ReturnStatus.REQUESTED.value,
            idempotency_key=idempotency_key,
            policy_version=cfg.policy_version,
        )
        db.add(ret)
        await db.flush()

        ticket_ref: str | None = None
        if eligibility.requires_human_review:
            next_status = ReturnStatus.MANUAL_REVIEW.value
            validate_return_transition(ret.status, next_status)
            ret.status = next_status
            ret.inspection_status = "pending"
            ret.inspection_notes = eligibility.reason
            ticket = await create_handoff_ticket(
                db,
                HandoffRequest(
                    session_id=session_id,
                    customer_id=str(customer_uuid),
                    order_id=normalized_id,
                    reason=eligibility.reason,
                    summary=f"Return {ret_ref} for order {normalized_id} routed for human review.",
                    attempted_actions=["return_eligibility_checked", "return_requested"],
                    priority="high",
                ),
            )
            ticket_ref = ticket.ticket_reference
        else:
            pickup = await gateway.schedule_pickup(
                idempotency_key=idempotency_key,
                order_id=normalized_id,
                return_reference=ret_ref,
                reason=reason,
                now=current_time,
            )
            next_status = (
                ReturnStatus.PICKUP_FAILED.value
                if pickup.status == "PICKUP_FAILED"
                else ReturnStatus.PICKUP_SCHEDULED.value
            )
            validate_return_transition(ret.status, next_status)
            ret.status = next_status
            ret.pickup_reference = pickup.pickup_reference
            ret.pickup_scheduled_at = pickup.scheduled_at
            ret.inspection_status = pickup.inspection_status
            ret.inspection_notes = pickup.notes

        await record_audit_log(
            db,
            session_id=session_id,
            customer_id=customer_uuid,
            action="RETURN_CREATED",
            resource_type="return",
            resource_id=ret_ref,
            previous_state=None,
            new_state={
                "order_id": normalized_id,
                "status": ret.status,
                "pickup_reference": ret.pickup_reference,
            },
            policy_version=cfg.policy_version,
        )
        await db.commit()
    except IntegrityError:
        await db.rollback()
        existing = await db.scalar(
            select(ReturnRequest).where(ReturnRequest.idempotency_key == idempotency_key)
        )
        if existing is not None:
            return _serialize_return(existing, idempotent_replay=True)
        # Active return unique constraint collided across concurrent distinct requests
        return {
            "status": "rejected",
            "order_id": normalized_id,
            "reason_code": "DUPLICATE_ACTIVE_RETURN",
            "reason": "There is already an active return for this order.",
        }
    except Exception:
        await db.rollback()
        raise

    logger.info(f"[RETURN CREATED] return={ret_ref} order={normalized_id} status={ret.status}")
    logger.info(f"[TRANSACTION COMPLETED] action=return order={normalized_id} session={session_id}")
    return _serialize_return(ret, idempotent_replay=False, ticket_ref=ticket_ref)


async def confirm_and_initiate_return(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    logistics_gateway: LogisticsGateway | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Validate session + single-use confirmation token and create the return."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise UnauthorizedSessionError("Authenticated voice session required.")

    status, payload = await consume_confirmation(
        confirmation_id=confirmation_id,
        session_id=session_id,
        customer_id=customer_id,
        expected_action="return",
    )
    if status != "ok" or payload is None:
        raise ConfirmationError(f"Confirmation token rejected ({status}).")

    idem_key = str(
        payload.metadata.get("idempotency_key")
        or f"idem:return:{customer_id}:{payload.order_id}:{payload.confirmation_id}"
    )
    return await execute_return_by_key(
        db,
        session_id=session_id,
        customer_id=customer_id,
        order_id=payload.order_id,
        reason=payload.reason,
        idempotency_key=idem_key,
        logistics_gateway=logistics_gateway,
        now=now,
    )


async def transition_return_status(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    return_reference: str,
    next_status: str,
    inspection_status: str | None = None,
    inspection_notes: str | None = None,
    now: datetime | None = None,
) -> ReturnRequest:
    """Enforce return state machine transitions under a row lock with audit logging."""
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    customer_uuid = uuid.UUID(str(customer_id))
    ret = await db.scalar(
        select(ReturnRequest)
        .where(
            ReturnRequest.return_reference == return_reference,
            ReturnRequest.customer_id == customer_uuid,
        )
        .with_for_update()
    )
    if ret is None:
        raise PermissionError("Return record not found for verified customer.")

    prev_status = ret.status
    validate_return_transition(prev_status, next_status)
    ret.status = next_status
    if next_status == ReturnStatus.PICKED_UP.value and ret.picked_up_at is None:
        ret.picked_up_at = current_time
    elif next_status == ReturnStatus.RECEIVED.value and ret.received_at is None:
        ret.received_at = current_time
    if inspection_status is not None:
        ret.inspection_status = inspection_status
    if inspection_notes is not None:
        ret.inspection_notes = inspection_notes

    await record_audit_log(
        db,
        session_id=session_id,
        customer_id=customer_uuid,
        action="RETURN_STATUS_UPDATED",
        resource_type="return",
        resource_id=ret.return_reference,
        previous_state={"status": prev_status},
        new_state={"status": next_status, "inspection_status": ret.inspection_status},
        policy_version=ret.policy_version,
    )
    await db.commit()
    return ret
