"""In-memory mock PaymentGateway supporting delays, failures, and unknown-outcome recovery."""

import asyncio
import secrets
from decimal import Decimal
from typing import Literal

from app.integrations.payment_gateway import PaymentGateway, PaymentRefundOutcome


class MockPaymentGateway(PaymentGateway):
    """Deterministic mock payment provider with configurable outcome overrides by key."""

    def __init__(self) -> None:
        self._by_idempotency_key: dict[str, PaymentRefundOutcome] = {}
        self._by_payment_ref: dict[str, PaymentRefundOutcome] = {}
        self._scripted_first_attempt: dict[str, Literal["completed", "processing", "failed", "unknown"]] = {}
        self._reconcile_outcomes: dict[str, PaymentRefundOutcome] = {}
        self._delay_seconds_by_key: dict[str, float] = {}

    def script_outcome(
        self,
        idempotency_key: str,
        *,
        first_outcome: Literal["completed", "processing", "failed", "unknown"],
        reconciled_outcome: Literal["completed", "processing", "failed"] = "processing",
        delay_seconds: float = 0.0,
    ) -> None:
        """Configure deterministic test behavior for an idempotency key."""
        self._scripted_first_attempt[idempotency_key] = first_outcome
        self._delay_seconds_by_key[idempotency_key] = delay_seconds
        if first_outcome == "unknown":
            ref = f"PAY-MOCK-{secrets.token_hex(4).upper()}"
            self._reconcile_outcomes[idempotency_key] = PaymentRefundOutcome(
                outcome=reconciled_outcome,
                payment_reference=ref if reconciled_outcome != "failed" else None,
                failure_reason="Gateway rejected payout during settlement." if reconciled_outcome == "failed" else None,
            )

    async def initiate_refund(
        self,
        *,
        idempotency_key: str,
        amount: Decimal,
        currency: str,
        payment_method: str,
        reason: str,
    ) -> PaymentRefundOutcome:
        _ = (amount, currency, payment_method, reason)
        if idempotency_key in self._by_idempotency_key:
            return self._by_idempotency_key[idempotency_key]

        delay = self._delay_seconds_by_key.get(idempotency_key, 0.0)
        if delay > 0:
            await asyncio.sleep(delay)

        mode = self._scripted_first_attempt.pop(idempotency_key, "processing")
        if mode == "unknown":
            # Do not store resolved outcome yet; caller must reconcile via idempotency key.
            return PaymentRefundOutcome(
                outcome="unknown",
                failure_reason="Mock gateway timeout; payout state uncertain.",
                delay_seconds=delay,
            )

        if mode == "failed":
            outcome = PaymentRefundOutcome(
                outcome="failed",
                failure_reason="Mock payment gateway declined refund payout.",
                delay_seconds=delay,
            )
        else:
            ref = f"PAY-MOCK-{secrets.token_hex(4).upper()}"
            outcome = PaymentRefundOutcome(
                outcome=mode,
                payment_reference=ref,
                delay_seconds=delay,
            )
            self._by_payment_ref[ref] = outcome

        self._by_idempotency_key[idempotency_key] = outcome
        return outcome

    async def get_refund_status(self, payment_reference: str) -> PaymentRefundOutcome:
        if payment_reference in self._by_payment_ref:
            return self._by_payment_ref[payment_reference]
        return PaymentRefundOutcome(
            outcome="failed",
            payment_reference=payment_reference,
            failure_reason="Unknown payment reference.",
        )

    async def get_refund_status_by_idempotency_key(
        self, idempotency_key: str
    ) -> PaymentRefundOutcome | None:
        if idempotency_key in self._by_idempotency_key:
            return self._by_idempotency_key[idempotency_key]
        if idempotency_key in self._reconcile_outcomes:
            resolved = self._reconcile_outcomes.pop(idempotency_key)
            self._by_idempotency_key[idempotency_key] = resolved
            if resolved.payment_reference:
                self._by_payment_ref[resolved.payment_reference] = resolved
            return resolved
        return None
