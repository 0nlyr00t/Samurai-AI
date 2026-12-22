"""Strict, immutable inputs and outcomes for intent time governance."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class TimeActionKind(StrEnum):
    EXTEND = "extend"
    REPLAN = "replan"
    EXPIRE = "expire"


class IntentTimeAssessment(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    intent_id: str = Field(min_length=1)
    assessment: TimeAssessment


class IntentTimeAction(BaseModel):
    # JSON boundary: enum strings and arrays must validate into domain types.
    model_config = ConfigDict(frozen=True, extra="forbid")

    intent_id: str = Field(min_length=1)
    action: TimeActionKind
    reason: str = Field(min_length=1, max_length=500)
    evidence_ids: tuple[str, ...] = Field(default=(), max_length=8)


class TimePolicy(BaseModel):
    """Review, inactivity and extension limits for one intent."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    review_seconds: int = Field(gt=0)
    idle_seconds: int | None = Field(default=None, gt=0)
    max_extensions: int = Field(default=0, ge=0)


class TimeSignals(BaseModel):
    """Observed timestamps; a heartbeat is not evidence of meaningful activity."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    started: datetime
    last_heartbeat: datetime | None = None
    last_activity: datetime | None = None
    last_progress: datetime | None = None
    extensions_used: int = Field(default=0, ge=0)
    review_started_at: datetime | None = None


class TimeState(StrEnum):
    ACTIVE = "active"
    REVIEW = "review"
    IDLE = "idle"
    EXPIRED = "expired"


class TimeAssessment(BaseModel):
    """A deterministic assessment and the remaining time to each hard boundary."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    state: TimeState
    seconds_to_review: int = Field(ge=0)
    seconds_to_hard: int | None = Field(default=None, ge=0)
    reason: str = Field(min_length=1)


__all__ = [
    "IntentTimeAction",
    "IntentTimeAssessment",
    "TimeActionKind",
    "TimeAssessment",
    "TimePolicy",
    "TimeSignals",
    "TimeState",
]
