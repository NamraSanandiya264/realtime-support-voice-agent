"""Pydantic-validated cancellation tool helpers scoped to verified session and customer_id."""

from typing import Any

from app.db.session import async_session_factory
from app.integrations.payment_gateway import PaymentGateway
from app.schemas.transactions import CancellationRequest, ConfirmExecuteRequest
from app.services.cancellation_service import confirm_and_cancel_order, prepare_cancellation


async def check_cancellation_eligibility_tool(
    *,
    session_id: str,
    customer_id: str,
    order_id: str,
    reason: str = "Customer requested order cancellation",
) -> dict[str, Any]:
    """Validate inputs, check cancellation eligibility, and stage confirmation if eligible."""
    req = CancellationRequest(order_id=order_id, reason=reason)
    async with async_session_factory() as db:
        eligibility, confirmation = await prepare_cancellation(
            db, session_id=session_id, customer_id=customer_id, request=req
        )
    return {
        "eligibility": eligibility.model_dump(mode="json"),
        "confirmation": confirmation.model_dump(mode="json") if confirmation else None,
    }


async def cancel_order_tool(
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    payment_gateway: PaymentGateway | None = None,
) -> dict[str, Any]:
    """Validate confirmation ID and execute order cancellation atomically."""
    req = ConfirmExecuteRequest(confirmation_id=confirmation_id)
    async with async_session_factory() as db:
        return await confirm_and_cancel_order(
            db,
            session_id=session_id,
            customer_id=customer_id,
            confirmation_id=req.confirmation_id,
            payment_gateway=payment_gateway,
        )
