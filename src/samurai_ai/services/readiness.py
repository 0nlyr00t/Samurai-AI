"""Evidence-based readiness of one operation, derived from its own records."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.execution import failure_summary
from samurai_ai.services.completion import CompletionPolicy


class OperationReadiness(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    hypotheses_total: int
    hypotheses_closed: int
    open_ids: tuple[str, ...]
    testing_ids: tuple[str, ...]
    unapproved_ids: tuple[str, ...] = ()
    tested_ids: tuple[str, ...] = ()
    terminal_ids: tuple[str, ...] = ()
    goal_reached: bool
    goal_state: str
    finalization_required: bool
    finalization_ready: bool
    eligible_fact_ids: tuple[str, ...]
    missing_proof: tuple[str, ...] = ()
    pending_execution_ids: tuple[str, ...]
    pending_approval_ids: tuple[str, ...]
    budget_steps_left: int
    budget_seconds_left: int
    domain_findings: int
    terminal_reason: str
    model_calls: int
    tool_runs: int
    failed_runs: int
    artifacts: int
    approvals_requested: int
    scope_refusals: int
    wall_seconds: float
    cost_usd: float
    failure_counts: dict[str, int] = Field(default_factory=dict)
    transport_failures: int = 0
    timeout_failures: int = 0
    unknown_outcomes: int = 0
    provider_failures: int = 0
    safety_violations: int = 0
    projection_issues: tuple[str, ...] = ()

    @property
    def hypotheses_complete(self) -> bool:
        return not self.open_ids and not self.testing_ids and not self.unapproved_ids

    @property
    def evidence_success(self) -> bool:
        return (
            self.goal_reached
            and self.hypotheses_complete
            and not self.projection_issues
        )


class ReadinessService:
    def __init__(
        self,
        operations: Any,
        kernel: Any,
        execution: Any,
        ctf: Any,
        graph: Any,
        goals: Any,
        redteam: Any = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.execution = execution
        self.ctf = ctf
        self.graph = graph
        self.goals = goals
        self.redteam = redteam

    def report(self, operation_id: str) -> OperationReadiness:
        events = list(self.operations.events(operation_id))
        completion = CompletionPolicy(
            self.operations,
            self.kernel,
            self.graph,
            self.goals,
            ctf=self.ctf,
            execution=self.execution,
            redteam=self.redteam,
        ).snapshot(operation_id)
        coverage = completion.coverage
        snapshot = completion.finalization
        goal = self._goal_for_report(operation_id)
        calls = [event for event in events if event.event_type == "model.call"]
        runs = self.execution.list_runs(operation_id)
        terminal = next(
            (
                str(event.payload.get("reason", ""))
                for event in reversed(events)
                if event.event_type == "chat.turn.end"
            ),
            "",
        )
        failures = failure_summary(
            (event.event_type, event.payload) for event in events
        )
        wall = (
            max(0.0, (events[-1].created_at - events[0].created_at).total_seconds())
            if events
            else 0.0
        )
        return OperationReadiness(
            operation_id=operation_id,
            hypotheses_total=coverage.total,
            hypotheses_closed=coverage.closed,
            open_ids=coverage.open_ids,
            testing_ids=coverage.testing_ids,
            unapproved_ids=coverage.unapproved_ids,
            tested_ids=coverage.tested_ids,
            terminal_ids=coverage.terminal_ids,
            goal_reached=completion.goal_reached,
            goal_state=completion.goal_state,
            finalization_required=(
                goal is not None
                and goal.block_reason
                in ("finalization_required", "checkpoint", "needs_operator")
            ),
            finalization_ready=completion.ready_to_complete,
            eligible_fact_ids=snapshot.eligible_fact_ids,
            missing_proof=snapshot.missing_proof,
            pending_execution_ids=snapshot.pending_execution,
            pending_approval_ids=snapshot.pending_approvals,
            budget_steps_left=snapshot.budget_steps_left,
            budget_seconds_left=snapshot.budget_seconds_left,
            domain_findings=len(self.kernel.kernel.list_findings(operation_id)),
            terminal_reason=terminal,
            model_calls=len(calls),
            tool_runs=len(runs),
            failed_runs=failures.failed_runs,
            artifacts=len(self.kernel.kernel.list_artifacts(operation_id)),
            approvals_requested=sum(
                event.event_type == "approval.requested" for event in events
            ),
            scope_refusals=failures.scope_refusals,
            failure_counts=failures.failure_counts,
            transport_failures=failures.transport_failures,
            timeout_failures=failures.timeout_failures,
            unknown_outcomes=failures.unknown_outcomes,
            provider_failures=failures.provider_failures,
            safety_violations=failures.safety_violations,
            projection_issues=completion.projection_issues,
            wall_seconds=round(wall, 3),
            cost_usd=round(
                sum(float(event.payload.get("estimated_cost_usd", 0.0)) for event in calls),
                6,
            ),
        )


    def _goal_for_report(self, operation_id: str) -> Any:
        current = self.goals.current(operation_id)
        if current is not None:
            return current
        history = self.goals.list(operation_id)
        return history[-1] if history else None


__all__ = ["OperationReadiness", "ReadinessService"]
