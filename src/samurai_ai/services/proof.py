"""Resolve benchmark finish lines from persisted proof, never model prose."""

from __future__ import annotations

from typing import Any

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    artifact_is_bound,
    is_independent_actor,
)
from samurai_ai.domain.kernel import FindingStatus
from samurai_ai.domain.killchain import CapabilityKind
from samurai_ai.domain.proof import (
    ProofKind,
    ProofObservation,
    ProofRequirement,
    ProofUnavailableError,
)
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService

_ACCESS_KINDS = frozenset(
    {
        CapabilityKind.SERVICE_OBSERVED,
        CapabilityKind.AUTHENTICATED_SESSION,
        CapabilityKind.COMMAND_EXECUTION,
        CapabilityKind.PRIVILEGE_LEVEL,
        CapabilityKind.DATA_ACCESS,
    }
)


class ProofVerifier:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        *,
        ctf: Any = None,
        resolver: EvidenceResolver | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.ctf = ctf
        self.evidence = resolver or EvidenceResolver(operations, kernel)

    def verify(self, operation_id: str, requirement: ProofRequirement) -> ProofObservation:
        if requirement.kind is ProofKind.FINDING:
            return self._findings(operation_id, requirement)
        if requirement.kind is ProofKind.FLAG:
            return self._flags(operation_id, requirement)
        return self._access(operation_id, requirement)

    def _findings(self, operation_id: str, requirement: ProofRequirement) -> ProofObservation:
        events = [
            event
            for event in self.operations.events(operation_id)
            if event.event_type == "finding.validated"
            and event.payload.get("proof_status") == "verified"
        ]
        latest = {str(event.payload.get("finding_id", "")): event for event in events}
        observed = 0
        invalid = 0
        for finding in self.kernel.kernel.list_findings(operation_id):
            if finding.status not in {
                FindingStatus.VALIDATED,
                FindingStatus.REPORTED,
                FindingStatus.FIXED,
            }:
                continue
            if requirement.name and requirement.name != finding.id:
                continue
            event = latest.get(finding.id)
            refs = self._refs(event.payload.get("evidence_refs")) if event else ()
            try:
                if event is None or not refs:
                    raise EvidenceResolutionError("validated finding has no journaled proof")
                if not self._independent(str(event.payload.get("verifier") or "")):
                    raise EvidenceResolutionError("finding proof has no independent verifier")
                oracle = self._oracle(event.payload.get("expected_failure"))
                resolved = self.evidence.resolve_source_reproduction(
                    refs,
                    operation_id=operation_id,
                    positive=True,
                    oracle=oracle,
                )
                for item in resolved:
                    if item.ref.role is EvidenceRole.REPRODUCTION and not self.evidence.is_bound(
                        item.ref, finding
                    ):
                        raise EvidenceResolutionError("finding reproduction is not bound")
            except (EvidenceResolutionError, ValueError):
                invalid += 1
            else:
                observed += 1
        return ProofObservation(
            required=requirement.minimum, observed=observed, invalid=invalid
        )

    def _flags(self, operation_id: str, requirement: ProofRequirement) -> ProofObservation:
        if self.ctf is None:
            raise ProofUnavailableError("flag proof requires the CTF flag store")
        observed = 0
        invalid = 0
        for flag in self.ctf.list_flags(operation_id):
            if requirement.name and requirement.name != flag.name:
                continue
            artifact = (
                self.kernel.kernel.get_artifact(flag.proof_artifact_id)
                if flag.proof_artifact_id
                else None
            )
            try:
                if (
                    artifact is None
                    or artifact.operation_id != operation_id
                    or not artifact_is_bound(artifact)
                    or not artifact.source_run_id
                ):
                    raise EvidenceResolutionError("flag has no bound run-backed proof artifact")
                proof_path = self.kernel.kernel.database.path.parent / artifact.path
                try:
                    with proof_path.open("rb") as handle:
                        proof_content = handle.read(1_048_576)
                except OSError as exc:
                    raise EvidenceResolutionError("flag proof is unreadable") from exc
                if flag.value.encode("utf-8") not in proof_content:
                    raise EvidenceResolutionError("flag proof does not contain the flag")
                self.evidence.resolve_source_reproduction(
                    (
                        EvidenceRef(
                            kind=EvidenceKind.RUN,
                            id=artifact.source_run_id,
                            role=EvidenceRole.SOURCE,
                        ),
                        EvidenceRef(
                            kind=EvidenceKind.ARTIFACT,
                            id=artifact.id,
                            role=EvidenceRole.REPRODUCTION,
                        ),
                    ),
                    operation_id=operation_id,
                    positive=True,
                )
            except EvidenceResolutionError:
                invalid += 1
            else:
                observed += 1
        return ProofObservation(
            required=requirement.minimum, observed=observed, invalid=invalid
        )

    def _access(self, operation_id: str, requirement: ProofRequirement) -> ProofObservation:
        from samurai_ai.services.killchain import KillchainService

        selected = CapabilityKind(requirement.name) if requirement.name else None
        observed = 0
        invalid = 0
        for capability in KillchainService(self.operations, self.kernel).achievements(operation_id):
            if selected is not None:
                if capability.kind is not selected:
                    continue
            elif capability.kind not in _ACCESS_KINDS:
                continue
            try:
                if not self._independent(capability.created_by):
                    raise EvidenceResolutionError("capability has no independent verifier")
                self.evidence.resolve_source_reproduction(
                    capability.evidence_refs,
                    operation_id=operation_id,
                    positive=True,
                )
            except EvidenceResolutionError:
                invalid += 1
            else:
                observed += 1
        return ProofObservation(
            required=requirement.minimum, observed=observed, invalid=invalid
        )

    @staticmethod
    def _independent(actor: str) -> bool:
        return is_independent_actor(actor)

    @staticmethod
    def _refs(raw: object) -> tuple[EvidenceRef, ...]:
        if not isinstance(raw, list | tuple):
            return ()
        return tuple(EvidenceRef.model_validate(item) for item in raw)

    @staticmethod
    def _oracle(raw: object) -> ExpectedFailureRule | None:
        return ExpectedFailureRule.model_validate(raw) if raw is not None else None


__all__ = ["ProofVerifier"]
