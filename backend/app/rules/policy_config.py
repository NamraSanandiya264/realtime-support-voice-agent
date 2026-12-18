"""Single-source, versioned business policy configuration backed by Settings."""

from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum

from app.config import get_settings


class RefundStatus(StrEnum):
    REQUESTED = "REQUESTED"
    APPROVED = "APPROVED"
    PROCESSING = "PROCESSING"
    COMPLETED = "COMPLETED"
    PENDING_REVIEW = "PENDING_REVIEW"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class ReturnStatus(StrEnum):
    REQUESTED = "REQUESTED"
    PICKUP_SCHEDULED = "PICKUP_SCHEDULED"
    PICKED_UP = "PICKED_UP"
    RECEIVED = "RECEIVED"
    INSPECTED = "INSPECTED"
    APPROVED = "APPROVED"
    REFUND_INITIATED = "REFUND_INITIATED"
    COMPLETED = "COMPLETED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    PICKUP_FAILED = "PICKUP_FAILED"
    MANUAL_REVIEW = "MANUAL_REVIEW"


ACTIVE_REFUND_STATUSES = frozenset({
    RefundStatus.REQUESTED.value,
    RefundStatus.APPROVED.value,
    RefundStatus.PROCESSING.value,
    RefundStatus.PENDING_REVIEW.value,
})

TERMINAL_RETURN_STATUSES = frozenset({
    ReturnStatus.COMPLETED.value,
    ReturnStatus.REJECTED.value,
    ReturnStatus.CANCELLED.value,
})

ALLOWED_REFUND_TRANSITIONS: dict[str, frozenset[str]] = {
    RefundStatus.REQUESTED.value: frozenset({
        RefundStatus.APPROVED.value,
        RefundStatus.PROCESSING.value,
        RefundStatus.PENDING_REVIEW.value,
        RefundStatus.REJECTED.value,
        RefundStatus.FAILED.value,
        RefundStatus.CANCELLED.value,
    }),
    RefundStatus.APPROVED.value: frozenset({
        RefundStatus.PROCESSING.value,
        RefundStatus.COMPLETED.value,
        RefundStatus.FAILED.value,
        RefundStatus.CANCELLED.value,
    }),
    RefundStatus.PROCESSING.value: frozenset({
        RefundStatus.COMPLETED.value,
        RefundStatus.FAILED.value,
        RefundStatus.PENDING_REVIEW.value,
    }),
    RefundStatus.PENDING_REVIEW.value: frozenset({
        RefundStatus.APPROVED.value,
        RefundStatus.PROCESSING.value,
        RefundStatus.REJECTED.value,
        RefundStatus.CANCELLED.value,
    }),
    RefundStatus.FAILED.value: frozenset({
        RefundStatus.PROCESSING.value,
        RefundStatus.PENDING_REVIEW.value,
        RefundStatus.CANCELLED.value,
    }),
    RefundStatus.COMPLETED.value: frozenset(),
    RefundStatus.REJECTED.value: frozenset(),
    RefundStatus.CANCELLED.value: frozenset(),
}

ALLOWED_RETURN_TRANSITIONS: dict[str, frozenset[str]] = {
    ReturnStatus.REQUESTED.value: frozenset({
        ReturnStatus.PICKUP_SCHEDULED.value,
        ReturnStatus.CANCELLED.value,
        ReturnStatus.REJECTED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.PICKUP_SCHEDULED.value: frozenset({
        ReturnStatus.PICKED_UP.value,
        ReturnStatus.PICKUP_FAILED.value,
        ReturnStatus.CANCELLED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.PICKUP_FAILED.value: frozenset({
        ReturnStatus.PICKUP_SCHEDULED.value,
        ReturnStatus.CANCELLED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.PICKED_UP.value: frozenset({
        ReturnStatus.RECEIVED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.RECEIVED.value: frozenset({
        ReturnStatus.INSPECTED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.INSPECTED.value: frozenset({
        ReturnStatus.APPROVED.value,
        ReturnStatus.REJECTED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.APPROVED.value: frozenset({
        ReturnStatus.REFUND_INITIATED.value,
        ReturnStatus.COMPLETED.value,
    }),
    ReturnStatus.REFUND_INITIATED.value: frozenset({
        ReturnStatus.COMPLETED.value,
        ReturnStatus.MANUAL_REVIEW.value,
    }),
    ReturnStatus.MANUAL_REVIEW.value: frozenset({
        ReturnStatus.APPROVED.value,
        ReturnStatus.REJECTED.value,
        ReturnStatus.CANCELLED.value,
    }),
    ReturnStatus.COMPLETED.value: frozenset(),
    ReturnStatus.REJECTED.value: frozenset(),
    ReturnStatus.CANCELLED.value: frozenset(),
}

ISSUE_ESCALATION_KEYWORDS = frozenset({
    "damaged",
    "damage",
    "broken",
    "defective",
    "defect",
    "wrong",
    "incorrect",
    "missing",
    "dispute",
    "chargeback",
    "fraud",
})

SUPPORTED_RETURN_REASONS = frozenset({
    "change_of_mind",
    "no_longer_needed",
    "incorrect_product",
    "damaged_product",
    "defective_product",
    "not_as_described",
    "other",
})


@dataclass(frozen=True)
class PolicyConfig:
    """Authoritative machine-readable policy parameters."""

    policy_version: str
    default_currency: str
    return_window_days: int
    refund_window_days: int
    damage_report_window_hours: int
    max_auto_refund_amount: Decimal
    refund_processing_min_days: int
    refund_processing_max_days: int
    return_pickup_min_days: int
    return_pickup_max_days: int
    allow_final_sale_return: bool = False
    cancellable_order_status: str = "processing"
    cod_payment_methods: tuple[str, ...] = ("cod", "cash_on_delivery")
    prepaid_paid_statuses: tuple[str, ...] = ("paid", "partially_refunded")


def get_policy_config() -> PolicyConfig:
    """Return the active PolicyConfig synchronized with application settings."""
    settings = get_settings()
    return PolicyConfig(
        policy_version=settings.policy_version,
        default_currency=settings.default_currency,
        return_window_days=settings.return_window_days,
        refund_window_days=settings.refund_window_days,
        damage_report_window_hours=settings.damage_report_window_hours,
        max_auto_refund_amount=settings.max_auto_refund_amount,
        refund_processing_min_days=settings.refund_processing_min_days,
        refund_processing_max_days=settings.refund_processing_max_days,
        return_pickup_min_days=settings.return_pickup_min_days,
        return_pickup_max_days=settings.return_pickup_max_days,
    )


def validate_refund_transition(current_status: str, next_status: str) -> None:
    """Raise ValueError if a refund status transition is disallowed."""
    allowed = ALLOWED_REFUND_TRANSITIONS.get(current_status, frozenset())
    if next_status not in allowed:
        raise ValueError(
            f"Invalid refund status transition from {current_status!r} to {next_status!r}"
        )


def validate_return_transition(current_status: str, next_status: str) -> None:
    """Raise ValueError if a return status transition is disallowed."""
    allowed = ALLOWED_RETURN_TRANSITIONS.get(current_status, frozenset())
    if next_status not in allowed:
        raise ValueError(
            f"Invalid return status transition from {current_status!r} to {next_status!r}"
        )
