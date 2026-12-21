"""Central resolution of typed evidence references across operation stores."""

from __future__ import annotations

from pathlib import Path

from samurai_ai.domain.evidence import (
    PROOF_RUN_STATUSES,
    EvidenceAudit,
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    FindingProof,
    ResolvedEvidence,
    artifact_is_bound,
)
from samurai_ai.domain.execution import ToolRun, ToolRunStatus
from samurai_ai.domain.kernel import Artifact, Finding, FindingStatus
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.traffic import TrafficRepository

_ORACLE_OUTPUT_LIMIT = 1_048_576


class EvidenceBinder:
    def __init__(
        self, operations: OperationService, kernel: KernelService, resolver: EvidenceResolver
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.resolver = resolver

    def bind(
        self, finding: Finding, refs: tuple[EvidenceRef, ...], *, note: str
    ) -> None:
        from samurai_ai.domain.traffic import TrafficRole
        from samurai_ai.services.traffic import TrafficService

        traffic = TrafficService(self.operations, self.kernel, self.resolver.traffic)
        for ref in refs:
            if ref.kind is EvidenceKind.ARTIFACT:
                current = self.kernel.get_finding_by_id(finding.id)
                if ref.id not in current.evidence_ids:
                    if current.status in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
                        self.kernel.attach_evidence(finding.id, ref.id, proposal=False)
                    else:
                        self.kernel.attach_resolved_evidence(finding.id, ref.id)
            elif ref.kind in (EvidenceKind.TRAFFIC, EvidenceKind.CONTROL):
                role = (
                    TrafficRole.VERIFICATION
                    if ref.role in (EvidenceRole.CONTROL, EvidenceRole.CLEANUP)
                    else TrafficRole.PROOF
                    if ref.role is EvidenceRole.REPRODUCTION
                    else TrafficRole.SUPPORTING
                )
                traffic.bind(finding.id, ref.id, role, note=f"{note}:{ref.role.value}")


class EvidenceResolver:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        *,
        runs: ToolRunRepository | None = None,
        traffic: TrafficRepository | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        database = operations.repository.database
        self.runs = runs or ToolRunRepository(database)
        self.traffic = traffic or TrafficRepository(database)

    def audit(self, operation_id: str) -> EvidenceAudit:
        """Re-resolve unique journaled refs with the verdict's original polarity."""
        checked: dict[tuple[str, str, str, bool], bool] = {}
        labels: dict[tuple[str, str, str, bool], str] = {}
        for event in self.operations.events(operation_id):
            positive = event.event_type not in {
                "hypothesis.refuted",
                "retest.inconclusive",
            }
            if event.event_type == "impact.attempt":
                positive = event.payload.get("outcome") == "confirmed"
            oracle = self._event_oracle(event.payload.get("expected_failure"))
            raw_refs: list[object] = []
            for field in (
                "evidence_refs",
                "verification_refs",
                "control_refs",
                "cleanup_refs",
            ):
                value = event.payload.get(field)
                if isinstance(value, list | tuple):
                    raw_refs.extend(value)
            for raw in raw_refs:
                try:
                    ref = EvidenceRef.model_validate(raw)
                except ValueError:
                    key = ("invalid", event.event_type, str(len(checked)), positive)
                    checked[key] = False
                    labels[key] = f"malformed:{event.event_type}"
                    continue
                key = (ref.kind.value, ref.id, ref.role.value, positive)
                if key in checked:
                    continue
                labels[key] = ref.id
                try:
                    self.resolve(
                        ref,
                        operation_id=operation_id,
                        positive=positive,
                        oracle=oracle,
                    )
                except EvidenceResolutionError:
                    checked[key] = False
                else:
                    checked[key] = True
        invalid = tuple(sorted(labels[key] for key, valid in checked.items() if not valid))
        return EvidenceAudit(
            total=len(checked),
            valid=sum(checked.values()),
            invalid_ids=invalid,
        )

    @staticmethod
    def _event_oracle(raw: object) -> ExpectedFailureRule | None:
        if raw is None:
            return None
        try:
            return ExpectedFailureRule.model_validate(raw)
        except ValueError:
            return None

    def resolve(
        self,
        ref: EvidenceRef,
        *,
        operation_id: str | None = None,
        positive: bool = False,
        oracle: ExpectedFailureRule | None = None,
    ) -> ResolvedEvidence:
        if ref.kind is EvidenceKind.RUN:
            return self._resolve_run(ref, operation_id, positive, oracle)
        if ref.kind is EvidenceKind.ARTIFACT:
            return self._resolve_artifact(ref, operation_id, positive, oracle)
        return self._resolve_traffic(ref, operation_id, positive, oracle)

    def resolve_many(
        self,
        refs: tuple[EvidenceRef, ...],
        *,
        operation_id: str,
        positive: bool,
        oracle: ExpectedFailureRule | None = None,
    ) -> tuple[ResolvedEvidence, ...]:
        return tuple(
            self.resolve(ref, operation_id=operation_id, positive=positive, oracle=oracle)
            for ref in refs
        )

    def resolve_source_reproduction(
        self,
        refs: tuple[EvidenceRef, ...],
        *,
        operation_id: str,
        positive: bool,
        oracle: ExpectedFailureRule | None = None,
    ) -> tuple[ResolvedEvidence, ...]:
        resolved = self.resolve_many(
            refs, operation_id=operation_id, positive=positive, oracle=oracle
        )
        sources = [
            item
            for item in resolved
            if item.ref.kind is EvidenceKind.RUN and item.ref.role is EvidenceRole.SOURCE
        ]
        reproductions = [
            item
            for item in resolved
            if item.ref.kind in (EvidenceKind.ARTIFACT, EvidenceKind.TRAFFIC)
            and item.ref.role is EvidenceRole.REPRODUCTION
        ]
        if not sources or not reproductions:
            raise EvidenceResolutionError("proof needs a source run and reproduction evidence")
        if not any(
            reproduction.source_run_id == source.ref.id
            for source in sources
            for reproduction in reproductions
        ):
            raise EvidenceResolutionError(
                "reproduction is not bound to the cited source run"
            )
        return resolved

    def validate_finding(
        self, finding: Finding, proof: FindingProof
    ) -> tuple[ResolvedEvidence, ...]:
        source = self.resolve(
            proof.source,
            operation_id=finding.operation_id,
            positive=True,
            oracle=proof.oracle,
        )
        reproduction = self.resolve(
            proof.reproduction,
            operation_id=finding.operation_id,
            positive=True,
            oracle=proof.oracle,
        )
        if reproduction.source_run_id != proof.source.id:
            raise EvidenceResolutionError(
                "finding reproduction must name the same source run as the proof"
            )
        if not self.is_bound(proof.reproduction, finding):
            raise EvidenceResolutionError(
                f"evidence {proof.reproduction.id} is not bound to finding {finding.id}"
            )
        resolved = [source, reproduction]
        if proof.control is not None:
            resolved.append(
                self.resolve(
                    proof.control,
                    operation_id=finding.operation_id,
                    positive=True,
                )
            )
        return tuple(resolved)

    def is_bound(self, ref: EvidenceRef, finding: Finding) -> bool:
        if ref.kind is EvidenceKind.ARTIFACT:
            return ref.id in finding.evidence_ids
        if ref.kind in (EvidenceKind.TRAFFIC, EvidenceKind.CONTROL):
            return any(
                binding.traffic_id == ref.id
                for binding in self.traffic.bindings(finding.id)
            )
        return False

    def _resolve_run(
        self,
        ref: EvidenceRef,
        operation_id: str | None,
        positive: bool,
        oracle: ExpectedFailureRule | None,
    ) -> ResolvedEvidence:
        run = self.runs.get_run(ref.id)
        if run is None:
            raise EvidenceResolutionError(f"evidence run not found: {ref.id}")
        self._ownership(run.operation_id, operation_id, ref)
        if run.status not in PROOF_RUN_STATUSES:
            raise EvidenceResolutionError(
                f"evidence run {ref.id} is {run.status.value}; terminal observed outcome required"
            )
        is_positive = self._run_positive(run, oracle)
        if positive and not is_positive:
            raise EvidenceResolutionError(
                f"run {ref.id} does not prove a positive result without a matching oracle"
            )
        return ResolvedEvidence(ref, run.operation_id, run.id, is_positive)

    def _resolve_artifact(
        self,
        ref: EvidenceRef,
        operation_id: str | None,
        positive: bool,
        oracle: ExpectedFailureRule | None,
    ) -> ResolvedEvidence:
        artifact = self.kernel.kernel.get_artifact(ref.id)
        if artifact is None:
            raise EvidenceResolutionError(f"evidence artifact not found: {ref.id}")
        self._ownership(artifact.operation_id, operation_id, ref)
        if not artifact_is_bound(artifact):
            raise EvidenceResolutionError(f"artifact {ref.id} is an unbound agent claim")
        is_positive = True
        if artifact.source_run_id:
            run_ref = EvidenceRef(
                kind=EvidenceKind.RUN,
                id=artifact.source_run_id,
                role=EvidenceRole.SOURCE,
            )
            is_positive = self._resolve_run(
                run_ref, artifact.operation_id, positive, oracle
            ).positive
        return ResolvedEvidence(ref, artifact.operation_id, artifact.source_run_id, is_positive)

    def _resolve_traffic(
        self,
        ref: EvidenceRef,
        operation_id: str | None,
        positive: bool,
        oracle: ExpectedFailureRule | None,
    ) -> ResolvedEvidence:
        pair = self.traffic.get(ref.id)
        if pair is None:
            raise EvidenceResolutionError(f"evidence traffic not found: {ref.id}")
        self._ownership(pair.operation_id, operation_id, ref)
        if positive and pair.status <= 0:
            raise EvidenceResolutionError(f"traffic {ref.id} has no observed response")
        if pair.source_run_id:
            run_ref = EvidenceRef(
                kind=EvidenceKind.RUN,
                id=pair.source_run_id,
                role=EvidenceRole.SOURCE,
            )
            self._resolve_run(run_ref, pair.operation_id, positive, oracle)
        return ResolvedEvidence(ref, pair.operation_id, pair.source_run_id, pair.status > 0)

    def _run_positive(self, run: ToolRun, oracle: ExpectedFailureRule | None) -> bool:
        if run.status is ToolRunStatus.COMPLETED:
            return run.exit_code == 0
        if oracle is None or oracle.run_id != run.id or run.status is not ToolRunStatus.FAILED:
            return False
        if oracle.exit_code is not None and run.exit_code != oracle.exit_code:
            return False
        if oracle.output_contains is not None:
            if oracle.output_contains not in self._run_output(run):
                return False
        return True

    def _run_output(self, run: ToolRun) -> str:
        chunks: list[str] = []
        remaining = _ORACLE_OUTPUT_LIMIT
        for artifact in self.kernel.kernel.list_artifacts(run.operation_id):
            if artifact.source_run_id != run.id or remaining <= 0:
                continue
            path = self._artifact_path(artifact)
            try:
                data = path.read_bytes()[:remaining]
            except OSError:
                continue
            chunks.append(data.decode("utf-8", errors="replace"))
            remaining -= len(data)
        return "\n".join(chunks)

    def _artifact_path(self, artifact: Artifact) -> Path:
        return self.kernel.kernel.database.path.parent / artifact.path

    @staticmethod
    def _ownership(actual: str, expected: str | None, ref: EvidenceRef) -> None:
        if expected is not None and actual != expected:
            raise EvidenceResolutionError(
                f"evidence {ref.id} belongs to another operation"
            )


__all__ = ["EvidenceBinder", "EvidenceResolver"]
