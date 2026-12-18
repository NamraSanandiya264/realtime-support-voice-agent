"""Pydantic-validated refund tool helpers scoped to verified session and customer_id."""

from typing import Any

from app.db.session import async_session_factory
from app.integrations.payment_gateway import PaymentGateway
from app.schemas.transactions import ConfirmExecuteRequest, RefundInitiateRequest
from app.services.refund_service import confirm_and_initiate_refund, prepare_refund


async def check_refund_eligibility_tool(
    *,
    session_id: str,
    customer_id: str,
    order_id: str,
    reason: str,
) -> dict[str, Any]:
    """Validate inputs, evaluate deterministic refund eligibility, and stage confirmation if eligible."""
    req = RefundInitiateRequest(order_id=order_id, reason=reason)
    async with async_session_factory() as db:
        eligibility, confirmation = await prepare_refund(
            db, session_id=session_id, customer_id=customer_id, request=req
        )
    return {
        "eligibility": eligibility.model_dump(mode="json"),
        "confirmation": confirmation.model_dump(mode="json") if confirmation else None,
    }


async def initiate_refund_tool(
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    payment_gateway: PaymentGateway | None = None,
) -> dict[str, Any]:
    """Validate confirmation ID and execute verified refund transaction."""
    req = ConfirmExecuteRequest(confirmation_id=confirmation_id)
    async with async_session_factory() as db:
        return await confirm_and_initiate_refund(
            db,
            session_id=session_id,
            customer_id=customer_id,
            confirmation_id=req.confirmation_id,
            payment_gateway=payment_gateway,
        )
