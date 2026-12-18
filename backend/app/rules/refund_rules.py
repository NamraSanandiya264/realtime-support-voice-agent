"""Pure deterministic refund eligibility rules."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.rules.policy_config import ISSUE_ESCALATION_KEYWORDS, PolicyConfig
from app.rules.return_rules import evaluate_return_rules
from app.schemas.eligibility import EligibilityResult


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def evaluate_refund_rules(
    *,
    order_id: str,
    order_status: str,
    total_amount: Decimal,
    currency: str,
    payment_status: str,
    payment_method: str,
    is_final_sale: bool,
    delivered_at: datetime | None,
    has_active_refund: bool,
    has_active_return: bool,
    has_passed_return_inspection: bool,
    refunded_amount: Decimal,
    reason: str,
    config: PolicyConfig,
    now: datetime | None = None,
) -> EligibilityResult:
    """Evaluate direct refund eligibility without trusting LLM-provided figures."""
    current_time = _ensure_utc(now or datetime.now(UTC))
    status_norm = order_status.strip().lower()
    method_norm = payment_method.strip().lower()
    payment_norm = payment_status.strip().lower()
    remaining_refundable = max(Decimal("0.00"), total_amount - refunded_amount)

    if has_active_refund:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="DUPLICATE_ACTIVE_REFUND",
            reason="There is already an active refund for this order.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if payment_norm in ("pending", "failed", "cod_pending"):
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="ORDER_NOT_PAID",
            reason="No settled payment exists on this order, so a refund cannot be issued.",
            refund_amount=Decimal("0.00"),
            currency=currency,
            policy_version=config.policy_version,
        )

    if remaining_refundable <= Decimal("0.00") or status_norm == "refunded" or payment_norm == "refunded":
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="ALREADY_FULLY_REFUNDED",
            reason="This order has already been fully refunded.",
            refund_amount=Decimal("0.00"),
            currency=currency,
            policy_version=config.policy_version,
        )

    lowered = reason.lower()
    has_issue_keyword = any(kw in lowered for kw in ISSUE_ESCALATION_KEYWORDS)
    is_cod = method_norm in config.cod_payment_methods or payment_norm == "cod_paid"
    is_high_value = remaining_refundable > config.max_auto_refund_amount

    if status_norm == "cancelled":
        requires_human_review = is_cod or is_high_value or has_issue_keyword
        return EligibilityResult(
            eligible=True,
            order_id=order_id,
            operation="refund",
            reason_code="CANCELLED_PREPAID_HUMAN_REVIEW" if requires_human_review else "CANCELLED_PREPAID_REFUND_ELIGIBLE",
            reason=(
                "Cancelled order qualifies for refund, but requires human specialist review."
                if requires_human_review
                else f"Cancelled prepaid order is eligible for refund to the original payment method within {config.refund_processing_min_days}-{config.refund_processing_max_days} business days."
            ),
            refund_amount=remaining_refundable,
            currency=currency,
            requires_confirmation=True,
            requires_human_review=requires_human_review,
            policy_version=config.policy_version,
        )

    if status_norm == "processing":
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="CANCEL_ORDER_FOR_REFUND",
            reason="This order is still in Processing. Cancel the order first to receive a prepaid refund.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm in ("shipped", "out_for_delivery"):
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="ORDER_IN_TRANSIT",
            reason="This order is already in transit. A return and inspection after delivery are required before a refund.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm != "delivered" or delivered_at is None:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="ORDER_NOT_REFUNDABLE",
            reason="This order is not currently eligible for a direct refund.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if has_passed_return_inspection:
        delivered_utc = _ensure_utc(delivered_at)
        elapsed = max(timedelta(0), current_time - delivered_utc)
        days_remaining = max(0, config.refund_window_days - elapsed.days)
        requires_human_review = is_cod or is_high_value or has_issue_keyword
        return EligibilityResult(
            eligible=True,
            order_id=order_id,
            operation="refund",
            reason_code="RETURN_INSPECTION_PASSED_HUMAN_REVIEW" if requires_human_review else "RETURN_INSPECTION_PASSED",
            reason=(
                "Return passed inspection; refund payout requires human specialist review."
                if requires_human_review
                else f"Return passed inspection and is eligible for refund within {config.refund_processing_min_days}-{config.refund_processing_max_days} business days."
            ),
            refund_amount=remaining_refundable,
            currency=currency,
            days_remaining=days_remaining,
            requires_confirmation=True,
            requires_human_review=requires_human_review,
            policy_version=config.policy_version,
        )

    if has_active_return:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code="RETURN_INSPECTION_PENDING",
            reason="A return is already in progress; the refund will be issued once the returned item passes inspection.",
            currency=currency,
            policy_version=config.policy_version,
        )

    # Check whether the order would at least qualify for return first
    return_eval = evaluate_return_rules(
        order_id=order_id,
        order_status=order_status,
        total_amount=total_amount,
        currency=currency,
        payment_status=payment_status,
        payment_method=payment_method,
        is_final_sale=is_final_sale,
        delivered_at=delivered_at,
        has_active_return=False,
        has_active_refund=False,
        refunded_amount=refunded_amount,
        reason=reason,
        config=config,
        now=current_time,
    )
    if not return_eval.eligible:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="refund",
            reason_code=return_eval.reason_code,
            reason=return_eval.reason,
            refund_amount=return_eval.refund_amount,
            currency=currency,
            days_remaining=return_eval.days_remaining,
            requires_confirmation=False,
            requires_human_review=return_eval.requires_human_review,
            policy_version=config.policy_version,
        )

    return EligibilityResult(
        eligible=False,
        order_id=order_id,
        operation="refund",
        reason_code="RETURN_REQUIRED_BEFORE_REFUND",
        reason="Delivered physical items must be returned and pass inspection before a refund can be issued.",
        refund_amount=remaining_refundable,
        currency=currency,
        days_remaining=return_eval.days_remaining,
        requires_confirmation=False,
        requires_human_review=return_eval.requires_human_review,
        policy_version=config.policy_version,
    )
