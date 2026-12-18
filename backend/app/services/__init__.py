"""Phase 2 & 3 backend domain services package."""

from app.services.audit_service import record_audit_log
from app.services.cancellation_service import (
    confirm_and_cancel_order,
    execute_cancellation_by_key,
    prepare_cancellation,
)
from app.services.confirmation_service import (
    cancel_confirmation,
    consume_confirmation,
    create_pending_confirmation,
    invalidate_pending_for_session,
)
from app.services.handoff_service import create_handoff_ticket
from app.services.otp_service import (
    create_and_send_otp,
    create_auth_session,
    get_latest_otp,
    revoke_auth_session,
    validate_auth_session,
    verify_otp,
)
from app.services.refund_service import (
    confirm_and_initiate_refund,
    execute_refund_by_key,
    prepare_refund,
    reconcile_refund_by_idempotency_key,
    transition_refund_status,
)
from app.services.return_service import (
    confirm_and_initiate_return,
    execute_return_by_key,
    prepare_return,
    transition_return_status,
)
from app.services.tracking_service import get_refund_status, get_return_status

__all__ = [
    "cancel_confirmation",
    "confirm_and_cancel_order",
    "confirm_and_initiate_refund",
    "confirm_and_initiate_return",
    "consume_confirmation",
    "create_and_send_otp",
    "create_auth_session",
    "create_handoff_ticket",
    "create_pending_confirmation",
    "execute_cancellation_by_key",
    "execute_refund_by_key",
    "execute_return_by_key",
    "get_latest_otp",
    "get_refund_status",
    "get_return_status",
    "invalidate_pending_for_session",
    "prepare_cancellation",
    "prepare_refund",
    "prepare_return",
    "reconcile_refund_by_idempotency_key",
    "record_audit_log",
    "revoke_auth_session",
    "transition_refund_status",
    "transition_return_status",
    "validate_auth_session",
    "verify_otp",
]
