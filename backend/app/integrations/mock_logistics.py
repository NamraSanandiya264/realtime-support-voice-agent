"""In-memory mock LogisticsGateway supporting pickup scheduling, failure, and inspection."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from app.integrations.logistics_gateway import LogisticsGateway, LogisticsPickupOutcome


class MockLogisticsGateway(LogisticsGateway):
    """Deterministic mock courier & warehouse inspection service."""

    def __init__(self) -> None:
        self._by_idempotency_key: dict[str, LogisticsPickupOutcome] = {}
        self._by_pickup_ref: dict[str, LogisticsPickupOutcome] = {}
        self._fail_keys: set[str] = set()

    def script_pickup_failure(self, idempotency_key: str) -> None:
        """Force the next schedule_pickup for this key to simulate courier failure."""
        self._fail_keys.add(idempotency_key)

    async def schedule_pickup(
        self,
        *,
        idempotency_key: str,
        order_id: str,
        return_reference: str,
        reason: str,
        now: datetime | None = None,
    ) -> LogisticsPickupOutcome:
        _ = (order_id, return_reference, reason)
        if idempotency_key in self._by_idempotency_key:
            return self._by_idempotency_key[idempotency_key]

        current = (now or datetime.now(UTC)).astimezone(UTC)
        ref = f"PKP-MOCK-{secrets.token_hex(4).upper()}"

        if idempotency_key in self._fail_keys:
            self._fail_keys.discard(idempotency_key)
            outcome = LogisticsPickupOutcome(
                status="PICKUP_FAILED",
                pickup_reference=ref,
                notes="Courier slot unavailable for requested pickup.",
            )
        else:
            outcome = LogisticsPickupOutcome(
                status="PICKUP_SCHEDULED",
                pickup_reference=ref,
                scheduled_at=current + timedelta(days=2),
                inspection_status="pending",
                notes="Pickup scheduled within 2-3 business days.",
            )

        self._by_idempotency_key[idempotency_key] = outcome
        self._by_pickup_ref[ref] = outcome
        return outcome

    async def get_pickup_status(self, pickup_reference: str) -> LogisticsPickupOutcome | None:
        return self._by_pickup_ref.get(pickup_reference)

    async def update_pickup_status(
        self,
        pickup_reference: str,
        *,
        status: Literal["PICKUP_SCHEDULED", "PICKED_UP", "RECEIVED", "PICKUP_FAILED"],
        notes: str | None = None,
    ) -> LogisticsPickupOutcome:
        existing = self._by_pickup_ref.get(pickup_reference)
        updated = LogisticsPickupOutcome(
            status=status,
            pickup_reference=pickup_reference,
            scheduled_at=existing.scheduled_at if existing else None,
            inspection_status=existing.inspection_status if existing else "pending",
            notes=notes or (existing.notes if existing else None),
        )
        self._by_pickup_ref[pickup_reference] = updated
        return updated

    async def simulate_inspection(
        self,
        pickup_reference: str,
        *,
        passed: bool,
        notes: str = "",
    ) -> LogisticsPickupOutcome:
        existing = self._by_pickup_ref.get(pickup_reference)
        updated = LogisticsPickupOutcome(
            status="INSPECTED",
            pickup_reference=pickup_reference,
            scheduled_at=existing.scheduled_at if existing else None,
            inspection_status="passed" if passed else "failed",
            notes=notes or ("Inspection passed." if passed else "Item failed quality check."),
        )
        self._by_pickup_ref[pickup_reference] = updated
        return updated
