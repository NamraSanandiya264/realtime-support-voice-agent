"""Pydantic-validated refund and return tracking tool wrappers."""

from typing import Any

from app.db.session import async_session_factory
from app.schemas.transactions import TrackingQueryRequest
from app.services.tracking_service import get_refund_status, get_return_status


async def get_refund_status_tool(
    *,
    session_id: str,
    customer_id: str,
    order_id: str | None = None,
    refund_id: str | None = None,
) -> list[dict[str, Any]]:
    req = TrackingQueryRequest(order_id=order_id, reference_id=refund_id)
    async with async_session_factory() as db:
        return await get_refund_status(
            db,
            session_id=session_id,
            customer_id=customer_id,
            order_id=req.order_id,
            refund_id=req.reference_id,
        )


async def get_return_status_tool(
    *,
    session_id: str,
    customer_id: str,
    order_id: str | None = None,
    return_id: str | None = None,
) -> list[dict[str, Any]]:
    req = TrackingQueryRequest(order_id=order_id, reference_id=return_id)
    async with async_session_factory() as db:
        return await get_return_status(
            db,
            session_id=session_id,
            customer_id=customer_id,
            order_id=req.order_id,
            return_id=req.reference_id,
        )
