"""Tool helpers for strict 10-digit phone normalization and async PostgreSQL queries."""

import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.db.models import Customer, Order, Refund, ReturnRequest
from app.db.session import async_session_factory
from app.rules.policy_config import ACTIVE_REFUND_STATUSES, TERMINAL_RETURN_STATUSES

PHONE_10_DIGIT_RE = re.compile(r"^[0-9]{10}$")
_EXPLICIT_ORDER_PREFIX_RE = re.compile(r"^(?:(?:ORDER|ORD)(?:ID|NUMBER|NO)?|ID)\d+$")
_EXPLICIT_ORDER_TEXT_RE = re.compile(
    r"^(?:O\.?R\.?D\.?[\s\-:#]*\S+|ORDER\s+(?:ID|NUMBER|NO|#)?[\s\-:#]*\S+|ID[\s\-:#]+\S+|#\s*\S+)",
    re.IGNORECASE,
)


def normalize_phone(raw: str) -> str | None:
    """Normalize a phone string to strictly 10 digits or return None.

    Strips non-digit characters and removes a leading country code only when the
    caller spoke a standard +91/91 (12-digit) or +1/1 (11-digit) prefix.
    """
    if not raw:
        return None

    digits = re.sub(r"\D", "", raw)
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]

    if PHONE_10_DIGIT_RE.match(digits):
        return digits
    return None


def looks_like_order_id(raw: str) -> bool:
    """Return True when input has an order prefix or is a short numeric order code (1-6 digits)."""
    text = (raw or "").strip()
    if not text:
        return False
    compact = re.sub(r"[^A-Z0-9]", "", text.upper())
    if _EXPLICIT_ORDER_PREFIX_RE.match(compact) or _EXPLICIT_ORDER_TEXT_RE.match(text):
        return True
    if not re.search(r"[A-Za-z]", text):
        digits = re.sub(r"\D", "", text)
        if 1 <= len(digits) <= 6:
            return True
    return False


def normalize_order_id(raw: str) -> str:
    """Normalize spoken or typed order IDs like '1001', 'order id 1001', or 'ORD 1001' into 'ORD-1001'."""
    text = (raw or "").strip().upper()
    compact = re.sub(r"[^A-Z0-9]", "", text)
    match = re.match(r"^(?:(?:ORDER|ORD)(?:ID|NUMBER|NO)?|ID)?(\d+)$", compact)
    if match:
        return f"ORD-{match.group(1)}"
    return re.sub(r"\s+", "", text)


def _customer_summary(customer: Customer) -> dict[str, str]:
    return {
        "id": str(customer.id),
        "full_name": customer.full_name,
        "email": customer.email,
        "phone": customer.phone,
    }


async def find_customer_by_phone(phone_10: str) -> dict[str, str] | None:
    """Fetch a customer record by strictly validated 10-digit phone number."""
    async with async_session_factory() as session:
        customer = await session.scalar(select(Customer).where(Customer.phone == phone_10))
        if customer is None:
            return None
        return _customer_summary(customer)


async def find_customer_by_order_id(order_id: str) -> dict[str, str] | None:
    """Resolve only the owning customer summary for an order ID (never order details)."""
    normalized_id = normalize_order_id(order_id)
    async with async_session_factory() as session:
        order = await session.scalar(
            select(Order)
            .options(joinedload(Order.customer))
            .where(Order.id == normalized_id)
        )
        if order is None or order.customer is None:
            return None
        summary = _customer_summary(order.customer)
        summary["matched_order_id"] = order.id
        return summary


async def get_orders_for_customer(
    customer_id: str,
    order_id: str | None = None,
) -> list[dict[str, Any]]:
    """Fetch live orders for an already OTP-verified customer."""
    customer_uuid = uuid.UUID(customer_id)
    async with async_session_factory() as session:
        stmt = (
            select(Order)
            .where(Order.customer_id == customer_uuid)
            .order_by(Order.id.asc())
        )
        if order_id:
            stmt = stmt.where(Order.id == normalize_order_id(order_id))

        orders = (await session.scalars(stmt)).all()
        if not orders:
            return []

        order_ids = [o.id for o in orders]
        active_refunds = {
            r.order_id: r
            for r in (
                await session.scalars(
                    select(Refund).where(
                        Refund.customer_id == customer_uuid,
                        Refund.order_id.in_(order_ids),
                        Refund.status.in_(ACTIVE_REFUND_STATUSES),
                    )
                )
            ).all()
        }
        active_returns = {
            ret.order_id: ret
            for ret in (
                await session.scalars(
                    select(ReturnRequest).where(
                        ReturnRequest.customer_id == customer_uuid,
                        ReturnRequest.order_id.in_(order_ids),
                        ~ReturnRequest.status.in_(TERMINAL_RETURN_STATUSES),
                    )
                )
            ).all()
        }

        return [
            {
                "order_id": order.id,
                "item_name": order.item_name,
                "status": order.status,
                "total_amount": f"{order.total_amount:.2f}",
                "currency": order.currency,
                "payment_status": order.payment_status,
                "payment_method": order.payment_method,
                "is_final_sale": order.is_final_sale,
                "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
                "estimated_delivery": order.estimated_delivery,
                "active_refund_status": (
                    active_refunds[order.id].status if order.id in active_refunds else None
                ),
                "active_return_status": (
                    active_returns[order.id].status if order.id in active_returns else None
                ),
            }
            for order in orders
        ]
