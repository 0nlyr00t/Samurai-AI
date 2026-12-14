"""Execute safe verification plans through governed WebSession tool runs."""

from __future__ import annotations

from typing import Literal
from uuid import uuid4

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.execution import (
    ExternalOutcome,
    SecretRedactor,
    ToolExecutionError,
    ToolRunStatus,
)
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.traffic import TrafficPair
from samurai_ai.domain.verification import (
    HypothesisClass,
    RoleContext,
    VerificationObservation,
    VerificationPlan,
    VerificationResult,
    VerificationVerdict,
)
from samurai_ai.domain.web import WebActionResult
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.verifiers import ObservedResponse, verifier_for
from samurai_ai.storage.replay import ReplayRepository
from samurai_ai.storage.traffic import TrafficRepository


class VerificationService:
    """A verifier produces evidence and a verdict, never a finding transition."""

    def __init__(
        self,
        operations: OperationService,
        execution: ToolExecutionService,
        *,
        traffic: TrafficRepository | None = None,
    ) -> None:
        self.operations = operations
        self.execution = execution
        self.traffic = traffic or TrafficRepository(operations.repository.database)
        self.replay = ReplayRepository(operations.repository.database)

    def verify(
        self,
        operation_id: str,
        plan: VerificationPlan,
        *,
        approval_id: str,
        task_id: str | None = None,
    ) -> VerificationResult:
        self.operations.get(operation_id)
        verifier = verifier_for(plan.hypothesis_class)
        blocked = self._plan_blocker(operation_id, plan)
        if blocked:
            return self._result(operation_id, plan, VerificationVerdict.BLOCKED, blocked)
        control_role = verifier.control_role(plan)
        probe_role = verifier.probe_role(plan)
        controls, control_observations, failure = self._repeat(
            operation_id,
            plan,
            template_id=(
                plan.request_template
                if plan.hypothesis_class is HypothesisClass.AUTHZ
                else str(plan.control_template)
            ),
            role=control_role,
            phase="control",
            approval_id=approval_id,
            task_id=task_id,
        )
        if failure:
            return self._result(
                operation_id,
                plan,
                VerificationVerdict.INCONCLUSIVE,
                failure,
                observations=control_observations,
            )
        probes, probe_observations, failure = self._repeat(
            operation_id,
            plan,
            template_id=plan.request_template,
            role=probe_role,
            phase="probe",
            approval_id=approval_id,
            task_id=task_id,
        )
        observations = (*control_observations, *probe_observations)
        if failure:
            return self._result(
                operation_id,
                plan,
                VerificationVerdict.INCONCLUSIVE,
                failure,
                observations=observations,
            )
        decision = verifier.evaluate(plan, controls, probes)
        refs = (
            self._refs(controls, probes)
            if decision.verdict
            in (
                VerificationVerdict.REPRODUCED,
                VerificationVerdict.REFUTED,
            )
            else ()
        )
        return self._result(
            operation_id,
            plan,
            decision.verdict,
            decision.reason,
            refs=refs,
            observations=observations,
        )

    def _plan_blocker(self, operation_id: str, plan: VerificationPlan) -> str | None:
        if plan.state_changing:
            return "state-changing verification needs a separate approval and cleanup workflow"
        try:
            request = self.execution.web_sessions.request_template(
                operation_id, plan.session_id, plan.request_template
            )
            control = (
                request
                if plan.hypothesis_class is HypothesisClass.AUTHZ
                else self.execution.web_sessions.request_template(
                    operation_id, plan.session_id, str(plan.control_template)
                )
            )
            identities = {
                role.name: self.execution.web_sessions.identity_id(
                    operation_id, plan.session_id, role.name
                )
                for role in plan.roles
            }
            auth_fingerprints = [
                self.execution.web_sessions.auth_fingerprint(
                    operation_id, plan.session_id, role.name
                )
                for role in plan.roles
            ]
        except ToolExecutionError as exc:
            failure = exc.failure_class.value if exc.failure_class else "invalid-context"
            return f"verification context unavailable: {failure}"
        if request.method not in ("GET", "HEAD") or control.method not in ("GET", "HEAD"):
            return "only read-only GET/HEAD verification is enabled"
        if request.body or control.body:
            return "verification templates must not carry a request body"
        if request.version != plan.request_version:
            return "request template version does not match the plan"
        if (
            plan.hypothesis_class is not HypothesisClass.AUTHZ
            and control.version != plan.control_version
        ):
            return "control template version does not match the plan"
        if request.url != plan.target_asset:
            return "target asset does not match the saved request template"
        if "[redacted]" in request.url or "[redacted]" in control.url:
            return "redacted templates cannot be replayed by a verifier"
        if any(identities.get(role.name) != role.identity_id for role in plan.roles):
            return "role identity metadata is absent or does not match the plan"
        if len(set(identities.values())) != len(plan.roles):
            return "role contexts do not contain independent identities"
        if (
            plan.hypothesis_class is HypothesisClass.AUTHZ
            and any(not value for value in auth_fingerprints)
        ):
            return "authz role contexts must contain authentication material"
        populated = [value for value in auth_fingerprints if value]
        if len(set(populated)) != len(populated):
            return "role contexts share the same authentication material"
        return None

    def _repeat(
        self,
        operation_id: str,
        plan: VerificationPlan,
        *,
        template_id: str,
        role: RoleContext,
        phase: Literal["control", "probe"],
        approval_id: str,
        task_id: str | None,
    ) -> tuple[tuple[ObservedResponse, ...], tuple[VerificationObservation, ...], str | None]:
        responses: list[ObservedResponse] = []
        observations: list[VerificationObservation] = []
        oracle = plan.control if phase == "control" else plan.oracle
        for _ in range(2):
            result = self.execution.run_tool(
                operation_id,
                "web.session",
                {
                    "action": "replay",
                    "session_id": plan.session_id,
                    "auth_context": role.name,
                    "template_id": template_id,
                    "template_version": (
                        plan.request_version
                        if phase == "probe" or plan.hypothesis_class is HypothesisClass.AUTHZ
                        else plan.control_version
                    ),
                },
                task_id=task_id,
                approval_id=approval_id,
            )
            action = WebActionResult.model_validate_json(result.stdout)
            pair = self._final_pair(operation_id, result.run.id)
            observations.append(
                VerificationObservation(
                    phase="baseline" if phase == "control" else phase,
                    auth_context=role.name,
                    run_id=result.run.id,
                    traffic_id=pair.id if pair else None,
                    status=pair.status if pair else None,
                    oracle_matched=(
                        oracle.matches(status=pair.status, body=pair.response_body)
                        if pair
                        else False
                    ),
                )
            )
            if (
                result.run.status is not ToolRunStatus.COMPLETED
                or result.run.external_outcome is not ExternalOutcome.OBSERVED
                or action.unknown
                or pair is None
                or pair.truncated
            ):
                reason = (
                    "transport outcome is unobserved"
                    if action.unknown or result.run.external_outcome is not ExternalOutcome.OBSERVED
                    else "response evidence is missing, truncated or failed"
                )
                return (), tuple(observations), reason
            if SecretRedactor.PLACEHOLDER in pair.response_body:
                return (
                    (),
                    tuple(observations),
                    "redacted response prevents stable oracle evaluation",
                )
            if not result.artifact_ids:
                return (), tuple(observations), "run-bound output artifact is missing"
            responses.append(ObservedResponse(result.run.id, pair, result.artifact_ids[0]))
        return tuple(responses), tuple(observations), None

    def _final_pair(self, operation_id: str, run_id: str) -> TrafficPair | None:
        pairs = [
            pair
            for pair in self.traffic.for_operation(operation_id)
            if pair.source_run_id == run_id and pair.status > 0
        ]
        return pairs[-1] if pairs else None

    @staticmethod
    def _refs(
        controls: tuple[ObservedResponse, ...], probes: tuple[ObservedResponse, ...]
    ) -> tuple[EvidenceRef, ...]:
        source = EvidenceRef(kind=EvidenceKind.RUN, id=probes[-1].run_id, role=EvidenceRole.SOURCE)
        reproduction = EvidenceRef(
            kind=EvidenceKind.TRAFFIC,
            id=probes[-1].pair.id,
            role=EvidenceRole.REPRODUCTION,
        )
        control = EvidenceRef(
            kind=EvidenceKind.TRAFFIC,
            id=controls[-1].pair.id,
            role=EvidenceRole.CONTROL,
        )
        excluded = {source.id, reproduction.id, control.id}
        supporting_traffic = [
            EvidenceRef(kind=EvidenceKind.TRAFFIC, id=item.pair.id, role=EvidenceRole.SUPPORTING)
            for item in (*controls, *probes)
            if item.pair.id not in excluded
        ]
        supporting_artifacts = [
            EvidenceRef(
                kind=EvidenceKind.ARTIFACT,
                id=item.artifact_id,
                role=EvidenceRole.SUPPORTING,
            )
            for item in (*controls, *probes)
        ]
        return (source, reproduction, control, *supporting_traffic, *supporting_artifacts)

    def _persistence_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = self.execution.redactor
        if self.execution.vault is not None:
            for value in self.execution.vault.redaction_values(operation_id):
                redactor.register(value)
                redactor.register_json(value)
                redactor.register_url(value)
                redactor.register_sha256(value)
        return redactor

    def _result(
        self,
        operation_id: str,
        plan: VerificationPlan,
        verdict: VerificationVerdict,
        reason: str,
        *,
        refs: tuple[EvidenceRef, ...] = (),
        observations: tuple[VerificationObservation, ...] = (),
    ) -> VerificationResult:
        result = VerificationResult(
            id=f"vrf_{uuid4().hex[:16]}",
            plan_fingerprint=plan.fingerprint,
            hypothesis_class=plan.hypothesis_class,
            verdict=verdict,
            reason=reason,
            evidence_refs=refs,
            observations=observations,
        )
        redacted_plan = redact_json_value(
            plan.model_dump(mode="json"), self._persistence_redactor(operation_id)
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type=f"verification.{verdict.value}",
            payload={
                "verification_id": result.id,
                "plan_fingerprint": plan.fingerprint,
                "hypothesis_class": plan.hypothesis_class.value,
                "verdict": verdict.value,
                "reason": reason,
                "evidence_refs": [ref.model_dump(mode="json") for ref in refs],
                "observations": [item.model_dump(mode="json") for item in observations],
            },
        )
        with self.operations.repository.database.transaction():
            self.replay.add_plan(operation_id, plan.fingerprint, result.id, redacted_plan)
            self.operations.repository.append_event(event)
        return result


__all__ = ["VerificationService"]
