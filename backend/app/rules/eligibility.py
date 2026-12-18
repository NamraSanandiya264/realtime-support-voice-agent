"""Database-scoped deterministic eligibility checks bound to verified customer_id."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal

from loguru import logger
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Order, Refund, ReturnRequest
from app.rules.cancellation_rules import evaluate_cancellation_rules
from app.rules.policy_config import (
    ACTIVE_REFUND_STATUSES,
    RefundStatus,
    ReturnStatus,
    TERMINAL_RETURN_STATUSES,
    get_policy_config,
)
from app.rules.refund_rules import evaluate_refund_rules
from app.rules.return_rules import evaluate_return_rules
from app.schemas.eligibility import EligibilityResult
from app.tools.orders import normalize_order_id


class OrderNotOwnedError(PermissionError):
    """Raised when an order does not exist or belongs to another customer."""


async def load_customer_order_facts(
    db: AsyncSession,
    *,
    customer_id: str,
    order_id: str,
    for_update: bool = False,
) -> tuple[Order, bool, bool, bool, Decimal]:
    """Fetch an order scoped strictly to verified customer_id along with refund/return state."""
    customer_uuid = uuid.UUID(str(customer_id))
    normalized_id = normalize_order_id(order_id)

    stmt = select(Order).where(
        Order.id == normalized_id,
        Order.customer_id == customer_uuid,
    )
    if for_update:
        stmt = stmt.with_for_update()

    order = await db.scalar(stmt)
    if order is None:
        raise OrderNotOwnedError(f"Order {normalized_id} not found for verified customer.")

    active_refund = await db.scalar(
        select(Refund.id).where(
            Refund.order_id == order.id,
            Refund.status.in_(ACTIVE_REFUND_STATUSES),
        )
    )
    active_return = await db.scalar(
        select(ReturnRequest.id).where(
            ReturnRequest.order_id == order.id,
            ~ReturnRequest.status.in_(TERMINAL_RETURN_STATUSES),
        )
    )
    passed_return = await db.scalar(
        select(ReturnRequest.id).where(
            ReturnRequest.order_id == order.id,
            ReturnRequest.status.in_((ReturnStatus.INSPECTED.value, ReturnStatus.APPROVED.value)),
            ReturnRequest.inspection_status == "passed",
        )
    )
    completed_refunds_total = await db.scalar(
        select(func.coalesce(func.sum(Refund.amount), 0)).where(
            Refund.order_id == order.id,
            Refund.status == RefundStatus.COMPLETED.value,
        )
    )
    refunded_decimal = Decimal(str(completed_refunds_total or "0.00"))
    return (
        order,
        active_refund is not None,
        active_return is not None,
        passed_return is not None,
        refunded_decimal,
    )


async def check_cancellation_eligibility(
    db: AsyncSession,
    *,
    customer_id: str,
    order_id: str,
    reason: str = "Customer requested cancellation",
    now: datetime | None = None,
    for_update: bool = False,
) -> EligibilityResult:
    cfg = get_policy_config()
    order, _, _, _, refunded_decimal = await load_customer_order_facts(
        db, customer_id=customer_id, order_id=order_id, for_update=for_update
    )
    result = evaluate_cancellation_rules(
        order_id=order.id,
        order_status=order.status,
        total_amount=order.total_amount,
        currency=order.currency,
        payment_status=order.payment_status,
        payment_method=order.payment_method,
        refunded_amount=refunded_decimal,
        reason=reason,
        config=cfg,
        now=now or datetime.now(UTC),
    )
    logger.info(
        f"[ELIGIBILITY CHECK] op=cancellation order={order.id} "
        f"eligible={result.eligible} code={result.reason_code} review={result.requires_human_review}"
    )
    return result


async def check_return_eligibility(
    db: AsyncSession,
    *,
    customer_id: str,
    order_id: str,
    reason: str,
    now: datetime | None = None,
    for_update: bool = False,
) -> EligibilityResult:
    cfg = get_policy_config()
    order, has_active_refund, has_active_return, _, refunded_decimal = await load_customer_order_facts(
        db, customer_id=customer_id, order_id=order_id, for_update=for_update
    )
    result = evaluate_return_rules(
        order_id=order.id,
        order_status=order.status,
        total_amount=order.total_amount,
        currency=order.currency,
        payment_status=order.payment_status,
        payment_method=order.payment_method,
        is_final_sale=order.is_final_sale,
        delivered_at=order.delivered_at,
        has_active_return=has_active_return,
        has_active_refund=has_active_refund,
        refunded_amount=refunded_decimal,
        reason=reason,
        config=cfg,
        now=now or datetime.now(UTC),
    )
    logger.info(
        f"[ELIGIBILITY CHECK] op=return order={order.id} "
        f"eligible={result.eligible} code={result.reason_code} review={result.requires_human_review}"
    )
    return result


async def check_refund_eligibility(
    db: AsyncSession,
    *,
    customer_id: str,
    order_id: str,
    reason: str,
    now: datetime | None = None,
    for_update: bool = False,
) -> EligibilityResult:
    cfg = get_policy_config()
    (
        order,
        has_active_refund,
        has_active_return,
        has_passed_inspection,
        refunded_decimal,
    ) = await load_customer_order_facts(
        db, customer_id=customer_id, order_id=order_id, for_update=for_update
    )
    result = evaluate_refund_rules(
        order_id=order.id,
        order_status=order.status,
        total_amount=order.total_amount,
        currency=order.currency,
        payment_status=order.payment_status,
        payment_method=order.payment_method,
        is_final_sale=order.is_final_sale,
        delivered_at=order.delivered_at,
        has_active_refund=has_active_refund,
        has_active_return=has_active_return,
        has_passed_return_inspection=has_passed_inspection,
        refunded_amount=refunded_decimal,
        reason=reason,
        config=cfg,
        now=now or datetime.now(UTC),
    )
    logger.info(
        f"[ELIGIBILITY CHECK] op=refund order={order.id} "
        f"eligible={result.eligible} code={result.reason_code} review={result.requires_human_review}"
    )
    return result
