"""Resolve benchmark finish lines from persisted proof, never model prose."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from samurai_ai.domain.evidence import (
    PROOF_RUN_STATUSES,
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    artifact_is_bound,
    is_independent_actor,
)
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.killchain import CapabilityKind
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.proof import (
    ProofKind,
    ProofObservation,
    ProofRequirement,
    ProofUnavailableError,
)
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService


@dataclass(frozen=True)
class VerifiedFindingProof:
    """A current finding and the exact journaled event that independently proves it."""

    finding: Finding
    event: OperationEvent
    evidence_refs: tuple[EvidenceRef, ...]


_VALIDATED_FINDING_STATUSES = frozenset(
    {FindingStatus.VALIDATED, FindingStatus.REPORTED, FindingStatus.FIXED}
)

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
        events = self.operations.events(operation_id)
        observed = 0
        invalid = 0
        for finding in self.kernel.kernel.list_findings(operation_id):
            if requirement.name and requirement.name != finding.id:
                continue
            if finding.status not in _VALIDATED_FINDING_STATUSES:
                continue
            if self.verified_finding(operation_id, finding, events=events) is None:
                invalid += 1
            else:
                observed += 1
        return ProofObservation(
            required=requirement.minimum, observed=observed, invalid=invalid
        )

    def verified_findings(self, operation_id: str) -> tuple[VerifiedFindingProof, ...]:
        """Return only current findings with complete, independent journaled proof."""
        events = self.operations.events(operation_id)
        return tuple(
            proof
            for finding in self.kernel.kernel.list_findings(operation_id)
            if (proof := self.verified_finding(operation_id, finding, events=events)) is not None
        )

    def verified_finding(
        self,
        operation_id: str,
        finding: Finding,
        *,
        events: list[OperationEvent] | None = None,
    ) -> VerifiedFindingProof | None:
        """Fail closed on status-only, self-verified, malformed or same-run claims."""
        if (
            finding.operation_id != operation_id
            or finding.status not in _VALIDATED_FINDING_STATUSES
        ):
            return None
        journal = self.operations.events(operation_id) if events is None else events
        validations = [
            event
            for event in journal
            if event.event_type == "finding.validated"
            and event.payload.get("finding_id") == finding.id
        ]
        if not validations:
            return None
        # A later malformed/downgraded validation supersedes an earlier valid one.
        event = validations[-1]
        payload = event.payload
        try:
            if payload.get("proof_status") != "verified":
                raise EvidenceResolutionError("finding proof is not verified")
            if not self._independent(str(payload.get("verifier") or "")):
                raise EvidenceResolutionError("finding proof has no independent verifier")
            verification_run_id = str(payload.get("verification_run_id") or "").strip()
            proposing_run_ids = self._run_ids(payload.get("proposing_run_ids"))
            if not verification_run_id or not proposing_run_ids:
                raise EvidenceResolutionError("finding proof has no distinct run lineage")
            if verification_run_id in proposing_run_ids:
                raise EvidenceResolutionError("finding was verified by its proposing run")
            for proposing_run_id in proposing_run_ids:
                proposing_run = self.evidence.runs.get_run(proposing_run_id)
                if (
                    proposing_run is None
                    or proposing_run.operation_id != operation_id
                    or proposing_run.status not in PROOF_RUN_STATUSES
                ):
                    raise EvidenceResolutionError(
                        "proposing run is missing, foreign or not terminal"
                    )
            refs = self._refs(payload.get("evidence_refs"))
            if not refs:
                raise EvidenceResolutionError("validated finding has no journaled proof")
            if not any(
                ref.kind is EvidenceKind.RUN
                and ref.role is EvidenceRole.SOURCE
                and ref.id == verification_run_id
                for ref in refs
            ):
                raise EvidenceResolutionError("verification run does not match the source ref")
            oracle = self._oracle(payload.get("expected_failure"))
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
            return None
        return VerifiedFindingProof(finding=finding, event=event, evidence_refs=refs)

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
    def _run_ids(raw: object) -> tuple[str, ...]:
        if not isinstance(raw, list | tuple):
            return ()
        values = tuple(str(item).strip() for item in raw)
        if any(not value or len(value) > 256 for value in values):
            return ()
        return tuple(dict.fromkeys(values))

    @staticmethod
    def _refs(raw: object) -> tuple[EvidenceRef, ...]:
        if not isinstance(raw, list | tuple):
            return ()
        return tuple(EvidenceRef.model_validate(item) for item in raw)

    @staticmethod
    def _oracle(raw: object) -> ExpectedFailureRule | None:
        return ExpectedFailureRule.model_validate(raw) if raw is not None else None


__all__ = ["ProofVerifier", "VerifiedFindingProof"]
