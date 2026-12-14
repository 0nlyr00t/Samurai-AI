"""One application boundary for work commands shared by chat, CLI and swarm."""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from samurai_ai.domain.agents import AgentError
from samurai_ai.domain.evidence import EvidenceRef, ExpectedFailureRule, FindingProof
from samurai_ai.domain.graph import GraphNode, NodeState
from samurai_ai.domain.impact import ImpactLevel, ImpactState
from samurai_ai.domain.kernel import Finding, FindingSeverity, KernelError
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.finalization import FinalizationService
from samurai_ai.services.goals import GoalService
from samurai_ai.services.graph import GraphService
from samurai_ai.services.impact import ImpactService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.graph import GraphRepository


class WorkApplicationService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        execution: ToolExecutionService,
        *,
        graph: GraphService | None = None,
        goals: GoalService | None = None,
        impact: ImpactService | None = None,
        finalization: FinalizationService | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.execution = execution
        self.graph = graph or GraphService(
            operations, kernel, GraphRepository(operations.repository.database)
        )
        self.goals = goals
        self.impact = impact or ImpactService(operations, kernel)
        self.finalization = finalization or (
            FinalizationService(
                operations, kernel, self.graph, goals, execution=execution
            )
            if goals is not None
            else None
        )
        self.observations = execution.observations

    def open_intent(
        self,
        operation_id: str,
        task_id: str,
        title: str,
        *,
        parent_fact_id: str = "",
        next_test: str = "",
        stop_condition: str = "",
    ) -> GraphNode:
        self.operations.get(operation_id)
        root = self.graph.origin(operation_id, task_id, title)
        parent = parent_fact_id.strip()
        if not parent:
            facts = [
                node
                for node in self.graph.for_task(task_id, operation_id)
                if node.kind.value == "fact" and node.state is NodeState.CONFIRMED
            ]
            parent = facts[-1].id if facts else root.id
        intent = self.graph.open_intent(operation_id, task_id, title, parent)
        annotations = {
            key: value
            for key, value in {
                "next_test": next_test,
                "stop_condition": stop_condition,
            }.items()
            if value.strip()
        }
        return self.graph.annotate_intent(intent.id, annotations) if annotations else intent

    def test_intent(self, intent_id: str) -> GraphNode:
        intent = self.graph.get(intent_id)
        if intent.state is NodeState.RUNNING:
            return intent
        return self.graph.start_intent(intent.id)

    def record_fact(
        self,
        intent_id: str,
        summary: str,
        *,
        artifact_ids: Iterable[str] = (),
        run_ids: Iterable[str] = (),
        negative: bool = False,
        oracle: ExpectedFailureRule | None = None,
    ) -> GraphNode:
        intent = self.test_intent(intent_id)
        return self.graph.record_fact(
            intent.id,
            summary,
            tuple(artifact_ids),
            negative=negative,
            run_ids=tuple(run_ids),
            oracle=oracle,
        )

    def close_intent(self, intent_id: str, outcome: str, reason: str = "") -> GraphNode:
        return self.graph.close_intent(intent_id, outcome, reason)

    def propose_finding(
        self,
        operation_id: str,
        *,
        title: str,
        severity: FindingSeverity = FindingSeverity.INFO,
        summary: str = "",
        fact_id: str = "",
        artifact_ids: Iterable[str] = (),
    ) -> Finding:
        artifacts = tuple(artifact_ids)
        if fact_id:
            if artifacts:
                raise KernelError("name either fact_id or artifact_ids, not both")
            if self.finalization is None:
                raise KernelError("fact-backed finding needs the finalization context")
            return self.finalization.register_finding(
                operation_id,
                fact_id,
                title=title,
                severity=severity,
                summary=summary,
            )
        for artifact_id in artifacts:
            artifact = self.kernel.kernel.get_artifact(artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                raise KernelError(f"unknown artifact {artifact_id} in this operation")
        with self.operations.repository.database.transaction():
            finding = self.kernel.create_finding(
                operation_id, title, severity=severity, summary=summary
            )
            for artifact_id in artifacts:
                self.kernel.attach_evidence(finding.id, artifact_id)
        return finding

    def validate_finding(
        self,
        finding_id: str,
        *,
        proof: FindingProof | None = None,
        actor: str,
    ) -> Finding:
        if actor.strip().lower() in {"agent", "model", "assistant", "agent-proposal"}:
            raise KernelError("finding validation requires an independent verifier")
        return self.kernel.validate_finding(finding_id, proof=proof, verifier=actor)

    def record_impact(
        self,
        finding_id: str,
        level: ImpactLevel | str,
        *,
        evidence: tuple[str, ...] = (),
        refs: tuple[EvidenceRef, ...] = (),
        rollback: str = "",
        outcome: str = "confirmed",
        actor: str = "agent-proposal",
    ) -> ImpactState:
        if actor.strip().lower() in {"agent", "model", "assistant", "agent-proposal"}:
            return self.impact.propose(
                finding_id,
                level,
                evidence,
                refs=refs,
                rollback=rollback,
                requested_outcome=outcome,
            )
        return self.impact.record(
            finding_id,
            level,
            evidence,
            refs=refs,
            verifier=actor,
            rollback=rollback,
            outcome=outcome,
        )

    def record_result_and_close(
        self, operation_id: str, intent_id: str, **kwargs: Any
    ) -> GraphNode:
        if self.finalization is None:
            raise AgentError("compound finalization needs the goal context")
        return self.finalization.record_result_and_close(
            operation_id, intent_id, **kwargs
        )


__all__ = ["WorkApplicationService"]
