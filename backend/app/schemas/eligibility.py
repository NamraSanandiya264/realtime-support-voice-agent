"""Structured deterministic eligibility response schema."""

from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class EligibilityResult(BaseModel):
    """Result returned by deterministic cancellation, return, and refund rule evaluators."""

    model_config = ConfigDict(frozen=True)

    eligible: bool
    order_id: str
    operation: Literal["refund", "return", "cancellation"]
    reason_code: str
    reason: str
    refund_amount: Decimal | None = Field(default=None, ge=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    days_remaining: int | None = None
    requires_confirmation: bool = False
    requires_human_review: bool = False
    policy_version: str
