"""Immutable audit log helper with PII-redacted structured logging."""

import uuid
from typing import Any

from loguru import logger
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog


async def record_audit_log(
    db: AsyncSession,
    *,
    session_id: str,
    customer_id: str | uuid.UUID | None,
    action: str,
    resource_type: str,
    resource_id: str,
    previous_state: dict[str, Any] | None = None,
    new_state: dict[str, Any] | None = None,
    policy_version: str | None = None,
) -> AuditLog:
    """Append an AuditLog row inside the caller's active database transaction."""
    customer_uuid = uuid.UUID(str(customer_id)) if customer_id else None
    entry = AuditLog(
        session_id=session_id,
        customer_id=customer_uuid,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        previous_state=previous_state,
        new_state=new_state,
        policy_version=policy_version,
    )
    db.add(entry)
    await db.flush()
    logger.info(
        f"[AUDIT] action={action} resource={resource_type}:{resource_id} "
        f"session={session_id}"
    )
    return entry
