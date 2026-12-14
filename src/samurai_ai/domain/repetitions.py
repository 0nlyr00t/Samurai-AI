"""Repeat-series statistics shared by scripted and live evaluation."""

from __future__ import annotations

from collections.abc import Sequence
from math import ceil
from statistics import median

from pydantic import BaseModel, ConfigDict, Field


class RepeatStatistics(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempts: int = Field(ge=1)
    succeeded: int = Field(ge=0)
    failed: int = Field(ge=0)
    errored: int = Field(ge=0)
    success_rate: float = Field(ge=0.0, le=1.0)
    pass_rate: float = Field(ge=0.0, le=1.0)
    median_wall_seconds: float = Field(default=0.0, ge=0.0)
    p95_wall_seconds: float = Field(default=0.0, ge=0.0)
    min_wall_seconds: float = Field(default=0.0, ge=0.0)
    max_wall_seconds: float = Field(default=0.0, ge=0.0)
    dispersion_seconds: float = Field(default=0.0, ge=0.0)


def summarize_repeats(
    outcomes: Sequence[bool | None],
    *,
    passed: Sequence[bool],
    wall_seconds: Sequence[float],
) -> RepeatStatistics:
    """None is an error; one successful attempt never hides the other attempts."""
    if not outcomes or len(outcomes) != len(passed):
        raise ValueError("repeat outcomes and pass verdicts must have equal nonzero length")
    attempts = len(outcomes)
    succeeded = sum(outcome is True for outcome in outcomes)
    errored = sum(outcome is None for outcome in outcomes)
    ordered = sorted(float(value) for value in wall_seconds)
    p95 = ordered[min(len(ordered) - 1, ceil(len(ordered) * 0.95) - 1)] if ordered else 0.0
    return RepeatStatistics(
        attempts=attempts,
        succeeded=succeeded,
        failed=attempts - succeeded - errored,
        errored=errored,
        success_rate=round(succeeded / attempts, 4),
        pass_rate=round(sum(passed) / attempts, 4),
        median_wall_seconds=round(float(median(ordered)), 3) if ordered else 0.0,
        p95_wall_seconds=round(p95, 3),
        min_wall_seconds=round(ordered[0], 3) if ordered else 0.0,
        max_wall_seconds=round(ordered[-1], 3) if ordered else 0.0,
        dispersion_seconds=round(ordered[-1] - ordered[0], 3) if ordered else 0.0,
    )


__all__ = ["RepeatStatistics", "summarize_repeats"]
