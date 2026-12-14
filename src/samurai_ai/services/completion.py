"""Shared operation completion snapshot and evidence-vetoing judge decision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from samurai_ai.domain.completion import CompletionDecision
from samurai_ai.domain.completion import decide as decide_judge
from samurai_ai.domain.hypotheses import HypothesisCoverage, hypothesis_coverage
from samurai_ai.services.finalization import FinalizationService, FinalizationSnapshot
from samurai_ai.services.goals import GoalService
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService


@dataclass(frozen=True)
class CompletionSnapshot:
    operation_id: str
    coverage: HypothesisCoverage
    finalization: FinalizationSnapshot
    goal_reached: bool
    goal_state: str
    projection_issues: tuple[str, ...]

    @property
    def ready_to_complete(self) -> bool:
        return (
            self.coverage.complete
            and not self.projection_issues
            and self.finalization.ready_to_complete
        )

    @property
    def blockers(self) -> dict[str, tuple[str, ...]]:
        return {
            "unfinished_ids": self.coverage.unfinished_ids,
            "missing_proof": self.finalization.missing_proof,
            "pending_execution": self.finalization.pending_execution,
            "pending_approvals": self.finalization.pending_approvals,
            "projection_issues": self.projection_issues,
        }

    def as_dict(self) -> dict[str, Any]:
        return {
            "operation_id": self.operation_id,
            "ready_to_complete": self.ready_to_complete,
            "goal_reached": self.goal_reached,
            "goal_state": self.goal_state,
            "tested_ids": self.coverage.tested_ids,
            "terminal_ids": self.coverage.terminal_ids,
            **self.blockers,
        }


class CompletionPolicy:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        graph: GraphService,
        goals: GoalService,
        *,
        ctf: Any = None,
        execution: Any = None,
        redteam: Any = None,
        finalization: FinalizationService | None = None,
    ) -> None:
        self.operations = operations
        self.goals = goals
        self.ctf = ctf
        self.graph = graph
        self.redteam = redteam
        self.finalization = finalization or FinalizationService(
            operations,
            kernel,
            graph,
            goals,
            ctf=ctf,
            execution=execution,
        )

    def snapshot(self, operation_id: str) -> CompletionSnapshot:
        coverage = hypothesis_coverage(
            self.graph.for_operation(operation_id),
            self.ctf.list_hypotheses(operation_id) if self.ctf is not None else (),
        )
        projection_issues = tuple(
            issue
            for service in (self.ctf, self.redteam)
            if service is not None
            for issue in service.projection_issues(operation_id, self.graph)
        )
        goal = self.goals.current(operation_id)
        if goal is None:
            history = self.goals.list(operation_id)
            goal = history[-1] if history else None
        return CompletionSnapshot(
            operation_id=operation_id,
            coverage=coverage,
            finalization=self.finalization.snapshot(operation_id),
            goal_reached=self.goals.reached(operation_id),
            goal_state=goal.state.value if goal is not None else "",
            projection_issues=projection_issues,
        )

    def decide(
        self, operation_id: str, verdict: str | None
    ) -> tuple[CompletionDecision, CompletionSnapshot]:
        snapshot = self.snapshot(operation_id)
        decision = decide_judge(verdict, snapshot.finalization.missing_proof)
        if decision is CompletionDecision.COMPLETE and not snapshot.ready_to_complete:
            decision = CompletionDecision.UNPROVEN
        return decision, snapshot


__all__ = ["CompletionPolicy", "CompletionSnapshot"]
