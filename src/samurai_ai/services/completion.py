"""Shared operation completion snapshot and evidence-vetoing judge decision."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from samurai_ai.domain.completion import CompletionDecision
from samurai_ai.domain.completion import decide as decide_judge
from samurai_ai.domain.coverage import CoverageSnapshot, CoverageStatus
from samurai_ai.domain.exploration import ExplorationMode
from samurai_ai.domain.hypotheses import HypothesisCoverage, hypothesis_coverage
from samurai_ai.domain.kernel import FindingStatus
from samurai_ai.services.coverage import CoverageService
from samurai_ai.services.finalization import FinalizationService, FinalizationSnapshot
from samurai_ai.services.goals import GoalService
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.surface import SurfaceRepository


@dataclass(frozen=True)
class CompletionSnapshot:
    operation_id: str
    coverage: HypothesisCoverage
    finalization: FinalizationSnapshot
    goal_reached: bool
    goal_state: str
    projection_issues: tuple[str, ...]
    engine_mode: bool = False
    methodology_coverage: CoverageSnapshot | None = None
    pending_coverage_ids: tuple[str, ...] = ()
    waived_coverage_ids: tuple[str, ...] = ()
    candidate_finding_ids: tuple[str, ...] = ()

    @property
    def ready_to_complete(self) -> bool:
        ready = (
            self.coverage.complete
            and not self.projection_issues
            and self.finalization.ready_to_complete
        )
        if self.engine_mode:
            ready = (
                ready
                and not self.pending_coverage_ids
                and not self.candidate_finding_ids
            )
        return ready

    @property
    def blockers(self) -> dict[str, tuple[str, ...]]:
        return {
            "unfinished_ids": self.coverage.unfinished_ids,
            "missing_proof": self.finalization.missing_proof,
            "pending_execution": self.finalization.pending_execution,
            "pending_approvals": self.finalization.pending_approvals,
            "projection_issues": self.projection_issues,
            "pending_coverage": self.pending_coverage_ids,
            "candidate_findings": self.candidate_finding_ids,
        }

    def as_dict(self) -> dict[str, Any]:
        coverage = self.methodology_coverage
        return {
            "operation_id": self.operation_id,
            "ready_to_complete": self.ready_to_complete,
            "goal_reached": self.goal_reached,
            "goal_state": self.goal_state,
            "engine_mode": self.engine_mode,
            "tested_ids": self.coverage.tested_ids,
            "terminal_ids": self.coverage.terminal_ids,
            "applicable_coverage_total": coverage.total if coverage is not None else 0,
            "applicable_coverage_closed": coverage.closed if coverage is not None else 0,
            "waived_coverage_ids": self.waived_coverage_ids,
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
        coverage: CoverageService | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.goals = goals
        self.ctf = ctf
        self.graph = graph
        self.redteam = redteam
        self.coverage_service = coverage or CoverageService(
            operations,
            kernel,
            SurfaceRepository(operations.repository.database),
            graph.graph,
        )
        self.finalization = finalization or FinalizationService(
            operations,
            kernel,
            graph,
            goals,
            ctf=ctf,
            execution=execution,
        )

    def snapshot(
        self,
        operation_id: str,
        *,
        coverage_snapshot: CoverageSnapshot | None = None,
    ) -> CompletionSnapshot:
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
        writer = getattr(self.operations, "exploration_writer", None)
        mode = (
            writer(operation_id).exploration_mode
            if callable(writer)
            else ExplorationMode.LEGACY
        )
        engine_mode = mode is ExplorationMode.ENGINE
        methodology: CoverageSnapshot | None = None
        pending_coverage: tuple[str, ...] = ()
        waived_coverage: tuple[str, ...] = ()
        candidates: tuple[str, ...] = ()
        if engine_mode:
            methodology = coverage_snapshot or self.coverage_service.snapshot(operation_id)
            pending_coverage = methodology.unresolved_ids
            waived_coverage = tuple(
                item.id
                for item in methodology.items
                if item.state is CoverageStatus.WAIVED
            )
            candidates = tuple(
                finding.id
                for finding in self.kernel.kernel.list_findings(operation_id)
                if finding.status in {FindingStatus.CANDIDATE, FindingStatus.VALIDATING}
            )
        return CompletionSnapshot(
            operation_id=operation_id,
            coverage=coverage,
            finalization=self.finalization.snapshot(operation_id),
            goal_reached=self.goals.reached(operation_id),
            goal_state=goal.state.value if goal is not None else "",
            projection_issues=projection_issues,
            engine_mode=engine_mode,
            methodology_coverage=methodology,
            pending_coverage_ids=pending_coverage,
            waived_coverage_ids=waived_coverage,
            candidate_finding_ids=candidates,
        )

    def decide(
        self, operation_id: str, verdict: str | None
    ) -> tuple[CompletionDecision, CompletionSnapshot]:
        snapshot = self.snapshot(operation_id)
        decision = decide_judge(verdict, snapshot.finalization.missing_proof)
        if decision is CompletionDecision.COMPLETE and not snapshot.ready_to_complete:
            decision = CompletionDecision.UNPROVEN
        return decision, snapshot

    def complete_goal(self, operation_id: str, *, objective: str = "") -> Any:
        """The single owner of GoalService.complete for guarded and operator paths."""
        goal = self.goals.current(operation_id)
        if goal is None and not self.goals.reached(operation_id) and objective.strip():
            goal = self.goals.create(operation_id, objective.strip())
        if goal is not None and not goal.state.terminal:
            return self.goals.complete(goal.id)
        return goal

    def complete_if_proven(
        self,
        operation_id: str,
        *,
        verdict: str = "stop",
        objective: str = "",
    ) -> tuple[CompletionDecision, CompletionSnapshot]:
        """Complete the goal only when readiness and proof both pass the gate."""
        snapshot = self.snapshot(operation_id)
        if self.goals.reached(operation_id) and self.goals.current(operation_id) is None:
            decision = (
                CompletionDecision.COMPLETE
                if snapshot.ready_to_complete
                else CompletionDecision.UNPROVEN
            )
            return decision, snapshot
        decision = decide_judge(verdict, snapshot.finalization.missing_proof)
        if decision is CompletionDecision.COMPLETE and not snapshot.ready_to_complete:
            decision = CompletionDecision.UNPROVEN
        if decision is CompletionDecision.COMPLETE:
            self.complete_goal(operation_id, objective=objective)
        return decision, snapshot


__all__ = ["CompletionPolicy", "CompletionSnapshot"]
