"""Verified customer refund and return status tracking service."""

import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, Refund, ReturnRequest
from app.services.otp_service import validate_auth_session
from app.tools.orders import normalize_order_id


def _next_refund_action(status: str) -> str:
    return {
        "REQUESTED": "Awaiting automated approval.",
        "APPROVED": "Refund approved; payout initiation queued.",
        "PROCESSING": "Wait 5-7 business days for payout to your original payment method.",
        "COMPLETED": "Refund settled to your original payment method.",
        "PENDING_REVIEW": "Queued for human specialist review.",
        "FAILED": "Payout failed; contact a specialist to retry.",
        "REJECTED": "Refund rejected under store policy.",
        "CANCELLED": "Refund request was cancelled.",
    }.get(status, "Contact support for details.")


def _next_return_action(status: str) -> str:
    return {
        "REQUESTED": "Scheduling courier pickup within 2-3 business days.",
        "PICKUP_SCHEDULED": "Keep the item packaged for courier pickup.",
        "PICKED_UP": "In transit back to our warehouse.",
        "RECEIVED": "Arrived at warehouse; awaiting quality inspection.",
        "INSPECTED": "Inspection recorded; preparing refund approval.",
        "APPROVED": "Inspection passed; initiating refund.",
        "REFUND_INITIATED": "Refund initiated (5-7 business days).",
        "COMPLETED": "Return and refund completed.",
        "PICKUP_FAILED": "Pickup failed; specialist can reschedule.",
        "MANUAL_REVIEW": "Assigned to human specialist for review.",
        "REJECTED": "Return rejected.",
        "CANCELLED": "Return cancelled.",
    }.get(status, "Contact support for details.")


async def get_refund_status(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    order_id: str | None = None,
    refund_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch refund status records scoped strictly to verified customer_id."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise PermissionError("Authenticated voice session required.")

    customer_uuid = uuid.UUID(str(customer_id))
    stmt = (
        select(Refund, Order.item_name)
        .join(Order, Refund.order_id == Order.id)
        .where(Refund.customer_id == customer_uuid)
        .order_by(Refund.created_at.desc())
    )
    if order_id:
        stmt = stmt.where(Refund.order_id == normalize_order_id(order_id))
    if refund_id:
        stmt = stmt.where(Refund.refund_reference == refund_id.strip().upper())

    rows = (await db.execute(stmt)).all()
    return [
        {
            "refund_reference": ref.refund_reference,
            "order_id": ref.order_id,
            "item_name": item_name,
            "status": ref.status,
            "amount": str(ref.amount),
            "currency": ref.currency,
            "requested_at": ref.requested_at.isoformat(),
            "expected_completion_at": (
                ref.expected_completion_at.isoformat() if ref.expected_completion_at else None
            ),
            "next_action": _next_refund_action(ref.status),
        }
        for ref, item_name in rows
    ]


async def get_return_status(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str,
    order_id: str | None = None,
    return_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch return status records scoped strictly to verified customer_id."""
    if not await validate_auth_session(session_id=session_id, customer_id=customer_id):
        raise PermissionError("Authenticated voice session required.")

    customer_uuid = uuid.UUID(str(customer_id))
    stmt = (
        select(ReturnRequest, Order.item_name)
        .join(Order, ReturnRequest.order_id == Order.id)
        .where(ReturnRequest.customer_id == customer_uuid)
        .order_by(ReturnRequest.created_at.desc())
    )
    if order_id:
        stmt = stmt.where(ReturnRequest.order_id == normalize_order_id(order_id))
    if return_id:
        stmt = stmt.where(ReturnRequest.return_reference == return_id.strip().upper())

    rows = (await db.execute(stmt)).all()
    return [
        {
            "return_reference": ret.return_reference,
            "order_id": ret.order_id,
            "item_name": item_name,
            "status": ret.status,
            "pickup_reference": ret.pickup_reference,
            "pickup_scheduled_at": (
                ret.pickup_scheduled_at.isoformat() if ret.pickup_scheduled_at else None
            ),
            "inspection_status": ret.inspection_status,
            "created_at": ret.created_at.isoformat(),
            "next_action": _next_return_action(ret.status),
        }
        for ret, item_name in rows
    ]
