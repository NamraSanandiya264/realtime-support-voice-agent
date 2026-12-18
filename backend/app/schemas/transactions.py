"""Pydantic input validation and confirmation payload schemas."""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator


class RefundInitiateRequest(BaseModel):
    order_id: str = Field(min_length=3, max_length=32)
    reason: str = Field(min_length=2, max_length=500)


class ReturnInitiateRequest(BaseModel):
    order_id: str = Field(min_length=3, max_length=32)
    reason: str = Field(min_length=2, max_length=500)


class CancellationRequest(BaseModel):
    order_id: str = Field(min_length=3, max_length=32)
    reason: str = Field(default="Customer requested order cancellation", min_length=2, max_length=500)


class ConfirmExecuteRequest(BaseModel):
    confirmation_id: str = Field(min_length=4, max_length=64)

    @field_validator("confirmation_id")
    @classmethod
    def _normalize_id(cls, value: str) -> str:
        return value.strip().upper()


class ConfirmationPayload(BaseModel):
    confirmation_id: str
    session_id: str
    customer_id: str
    action: Literal["refund", "return", "cancellation"]
    order_id: str
    item_name: str
    amount: Decimal | None = Field(default=None, ge=0)
    currency: str = Field(default="INR", min_length=3, max_length=3)
    reason: str
    status: Literal["pending", "consumed", "cancelled"] = "pending"
    expires_in_seconds: int = Field(gt=0)
    policy_version: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class TrackingQueryRequest(BaseModel):
    order_id: str | None = Field(default=None, max_length=32)
    reference_id: str | None = Field(default=None, max_length=32)


class HandoffRequest(BaseModel):
    session_id: str = Field(min_length=1, max_length=128)
    customer_id: str | None = None
    order_id: str | None = None
    reason: str = Field(min_length=2, max_length=500)
    summary: str = Field(min_length=2, max_length=1000)
    attempted_actions: list[str] = Field(default_factory=list)
    priority: Literal["low", "normal", "high", "urgent"] = "normal"
