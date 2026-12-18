"""Pure deterministic cancellation eligibility rules."""

from datetime import datetime
from decimal import Decimal

from app.rules.policy_config import ISSUE_ESCALATION_KEYWORDS, PolicyConfig
from app.schemas.eligibility import EligibilityResult


def _has_escalation_keyword(reason: str) -> bool:
    tokens = set(reason.lower().replace("-", " ").split())
    return bool(tokens & ISSUE_ESCALATION_KEYWORDS) or any(
        kw in reason.lower() for kw in ("dispute", "fraud", "chargeback")
    )


def evaluate_cancellation_rules(
    *,
    order_id: str,
    order_status: str,
    total_amount: Decimal,
    currency: str,
    payment_status: str,
    payment_method: str,
    refunded_amount: Decimal,
    reason: str,
    config: PolicyConfig,
    now: datetime | None = None,
) -> EligibilityResult:
    """Evaluate order cancellation eligibility solely from authoritative order fields."""
    _ = now  # reserved for future time-based cancellation rules
    status_norm = order_status.strip().lower()
    method_norm = payment_method.strip().lower()
    payment_norm = payment_status.strip().lower()
    remaining_refundable = max(Decimal("0.00"), total_amount - refunded_amount)

    if status_norm == "cancelled":
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="cancellation",
            reason_code="ALREADY_CANCELLED",
            reason="This order is already cancelled.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm == "refunded":
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="cancellation",
            reason_code="ORDER_ALREADY_REFUNDED",
            reason="This order has already been refunded.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm in ("shipped", "out_for_delivery"):
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="cancellation",
            reason_code="ORDER_ALREADY_SHIPPED",
            reason="This order has already shipped and cannot be cancelled. Once delivered, you can request a return within 14 days.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm == "delivered":
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="cancellation",
            reason_code="USE_RETURN_PATH",
            reason="This order has already been delivered, so it must follow the return process instead of cancellation.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm != config.cancellable_order_status:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="cancellation",
            reason_code="ORDER_NOT_CANCELLABLE",
            reason="Only orders in Processing status can be cancelled.",
            currency=currency,
            policy_version=config.policy_version,
        )

    is_prepaid_paid = (
        payment_norm in config.prepaid_paid_statuses
        and method_norm not in config.cod_payment_methods
    )
    refund_amount = remaining_refundable if is_prepaid_paid else Decimal("0.00")
    requires_human_review = (
        (refund_amount > config.max_auto_refund_amount)
        or _has_escalation_keyword(reason)
        or (payment_norm == "paid" and method_norm in config.cod_payment_methods)
    )

    reason_code = (
        "CANCEL_ELIGIBLE_HUMAN_REVIEW"
        if requires_human_review
        else "CANCEL_ELIGIBLE"
    )
    msg = (
        "Order is in Processing and can be cancelled; its refund requires human specialist review."
        if requires_human_review
        else (
            "Order is in Processing and can be cancelled with an automatic refund to your original payment method."
            if refund_amount > Decimal("0.00")
            else "Order is in Processing and can be cancelled."
        )
    )
    return EligibilityResult(
        eligible=True,
        order_id=order_id,
        operation="cancellation",
        reason_code=reason_code,
        reason=msg,
        refund_amount=refund_amount,
        currency=currency,
        requires_confirmation=True,
        requires_human_review=requires_human_review,
        policy_version=config.policy_version,
    )
