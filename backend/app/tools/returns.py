"""Pydantic-validated return tool helpers scoped to verified session and customer_id."""

from typing import Any

from app.db.session import async_session_factory
from app.integrations.logistics_gateway import LogisticsGateway
from app.schemas.transactions import ConfirmExecuteRequest, ReturnInitiateRequest
from app.services.return_service import confirm_and_initiate_return, prepare_return


async def check_return_eligibility_tool(
    *,
    session_id: str,
    customer_id: str,
    order_id: str,
    reason: str,
) -> dict[str, Any]:
    """Validate inputs, evaluate deterministic return eligibility, and stage confirmation if eligible."""
    req = ReturnInitiateRequest(order_id=order_id, reason=reason)
    async with async_session_factory() as db:
        eligibility, confirmation = await prepare_return(
            db, session_id=session_id, customer_id=customer_id, request=req
        )
    return {
        "eligibility": eligibility.model_dump(mode="json"),
        "confirmation": confirmation.model_dump(mode="json") if confirmation else None,
    }


async def initiate_return_tool(
    *,
    session_id: str,
    customer_id: str,
    confirmation_id: str,
    logistics_gateway: LogisticsGateway | None = None,
) -> dict[str, Any]:
    """Validate confirmation ID and execute verified return pickup initiation."""
    req = ConfirmExecuteRequest(confirmation_id=confirmation_id)
    async with async_session_factory() as db:
        return await confirm_and_initiate_return(
            db,
            session_id=session_id,
            customer_id=customer_id,
            confirmation_id=req.confirmation_id,
            logistics_gateway=logistics_gateway,
        )
