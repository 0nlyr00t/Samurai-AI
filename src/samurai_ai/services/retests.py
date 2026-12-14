"""Retests with typed proof and atomic verdict/status/evidence updates."""

from __future__ import annotations

from datetime import UTC, datetime

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    is_independent_actor,
    is_operator_actor,
)
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.retest import (
    EVIDENCE_MAX,
    SUMMARY_MAX,
    Retest,
    RetestError,
    RetestNotFoundError,
    RetestVerdict,
)
from samurai_ai.services.evidence import EvidenceBinder, EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.traffic import TrafficService
from samurai_ai.storage.retests import RetestRepository

RETESTABLE = (FindingStatus.VALIDATED, FindingStatus.REPORTED)


def _now() -> str:
    return datetime.now(UTC).isoformat()


class RetestService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        retests: RetestRepository,
        traffic: TrafficService,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.retests = retests
        self.traffic = traffic
        self.evidence = EvidenceResolver(operations, kernel, traffic=traffic.traffic)
        self.binder = EvidenceBinder(operations, kernel, self.evidence)

    def start(self, finding_id: str, *, created_by: str = "operator") -> Retest:
        finding = self._finding(finding_id)
        if finding.status not in RETESTABLE:
            raise RetestError(
                f"finding {finding_id} is {finding.status.value}; "
                f"only validated or reported findings are re-tested"
            )
        if self.retests.open_for_finding(finding_id) is not None:
            raise RetestError(f"finding {finding_id} already has an open retest")
        retest = Retest(
            operation_id=finding.operation_id, finding_id=finding_id, created_by=created_by
        )
        self.retests.add(retest)
        self._event(finding.operation_id, "retest.started", retest)
        return retest

    def finish(
        self,
        retest_id: str,
        verdict: RetestVerdict,
        summary: str,
        evidence: str,
        control: str = "",
        *,
        verification_refs: tuple[EvidenceRef, ...] = (),
        control_refs: tuple[EvidenceRef, ...] = (),
        cleanup_refs: tuple[EvidenceRef, ...] = (),
        operator_override: str = "",
        verifier: str = "operator",
    ) -> Retest:
        retest = self.get(retest_id)
        if not retest.open:
            raise RetestError(f"retest {retest_id} already has a verdict: {retest.verdict}")
        finding = self._finding(retest.finding_id)
        summary = " ".join(summary.split())[:SUMMARY_MAX]
        evidence = evidence.strip()[:EVIDENCE_MAX]
        control = " ".join(control.split())[:SUMMARY_MAX]
        override = " ".join(operator_override.split())[:500]
        verifier = verifier.strip()[:200]
        if not summary:
            raise RetestError("a verdict needs a summary of what was actually checked")
        if not evidence:
            raise RetestError(
                f"verdict {verdict.value} needs evidence — requests, responses or command output"
            )
        if verdict is RetestVerdict.FIXED and not control:
            raise RetestError(
                "verdict fixed needs a control: a comparable request that still behaves normally"
            )
        if verdict is not RetestVerdict.INCONCLUSIVE and not is_independent_actor(verifier):
            raise RetestError("a positive retest verdict requires an independent verifier")

        if override and not is_operator_actor(verifier):
            raise RetestError("operator override requires an operator actor")
        if override and (verification_refs or control_refs or cleanup_refs):
            raise RetestError("operator override is a text-only path and cannot carry refs")
        proof_status = "not_required"
        if verdict in (RetestVerdict.REPRODUCED, RetestVerdict.FIXED):
            if override:
                proof_status = "operator_override"
            else:
                if not verification_refs:
                    raise RetestError(
                        f"verdict {verdict.value} needs typed verification refs "
                        "or explicit operator override"
                    )
                self._resolve_refs(
                    verification_refs,
                    operation_id=retest.operation_id,
                    role=EvidenceRole.REPRODUCTION,
                    positive=True,
                )
                if verdict is RetestVerdict.FIXED:
                    if not control_refs:
                        raise RetestError("verdict fixed needs typed control refs")
                    self._resolve_refs(
                        control_refs,
                        operation_id=retest.operation_id,
                        role=EvidenceRole.CONTROL,
                        positive=True,
                    )
                proof_status = "verified"
        elif verification_refs or control_refs:
            if verification_refs:
                self._resolve_refs(
                    verification_refs,
                    operation_id=retest.operation_id,
                    role=EvidenceRole.REPRODUCTION,
                    positive=False,
                    require_source=False,
                )
            if control_refs:
                self._resolve_refs(
                    control_refs,
                    operation_id=retest.operation_id,
                    role=EvidenceRole.CONTROL,
                    positive=False,
                    require_source=False,
                )
            proof_status = "verified"
        if cleanup_refs:
            self._resolve_refs(
                cleanup_refs,
                operation_id=retest.operation_id,
                role=EvidenceRole.CLEANUP,
                positive=True,
            )

        all_refs = (*verification_refs, *control_refs, *cleanup_refs)
        control_pair = next(
            (
                ref.id
                for ref in control_refs
                if ref.kind in (EvidenceKind.TRAFFIC, EvidenceKind.CONTROL)
            ),
            "",
        )
        database = self.operations.repository.database
        with database.transaction():
            self.binder.bind(finding, all_refs, note="retest")
            finished = self.retests.finish(
                retest_id,
                verdict,
                summary,
                evidence,
                control,
                control_pair,
                verification_refs,
                control_refs,
                cleanup_refs,
                proof_status,
                override,
                _now(),
            )
            if finished is None:
                raise RetestError(f"retest {retest_id} was finished concurrently")
            self._event(finished.operation_id, "retest.finished", finished, verifier=verifier)
            if verdict is RetestVerdict.FIXED:
                self.kernel.mark_fixed(finished.finding_id)
            if verdict is RetestVerdict.FIXED or all_refs:
                self.kernel.bump_evidence_version(finished.finding_id)
        return finished

    def verify_cleanup(
        self,
        retest_id: str,
        cleanup_refs: tuple[EvidenceRef, ...],
        *,
        verifier: str = "operator",
    ) -> Retest:
        retest = self.get(retest_id)
        if retest.open or retest.verdict not in (
            RetestVerdict.FIXED,
            RetestVerdict.REPRODUCED,
        ):
            raise RetestError("cleanup verification needs a finished fixed/reproduced retest")
        if not cleanup_refs:
            raise RetestError("cleanup verification needs typed post-cleanup refs")
        if not retest.cleanup_refs:
            raise RetestError("cleanup verification needs separate actual cleanup execution refs")
        if {ref.id for ref in cleanup_refs} & {ref.id for ref in retest.cleanup_refs}:
            raise RetestError("cleanup execution and verification evidence must be distinct")
        if not is_independent_actor(verifier):
            raise RetestError("cleanup verification requires an independent verifier")
        self._resolve_refs(
            cleanup_refs,
            operation_id=retest.operation_id,
            role=EvidenceRole.CLEANUP,
            positive=True,
        )
        self._resolve_refs(
            retest.cleanup_refs,
            operation_id=retest.operation_id,
            role=EvidenceRole.CLEANUP,
            positive=True,
        )
        finding = self._finding(retest.finding_id)
        database = self.operations.repository.database
        with database.transaction():
            current = self.retests.get(retest_id)
            if current is None or current.cleanup_refs != retest.cleanup_refs:
                raise RetestError("cleanup execution evidence changed concurrently")
            combined = tuple(
                dict.fromkeys((*current.cleanup_verification_refs, *cleanup_refs))
            )
            self.binder.bind(finding, cleanup_refs, note="retest-cleanup-verification")
            updated = self.retests.update_cleanup_verification(retest_id, combined)
            if updated is None:
                raise RetestError(f"retest {retest_id} cleanup was changed concurrently")
            self._event(
                updated.operation_id,
                "retest.cleanup-verified",
                updated,
                verifier=verifier.strip()[:200],
            )
            self.kernel.bump_evidence_version(updated.finding_id)
        return updated

    def get(self, retest_id: str) -> Retest:
        retest = self.retests.get(retest_id)
        if retest is None:
            raise RetestNotFoundError(f"retest not found: {retest_id}")
        return retest

    def for_finding(self, finding_id: str) -> list[Retest]:
        return self.retests.for_finding(finding_id)

    def _resolve_refs(
        self,
        refs: tuple[EvidenceRef, ...],
        *,
        operation_id: str,
        role: EvidenceRole,
        positive: bool,
        require_source: bool = True,
    ) -> None:
        if any(ref.role is not role for ref in refs):
            raise RetestError(f"all {role.value} refs must have role={role.value}")
        try:
            resolved = self.evidence.resolve_many(
                refs, operation_id=operation_id, positive=positive
            )
        except EvidenceResolutionError as exc:
            raise RetestError(str(exc)) from exc
        if require_source:
            for item in resolved:
                if item.ref.kind is not EvidenceKind.RUN and not item.source_run_id:
                    raise RetestError(
                        f"evidence {item.ref.id} has no governed source run"
                    )

    def _finding(self, finding_id: str) -> Finding:
        finding = self.kernel.kernel.get_finding(finding_id)
        if finding is None:
            raise RetestError(f"finding not found: {finding_id}")
        return finding

    def _event(
        self,
        operation_id: str,
        event_type: str,
        retest: Retest,
        *,
        verifier: str = "",
    ) -> None:
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type=event_type,
                payload={
                    "retest_id": retest.id,
                    "finding_id": retest.finding_id,
                    "verdict": retest.verdict.value if retest.verdict else "",
                    "verification_refs": [
                        ref.model_dump(mode="json") for ref in retest.verification_refs
                    ],
                    "control_refs": [
                        ref.model_dump(mode="json") for ref in retest.control_refs
                    ],
                    "cleanup_refs": [
                        ref.model_dump(mode="json") for ref in retest.cleanup_refs
                    ],
                    "cleanup_execution_refs": [
                        ref.model_dump(mode="json") for ref in retest.cleanup_refs
                    ],
                    "cleanup_verification_refs": [
                        ref.model_dump(mode="json")
                        for ref in retest.cleanup_verification_refs
                    ],
                    "proof_status": retest.proof_status,
                    "override_reason": retest.override_reason,
                    "verifier": verifier,
                },
            )
        )
