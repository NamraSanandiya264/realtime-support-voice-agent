"""Single-use Redis pending-confirmation tokens bound to customer, session, action, and order."""

import json
import secrets
from decimal import Decimal
from typing import Any, Literal

from loguru import logger

from app.config import get_settings
from app.schemas.transactions import ConfirmationPayload
from app.services.otp_service import get_redis_client

_CONSUME_LUA = """
local val = redis.call('GET', KEYS[1])
if not val then
  return {'MISSING', ''}
end
local ok, data = pcall(cjson.decode, val)
if not ok then
  return {'INVALID', ''}
end
if tostring(data['customer_id']) ~= ARGV[1] or tostring(data['session_id']) ~= ARGV[2] then
  return {'FORBIDDEN', ''}
end
if ARGV[3] ~= '' and tostring(data['action']) ~= ARGV[3] then
  return {'MISMATCH', ''}
end
redis.call('DEL', KEYS[1])
return {'OK', val}
"""


def _confirm_key(confirmation_id: str) -> str:
    return f"confirm:{confirmation_id.strip().upper()}"


def _session_confirm_set_key(session_id: str) -> str:
    return f"confirm_session:{session_id}"


async def create_pending_confirmation(
    *,
    session_id: str,
    customer_id: str,
    action: Literal["refund", "return", "cancellation"],
    order_id: str,
    item_name: str,
    reason: str,
    policy_version: str,
    amount: Decimal | None = None,
    currency: str = "INR",
    metadata: dict[str, Any] | None = None,
    ttl_seconds: int | None = None,
) -> ConfirmationPayload:
    """Invalidate any prior pending action for this session and issue a new 120s token."""
    settings = get_settings()
    ttl = ttl_seconds or settings.action_confirmation_ttl_seconds
    confirmation_id = f"CONF-{secrets.token_hex(4).upper()}"

    payload = ConfirmationPayload(
        confirmation_id=confirmation_id,
        session_id=session_id,
        customer_id=str(customer_id),
        action=action,
        order_id=order_id,
        item_name=item_name,
        amount=amount,
        currency=currency,
        reason=reason,
        status="pending",
        expires_in_seconds=ttl,
        policy_version=policy_version,
        metadata=metadata or {},
    )

    client = get_redis_client()
    await invalidate_pending_for_session(session_id)
    await client.set(_confirm_key(confirmation_id), payload.model_dump_json(), ex=ttl)
    await client.set(_session_confirm_set_key(session_id), confirmation_id, ex=ttl)

    logger.info(
        f"[ACTION PENDING] id={confirmation_id} action={action} "
        f"order={order_id} session={session_id} ttl={ttl}s"
    )
    return payload


async def consume_confirmation(
    *,
    confirmation_id: str,
    session_id: str,
    customer_id: str,
    expected_action: Literal["refund", "return", "cancellation"] | None = None,
) -> tuple[str, ConfirmationPayload | None]:
    """Atomically verify ownership/session/action and consume a confirmation token once."""
    client = get_redis_client()
    key = _confirm_key(confirmation_id)
    result = await client.eval(
        _CONSUME_LUA,
        1,
        key,
        str(customer_id),
        session_id,
        expected_action or "",
    )
    status_code = result[0].decode() if isinstance(result[0], bytes) else str(result[0])
    raw_json = result[1].decode() if isinstance(result[1], bytes) else str(result[1])

    if status_code != "OK":
        logger.warning(
            f"[ACTION CONFIRMED] rejected id={confirmation_id} code={status_code} session={session_id}"
        )
        return status_code.lower(), None

    data = json.loads(raw_json)
    data["status"] = "consumed"
    payload = ConfirmationPayload.model_validate(data)
    await client.delete(_session_confirm_set_key(session_id))
    logger.info(
        f"[ACTION CONFIRMED] id={payload.confirmation_id} action={payload.action} "
        f"order={payload.order_id} session={session_id}"
    )
    return "ok", payload


async def cancel_confirmation(
    *,
    confirmation_id: str,
    session_id: str,
    customer_id: str,
) -> bool:
    """Explicitly cancel a pending confirmation if owned by the caller session."""
    status, _payload = await consume_confirmation(
        confirmation_id=confirmation_id,
        session_id=session_id,
        customer_id=customer_id,
    )
    if status == "ok":
        logger.info(f"[ACTION CANCELLED] id={confirmation_id} session={session_id}")
        return True
    return False


async def invalidate_pending_for_session(session_id: str) -> None:
    """Invalidate any active confirmation tied to a session (e.g. caller changed order/intent)."""
    client = get_redis_client()
    sess_key = _session_confirm_set_key(session_id)
    prior_id = await client.get(sess_key)
    if prior_id:
        await client.delete(_confirm_key(prior_id), sess_key)
        logger.info(f"[ACTION CANCELLED] invalidated prior id={prior_id} session={session_id}")
