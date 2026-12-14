"""Persistent model budget reservation records."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.execution import ExternalOutcome


class ReservationStatus(StrEnum):
    ACTIVE = "active"
    SETTLED = "settled"
    RELEASED = "released"
    UNKNOWN = "unknown"


class BudgetReservation(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: f"res_{uuid4().hex[:12]}")
    operation_id: str
    model_id: str
    status: ReservationStatus = ReservationStatus.ACTIVE
    reserved_calls: int = Field(default=1, ge=1)
    reserved_tokens: int = Field(ge=0)
    reserved_cost_usd: float = Field(ge=0.0)
    actual_calls: int = Field(default=0, ge=0)
    actual_tokens: int = Field(default=0, ge=0)
    actual_cost_usd: float = Field(default=0.0, ge=0.0)
    external_outcome: ExternalOutcome = ExternalOutcome.NOT_ATTEMPTED
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    finished_at: datetime | None = None


__all__ = ["BudgetReservation", "ReservationStatus"]
