from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from samurai_ai.domain.evidence import (
    PROOF_RUN_STATUSES,
    EvidenceKind,
    EvidenceRef,
    EvidenceRole,
    FindingProof,
    artifact_is_bound,
    fact_has_artifacts,
    fact_is_positive,
    fact_is_proven,
    is_independent_actor,
)
from samurai_ai.domain.exploration import ExplorationMode
from samurai_ai.domain.finding_identity import FindingIdentity, finding_dedup_key
from samurai_ai.domain.graph import NodeKind
from samurai_ai.domain.hypotheses import hypothesis_coverage
from samurai_ai.domain.kernel import (
    Approval,
    ApprovalStateError,
    ApprovalStatus,
    Artifact,
    ArtifactError,
    ArtifactKind,
    Finding,
    FindingSeverity,
    FindingStateError,
    FindingStatus,
    GateStateError,
    GateStatus,
    KernelError,
    OperationPlan,
    PlanTask,
    RiskClass,
    StageGate,
    TaskEvidenceError,
    TaskOutcomeKind,
    TaskStateError,
    TaskStatus,
)
from samurai_ai.domain.operations import Operation, OperationEvent, OperationMode, OperationStatus
from samurai_ai.domain.redteam import ROE_APPROVAL_ACTION
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.kernel import KernelConflictError, KernelRepository

_PLAN_CONFLICT_RETRIES = 3


class KernelPreconditionError(KernelError):
    pass


class PolicyViolationError(KernelError):
    pass


class ApprovalNotFoundError(LookupError):
    pass


class FindingNotFoundError(LookupError):
    pass


class DuplicateFindingError(KernelError):
    def __init__(self, dedup_key: str, existing_finding_id: str) -> None:
        self.dedup_key = dedup_key
        self.existing_finding_id = existing_finding_id
        super().__init__(f"finding duplicates {existing_finding_id} by canonical identity")


class KernelSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    tasks_done: int
    tasks_total: int
    gates_passed: int
    gates_total: int
    pending_approvals: int
    artifacts: int
    findings: int


class KernelService:
    def __init__(self, operations: OperationService, kernel: KernelRepository) -> None:
        self.operations = operations
        self.kernel = kernel
        # Read-only graph port shared by every task completion path. Keeping it
        # here prevents CLI/swarm/subagents from bypassing the graph invariants.
        self.graph = GraphRepository(operations.repository.database)

    def create_plan(
        self,
        operation_id: str,
        title: str,
        tasks: Iterable[PlanTask],
        gates: Iterable[StageGate],
    ) -> OperationPlan:
        self.operations.get(operation_id)
        if self.kernel.get_current_plan(operation_id) is not None:
            raise KernelPreconditionError(
                f"operation {operation_id} already has a current plan; use revise_plan"
            )
        plan = OperationPlan(
            operation_id=operation_id,
            title=title,
            tasks=tuple(tasks),
            gates=tuple(gates),
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="plan.created",
            payload={"plan_id": plan.id, "title": plan.title},
        )
        self.kernel.add_plan(plan, event)
        return plan

    def revise_plan(
        self,
        operation_id: str,
        title: str,
        tasks: Iterable[PlanTask],
        gates: Iterable[StageGate],
    ) -> OperationPlan:
        self.operations.get(operation_id)
        current = self._get_plan(operation_id)
        plan = OperationPlan(
            operation_id=operation_id,
            title=title,
            tasks=tuple(tasks),
            gates=tuple(gates),
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="plan.revised",
            payload={"plan_id": plan.id, "supersedes": current.id},
        )
        self.kernel.replace_current_plan(plan, event)
        return plan

    def approve_plan(self, operation_id: str) -> OperationPlan:
        plan = self._get_plan(operation_id)
        if plan.approved:
            return plan
        expected_version = plan.version
        plan.approved = True
        plan.touch()
        event = OperationEvent(
            operation_id=operation_id,
            event_type="plan.approved",
            payload={"plan_id": plan.id},
        )
        self.kernel.save_plan(plan, expected_version, event)
        return plan

    def get_current_plan(self, operation_id: str) -> OperationPlan | None:
        self.operations.get(operation_id)
        return self.kernel.get_current_plan(operation_id)

    def require_executable_plan(
        self, operation_id: str, *, required: bool = True
    ) -> OperationPlan | None:
        """Central execution gate: live operation, approved plan, role-played ROE."""
        operation = self.operations.get(operation_id)
        if operation.status in (
            OperationStatus.COMPLETE,
            OperationStatus.PAUSED,
            OperationStatus.BLOCKED,
        ):
            raise KernelPreconditionError(
                f"operation {operation_id} is {operation.status.value}; execution is closed"
            )
        plan = self.get_current_plan(operation_id)
        if plan is None:
            if required:
                raise KernelPreconditionError(
                    f"operation {operation_id} has no current plan"
                )
            return None
        if not plan.approved:
            raise KernelPreconditionError(
                f"current plan {plan.id} is not approved"
            )
        if operation.mode is OperationMode.RED_TEAM:
            pending = [
                approval
                for approval in self.kernel.list_approvals(
                    operation_id, status=ApprovalStatus.PENDING
                )
                if approval.action == ROE_APPROVAL_ACTION
            ]
            if pending:
                raise KernelPreconditionError(
                    f"operation {operation_id} is waiting for ROE approval {pending[0].id}"
                )
        return plan

    def start_task(self, operation_id: str, task_id: str) -> OperationPlan:
        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            task = plan.task_by_id(task_id)
            if task is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
            if task.status != TaskStatus.PENDING:
                raise TaskStateError(f"task {task_id} cannot start from {task.status.value}")
            for dependency_id in task.depends_on:
                dependency = plan.task_by_id(dependency_id)
                if dependency is None or dependency.status not in (
                    TaskStatus.DONE,
                    TaskStatus.SKIPPED,
                ):
                    raise TaskStateError(
                        f"task {task_id} cannot start before dependency {dependency_id} finishes"
                    )
            task.status = TaskStatus.IN_PROGRESS
            return "task.started", {"plan_id": plan.id, "task_id": task_id}

        return self._apply_plan_mutation(operation_id, mutate)

    def complete_task(
        self,
        operation_id: str,
        task_id: str,
        *,
        force: bool = False,
        no_finding: str = "",
    ) -> OperationPlan:
        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            task = plan.task_by_id(task_id)
            if task is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
            if task.status != TaskStatus.IN_PROGRESS:
                raise TaskStateError(f"task {task_id} cannot complete from {task.status.value}")
            self._validate_task_completion(operation_id, task, force, no_finding)
            task.status = TaskStatus.DONE
            return "task.completed", {
                "plan_id": plan.id,
                "task_id": task_id,
                "no_finding": no_finding.strip(),
            }

        return self._apply_plan_mutation(operation_id, mutate)

    def _validate_task_completion(
        self,
        operation_id: str,
        task: PlanTask,
        force: bool,
        no_finding: str,
    ) -> None:
        task_id = str(task.id)
        self._validate_required_artifacts(operation_id, task)
        coverage = hypothesis_coverage(self.graph.for_task(task_id, operation_id))
        open_intents = [
            node.id
            for node in self.graph.for_task(task_id, operation_id)
            if node.kind is NodeKind.INTENT and node.open
        ]
        if open_intents:
            raise TaskEvidenceError(f"task {task_id} has open intents: {', '.join(open_intents)}")
        if coverage.unapproved_ids:
            raise TaskEvidenceError(
                f"task {task_id} has unapproved blockers: " + ", ".join(coverage.unapproved_ids)
            )
        if no_finding.strip() and self._task_has_any_finding(operation_id, task_id):
            raise TaskEvidenceError(
                f"task {task_id} already has a finding; no_finding contradicts it"
            )
        if (
            no_finding.strip()
            and task.outcome is TaskOutcomeKind.FINDING
            and self._task_has_positive_facts(operation_id, task_id)
            and not self._task_has_false_positive_finding(operation_id, task_id)
        ):
            raise TaskEvidenceError(
                f"task {task_id} has positive artifact-backed facts; "
                "no_finding cannot override evidence"
            )
        if force:
            return
        if not self._task_has_evidence(operation_id, task_id):
            raise TaskEvidenceError(
                f"task {task_id} has no evidence: run a tool, record a fact with an "
                "artifact id, or propose a finding — or close it with force"
            )
        if task.outcome is TaskOutcomeKind.EVIDENCE:
            # An evidence-backed answer or recon map is a complete result even
            # when it contains no vulnerability finding.
            return
        if not no_finding.strip() and not self._task_has_validated_finding(
            operation_id, task_id
        ):
            raise TaskEvidenceError(
                f"task {task_id} produced no finding with validated proof: "
                "propose and independently validate a finding, or close it explicitly — "
                '{"type":"complete_task","no_finding":"<why>"}'  # noqa: E501
            )

    def _validate_required_artifacts(self, operation_id: str, task: PlanTask) -> None:
        for requirement in task.required_artifacts:
            if not self.kernel.artifact_exists(operation_id, requirement, task_id=task.id):
                raise ArtifactError(f"task {task.id} is missing required artifact {requirement!r}")

    def _task_has_positive_facts(self, operation_id: str, task_id: str) -> bool:
        """Positive, artifact-backed facts contradict a no-finding verdict."""
        return any(
            fact_is_positive(node) and fact_has_artifacts(node)
            for node in self.graph.for_task(task_id, operation_id)
        )

    def _task_has_any_finding(self, operation_id: str, task_id: str) -> bool:
        """Any unresolved or validated finding contradicts a negative verdict."""
        return any(
            finding.status is not FindingStatus.FALSE_POSITIVE
            for finding in self._task_findings(operation_id, task_id)
        )

    def _task_has_false_positive_finding(
        self, operation_id: str, task_id: str
    ) -> bool:
        """An independently refuted finding is the proven no-vulnerability reason."""
        return any(
            finding.status is FindingStatus.FALSE_POSITIVE
            for finding in self._task_findings(operation_id, task_id)
        )

    def _task_has_validated_finding(self, operation_id: str, task_id: str) -> bool:
        """Only an independently reviewed finding can close vulnerability work."""
        from samurai_ai.services.proof import ProofVerifier

        verified_ids = {
            proof.finding.id
            for proof in ProofVerifier(self.operations, self).verified_findings(operation_id)
        }
        return any(
            finding.id in verified_ids
            for finding in self._task_findings(operation_id, task_id)
        )

    def _task_findings(self, operation_id: str, task_id: str) -> tuple[Finding, ...]:
        own = {
            artifact.id
            for artifact in self.kernel.list_artifacts(operation_id)
            if artifact.task_id == task_id
        }
        if not own:
            return ()
        return tuple(
            finding
            for finding in self.kernel.list_findings(operation_id)
            if own & set(finding.evidence_ids)
        )

    def _task_has_evidence(self, operation_id: str, task_id: str) -> bool:
        """A bound artifact of this task, or a confirmed fact in its graph.

        An artifact the agent imported without a run behind it is a claim, and
        another task's finding says nothing about this one.
        """
        if any(
            artifact.task_id == task_id and artifact_is_bound(artifact)
            for artifact in self.kernel.list_artifacts(operation_id)
        ):
            return True
        return any(fact_is_proven(node) for node in self.graph.for_task(task_id, operation_id))

    def reset_task(self, operation_id: str, task_id: str) -> OperationPlan:
        """Return a task to pending: after a stopped subagent, or to redo it."""

        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            task = plan.task_by_id(task_id)
            if task is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
            if task.status is TaskStatus.PENDING:
                return "", {}
            task.status = TaskStatus.PENDING
            return "task.reset", {"plan_id": plan.id, "task_id": task_id}

        return self._apply_plan_mutation(operation_id, mutate)

    def skip_task(self, operation_id: str, task_id: str) -> OperationPlan:
        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            task = plan.task_by_id(task_id)
            if task is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
            if task.status in (TaskStatus.DONE, TaskStatus.SKIPPED):
                raise TaskStateError(f"task {task_id} cannot skip from {task.status.value}")
            task.status = TaskStatus.SKIPPED
            return "task.skipped", {"plan_id": plan.id, "task_id": task_id}

        return self._apply_plan_mutation(operation_id, mutate)

    def block_task(self, operation_id: str, task_id: str) -> OperationPlan:
        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            task = plan.task_by_id(task_id)
            if task is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
            if task.status in (TaskStatus.DONE, TaskStatus.BLOCKED):
                raise TaskStateError(f"task {task_id} cannot block from {task.status.value}")
            task.status = TaskStatus.BLOCKED
            return "task.blocked", {"plan_id": plan.id, "task_id": task_id}

        return self._apply_plan_mutation(operation_id, mutate)

    def pass_gate(self, operation_id: str, gate_id: str) -> OperationPlan:
        def mutate(plan: OperationPlan) -> tuple[str, dict[str, Any]]:
            gate = plan.gate_by_id(gate_id)
            if gate is None:
                raise GateStateError(f"unknown gate {gate_id} in plan {plan.id}")
            if gate.status == GateStatus.PASSED:
                return "", {}
            for requirement in gate.required_artifacts:
                if not self.kernel.artifact_exists(operation_id, requirement, gate_id=gate_id):
                    raise ArtifactError(
                        f"gate {gate_id} is missing required artifact {requirement!r}"
                    )
            gate.status = GateStatus.PASSED
            return "gate.passed", {"plan_id": plan.id, "gate_id": gate_id}

        return self._apply_plan_mutation(operation_id, mutate)

    def _apply_plan_mutation(
        self,
        operation_id: str,
        mutate: Callable[[OperationPlan], tuple[str, dict[str, Any]]],
    ) -> OperationPlan:
        for attempt in range(_PLAN_CONFLICT_RETRIES):
            plan = self._get_plan(operation_id)
            expected_version = plan.version
            event_type, payload = mutate(plan)
            if not event_type:
                return plan
            plan.touch()
            event = OperationEvent(
                operation_id=operation_id, event_type=event_type, payload=payload
            )
            try:
                self.kernel.save_plan(plan, expected_version, event)
            except KernelConflictError:
                if attempt == _PLAN_CONFLICT_RETRIES - 1:
                    raise
                continue
            return plan
        raise KernelConflictError(f"plan for operation {operation_id} is contended")

    def request_approval(
        self,
        operation_id: str,
        action: str,
        risk_class: RiskClass,
        task_id: str | None = None,
        reason: str = "",
        requested_by: str = "system",
    ) -> Approval:
        self.operations.get(operation_id)
        approval = Approval(
            operation_id=operation_id,
            task_id=task_id,
            action=action,
            reason=reason,
            risk_class=risk_class,
            requested_by=requested_by,
        )
        if risk_class in (RiskClass.R0, RiskClass.R1):
            approval.auto = True
            approval.status = ApprovalStatus.APPROVED
            approval.decided_by = requested_by
            approval.decided_at = datetime.now(UTC)
            event = OperationEvent(
                operation_id=operation_id,
                event_type="approval.auto-approved",
                payload={"approval_id": approval.id, "action": action},
            )
            self.kernel.add_approval(approval, event)
            return approval
        if risk_class is RiskClass.R4:
            approval.auto = True
            approval.status = ApprovalStatus.REJECTED
            approval.decided_by = "policy"
            approval.decided_at = datetime.now(UTC)
            event = OperationEvent(
                operation_id=operation_id,
                event_type="approval.auto-rejected",
                payload={"approval_id": approval.id, "action": action},
            )
            self.kernel.add_approval(approval, event)
            raise PolicyViolationError(
                f"action {action!r} is denied by policy for risk class {risk_class.value}"
            )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="approval.requested",
            payload={"approval_id": approval.id, "action": action},
        )
        self.kernel.add_approval(approval, event)
        return approval

    def approve(self, approval_id: str, decided_by: str) -> Approval:
        return self._decide(approval_id, decided_by, ApprovalStatus.APPROVED)

    def reject(self, approval_id: str, decided_by: str) -> Approval:
        return self._decide(approval_id, decided_by, ApprovalStatus.REJECTED)

    def register_artifact(
        self,
        operation_id: str,
        kind: ArtifactKind,
        content: str,
        summary: str = "",
        requirement: str | None = None,
        task_id: str | None = None,
        gate_id: str | None = None,
        finding_id: str | None = None,
        created_by: str = "system",
        data: bytes | None = None,
        extension: str = "txt",
        source_run_id: str | None = None,
        artifact_id: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> Artifact:
        """Register evidence. ``data`` carries binary evidence (a PDF, an image)."""
        self.operations.get(operation_id)
        if task_id is not None:
            plan = self._get_plan(operation_id)
            if plan.task_by_id(task_id) is None:
                raise TaskStateError(f"unknown task {task_id} in plan {plan.id}")
        if gate_id is not None:
            plan = self._get_plan(operation_id)
            if plan.gate_by_id(gate_id) is None:
                raise GateStateError(f"unknown gate {gate_id} in plan {plan.id}")
        if finding_id is not None:
            finding = self._get_finding(finding_id)
            if finding.operation_id != operation_id:
                raise FindingNotFoundError(
                    f"finding {finding_id} does not belong to operation {operation_id}"
                )

        payload = data if data is not None else content.encode("utf-8")
        artifact_id = artifact_id or f"art_{uuid4().hex[:12]}"
        if not extension.isalnum() or not 1 <= len(extension) <= 10:
            raise ArtifactError("artifact extension must be 1..10 alphanumeric characters")
        relative_path = f"artifacts/{operation_id}/{artifact_id}.{extension}"
        artifact = Artifact(
            id=artifact_id,
            operation_id=operation_id,
            kind=kind,
            summary=summary,
            requirement=requirement,
            task_id=task_id,
            gate_id=gate_id,
            finding_id=finding_id,
            sha256=hashlib.sha256(payload).hexdigest(),
            size_bytes=len(payload),
            path=relative_path,
            created_by=created_by,
            source_run_id=source_run_id,
            metadata=metadata or {},
        )
        directory = self.kernel.artifact_root / operation_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{artifact.id}.{extension}").write_bytes(payload)
        event = OperationEvent(
            operation_id=operation_id,
            event_type="artifact.registered",
            payload={
                "artifact_id": artifact.id,
                "kind": kind.value,
                "requirement": requirement,
                "task_id": task_id,
                "gate_id": gate_id,
                "finding_id": finding_id,
            },
        )
        self.kernel.add_artifact(artifact, event)
        return artifact

    def read_artifact(
        self, operation_id: str, artifact_id: str, *, max_bytes: int = 1_048_576
    ) -> tuple[Artifact, bytes]:
        """Read a bounded immutable artifact after ownership and digest checks."""
        artifact = self.kernel.get_artifact(artifact_id)
        if artifact is None or artifact.operation_id != operation_id:
            raise ArtifactError("artifact is missing or belongs to another operation")
        if artifact.size_bytes > max_bytes:
            raise ArtifactError("artifact exceeds the reader size limit")
        database_root = self.kernel.database.path.parent
        artifacts_root = (database_root / "artifacts").resolve()
        path = (database_root / artifact.path).resolve()
        if not path.is_relative_to(artifacts_root):
            raise ArtifactError("artifact path escapes the controlled artifact store")
        try:
            with path.open("rb") as handle:
                data = handle.read(max_bytes + 1)
        except OSError as exc:
            raise ArtifactError("artifact content is unavailable") from exc
        if len(data) > max_bytes:
            raise ArtifactError("artifact exceeds the reader size limit")
        if hashlib.sha256(data).hexdigest() != artifact.sha256:
            raise ArtifactError("artifact SHA-256 does not match its record")
        return artifact, data

    def create_finding(
        self,
        operation_id: str,
        title: str,
        severity: FindingSeverity = FindingSeverity.INFO,
        summary: str = "",
        remediation: str = "",
        *,
        proposed_by: str = "system",
        proposing_run_ids: Iterable[str] = (),
        identity: FindingIdentity | None = None,
        enforce_dedup: bool = True,
        verification_task_id: str | None = None,
        verification_parent_fact_id: str | None = None,
    ) -> Finding:
        self.operations.get(operation_id)
        proposal_runs = tuple(
            dict.fromkeys(run_id.strip() for run_id in proposing_run_ids if run_id.strip())
        )[-64:]
        finding = Finding(
            operation_id=operation_id,
            title=title,
            severity=severity,
            summary=summary,
            remediation=remediation,
            proposed_by=proposed_by.strip()[:200] or "system",
            proposing_run_ids=proposal_runs,
            asset=identity.asset if identity is not None else "",
            parameter=identity.parameter if identity is not None else "",
            root_cause=identity.root_cause if identity is not None else "",
            actor=identity.actor if identity is not None else "",
            evidence_hash=identity.evidence_hash if identity is not None else "",
            dedup_key=identity.key if identity is not None and enforce_dedup else "",
        )
        existing = self.find_finding_duplicate(operation_id, finding.dedup_key)
        if existing is not None:
            raise DuplicateFindingError(finding.dedup_key, existing.id)
        event = OperationEvent(
            operation_id=operation_id,
            event_type="finding.created",
            payload={
                "finding_id": finding.id,
                "severity": severity.value,
                "proposed_by": finding.proposed_by,
                "proposing_run_ids": list(proposal_runs),
                "dedup_key": finding.dedup_key,
            },
        )
        with self.kernel.database.transaction():
            try:
                self.kernel.add_finding(finding, event)
            except sqlite3.IntegrityError:
                existing = self.find_finding_duplicate(operation_id, finding.dedup_key)
                if existing is None:
                    raise
                raise DuplicateFindingError(finding.dedup_key, existing.id) from None
            self._ensure_verification_intent(
                finding,
                task_id=verification_task_id,
                parent_fact_id=verification_parent_fact_id,
            )
        return finding

    def _ensure_verification_intent(
        self,
        finding: Finding,
        *,
        task_id: str | None = None,
        parent_fact_id: str | None = None,
    ) -> None:
        writer = self.operations.exploration_writer(finding.operation_id)
        if writer.exploration_mode is not ExplorationMode.ENGINE:
            return
        # Local import avoids a service-layer cycle: GraphService needs this
        # KernelService for evidence and plan invariants.
        from samurai_ai.services.graph import GraphService

        GraphService(self.operations, self, self.graph).ensure_verification_intent(
            finding.operation_id,
            finding.id,
            task_id=task_id,
            parent_fact_id=parent_fact_id,
        )

    def find_finding_duplicate(self, operation_id: str, dedup_key: str) -> Finding | None:
        if not dedup_key:
            return None
        return next(
            (
                finding
                for finding in self.kernel.list_findings(operation_id)
                if finding_dedup_key(finding) == dedup_key
            ),
            None,
        )

    def mark_fixed(self, finding_id: str) -> Finding:
        finding = self._get_finding(finding_id)
        expected_version = finding.version
        finding.mark_fixed()
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.marked-fixed",
            payload={"finding_id": finding_id},
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def bump_evidence_version(self, finding_id: str) -> Finding:
        """Register that a finding's evidence changed (traffic bound or unbound)."""
        finding = self._get_finding(finding_id)
        expected_version = finding.version
        finding.evidence_version += 1
        finding._touch()
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.evidence-version",
            payload={"finding_id": finding_id, "version": finding.evidence_version},
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def attach_evidence(
        self, finding_id: str, artifact_id: str, *, proposal: bool = True
    ) -> Finding:
        finding = self._get_finding(finding_id)
        if finding.status not in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
            raise FindingStateError(
                f"finding {finding_id} cannot accept unresolved evidence in {finding.status.value}"
            )
        return self._attach_artifact(
            finding, artifact_id, bump_version=False, proposal=proposal
        )

    def merge_finding_evidence(
        self, finding_id: str, artifact_ids: Iterable[str]
    ) -> Finding:
        """Fold new proof into a canonical duplicate without creating a second row."""
        finding = self._get_finding(finding_id)
        if finding.status not in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
            # A duplicate proposal is not independent verification of new evidence.
            return finding
        for artifact_id in artifact_ids:
            if artifact_id not in finding.evidence_ids:
                finding = self.attach_evidence(finding_id, artifact_id)
        return finding

    def attach_resolved_evidence(self, finding_id: str, artifact_id: str) -> Finding:
        """Attach resolver-checked evidence after validation and invalidate old reports."""
        finding = self._get_finding(finding_id)
        if finding.status not in (
            FindingStatus.VALIDATED,
            FindingStatus.REPORTED,
            FindingStatus.FIXED,
        ):
            raise FindingStateError(
                f"finding {finding_id} is not ready for resolved post-validation evidence"
            )
        artifact = self.kernel.get_artifact(artifact_id)
        if artifact is None or not artifact_is_bound(artifact):
            raise ArtifactError(f"evidence artifact {artifact_id} is not bound proof")
        return self._attach_artifact(finding, artifact_id, bump_version=True)

    def _attach_artifact(
        self,
        finding: Finding,
        artifact_id: str,
        *,
        bump_version: bool,
        proposal: bool = False,
    ) -> Finding:
        artifact = self.kernel.get_artifact(artifact_id)
        if artifact is None or artifact.operation_id != finding.operation_id:
            raise ArtifactError(
                f"evidence artifact {artifact_id} not found in operation {finding.operation_id}"
            )
        expected_version = finding.version
        is_new = artifact_id not in finding.evidence_ids
        finding.attach_evidence(artifact_id)
        if proposal and artifact.source_run_id:
            finding.proposing_run_ids = tuple(
                dict.fromkeys((*finding.proposing_run_ids, artifact.source_run_id))
            )[-64:]
        if bump_version and is_new:
            finding.evidence_version += 1
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.evidence-attached",
            payload={
                "finding_id": finding.id,
                "artifact_id": artifact_id,
                "evidence_version": finding.evidence_version,
                "proposing_run_ids": list(finding.proposing_run_ids),
            },
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def validate_finding(
        self,
        finding_id: str,
        *,
        proof: FindingProof | None = None,
        verifier: str = "operator",
    ) -> Finding:
        from samurai_ai.services.evidence import EvidenceResolver

        finding = self._get_finding(finding_id)
        if not verifier.strip() or verifier.strip().lower() in {"agent", "model", "assistant"}:
            raise ArtifactError("finding validation requires an independent verifier or operator")
        selected = proof or self._infer_finding_proof(finding)
        resolved = EvidenceResolver(self.operations, self).validate_finding(finding, selected)
        independent = is_independent_actor(verifier)
        distinct_runs = bool(finding.proposing_run_ids) and (
            selected.source.id not in finding.proposing_run_ids
        )
        if not independent or not distinct_runs:
            raise ArtifactError(
                "finding validation requires a verification ToolRun distinct from "
                "every proposing ToolRun"
            )
        runs = ToolRunRepository(self.kernel.database)
        for proposing_run_id in finding.proposing_run_ids:
            proposing_run = runs.get_run(proposing_run_id)
            if (
                proposing_run is None
                or proposing_run.operation_id != finding.operation_id
                or proposing_run.status not in PROOF_RUN_STATUSES
            ):
                raise ArtifactError(
                    "finding proposal lineage contains a missing, foreign or "
                    "non-terminal ToolRun"
                )
        expected_version = finding.version
        if finding.status == FindingStatus.CANDIDATE:
            finding.begin_validation()
        finding.mark_validated()
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.validated",
            payload={
                "finding_id": finding_id,
                "verifier": verifier.strip()[:200],
                "proof_status": "verified",
                "proposed_by": finding.proposed_by,
                "proposing_run_ids": list(finding.proposing_run_ids),
                "verification_run_id": selected.source.id,
                "evidence_refs": [item.ref.model_dump(mode="json") for item in resolved],
                "expected_failure": (
                    selected.oracle.model_dump(mode="json") if selected.oracle is not None else None
                ),
            },
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def _infer_finding_proof(self, finding: Finding) -> FindingProof:
        candidates: list[Artifact] = []
        for artifact_id in finding.evidence_ids:
            artifact = self.kernel.get_artifact(artifact_id)
            if (
                artifact is not None
                and artifact.operation_id == finding.operation_id
                and artifact.source_run_id
            ):
                candidates.append(artifact)
        # Verification evidence is attached after proposal evidence. Prefer a
        # genuinely separate ToolRun instead of turning the proposal into proof.
        candidates.sort(key=lambda item: item.source_run_id in finding.proposing_run_ids)
        for artifact in candidates:
            assert artifact.source_run_id is not None
            return FindingProof(
                source=EvidenceRef(
                    kind=EvidenceKind.RUN,
                    id=artifact.source_run_id,
                    role=EvidenceRole.SOURCE,
                ),
                reproduction=EvidenceRef(
                    kind=EvidenceKind.ARTIFACT,
                    id=artifact.id,
                    role=EvidenceRole.REPRODUCTION,
                ),
            )
        raise ArtifactError(f"finding {finding.id} needs a source run and bound reproduction proof")

    def mark_false_positive(
        self, finding_id: str, *, verifier: str = "operator"
    ) -> Finding:
        finding = self._get_finding(finding_id)
        expected_version = finding.version
        finding.mark_false_positive()
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.marked-false-positive",
            payload={
                "finding_id": finding_id,
                "verifier": verifier.strip()[:200] or "operator",
            },
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def reopen_finding(
        self,
        finding_id: str,
        artifact_ids: Iterable[str],
        *,
        proposing_run_ids: Iterable[str] = (),
    ) -> Finding:
        """A new proposal after independent refutation gets fresh evidence."""
        finding = self._get_finding(finding_id)
        artifacts = tuple(dict.fromkeys(artifact_ids))
        expected_version = finding.version
        finding.reopen_candidate()
        for artifact_id in artifacts:
            artifact = self.kernel.get_artifact(artifact_id)
            if artifact is None or artifact.operation_id != finding.operation_id:
                raise ArtifactError(
                    f"evidence artifact {artifact_id} not found in operation "
                    f"{finding.operation_id}"
                )
            finding.attach_evidence(artifact_id)
        source_runs = []
        for artifact_id in artifacts:
            artifact = self.kernel.get_artifact(artifact_id)
            if artifact is not None and artifact.source_run_id:
                source_runs.append(artifact.source_run_id)
        runs = tuple(
            dict.fromkeys(
                run_id
                for run_id in (*proposing_run_ids, *source_runs)
                if run_id
            )
        )
        if runs:
            finding.proposing_run_ids = tuple(
                dict.fromkeys((*finding.proposing_run_ids, *runs))
            )[-64:]
        finding.evidence_version += 1
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.reopened",
            payload={
                "finding_id": finding_id,
                "artifact_ids": list(artifacts),
                "proposing_run_ids": list(runs),
                "evidence_version": finding.evidence_version,
            },
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def mark_duplicate(self, finding_id: str, original_id: str) -> Finding:
        finding = self._get_finding(finding_id)
        original = self.kernel.get_finding(original_id)
        if original is None or original.operation_id != finding.operation_id:
            raise FindingNotFoundError(
                f"original finding {original_id} not found in operation {finding.operation_id}"
            )
        expected_version = finding.version
        finding.mark_duplicate(original_id)
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.marked-duplicate",
            payload={"finding_id": finding_id, "duplicate_of": original_id},
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def mark_reported(self, finding_id: str) -> Finding:
        finding = self._get_finding(finding_id)
        expected_version = finding.version
        finding.mark_reported()
        event = OperationEvent(
            operation_id=finding.operation_id,
            event_type="finding.reported",
            payload={"finding_id": finding_id},
        )
        self.kernel.save_finding(finding, expected_version, event)
        return finding

    def transition_operation(self, operation_id: str, target: OperationStatus) -> Operation:
        operation = self.operations.get(operation_id)
        stage = (operation.status, target)
        validators = {
            (OperationStatus.PLANNING, OperationStatus.APPROVAL): self._get_plan,
            (OperationStatus.APPROVAL, OperationStatus.EXECUTION): self._validate_execution,
            (OperationStatus.VERIFICATION, OperationStatus.REPORTING): self._validate_reporting,
            (OperationStatus.REPORTING, OperationStatus.COMPLETE): self._validate_complete,
        }
        validator = validators.get(stage)
        if validator is not None:
            validator(operation_id)
        return self.operations.transition(operation_id, target)

    def _validate_execution(self, operation_id: str) -> None:
        plan = self._get_plan(operation_id)
        if not plan.approved:
            raise KernelPreconditionError(f"current plan {plan.id} is not approved")
        pending = self.kernel.list_approvals(operation_id, status=ApprovalStatus.PENDING)
        if pending:
            raise KernelPreconditionError(
                f"operation {operation_id} has {len(pending)} pending approvals"
            )

    def _validate_reporting(self, operation_id: str) -> None:
        plan = self._get_plan(operation_id)
        open_gates = [gate.id for gate in plan.gates if gate.status != GateStatus.PASSED]
        if open_gates:
            raise KernelPreconditionError(f"gates not passed: {', '.join(open_gates)}")

    def _validate_complete(self, operation_id: str) -> None:
        current_plan = self.kernel.get_current_plan(operation_id)
        if current_plan is not None:
            unfinished = [
                task.id
                for task in current_plan.tasks
                if task.status not in (TaskStatus.DONE, TaskStatus.SKIPPED)
            ]
            if unfinished:
                raise KernelPreconditionError(f"tasks not finished: {', '.join(unfinished)}")
        open_findings = [
            finding.id
            for finding in self.kernel.list_findings(operation_id)
            if finding.status in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING)
        ]
        if open_findings:
            raise KernelPreconditionError(f"findings not resolved: {', '.join(open_findings)}")

    def complete_exploration_operation(self, operation_id: str) -> Operation:
        """Apply the normal completion gate plus an atomic all-goals guard."""
        self._validate_complete(operation_id)
        return self.operations.complete_exploration(operation_id)

    def summary(self, operation_id: str) -> KernelSummary:
        self.operations.get(operation_id)
        plan = self.kernel.get_current_plan(operation_id)
        tasks = plan.tasks if plan is not None else ()
        gates = plan.gates if plan is not None else ()
        return KernelSummary(
            operation_id=operation_id,
            tasks_done=sum(
                1 for task in tasks if task.status in (TaskStatus.DONE, TaskStatus.SKIPPED)
            ),
            tasks_total=len(tasks),
            gates_passed=sum(1 for gate in gates if gate.status == GateStatus.PASSED),
            gates_total=len(gates),
            pending_approvals=len(
                self.kernel.list_approvals(operation_id, status=ApprovalStatus.PENDING)
            ),
            artifacts=len(self.kernel.list_artifacts(operation_id)),
            findings=len(self.kernel.list_findings(operation_id)),
        )

    def _get_plan(self, operation_id: str) -> OperationPlan:
        plan = self.kernel.get_current_plan(operation_id)
        if plan is None:
            raise KernelPreconditionError(f"operation {operation_id} has no current plan")
        return plan

    def _get_approval(self, approval_id: str) -> Approval:
        approval = self.kernel.get_approval(approval_id)
        if approval is None:
            raise ApprovalNotFoundError(f"approval not found: {approval_id}")
        return approval

    def get_finding_by_id(self, finding_id: str) -> Finding:
        """Public lookup that fails loudly, for services outside the kernel."""
        return self._get_finding(finding_id)

    def _get_finding(self, finding_id: str) -> Finding:
        finding = self.kernel.get_finding(finding_id)
        if finding is None:
            raise FindingNotFoundError(f"finding not found: {finding_id}")
        return finding

    def _decide(self, approval_id: str, decided_by: str, decision: ApprovalStatus) -> Approval:
        approval = self._get_approval(approval_id)
        if approval.status != ApprovalStatus.PENDING:
            raise ApprovalStateError(f"approval {approval_id} was already {approval.status.value}")
        expected_version = approval.version
        approval.status = decision
        approval.decided_by = decided_by
        approval.decided_at = datetime.now(UTC)
        approval.version += 1
        event = OperationEvent(
            operation_id=approval.operation_id,
            event_type="approval.decided",
            payload={
                "approval_id": approval_id,
                "decision": decision.value,
                "decided_by": decided_by,
            },
        )
        self.kernel.save_approval(approval, expected_version, event)
        return approval
