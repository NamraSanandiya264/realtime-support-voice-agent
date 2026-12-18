"""Payment gateway abstraction for replaceable refund execution."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from decimal import Decimal
from typing import Literal


@dataclass(frozen=True)
class PaymentRefundOutcome:
    """Result returned by a payment provider for an idempotent refund attempt."""

    outcome: Literal["completed", "processing", "failed", "unknown"]
    payment_reference: str | None = None
    failure_reason: str | None = None
    delay_seconds: float = 0.0


class PaymentGateway(ABC):
    """Abstract payment provider interface for refund initiation and reconciliation."""

    @abstractmethod
    async def initiate_refund(
        self,
        *,
        idempotency_key: str,
        amount: Decimal,
        currency: str,
        payment_method: str,
        reason: str,
    ) -> PaymentRefundOutcome:
        """Initiate a refund payout idempotently."""

    @abstractmethod
    async def get_refund_status(self, payment_reference: str) -> PaymentRefundOutcome:
        """Query provider state by payment reference."""

    @abstractmethod
    async def get_refund_status_by_idempotency_key(
        self, idempotency_key: str
    ) -> PaymentRefundOutcome | None:
        """Reconcile an unknown/timed-out refund call by its server idempotency key."""
