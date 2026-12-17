"""Tool helpers for strict 10-digit phone normalization and async PostgreSQL queries."""

import re
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import joinedload

from app.db.models import Customer, Order
from app.db.session import async_session_factory

PHONE_10_DIGIT_RE = re.compile(r"^[0-9]{10}$")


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


def normalize_order_id(raw: str) -> str:
    """Normalize spoken or typed order IDs like 'order 1001' into 'ORD-1001'."""
    cleaned = re.sub(r"\s+", "", raw.strip().upper())
    match = re.match(r"^(?:ORDER|ORD)-?(\d+)$", cleaned)
    if match:
        return f"ORD-{match.group(1)}"
    return cleaned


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
        return [
            {
                "order_id": order.id,
                "item_name": order.item_name,
                "status": order.status,
                "total_amount": f"{order.total_amount:.2f}",
                "is_final_sale": order.is_final_sale,
                "delivered_at": order.delivered_at.isoformat() if order.delivered_at else None,
                "estimated_delivery": order.estimated_delivery,
            }
            for order in orders
        ]
