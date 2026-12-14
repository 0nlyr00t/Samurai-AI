"""Impact escalation service: verified attempts and journal-backed budgets."""

from __future__ import annotations

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    ResolvedEvidence,
    is_independent_actor,
)
from samurai_ai.domain.impact import (
    ImpactAttempt,
    ImpactError,
    ImpactLevel,
    ImpactState,
    validate_attempt,
)
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.evidence import EvidenceBinder, EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService

_CONTROLLED_LEVELS = {
    ImpactLevel.AUTH_BYPASS,
    ImpactLevel.DATA_EXPORT,
    ImpactLevel.RCE,
}
class ImpactService:
    """Escalation lives in the journal: state is derived, never a side table."""

    def __init__(self, operations: OperationService, kernel: KernelService) -> None:
        self.operations = operations
        self.kernel = kernel
        self.evidence = EvidenceResolver(operations, kernel)
        self.binder = EvidenceBinder(operations, kernel, self.evidence)

    def state(self, finding_id: str) -> ImpactState:
        finding = self.kernel.get_finding_by_id(finding_id)
        state = ImpactState(finding_id=finding_id)
        for event in self.operations.events(finding.operation_id):
            if event.event_type != "impact.attempt":
                continue
            if event.payload.get("finding_id") != finding_id:
                continue
            payload = event.payload
            level = ImpactLevel(payload["level"])
            outcome = str(payload.get("outcome", "confirmed"))
            refs = self._refs(payload.get("evidence_refs") or ())
            proof_status = str(payload.get("proof_status", "legacy_unverified"))
            oracle_payload = payload.get("expected_failure")
            oracle = (
                ExpectedFailureRule.model_validate(oracle_payload)
                if isinstance(oracle_payload, dict)
                else None
            )
            if outcome == "confirmed":
                verifier = str(payload.get("verifier") or "")
                if (
                    not refs
                    or proof_status != "verified"
                    or not is_independent_actor(verifier)
                ):
                    outcome = "legacy_unverified"
                    proof_status = "legacy_unverified"
                else:
                    try:
                        self._resolve_proof(
                            finding,
                            level,
                            refs,
                            oracle=oracle,
                            positive=True,
                            require_binding=True,
                        )
                    except (EvidenceResolutionError, ImpactError, ValueError):
                        outcome = "legacy_unverified"
                        proof_status = "legacy_unverified"
            attempts = max(1, int(payload.get("attempts", 1)))
            requests = max(0, int(payload.get("requests", 0)))
            seconds = max(0.0, float(payload.get("seconds", 0.0)))
            state.budget.attempts += attempts
            state.budget.requests += requests
            state.budget.seconds += seconds
            state.attempts.append(
                ImpactAttempt(
                    finding_id=finding_id,
                    level=level,
                    evidence=tuple(payload.get("evidence") or ()),
                    outcome=outcome,
                    rollback=str(payload.get("rollback", "")),
                    evidence_refs=refs,
                    verifier=str(payload.get("verifier", "")),
                    proof_status=proof_status,
                    requests=requests,
                    seconds=seconds,
                    attempts=attempts,
                    oracle=oracle,
                )
            )
        return state

    def propose(
        self,
        finding_id: str,
        level: ImpactLevel | str,
        evidence: tuple[str, ...] = (),
        *,
        refs: tuple[EvidenceRef, ...] = (),
        rollback: str = "",
        requested_outcome: str = "confirmed",
        requests: int = 1,
        seconds: float = 0.0,
    ) -> ImpactState:
        """Record a model proposal without conferring an impact level."""
        if requested_outcome not in ("confirmed", "refuted"):
            raise ImpactError(f"unknown requested impact outcome: {requested_outcome!r}")
        finding = self._impactable_finding(finding_id)
        attempt = validate_attempt(
            ImpactAttempt(
                finding_id=finding_id,
                level=ImpactLevel(level),
                evidence=tuple(evidence),
                outcome="proposed",
                rollback=rollback,
                evidence_refs=refs,
                verifier="agent-proposal",
                proof_status="proposed",
                requests=requests,
                seconds=seconds,
            )
        )
        state = self.state(finding_id)
        state.budget.spend(requests=requests, seconds=seconds)
        self._append_attempt(finding, attempt, requested_outcome=requested_outcome)
        return self.state(finding_id)

    def record(
        self,
        finding_id: str,
        level: ImpactLevel | str,
        evidence: tuple[str, ...] = (),
        *,
        refs: tuple[EvidenceRef, ...] = (),
        verifier: str,
        rollback: str = "",
        outcome: str = "confirmed",
        requests: int = 1,
        seconds: float = 0.0,
        oracle: ExpectedFailureRule | None = None,
    ) -> ImpactState:
        finding = self._impactable_finding(finding_id)
        if not is_independent_actor(verifier):
            raise ImpactError("impact confirmation requires an independent verifier or operator")
        attempt = validate_attempt(
            ImpactAttempt(
                finding_id=finding_id,
                level=ImpactLevel(level),
                evidence=tuple(evidence),
                outcome=outcome,
                rollback=rollback,
                evidence_refs=refs,
                verifier=verifier.strip()[:200],
                proof_status="verified",
                requests=requests,
                seconds=seconds,
                oracle=oracle,
            )
        )
        resolved = self._resolve_proof(
            finding,
            attempt.level,
            refs,
            oracle=oracle,
            positive=outcome == "confirmed",
            require_binding=False,
        )
        state = self.state(finding_id)
        state.budget.spend(requests=requests, seconds=seconds)
        database = self.operations.repository.database
        with database.transaction():
            self.binder.bind(finding, refs, note="impact")
            self._append_attempt(finding, attempt, resolved=resolved)
            if attempt.outcome == "confirmed":
                self.kernel.bump_evidence_version(finding_id)
        return self.state(finding_id)

    def grade(self, finding_id: str) -> ImpactState:
        state = self.state(finding_id)
        if state.level is None:
            raise ImpactError(
                f"finding {finding_id} has no confirmed impact level yet; "
                "validate first, then escalate"
            )
        return state

    def suggest(self, finding_id: str) -> ImpactLevel | None:
        return self.state(finding_id).next_level()

    def _impactable_finding(self, finding_id: str) -> Finding:
        finding = self.kernel.get_finding_by_id(finding_id)
        if finding.status not in (FindingStatus.VALIDATED, FindingStatus.REPORTED):
            raise ImpactError(
                f"finding {finding_id} must be validated before impact escalation"
            )
        return finding

    def _resolve_proof(
        self,
        finding: Finding,
        level: ImpactLevel,
        refs: tuple[EvidenceRef, ...],
        *,
        oracle: ExpectedFailureRule | None,
        positive: bool,
        require_binding: bool,
    ) -> tuple[ResolvedEvidence, ...]:
        resolved = self.evidence.resolve_source_reproduction(
            refs,
            operation_id=finding.operation_id,
            positive=positive,
            oracle=oracle,
        )
        reproductions = [
            item
            for item in resolved
            if item.ref.kind in (EvidenceKind.ARTIFACT, EvidenceKind.TRAFFIC)
            and item.ref.role is EvidenceRole.REPRODUCTION
        ]
        source_and_reproduction_ids = {
            item.ref.id
            for item in resolved
            if item.ref.role in {EvidenceRole.SOURCE, EvidenceRole.REPRODUCTION}
        }
        controls = [
            item
            for item in resolved
            if item.ref.role is EvidenceRole.CONTROL
            and item.ref.kind in (
                EvidenceKind.ARTIFACT,
                EvidenceKind.TRAFFIC,
                EvidenceKind.CONTROL,
            )
            and item.ref.id not in source_and_reproduction_ids
        ]
        if positive and level in _CONTROLLED_LEVELS and not controls:
            raise ImpactError(
                f"impact level {level.value} needs a distinct observation control ref"
            )
        if require_binding:
            for item in (*reproductions, *controls):
                if not self.evidence.is_bound(item.ref, finding):
                    raise ImpactError(
                        f"impact evidence {item.ref.id} is not bound to finding {finding.id}"
                    )
        return resolved

    def _append_attempt(
        self,
        finding: Finding,
        attempt: ImpactAttempt,
        *,
        resolved: tuple[ResolvedEvidence, ...] = (),
        requested_outcome: str = "",
    ) -> None:
        source_refs = [
            item.ref.model_dump(mode="json")
            for item in resolved
            if item.ref.role in (EvidenceRole.SOURCE, EvidenceRole.REPRODUCTION)
        ]
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=finding.operation_id,
                event_type="impact.attempt",
                payload={
                    "finding_id": finding.id,
                    "level": attempt.level.value,
                    "outcome": attempt.outcome,
                    "evidence": list(attempt.evidence),
                    "evidence_refs": [
                        ref.model_dump(mode="json") for ref in attempt.evidence_refs
                    ],
                    "source_refs": source_refs,
                    "expected_failure": (
                        attempt.oracle.model_dump(mode="json")
                        if attempt.oracle is not None
                        else None
                    ),
                    "rollback": attempt.rollback,
                    "verifier": attempt.verifier,
                    "proof_status": attempt.proof_status,
                    "requested_outcome": requested_outcome,
                    "requests": attempt.requests,
                    "seconds": attempt.seconds,
                    "attempts": attempt.attempts,
                    "points": (
                        attempt.level.points if attempt.outcome == "confirmed" else 0
                    ),
                },
            )
        )

    @staticmethod
    def _refs(payload: object) -> tuple[EvidenceRef, ...]:
        if not isinstance(payload, list | tuple):
            return ()
        refs: list[EvidenceRef] = []
        for item in payload:
            try:
                refs.append(EvidenceRef.model_validate(item))
            except ValueError:
                return ()
        return tuple(refs)
