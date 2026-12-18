"""Persistent structured human handoff ticket service with privacy-safe summaries."""

import asyncio
import json
import secrets
import uuid
from typing import Any

from google import genai
from google.genai import types as genai_types
from loguru import logger
from sqlalchemy import desc, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import CallSession, HandoffTicket
from app.db.session import async_session_factory
from app.rules.policy_config import get_policy_config
from app.schemas.transactions import HandoffRequest
from app.services.audit_service import record_audit_log
from app.services.event_bus import agent_desk_bus

_ALLOWED_TRANSITIONS: dict[str, str] = {
    "OPEN": "ASSIGNED",
    "ASSIGNED": "RESOLVED",
}

_INPUT_TO_DB_STATUS: dict[str, str] = {
    "OPEN": "OPEN",
    "WAITING": "OPEN",
    "ASSIGNED": "ASSIGNED",
    "IN_PROGRESS": "ASSIGNED",
    "RESOLVED": "RESOLVED",
}

_DB_TO_DESK_STATUS: dict[str, str] = {
    "OPEN": "waiting",
    "ASSIGNED": "in_progress",
    "RESOLVED": "resolved",
    "CLOSED": "resolved",
}


def _otp_status_label(otp_status: str) -> str:
    labels = {
        "verified": "OTP verified",
        "pending": "OTP pending",
        "not_started": "OTP not started",
        "failed_lockout": "OTP failed 2x (locked out)",
        "account_locked": "Account OTP locked (5x/hr)",
    }
    return labels.get(otp_status, otp_status)


def _redact_unverified_transcript(
    transcript_snapshot: list[dict[str, Any]] | None,
    *,
    is_verified: bool,
) -> list[dict[str, Any]]:
    """Return bounded transcript snapshot without exposing tool/account data for unverified callers."""
    entries: list[dict[str, Any]] = []
    for item in (transcript_snapshot or [])[-25:]:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "user")
        if not is_verified and role == "tool":
            continue
        entries.append(
            {
                "role": role,
                "text": str(item.get("text") or ""),
                "node": str(item.get("node") or ""),
                "timestamp": str(item.get("timestamp") or ""),
            }
        )
    return entries


def build_fallback_summary_bullets(
    *,
    otp_status: str,
    customer_name: str | None,
    masked_phone: str | None,
    reason: str,
    caller_reason: str | None = None,
    order_id: str | None = None,
    order_summary_meta: dict[str, Any] | None = None,
    transcript_snapshot: list[dict[str, Any]] | None = None,
) -> list[str]:
    """Build 3 deterministic, privacy-safe handoff bullets from structured state."""
    verified = otp_status == "verified"
    phone_note = f" ({masked_phone})" if masked_phone else ""
    if verified and customer_name:
        bullet1 = f"Caller: {customer_name}{phone_note} — {_otp_status_label(otp_status)}."
    else:
        bullet1 = f"Caller: Unverified Caller{phone_note} — {_otp_status_label(otp_status)}."

    if verified:
        issue_bits: list[str] = []
        if order_id:
            if order_summary_meta and order_summary_meta.get("item_name"):
                meta_parts = [str(order_summary_meta["item_name"])]
                if order_summary_meta.get("status"):
                    meta_parts.append(str(order_summary_meta["status"]))
                if order_summary_meta.get("total_amount"):
                    curr = order_summary_meta.get("currency", "INR")
                    meta_parts.append(f"{curr} {order_summary_meta['total_amount']}")
                issue_bits.append(f"Order {order_id} ({', '.join(meta_parts)})")
            else:
                issue_bits.append(f"Order {order_id}")
        if caller_reason:
            issue_bits.append(caller_reason.strip())
        bullet2 = f"Issue: {'; '.join(issue_bits) or reason.strip()}."
    else:
        stated_user_msgs = [
            str(t.get("text") or "").strip()
            for t in (transcript_snapshot or [])
            if isinstance(t, dict) and t.get("role") == "user" and str(t.get("text") or "").strip()
        ]
        stated_note = (
            caller_reason.strip()
            if caller_reason
            else (stated_user_msgs[-1][:140] if stated_user_msgs else "Caller has not completed verification")
        )
        bullet2 = f"Stated request (unverified): {stated_note}. No private order data shared."

    next_step = (
        "Review verified order details and assist caller directly."
        if verified
        else "Re-verify caller identity manually before discussing any order details."
    )
    bullet3 = f"Trigger: {reason.strip().rstrip('.')}. Next step: {next_step}"
    return [bullet1, bullet2, bullet3]


def _serialize_privacy_safe_summary(ticket: HandoffTicket) -> dict[str, Any]:
    """Serialize HandoffTicket enforcing strict redaction if caller was not OTP verified."""
    is_verified = ticket.otp_status == "verified"
    display_name = ticket.customer_name if (is_verified and ticket.customer_name) else "Unverified Caller"
    safe_order_id = ticket.order_id if is_verified else None
    safe_bullets = list(ticket.summary_bullets or [])
    if len(safe_bullets) != 3:
        safe_bullets = build_fallback_summary_bullets(
            otp_status=ticket.otp_status,
            customer_name=display_name if is_verified else None,
            masked_phone=ticket.masked_phone,
            reason=ticket.reason,
            order_id=safe_order_id,
            transcript_snapshot=ticket.transcript_snapshot,
        )

    return {
        "id": str(ticket.id),
        "ticket_reference": ticket.ticket_reference,
        "session_id": ticket.session_id,
        "call_session_id": ticket.call_session_id,
        "customer_id": str(ticket.customer_id) if (is_verified and ticket.customer_id) else None,
        "customer_name": display_name,
        "masked_phone": ticket.masked_phone,
        "otp_status": ticket.otp_status,
        "order_id": safe_order_id,
        "reason": ticket.reason,
        "summary": ticket.summary if is_verified else (
            f"Unverified caller ({ticket.otp_status}) escalated: {ticket.reason}."
        ),
        "summary_bullets": safe_bullets,
        "transcript_snapshot": _redact_unverified_transcript(
            list(ticket.transcript_snapshot or []), is_verified=is_verified
        ),
        "attempted_actions": list(ticket.attempted_actions or []),
        "priority": ticket.priority,
        "status": ticket.status,
        "desk_status": _DB_TO_DESK_STATUS.get(ticket.status, "waiting"),
        "created_at": ticket.created_at.isoformat() if ticket.created_at else None,
        "updated_at": ticket.updated_at.isoformat() if ticket.updated_at else None,
    }


def serialize_handoff_ticket(ticket: HandoffTicket) -> dict[str, Any]:
    """Public serializer for REST and WS handoff payloads."""
    return _serialize_privacy_safe_summary(ticket)


async def _generate_gemini_3_bullets(
    *,
    otp_status: str,
    customer_name: str | None,
    masked_phone: str | None,
    reason: str,
    caller_reason: str | None,
    order_id: str | None,
    order_summary_meta: dict[str, Any] | None,
    transcript_snapshot: list[dict[str, Any]],
) -> list[str] | None:
    """Optionally refine 3 concise handoff bullets with Gemini 2.5 Flash (4s strict timeout)."""
    settings = get_settings()
    if not settings.google_api_key or settings.google_api_key.startswith("your_"):
        return None

    verified = otp_status == "verified"
    safe_context = {
        "caller": (customer_name if (verified and customer_name) else "Unverified Caller"),
        "masked_phone": masked_phone,
        "otp_status": otp_status,
        "trigger_reason": reason,
        "caller_reason": caller_reason,
        "order": (
            {"order_id": order_id, **(order_summary_meta or {})}
            if (verified and order_id)
            else None
        ),
        "recent_transcript": [
            {"role": t.get("role"), "text": str(t.get("text") or "")[:200]}
            for t in transcript_snapshot[-8:]
            if isinstance(t, dict)
        ],
    }
    prompt = (
        "Summarize this support call escalation into EXACTLY 3 short factual bullet strings as a JSON array of 3 strings.\n"
        "Bullet 1: caller + OTP verification state.\n"
        "Bullet 2: concise customer issue/request.\n"
        "Bullet 3: transfer trigger reason + recommended next step for human agent.\n"
        "STRICT RULE: if otp_status != 'verified', DO NOT include any real person name, order ID, item name, or dollar/INR amount.\n"
        f"Data: {json.dumps(safe_context)}"
    )

    client = genai.Client(api_key=settings.google_api_key)
    try:
        resp = await asyncio.wait_for(
            client.aio.models.generate_content(
                model=settings.google_model,
                contents=prompt,
                config=genai_types.GenerateContentConfig(
                    temperature=0.2,
                    response_mime_type="application/json",
                    thinking_config=genai_types.ThinkingConfig(thinking_budget=0),
                ),
            ),
            timeout=4.0,
        )
        parsed = json.loads((resp.text or "").strip())
        if isinstance(parsed, list) and len(parsed) == 3:
            bullets = [str(item).strip().lstrip("-• ").strip() for item in parsed]
            if all(bullets):
                return bullets
    except asyncio.CancelledError:
        return None
    except TimeoutError:
        logger.debug("Gemini handoff summary timed out (>4s); keeping deterministic fallback.")
    except Exception as exc:
        logger.debug(f"Gemini handoff summary skipped ({type(exc).__name__}); keeping fallback.")
    finally:
        try:
            await client.aio.aclose()
        except Exception:
            pass
    return None


async def refine_handoff_summary_and_broadcast(
    *,
    ticket_id: uuid.UUID,
    session_id: str,
    otp_status: str,
    customer_name: str | None,
    masked_phone: str | None,
    reason: str,
    caller_reason: str | None,
    order_id: str | None,
    order_summary_meta: dict[str, Any] | None,
    transcript_snapshot: list[dict[str, Any]],
) -> None:
    """Background task that refines summary_bullets and pushes handoff_updated if improved."""
    bullets = await _generate_gemini_3_bullets(
        otp_status=otp_status,
        customer_name=customer_name,
        masked_phone=masked_phone,
        reason=reason,
        caller_reason=caller_reason,
        order_id=order_id,
        order_summary_meta=order_summary_meta,
        transcript_snapshot=transcript_snapshot,
    )
    if not bullets:
        return

    try:
        async with async_session_factory() as db:
            ticket = await db.get(HandoffTicket, ticket_id)
            if ticket is None:
                return
            ticket.summary_bullets = bullets
            await db.commit()
            await db.refresh(ticket)
            await agent_desk_bus.emit(
                "handoff_updated",
                session_id=session_id,
                payload=serialize_handoff_ticket(ticket),
            )
    except Exception as exc:
        logger.debug(f"Background handoff refinement DB update skipped: {exc}")


async def create_handoff_ticket(
    db: AsyncSession,
    request: HandoffRequest,
    *,
    otp_status: str | None = None,
    customer_name: str | None = None,
    masked_phone: str | None = None,
    caller_reason: str | None = None,
    order_summary_meta: dict[str, Any] | None = None,
    transcript_snapshot: list[dict[str, Any]] | None = None,
    link_call_session: bool = False,
) -> HandoffTicket:
    """Persist a structured escalation ticket idempotently and log an audit record."""
    # Direct service callers (refund/return/cancel after auth) omit otp_status; flow callers always pass it explicitly.
    effective_otp_status = otp_status if otp_status is not None else (
        "verified" if request.customer_id else "not_started"
    )
    is_verified = effective_otp_status == "verified"
    customer_uuid = uuid.UUID(str(request.customer_id)) if (is_verified and request.customer_id) else None
    safe_order_id = request.order_id if is_verified else None
    safe_customer_name = customer_name if (is_verified and customer_name) else "Unverified Caller"

    call_sess = await db.get(CallSession, request.session_id)
    if call_sess is not None:
        existing = await db.scalar(
            select(HandoffTicket).where(HandoffTicket.call_session_id == call_sess.id)
        )
        if existing is not None:
            return existing
        call_sess.outcome = "escalated_to_human"

    safe_transcript = _redact_unverified_transcript(
        transcript_snapshot if transcript_snapshot is not None else (call_sess.transcript if call_sess else []),
        is_verified=is_verified,
    )
    fallback_bullets = build_fallback_summary_bullets(
        otp_status=effective_otp_status,
        customer_name=safe_customer_name if is_verified else None,
        masked_phone=masked_phone,
        reason=request.reason,
        caller_reason=caller_reason,
        order_id=safe_order_id,
        order_summary_meta=order_summary_meta if is_verified else None,
        transcript_snapshot=safe_transcript,
    )
    safe_summary = (
        request.summary
        if is_verified
        else f"Unverified caller ({effective_otp_status}) escalated: {request.reason.rstrip('.')}."
    )

    ticket_ref = f"TKT-{secrets.token_hex(4).upper()}"
    ticket = HandoffTicket(
        ticket_reference=ticket_ref,
        session_id=request.session_id,
        call_session_id=call_sess.id if (call_sess is not None or link_call_session) and call_sess else None,
        customer_id=customer_uuid,
        order_id=safe_order_id,
        customer_name=safe_customer_name,
        masked_phone=masked_phone,
        otp_status=effective_otp_status,
        reason=request.reason,
        summary=safe_summary,
        summary_bullets=fallback_bullets,
        transcript_snapshot=safe_transcript,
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
            "order_id": safe_order_id,
            "priority": request.priority,
            "status": "OPEN",
            "otp_status": effective_otp_status,
        },
        policy_version=get_policy_config().policy_version,
    )

    logger.warning(
        f"[HUMAN HANDOFF] ticket={ticket_ref} session={request.session_id} "
        f"order={safe_order_id or 'none'} priority={request.priority} otp={effective_otp_status}"
    )
    return ticket


async def list_handoff_tickets(db: AsyncSession, limit: int = 25) -> list[HandoffTicket]:
    """Return the most recent handoff tickets ordered newest-first."""
    stmt = select(HandoffTicket).order_by(desc(HandoffTicket.created_at)).limit(limit)
    return list((await db.execute(stmt)).scalars().all())


async def update_handoff_ticket_status(
    db: AsyncSession,
    ticket_id: uuid.UUID,
    requested_status: str,
) -> HandoffTicket | None:
    """Validate and apply status transitions (OPEN -> ASSIGNED -> RESOLVED) with AuditLog."""
    normalized = _INPUT_TO_DB_STATUS.get((requested_status or "").strip().upper())
    if not normalized:
        raise ValueError(f"Unsupported handoff status: {requested_status!r}")

    ticket = await db.get(HandoffTicket, ticket_id)
    if ticket is None:
        return None

    expected_next = _ALLOWED_TRANSITIONS.get(ticket.status)
    if normalized != expected_next:
        raise ValueError(
            f"Invalid handoff status transition {ticket.status} -> {normalized}"
        )

    previous_status = ticket.status
    ticket.status = normalized
    await db.flush()

    await record_audit_log(
        db,
        session_id=ticket.session_id,
        customer_id=ticket.customer_id,
        action="HANDOFF_STATUS_UPDATED",
        resource_type="handoff_ticket",
        resource_id=ticket.ticket_reference,
        previous_state={"status": previous_status},
        new_state={"status": normalized},
        policy_version=get_policy_config().policy_version,
    )
    return ticket
