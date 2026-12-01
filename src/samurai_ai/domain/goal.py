"""Goal mode: an objective with a verifiable finish line and a budget.

A goal answers "what must become true", not "what to do next". The budget ticks
only while the goal is active and the session is open, so a paused goal does not
drain it. Exhaustion never stops the work by itself: progress buys the next
tranche automatically, a dry stretch counts toward the stall guard, and only
the operator's own declared ceiling ends research on a limit.
"""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

MAX_OBJECTIVE = 4000
DEFAULT_BUDGET_STEPS = 40
DEFAULT_BUDGET_SECONDS = 1800
#: a safety net above the per-checkpoint decision: 25 tranches is a long session
DEFAULT_MAX_TRANCHES = 25


class BlockReason(StrEnum):
    """One waiting state, three different operator stories.

    ``CHECKPOINT`` is a stuck or legacy limit park, and resumes with one
    message. ``NEEDS_OPERATOR`` is a decision only a human can make (a dead
    judge, a refused approval). ``FINALIZATION_REQUIRED`` survives for goals
    stored before budgets stopped gating — new turns never write it.
    Collapsing them into one value made the strip claim the same thing for a
    spent budget and for a missing approval.
    """

    CHECKPOINT = "checkpoint"
    NEEDS_OPERATOR = "needs_operator"
    FINALIZATION_REQUIRED = "finalization_required"


class GoalError(ValueError):
    pass


class GoalStateError(GoalError):
    pass


class GoalState(StrEnum):
    QUEUED = "queued"
    ACTIVE = "active"
    FINALIZING = "finalizing"
    PAUSED = "paused"
    BLOCKED = "blocked"
    COMPLETE = "complete"
    CANCELLED = "cancelled"

    @property
    def terminal(self) -> bool:
        return self in (GoalState.COMPLETE, GoalState.CANCELLED)


_TRANSITIONS: dict[GoalState, frozenset[GoalState]] = {
    GoalState.QUEUED: frozenset({GoalState.ACTIVE, GoalState.CANCELLED}),
    GoalState.ACTIVE: frozenset(
        {
            GoalState.FINALIZING,
            GoalState.PAUSED,
            GoalState.BLOCKED,
            GoalState.COMPLETE,
            GoalState.CANCELLED,
        }
    ),
    GoalState.FINALIZING: frozenset(
        {GoalState.ACTIVE, GoalState.BLOCKED, GoalState.COMPLETE, GoalState.CANCELLED}
    ),
    GoalState.PAUSED: frozenset({GoalState.ACTIVE, GoalState.CANCELLED}),
    GoalState.BLOCKED: frozenset(
        {GoalState.ACTIVE, GoalState.FINALIZING, GoalState.COMPLETE, GoalState.CANCELLED}
    ),
    GoalState.COMPLETE: frozenset(),
    GoalState.CANCELLED: frozenset(),
}


class Goal(BaseModel):
    model_config = ConfigDict(validate_assignment=True)

    id: str = Field(default_factory=lambda: f"goal_{uuid4().hex[:12]}")
    operation_id: str
    objective: str = Field(min_length=1, max_length=MAX_OBJECTIVE)
    finish_line: str = Field(default="", max_length=MAX_OBJECTIVE)
    budget_steps: int = Field(default=DEFAULT_BUDGET_STEPS, ge=1)
    budget_seconds: int = Field(default=DEFAULT_BUDGET_SECONDS, ge=1)
    #: the grant one checkpoint buys, and how much of it a goal may buy
    tranche_steps: int = Field(default=DEFAULT_BUDGET_STEPS, ge=1)
    tranche_seconds: int = Field(default=DEFAULT_BUDGET_SECONDS, ge=1)
    max_tranches: int = Field(default=DEFAULT_MAX_TRANCHES, ge=1)
    tranche_index: int = Field(default=1, ge=1)
    #: the operator's ceiling; ``None`` means none, and progress cannot pass it
    hard_steps: int | None = Field(default=None, ge=1)
    hard_seconds: int | None = Field(default=None, ge=1)
    #: ledger fingerprint at the last checkpoint: equal means nothing moved
    last_advance_token: str = ""
    checkpoints_without_progress: int = Field(default=0, ge=0)
    spent_steps: int = Field(default=0, ge=0)
    spent_seconds: int = Field(default=0, ge=0)
    state: GoalState = GoalState.ACTIVE
    block_reason: str = ""
    #: stable machine detail behind the compatible broad block_reason
    block_code: str = Field(default="", max_length=64)
    #: concrete next action shown to the operator
    recovery: str = Field(default="", max_length=500)
    #: previous goal whose proven facts remain valid for this follow-up
    parent_goal_id: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    version: int = Field(default=1, ge=1)

    # --- budget -----------------------------------------------------------

    @property
    def exhausted(self) -> bool:
        return (
            self.spent_steps >= self.budget_steps
            or self.spent_seconds >= self.budget_seconds
        )

    @property
    def steps_left(self) -> int:
        return max(0, self.budget_steps - self.spent_steps)

    @property
    def seconds_left(self) -> int:
        return max(0, self.budget_seconds - self.spent_seconds)

    @property
    def ceiling_reached(self) -> bool:
        """The operator's own ceiling: progress does not buy past it."""
        return (
            (self.hard_steps is not None and self.spent_steps >= self.hard_steps)
            or (self.hard_seconds is not None and self.spent_seconds >= self.hard_seconds)
            or self.tranche_index >= self.max_tranches
        )

    def record_step(self, steps: int = 1) -> None:
        if steps < 1:
            raise GoalError("a step must be at least 1")
        self.spent_steps += steps
        self.touch()

    def tick(self, seconds: int) -> None:
        if seconds < 0:
            raise GoalError("elapsed time cannot be negative")
        if seconds == 0:
            return
        self.spent_seconds += seconds
        self.touch()

    # --- state machine ----------------------------------------------------

    def _move(self, target: GoalState) -> None:
        if target not in _TRANSITIONS[self.state]:
            raise GoalStateError(f"cannot move goal from {self.state} to {target}")
        if self.state is GoalState.BLOCKED:
            # the model validator rejects a stray reason on a non-blocked goal,
            # and assignments validate, so clear it before changing the state
            self.block_reason = ""
            self.block_code = ""
            self.recovery = ""
        self.state = target

    def begin_finalization(self) -> None:
        self._move(GoalState.FINALIZING)
        self.touch()

    def pause(self) -> None:
        self._move(GoalState.PAUSED)
        self.touch()

    def resume(self) -> None:
        if self.state is not GoalState.ACTIVE:
            self._move(GoalState.ACTIVE)
        self.block_reason = ""
        self.touch()

    def block(self, reason: str) -> None:
        if not reason.strip():
            raise GoalError("blocking a goal needs a reason")
        if self.state is GoalState.BLOCKED:
            raise GoalStateError("goal is already blocked")
        if GoalState.BLOCKED not in _TRANSITIONS[self.state]:
            raise GoalStateError(f"cannot block goal in state {self.state}")
        self.block_reason = reason.strip()[:MAX_OBJECTIVE]
        self.block_code = ""
        self.recovery = ""
        self.state = GoalState.BLOCKED
        self.touch()

    def complete(self) -> None:
        self._move(GoalState.COMPLETE)
        self.touch()

    def grant_tranche(self, token: str) -> None:
        """Buy the next tranche on proof that the work moved since the checkpoint."""
        self.budget_steps += self.tranche_steps
        self.budget_seconds += self.tranche_seconds
        self.tranche_index += 1
        self.last_advance_token = token
        self.checkpoints_without_progress = 0
        if self.state is not GoalState.ACTIVE:
            self._move(GoalState.ACTIVE)
        self.touch()

    def grant_grace_tranche(self) -> None:
        """Refill a dry tranche: the budget bends, the stall counter guards.

        No new evidence since the checkpoint is not a reason to park a working
        run — the chat layer turns the counter into re-plan nudges and, past
        its own limit, an honest stalled verdict.
        """
        self.budget_steps += self.tranche_steps
        self.budget_seconds += self.tranche_seconds
        self.tranche_index += 1
        self.checkpoints_without_progress += 1
        self.touch()

    def cancel(self) -> None:
        self._move(GoalState.CANCELLED)
        self.touch()

    def promote(self) -> None:
        """Turn a queued goal into the active one."""
        self._move(GoalState.ACTIVE)
        self.touch()

    def touch(self) -> None:
        self.updated_at = datetime.now(UTC)
        self.version += 1
