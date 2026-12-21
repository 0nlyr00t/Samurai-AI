"""Execute safe verification plans through governed WebSession tool runs."""

from __future__ import annotations

from collections.abc import Callable
from typing import Literal
from uuid import uuid4

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
)
from samurai_ai.domain.execution import (
    ExternalOutcome,
    SecretRedactor,
    ToolExecutionError,
    ToolRunStatus,
)
from samurai_ai.domain.kernel import ArtifactError, Finding
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.traffic import TrafficPair
from samurai_ai.domain.verification import (
    HypothesisClass,
    RoleContext,
    VerificationArtifactEvidence,
    VerificationContextEvidence,
    VerificationEvidence,
    VerificationObservation,
    VerificationPlan,
    VerificationResult,
    VerificationRunEvidence,
    VerificationTemplateEvidence,
    VerificationTrafficEvidence,
    VerificationVerdict,
)
from samurai_ai.domain.web import RequestTemplate, WebActionResult, request_template_is_redacted
from samurai_ai.services.evidence import EvidenceBinder, EvidenceResolver
from samurai_ai.services.execution import ToolExecutionService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.verifiers import (
    GovernedReplayVerifier,
    ObservedResponse,
    verifier_for,
)
from samurai_ai.storage.replay import ReplayRepository
from samurai_ai.storage.traffic import TrafficRepository

MAX_EVIDENCE_ITEMS = 8
MAX_EVIDENCE_TEXT = 2000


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

    def evidence(self, operation_id: str, finding_id: str) -> VerificationEvidence:
        """Collect bounded saved refs for a separate verification run."""
        self.operations.get(operation_id)
        kernel = self.execution.kernel
        finding = kernel.kernel.get_finding(finding_id)
        if finding is None or finding.operation_id != operation_id:
            raise EvidenceResolutionError(f"finding {finding_id} not found in this operation")
        redactor = self._persistence_redactor(operation_id)
        run_ids = list(finding.proposing_run_ids)
        artifacts: list[VerificationArtifactEvidence] = []
        for artifact_id in finding.evidence_ids[:MAX_EVIDENCE_ITEMS]:
            artifact = kernel.kernel.get_artifact(artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                continue
            if artifact.source_run_id and artifact.source_run_id not in run_ids:
                run_ids.append(artifact.source_run_id)
            content = ""
            try:
                _record, data = kernel.read_artifact(
                    operation_id, artifact_id, max_bytes=MAX_EVIDENCE_TEXT * 4
                )
                content = self._bounded(data.decode("utf-8", errors="replace"))
            except ArtifactError:
                content = ""
            artifacts.append(
                VerificationArtifactEvidence(
                    artifact_id=artifact.id,
                    kind=artifact.kind.value,
                    source_run_id=artifact.source_run_id,
                    sha256=artifact.sha256,
                    summary=artifact.summary[:500],
                    content=content,
                )
            )
        bound_ids = {binding.traffic_id for binding in self.traffic.bindings(finding_id)}
        pairs = [
            pair
            for pair in self.traffic.for_operation(operation_id)
            if pair.id in bound_ids
            or (pair.source_run_id is not None and pair.source_run_id in run_ids)
        ]
        for pair in pairs[:MAX_EVIDENCE_ITEMS]:
            if pair.source_run_id and pair.source_run_id not in run_ids:
                run_ids.append(pair.source_run_id)
        runs: list[VerificationRunEvidence] = []
        for run_id in run_ids[:MAX_EVIDENCE_ITEMS]:
            run = self.execution.runs.get_run(run_id)
            if run is None or run.operation_id != operation_id:
                continue
            parameters = redact_json_value(run.parameters, redactor)
            bounded = self._bounded_json(parameters) if isinstance(parameters, dict) else {}
            runs.append(
                VerificationRunEvidence(
                    run_id=run.id,
                    tool_id=run.tool_id,
                    tool_version=run.tool_version,
                    status=run.status.value,
                    task_id=run.task_id,
                    intent_id=run.intent_id,
                    parameters=bounded if isinstance(bounded, dict) else {},
                    exit_code=run.exit_code,
                )
            )
        traffic = tuple(
            VerificationTrafficEvidence(
                traffic_id=pair.id,
                source_run_id=pair.source_run_id,
                method=pair.method,
                url=pair.url,
                status=pair.status,
                request_body=self._bounded(pair.request_body),
                response_body=self._bounded(pair.response_body),
                truncated=pair.truncated,
            )
            for pair in pairs[:MAX_EVIDENCE_ITEMS]
        )
        templates: dict[tuple[str, str, int], VerificationTemplateEvidence] = {}
        session_ids: list[str] = []

        def remember_template(
            session_id: str,
            template: RequestTemplate,
            source_run_id: str | None,
        ) -> None:
            key = (session_id, template.id, template.version)
            if key in templates:
                return
            templates[key] = VerificationTemplateEvidence(
                session_id=session_id,
                source_run_id=source_run_id,
                template_id=template.id,
                version=template.version,
                method=template.method,
                url=template.url,
                has_body=bool(template.body),
                redacted=request_template_is_redacted(template),
                headers=dict(template.headers),
            )

        for evidence_run in runs:
            record = self.replay.template_for_run(operation_id, evidence_run.run_id)
            if record is not None:
                remember_template(record.session_id, record.template, evidence_run.run_id)
            session_id = str(evidence_run.parameters.get("session_id") or "")
            if session_id and session_id not in session_ids:
                session_ids.append(session_id)
        contexts: list[VerificationContextEvidence] = []
        for session_key, _template_id, _version in list(templates)[:MAX_EVIDENCE_ITEMS]:
            if session_key not in session_ids:
                session_ids.append(session_key)
        for session_id in session_ids[:MAX_EVIDENCE_ITEMS]:
            try:
                live_contexts = self.execution.web_sessions.contexts(operation_id, session_id)
                live_templates = self.execution.web_sessions.templates(operation_id, session_id)
            except ToolExecutionError:
                continue
            for name, identity_id in live_contexts[:MAX_EVIDENCE_ITEMS]:
                contexts.append(
                    VerificationContextEvidence(
                        session_id=session_id,
                        auth_context=name,
                        identity_id=identity_id,
                    )
                )
            for template in live_templates:
                remember_template(session_id, template, None)
        summary = redactor.redact(finding.summary).text[:4000]
        return VerificationEvidence(
            finding_id=finding.id,
            title=finding.title,
            summary=summary,
            severity=finding.severity.value,
            status=finding.status.value,
            proposed_by=finding.proposed_by,
            asset=finding.asset,
            parameter=finding.parameter,
            root_cause=finding.root_cause,
            proposing_run_ids=tuple(finding.proposing_run_ids),
            runs=tuple(runs),
            artifacts=tuple(artifacts),
            traffic=traffic,
            templates=tuple(list(templates.values())[:MAX_EVIDENCE_ITEMS]),
            contexts=tuple(contexts[:MAX_EVIDENCE_ITEMS]),
        )

    @staticmethod
    def preflight(evidence: VerificationEvidence) -> str | None:
        """Reject obviously unreplayable evidence before paying for an LLM call."""
        replayable = [
            template
            for template in evidence.templates
            if template.method.upper() in {"GET", "HEAD"}
            and not template.has_body
            and not template.redacted
        ]
        if not replayable:
            return (
                "no saved read-only GET/HEAD request template is available; "
                "operator handoff required"
            )
        identities = {
            context.identity_id
            for context in evidence.contexts
            if context.identity_id
        }
        if not identities:
            return (
                "no saved role identity is available for replay; "
                "operator handoff required"
            )
        return None

    def apply(
        self,
        operation_id: str,
        finding_id: str,
        result: VerificationResult,
        *,
        note: str = "verification",
    ) -> Finding:
        """Route reproduced/refuted verdicts through the existing strict paths."""
        kernel = self.execution.kernel
        finding = kernel.kernel.get_finding(finding_id)
        if finding is None or finding.operation_id != operation_id:
            raise EvidenceResolutionError(f"finding {finding_id} not found in this operation")
        resolver = EvidenceResolver(self.operations, kernel, traffic=self.traffic)
        binder = EvidenceBinder(self.operations, kernel, resolver)
        database = self.operations.repository.database
        if result.verdict is VerificationVerdict.REPRODUCED:
            proof = result.finding_proof()
            if proof.source.id in finding.proposing_run_ids:
                raise EvidenceResolutionError(
                    "reproduced verification must use a run distinct from proposal"
                )
            with database.transaction():
                resolver.resolve_many(
                    result.evidence_refs, operation_id=operation_id, positive=True
                )
                binder.bind(finding, result.evidence_refs, note=note)
                return kernel.validate_finding(
                    finding_id,
                    proof=proof,
                    verifier=f"verifier:{proof.source.id}",
                )
        if result.verdict is VerificationVerdict.REFUTED:
            run_id = result.verification_run_id()
            if not run_id or run_id in finding.proposing_run_ids:
                raise EvidenceResolutionError(
                    "refuted verification needs a distinct source run"
                )
            if not result.evidence_refs:
                raise EvidenceResolutionError("refuted verification carries no evidence refs")
            with database.transaction():
                resolver.resolve_many(
                    result.evidence_refs, operation_id=operation_id, positive=False
                )
                # Refutation replay neither attaches artifacts nor consumes the
                # finite traffic-binding quota: repeated refute/reopen cycles
                # must remain possible and never infer negative replay as proof.
                return kernel.mark_false_positive(
                    finding_id, verifier=f"verifier:{run_id}"
                )
        return finding

    @staticmethod
    def _bounded(text: str) -> str:
        return text[:MAX_EVIDENCE_TEXT]

    @classmethod
    def _bounded_json(cls, value: object, depth: int = 0) -> object:
        if isinstance(value, str):
            return value[:MAX_EVIDENCE_TEXT]
        if value is None or isinstance(value, (int, float, bool)):
            return value
        if depth >= 3:
            return cls._bounded(str(value))
        if isinstance(value, dict):
            return {
                str(key)[:128]: cls._bounded_json(item, depth + 1)
                for key, item in list(value.items())[:32]
            }
        if isinstance(value, (list, tuple)):
            return [cls._bounded_json(item, depth + 1) for item in list(value)[:32]]
        return cls._bounded(str(value))

    def verify(
        self,
        operation_id: str,
        plan: VerificationPlan,
        *,
        approval_id: str | None = None,
        task_id: str | None = None,
        intent_id: str | None = None,
        approval_resolver: Callable[[str], bool] | None = None,
    ) -> VerificationResult:
        self.operations.get(operation_id)
        try:
            verifier = verifier_for(plan.hypothesis_class)
        except ValueError:
            # An unsupported class still gets governed replay with stable
            # control/probe repeats; it is never an automatic success.
            verifier = GovernedReplayVerifier()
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
            intent_id=intent_id,
            approval_resolver=approval_resolver,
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
            intent_id=intent_id,
            approval_resolver=approval_resolver,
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
        approval_id: str | None,
        task_id: str | None,
        intent_id: str | None = None,
        approval_resolver: Callable[[str], bool] | None = None,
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
                intent_id=intent_id,
                approval_id=approval_id,
                approval_resolver=approval_resolver,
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
