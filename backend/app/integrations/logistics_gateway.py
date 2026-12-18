"""Logistics gateway abstraction for return pickups and warehouse inspections."""

from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from typing import Literal


@dataclass(frozen=True)
class LogisticsPickupOutcome:
    """Result from scheduling or updating a courier return pickup."""

    status: Literal[
        "PICKUP_SCHEDULED",
        "PICKED_UP",
        "RECEIVED",
        "INSPECTED",
        "PICKUP_FAILED",
    ]
    pickup_reference: str | None = None
    scheduled_at: datetime | None = None
    inspection_status: Literal["pending", "passed", "failed"] | None = None
    notes: str | None = None


class LogisticsGateway(ABC):
    """Abstract logistics provider interface for return pickup and inspection."""

    @abstractmethod
    async def schedule_pickup(
        self,
        *,
        idempotency_key: str,
        order_id: str,
        return_reference: str,
        reason: str,
        now: datetime | None = None,
    ) -> LogisticsPickupOutcome:
        """Schedule a courier return pickup idempotently."""

    @abstractmethod
    async def get_pickup_status(self, pickup_reference: str) -> LogisticsPickupOutcome | None:
        """Retrieve current courier/inspection status by pickup reference."""

    @abstractmethod
    async def update_pickup_status(
        self,
        pickup_reference: str,
        *,
        status: Literal["PICKUP_SCHEDULED", "PICKED_UP", "RECEIVED", "PICKUP_FAILED"],
        notes: str | None = None,
    ) -> LogisticsPickupOutcome:
        """Simulate courier status progression or pickup failure."""

    @abstractmethod
    async def simulate_inspection(
        self,
        pickup_reference: str,
        *,
        passed: bool,
        notes: str = "",
    ) -> LogisticsPickupOutcome:
        """Simulate warehouse inspection pass or fail."""
