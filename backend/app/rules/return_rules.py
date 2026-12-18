"""Pure deterministic return eligibility rules."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.rules.policy_config import ISSUE_ESCALATION_KEYWORDS, PolicyConfig
from app.schemas.eligibility import EligibilityResult

_DAMAGE_WORDS = frozenset({"damaged", "damage", "broken", "defective", "defect", "wrong", "incorrect", "missing"})


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _contains_any(text: str, words: frozenset[str]) -> bool:
    lowered = text.lower()
    return any(word in lowered for word in words)


def evaluate_return_rules(
    *,
    order_id: str,
    order_status: str,
    total_amount: Decimal,
    currency: str,
    payment_status: str,
    payment_method: str,
    is_final_sale: bool,
    delivered_at: datetime | None,
    has_active_return: bool,
    has_active_refund: bool,
    refunded_amount: Decimal,
    reason: str,
    config: PolicyConfig,
    now: datetime | None = None,
) -> EligibilityResult:
    """Evaluate delivered physical item return eligibility from authoritative DB state."""
    current_time = _ensure_utc(now or datetime.now(UTC))
    status_norm = order_status.strip().lower()
    method_norm = payment_method.strip().lower()
    payment_norm = payment_status.strip().lower()
    remaining_refundable = max(Decimal("0.00"), total_amount - refunded_amount)

    if has_active_return:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="DUPLICATE_ACTIVE_RETURN",
            reason="There is already an active return for this order.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if has_active_refund:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="DUPLICATE_ACTIVE_REFUND",
            reason="There is already an active refund for this order.",
            currency=currency,
            policy_version=config.policy_version,
        )

    if status_norm != "delivered" or delivered_at is None:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="ORDER_NOT_DELIVERED",
            reason="Only delivered orders can be returned.",
            currency=currency,
            policy_version=config.policy_version,
        )

    delivered_utc = _ensure_utc(delivered_at)
    elapsed = max(timedelta(0), current_time - delivered_utc)
    return_deadline = timedelta(days=config.return_window_days)
    damage_deadline = timedelta(hours=config.damage_report_window_hours)
    days_remaining = max(0, config.return_window_days - elapsed.days)

    is_damage_or_exception = _contains_any(reason, _DAMAGE_WORDS)
    is_dispute_or_fraud = _contains_any(reason, ISSUE_ESCALATION_KEYWORDS - _DAMAGE_WORDS)

    if is_dispute_or_fraud:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="DISPUTE_HUMAN_REVIEW",
            reason="Disputes or suspected fraud require human specialist review.",
            refund_amount=remaining_refundable,
            currency=currency,
            days_remaining=days_remaining if elapsed <= return_deadline else 0,
            requires_confirmation=False,
            requires_human_review=True,
            policy_version=config.policy_version,
        )

    if is_damage_or_exception:
        if elapsed > damage_deadline:
            return EligibilityResult(
                eligible=False,
                order_id=order_id,
                operation="return",
                reason_code="DAMAGE_WINDOW_EXPIRED",
                reason=(
                    f"Damaged, defective, wrong, or missing item reports must be made within "
                    f"{config.damage_report_window_hours} hours of delivery; escalating for specialist review."
                ),
                refund_amount=remaining_refundable,
                currency=currency,
                days_remaining=0,
                requires_confirmation=False,
                requires_human_review=True,
                policy_version=config.policy_version,
            )
        return EligibilityResult(
            eligible=True,
            order_id=order_id,
            operation="return",
            reason_code="DAMAGE_EXCEPTION_HUMAN_REVIEW",
            reason="Damaged, defective, wrong, or missing item claim is within 48 hours and goes to specialist review.",
            refund_amount=remaining_refundable,
            currency=currency,
            days_remaining=days_remaining,
            requires_confirmation=True,
            requires_human_review=True,
            policy_version=config.policy_version,
        )

    if is_final_sale and not config.allow_final_sale_return:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="FINAL_SALE_INELIGIBLE",
            reason="Final-sale items are excluded from standard returns.",
            currency=currency,
            days_remaining=days_remaining if elapsed <= return_deadline else 0,
            policy_version=config.policy_version,
        )

    if elapsed > return_deadline:
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="RETURN_WINDOW_EXPIRED",
            reason=f"The {config.return_window_days}-day return window from delivery has expired.",
            currency=currency,
            days_remaining=0,
            policy_version=config.policy_version,
        )

    if remaining_refundable <= Decimal("0.00"):
        return EligibilityResult(
            eligible=False,
            order_id=order_id,
            operation="return",
            reason_code="ALREADY_FULLY_REFUNDED",
            reason="This order has already been fully refunded.",
            currency=currency,
            days_remaining=days_remaining,
            policy_version=config.policy_version,
        )

    is_cod = method_norm in config.cod_payment_methods or payment_norm == "cod_paid"
    is_high_value = remaining_refundable > config.max_auto_refund_amount
    requires_human_review = is_cod or is_high_value

    return EligibilityResult(
        eligible=True,
        order_id=order_id,
        operation="return",
        reason_code="WITHIN_RETURN_WINDOW_HUMAN_REVIEW" if requires_human_review else "WITHIN_RETURN_WINDOW",
        reason=(
            f"Product is within the {config.return_window_days}-day return window; refund requires specialist review after inspection."
            if requires_human_review
            else f"Product is eligible for return within the {config.return_window_days}-day window. Refund follows passed inspection."
        ),
        refund_amount=remaining_refundable,
        currency=currency,
        days_remaining=days_remaining,
        requires_confirmation=True,
        requires_human_review=requires_human_review,
        policy_version=config.policy_version,
    )
