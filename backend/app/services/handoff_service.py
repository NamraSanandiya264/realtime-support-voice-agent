"""Persistent structured human handoff ticket service."""

import secrets
import uuid

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import HandoffTicket
from app.rules.policy_config import get_policy_config
from app.schemas.transactions import HandoffRequest
from app.services.audit_service import record_audit_log


async def create_handoff_ticket(
    db: AsyncSession,
    request: HandoffRequest,
) -> HandoffTicket:
    """Persist a structured escalation ticket and log an audit record."""
    customer_uuid = uuid.UUID(str(request.customer_id)) if request.customer_id else None
    ticket_ref = f"TKT-{secrets.token_hex(4).upper()}"
    ticket = HandoffTicket(
        ticket_reference=ticket_ref,
        session_id=request.session_id,
        customer_id=customer_uuid,
        order_id=request.order_id,
        reason=request.reason,
        summary=request.summary,
        attempted_actions=list(request.attempted_actions),
        priority=request.priority,
        status="OPEN",
    )
    db.add(ticket)
    await db.flush()

    await record_audit_log(
        db,
        session_id=request.session_id,
        customer_id=customer_uuid,
        action="HANDOFF_CREATED",
        resource_type="handoff_ticket",
        resource_id=ticket_ref,
        new_state={
            "order_id": request.order_id,
            "priority": request.priority,
            "status": "OPEN",
        },
        policy_version=get_policy_config().policy_version,
    )

    logger.warning(
        f"[HUMAN HANDOFF] ticket={ticket_ref} session={request.session_id} "
        f"order={request.order_id or 'none'} priority={request.priority}"
    )
    return ticket
