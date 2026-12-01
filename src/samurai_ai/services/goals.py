"""Goal service: operator-owned objectives with a verifiable finish line.

The budget refills itself here, not in the model and not by the operator: a
spent tranche buys the next one, on progress or as a counted grace, and only
the operator's declared ceiling ends research on a limit. The clock only
advances while a goal is active, so pausing stops it.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import datetime

from samurai_ai.domain.completion import CompletionCriterion, CompletionCriterionError
from samurai_ai.domain.goal import (
    DEFAULT_BUDGET_SECONDS,
    DEFAULT_BUDGET_STEPS,
    BlockReason,
    Goal,
    GoalError,
    GoalState,
)
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.goals import GoalRepository


class GoalNotFoundError(LookupError):
    pass


class GoalService:
    def __init__(
        self,
        operations: OperationService,
        goals: GoalRepository,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.operations = operations
        self.goals = goals
        self.clock = clock
        #: per goal: the clock reading its spent time is accounted up to
        self._ticks: dict[str, float] = {}

    # --- creation ---------------------------------------------------------

    def create(
        self,
        operation_id: str,
        objective: str,
        *,
        finish_line: str = "",
        budget_steps: int = DEFAULT_BUDGET_STEPS,
        budget_seconds: int = DEFAULT_BUDGET_SECONDS,
        queue: bool = False,
        parent_goal_id: str = "",
    ) -> Goal:
        """Create a goal; ``queue`` puts it behind the current one."""
        self._require_operation(operation_id)
        if parent_goal_id:
            parent = self.get(parent_goal_id)
            if parent.operation_id != operation_id:
                raise GoalError("a follow-up goal must stay in the same operation")
        try:
            # a typo in a requirement must fail now, not at the finish line
            CompletionCriterion.parse(finish_line)
        except CompletionCriterionError as exc:
            raise GoalError(str(exc)) from exc
        state = GoalState.QUEUED if queue or self.goals.current(operation_id) else GoalState.ACTIVE
        goal = Goal(
            operation_id=operation_id,
            objective=objective,
            finish_line=finish_line,
            budget_steps=budget_steps,
            budget_seconds=budget_seconds,
            state=state,
            parent_goal_id=parent_goal_id,
        )
        self.goals.add(
            goal,
            self._event(goal, "goal.created", {"objective": goal.objective}),
        )
        if goal.state is GoalState.ACTIVE:
            self.restart_clock(goal.id)
        return goal

    def replace(self, operation_id: str, objective: str, **kwargs: object) -> Goal:
        current = self.goals.current(operation_id)
        if current is not None:
            self.cancel(current.id)
        return self.create(operation_id, objective, **kwargs)  # type: ignore[arg-type]

    # --- reads ------------------------------------------------------------

    def get(self, goal_id: str) -> Goal:
        goal = self.goals.get(goal_id)
        if goal is None:
            raise GoalNotFoundError(f"goal not found: {goal_id}")
        return goal

    def current(self, operation_id: str) -> Goal | None:
        return self.goals.current(operation_id)

    def list(self, operation_id: str) -> list[Goal]:
        return self.goals.list(operation_id)

    def reached(self, operation_id: str) -> bool:
        """A completed goal stays reached after it leaves the active-goal view."""
        return any(goal.state is GoalState.COMPLETE for goal in self.goals.list(operation_id))

    def evidence_since(self, goal: Goal) -> datetime:
        """Start of the proof window, following only explicit follow-up links."""
        current = goal
        seen: set[str] = set()
        while current.parent_goal_id:
            if current.id in seen:
                raise GoalError(f"goal lineage contains a cycle at {current.id}")
            seen.add(current.id)
            current = self.get(current.parent_goal_id)
        return current.created_at

    # --- transitions ------------------------------------------------------

    def pause(self, goal_id: str) -> Goal:
        goal = self.get(goal_id)
        expected = goal.version
        self._accrue(goal)
        goal.pause()
        return self._save(goal, expected, "goal.paused", {})

    def resume(self, goal_id: str) -> Goal:
        goal = self.get(goal_id)
        expected = goal.version
        goal.resume()
        saved = self._save(goal, expected, "goal.resumed", {})
        self.restart_clock(goal.id)
        return saved

    def begin_finalization(self, goal_id: str) -> Goal:
        """Stop research and allow only the bounded write-only closing path."""
        goal = self.get(goal_id)
        if goal.state is GoalState.FINALIZING:
            return goal
        expected = goal.version
        self._accrue(goal)
        goal.begin_finalization()
        self._stop_clock(goal.id)
        return self._save(
            goal,
            expected,
            "goal.finalizing",
            {
                "budget_steps": goal.budget_steps,
                "budget_seconds": goal.budget_seconds,
                "spent_steps": goal.spent_steps,
                "spent_seconds": goal.spent_seconds,
            },
        )

    def block(
        self,
        goal_id: str,
        reason: str,
        *,
        code: str = "",
        recovery: str = "",
    ) -> Goal:
        goal = self.get(goal_id)
        expected = goal.version
        self._accrue(goal)
        goal.block(reason)
        goal.block_code = code.strip()[:64]
        goal.recovery = recovery.strip()[:500]
        return self._save(
            goal,
            expected,
            "goal.blocked",
            {
                "reason": goal.block_reason,
                "code": goal.block_code,
                "recovery": goal.recovery,
            },
        )

    def checkpoint(self, goal_id: str, *, advanced: bool, token: str) -> Goal:
        """A spent tranche: buy the next one — never park on a budget.

        Progress buys a full tranche; a dry stretch buys a grace tranche and
        counts toward the stall guard (the chat layer turns that count into
        re-plan nudges and, past its own limit, an honest stalled verdict).
        The operator's declared ceiling is the one limit that ends research:
        the goal enters the closing path instead of refilling.
        """
        goal = self.get(goal_id)
        if goal.ceiling_reached:
            return self.begin_finalization(goal_id)
        expected = goal.version
        self._accrue(goal)
        if advanced:
            goal.grant_tranche(token)
            reason = "progress"
        else:
            goal.grant_grace_tranche()
            reason = "no_progress"
        self.restart_clock(goal.id)
        return self._save(
            goal,
            expected,
            "goal.tranche",
            {
                "index": goal.tranche_index,
                "reason": reason,
                "budget_steps": goal.budget_steps,
                "budget_seconds": goal.budget_seconds,
                "spent_steps": goal.spent_steps,
                "checkpoints_without_progress": goal.checkpoints_without_progress,
            },
        )

    def stall(self, goal_id: str, *, code: str, recovery: str) -> Goal:
        """Park a run the grace tranches could not move — resumable, not lost."""
        return self.block(goal_id, BlockReason.CHECKPOINT.value, code=code, recovery=recovery)

    def annotate_block(self, goal_id: str, *, code: str, recovery: str) -> Goal:
        """Add recovery metadata to an existing wait without another transition."""
        goal = self.get(goal_id)
        if goal.state is not GoalState.BLOCKED:
            raise GoalError(f"cannot annotate a block from {goal.state.value}")
        expected = goal.version
        goal.block_code = code.strip()[:64]
        goal.recovery = recovery.strip()[:500]
        goal.touch()
        return self._save(
            goal,
            expected,
            "goal.blocked",
            {
                "reason": goal.block_reason,
                "code": goal.block_code,
                "recovery": goal.recovery,
            },
        )

    def complete(self, goal_id: str) -> Goal:
        return self._finish(goal_id, complete=True)

    def cancel(self, goal_id: str) -> Goal:
        return self._finish(goal_id, complete=False)

    def _finish(self, goal_id: str, *, complete: bool) -> Goal:
        goal = self.get(goal_id)
        expected = goal.version
        self._accrue(goal)
        if complete:
            goal.complete()
            event_type = "goal.complete"
        else:
            goal.cancel()
            event_type = "goal.cancelled"
        saved = self._save(goal, expected, event_type, {})
        self._stop_clock(goal.id)
        self._promote_next(goal.operation_id)
        return saved

    # --- budget -----------------------------------------------------------

    def record_step(self, goal_id: str) -> Goal:
        """Count one step; exhaustion is the caller's checkpoint, not a stop."""
        goal = self.get(goal_id)
        if goal.state is not GoalState.ACTIVE:
            return goal
        expected = goal.version
        self._accrue(goal)
        goal.record_step()
        return self._save(goal, expected, "goal.step", {"spent_steps": goal.spent_steps})

    def extend(self, goal_id: str, *, steps: int, seconds: int) -> Goal:
        """Let the operator explicitly buy a fresh research budget."""
        if steps < 1 or seconds < 1:
            raise GoalError("an explicit goal extension needs positive steps and seconds")
        goal = self.get(goal_id)
        expected = goal.version
        goal.budget_steps += steps
        goal.budget_seconds += seconds
        goal.tranche_index += 1
        goal.checkpoints_without_progress = 0
        goal.last_advance_token = ""
        goal.resume()
        self.restart_clock(goal.id)
        return self._save(
            goal,
            expected,
            "goal.extended",
            {
                "added_steps": steps,
                "added_seconds": seconds,
                "budget_steps": goal.budget_steps,
                "budget_seconds": goal.budget_seconds,
            },
        )

    def resume_finalization(self, goal_id: str) -> Goal:
        """Re-enter only the closing path after the operator resolved blockers."""
        goal = self.get(goal_id)
        if goal.state is not GoalState.BLOCKED:
            raise GoalError(f"cannot resume finalization from {goal.state.value}")
        return self.begin_finalization(goal_id)

    def set_ceiling(
        self, goal_id: str, *, steps: int | None, seconds: int | None
    ) -> Goal:
        """Declare the ceiling progress cannot buy past; ``None`` lifts it.

        The tranche is a loop guard, not a limit: without a declared ceiling a
        productive run would go on forever. Declared here, it is the operator's
        decision and the journal says so.
        """
        goal = self.get(goal_id)
        expected = goal.version
        goal.hard_steps = steps
        goal.hard_seconds = seconds
        goal.touch()
        return self._save(
            goal,
            expected,
            "goal.ceiling",
            {"hard_steps": steps or None, "hard_seconds": seconds or None},
        )

    def restart_clock(self, goal_id: str) -> None:
        self._ticks[goal_id] = self.clock()

    def _stop_clock(self, goal_id: str) -> None:
        self._ticks.pop(goal_id, None)

    def _accrue(self, goal: Goal) -> None:
        """Move wall-clock time into the goal while it is active.

        Only whole seconds move; the fraction stays on the goal's own clock for
        the next accrual, so frequent steps cannot shave the budget down.
        """
        last = self._ticks.get(goal.id)
        if goal.state is not GoalState.ACTIVE or last is None:
            return
        elapsed = int(self.clock() - last)
        if elapsed > 0:
            self._ticks[goal.id] = last + elapsed
            goal.tick(elapsed)

    # --- internals --------------------------------------------------------

    def _promote_next(self, operation_id: str) -> None:
        queued = self.goals.next_queued(operation_id)
        if queued is None:
            return
        expected = queued.version
        queued.promote()
        self._save(queued, expected, "goal.promoted", {})
        self.restart_clock(queued.id)

    def _require_operation(self, operation_id: str) -> None:
        if self.operations.repository.get(operation_id) is None:
            raise GoalError(f"operation not found: {operation_id}")

    def _save(
        self,
        goal: Goal,
        expected_version: int,
        event_type: str,
        payload: dict[str, object],
    ) -> Goal:
        self.goals.save(
            goal, expected_version, self._event(goal, event_type, payload)
        )
        return goal

    @staticmethod
    def _event(goal: Goal, event_type: str, payload: dict[str, object]) -> OperationEvent:
        return OperationEvent(
            operation_id=goal.operation_id,
            event_type=event_type,
            payload={"goal_id": goal.id, "state": goal.state.value, **payload},
        )
