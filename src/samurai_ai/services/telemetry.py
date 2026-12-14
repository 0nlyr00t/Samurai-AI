"""Atomic offline telemetry correlation over immutable attack and artifact evidence."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from uuid import uuid4

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    is_independent_actor,
)
from samurai_ai.domain.execution import SecretRedactor, ToolRunStatus
from samurai_ai.domain.kernel import ArtifactKind
from samurai_ai.domain.killchain import Capability
from samurai_ai.domain.operations import OperationEvent, OperationMode
from samurai_ai.domain.redteam import (
    AttackStepStatus,
    DetectionProofStatus,
    RedTeamModeError,
)
from samurai_ai.domain.telemetry import (
    OFFLINE_PARSER_VERSION,
    DetectionOutcome,
    TelemetryConnectorKind,
    TelemetryImport,
    TelemetryQueryPlan,
    TelemetrySourceAlias,
    decide_detection,
    detection_outcome_id,
    telemetry_alias_id,
    telemetry_plan_id,
)
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.telemetry_artifacts import TelemetryArtifactStore
from samurai_ai.services.telemetry_parser import OfflineTelemetryParser
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.redteam import RedTeamRepository
from samurai_ai.storage.surface import SurfaceRepository
from samurai_ai.storage.telemetry import TelemetryRepository


class TelemetryError(ValueError):
    pass


class TelemetryService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        redteam: RedTeamRepository,
        telemetry: TelemetryRepository,
        *,
        vault: VaultService | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.redteam = redteam
        self.telemetry = telemetry
        self.vault = vault
        self.runs = ToolRunRepository(operations.repository.database)
        self.surfaces = SurfaceRepository(operations.repository.database)
        self.evidence = EvidenceResolver(operations, kernel, runs=self.runs)
        self.killchain = KillchainService(operations, kernel)
        self.artifacts = TelemetryArtifactStore(kernel)
        self.parser = OfflineTelemetryParser()

    def create_plan(
        self,
        operation_id: str,
        step_id: str,
        attack_run_id: str,
        *,
        technique_id: str,
        expected_event_types: tuple[str, ...],
        window_start: datetime,
        window_end: datetime,
        correlation: dict[str, str],
        attack_evidence_refs: tuple[EvidenceRef, ...] = (),
        capability_id: str | None = None,
    ) -> TelemetryQueryPlan:
        with self.operations.repository.database.transaction():
            operation = self.operations.get(operation_id)
            if operation.mode is not OperationMode.RED_TEAM:
                raise RedTeamModeError("telemetry plans require a red-team operation")
            step = self.redteam.get_step(step_id)
            if step is None or step.operation_id != operation_id:
                raise TelemetryError("attack step is missing or foreign")
            if step.status is not AttackStepStatus.EXECUTED:
                raise TelemetryError("telemetry plan requires an executed attack step")
            if step.technique_id != technique_id:
                raise TelemetryError("telemetry technique does not match the attack step")
            run = self.runs.get_run(attack_run_id)
            if run is None or run.operation_id != operation_id:
                raise TelemetryError("attack run is missing or foreign")
            if run.status is not ToolRunStatus.COMPLETED:
                raise TelemetryError("telemetry plan requires a completed observed attack run")
            if step.intent_id is not None and run.intent_id != step.intent_id:
                raise TelemetryError("attack run and step hypothesis links do not match")
            refs = tuple(dict.fromkeys(attack_evidence_refs))
            if refs:
                self._resolve_attack_proof(operation_id, attack_run_id, refs)
            if capability_id is not None:
                self._resolve_capability(operation_id, attack_run_id, capability_id)
            redactor = self._build_redactor(operation_id)
            redacted_correlation = {
                key: redactor.redact(value).text for key, value in correlation.items()
            }
            correlation_digests = {
                key: hashlib.sha256(value.encode("utf-8")).hexdigest()
                for key, value in correlation.items()
            }
            draft = TelemetryQueryPlan(
                id="",
                operation_id=operation_id,
                step_id=step_id,
                attack_run_id=attack_run_id,
                capability_id=capability_id,
                attack_evidence_refs=refs,
                technique_id=technique_id,
                expected_event_types=expected_event_types,
                window_start=window_start,
                window_end=window_end,
                correlation=redacted_correlation,
                correlation_digests=correlation_digests,
            )
            plan = draft.model_copy(update={"id": telemetry_plan_id(draft)})
            existing = self.telemetry.get_plan(operation_id, plan.id)
            if existing is not None:
                return existing
            self.telemetry.add_plan(plan)
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="telemetry.plan.created",
                    payload={
                        "plan_id": plan.id,
                        "step_id": step_id,
                        "attack_run_id": attack_run_id,
                        "capability_id": capability_id,
                        "connector": plan.connector.value,
                        "version": plan.version,
                    },
                )
            )
            return plan

    def correlate(
        self, operation_id: str, plan_id: str, source_artifact_id: str
    ) -> DetectionOutcome:
        with self.operations.repository.database.transaction():
            plan = self.telemetry.get_plan(operation_id, plan_id)
            if plan is None or plan.connector is not TelemetryConnectorKind.OFFLINE_JSON:
                raise TelemetryError("offline telemetry plan is unavailable")
            run = self.runs.get_run(plan.attack_run_id)
            if run is None or run.operation_id != operation_id:
                raise TelemetryError("attack run is missing or foreign")
            if run.status is not ToolRunStatus.COMPLETED:
                raise TelemetryError("attack run is not a completed observed action")
            planned_step = self.redteam.get_step(plan.step_id)
            if planned_step is None or planned_step.operation_id != operation_id:
                raise TelemetryError("attack step is missing or foreign")
            if planned_step.status is not AttackStepStatus.EXECUTED:
                raise TelemetryError("attack step is no longer executed")
            if planned_step.technique_id != plan.technique_id:
                raise TelemetryError("attack step technique no longer matches the plan")
            if planned_step.intent_id is not None and run.intent_id != planned_step.intent_id:
                raise TelemetryError("attack run and step hypothesis links do not match")
            source_ref = EvidenceRef(
                kind=EvidenceKind.ARTIFACT,
                id=source_artifact_id,
                role=EvidenceRole.SUPPORTING,
            )
            self.evidence.resolve(source_ref, operation_id=operation_id, positive=True)
            invalidated = self.surfaces.invalidations(operation_id)
            document = self.artifacts.read(operation_id, source_artifact_id)
            parsed = self.parser.parse(
                plan,
                document.artifact,
                document.data,
                oversized=document.oversized,
                invalidated=source_artifact_id in invalidated,
                redactor=self._build_redactor(operation_id),
            )
            existing = self.telemetry.get_outcome(
                operation_id, detection_outcome_id(plan.id, parsed.imported.id)
            )
            if existing is not None:
                self._record_source_alias(plan, parsed.imported, source_artifact_id)
                return existing
            action_proven = self._action_is_proven(plan, invalidated)
            verdict, reason = decide_detection(
                parsed.imported,
                action_proven=action_proven,
                matched_event_ids=parsed.matched_event_ids,
            )
            outcome_id = detection_outcome_id(plan.id, parsed.imported.id)
            result_artifact_id = f"art_{uuid4().hex[:20]}"
            outcome = DetectionOutcome(
                id=outcome_id,
                operation_id=operation_id,
                plan_id=plan.id,
                import_id=parsed.imported.id,
                step_id=plan.step_id,
                attack_run_id=plan.attack_run_id,
                capability_id=plan.capability_id,
                verdict=verdict,
                reason=reason,
                action_proven=action_proven,
                attack_evidence_refs=plan.attack_evidence_refs,
                telemetry_evidence_refs=(
                    source_ref,
                    EvidenceRef(
                        kind=EvidenceKind.ARTIFACT,
                        id=result_artifact_id,
                        role=EvidenceRole.REPRODUCTION,
                    ),
                ),
                result_artifact_id=result_artifact_id,
                matched_event_ids=parsed.matched_event_ids,
            )
            result_payload = {
                "contract_version": plan.version,
                "parser_version": OFFLINE_PARSER_VERSION,
                "plan": plan.model_dump(mode="json"),
                "import": parsed.imported.model_dump(mode="json"),
                "outcome": outcome.model_dump(mode="json"),
                "evidence_refs": [
                    ref.model_dump(mode="json") for ref in outcome.evidence_refs
                ],
            }
            result_json = json.dumps(
                redact_json_value(result_payload, self._build_redactor(operation_id)),
                ensure_ascii=False,
                indent=2,
                sort_keys=True,
            )
            self.kernel.register_artifact(
                operation_id,
                ArtifactKind.FILE,
                result_json,
                summary="Sanitized telemetry detection outcome",
                created_by="telemetry.offline",
                extension="json",
                artifact_id=result_artifact_id,
                metadata={
                    "telemetry_outcome_id": outcome.id,
                    "telemetry_plan_id": plan.id,
                    "parser_version": OFFLINE_PARSER_VERSION,
                },
            )
            self.telemetry.record(parsed.imported, outcome)
            self._record_source_alias(plan, parsed.imported, source_artifact_id)
            step = self.redteam.get_step(plan.step_id)
            if step is None or step.operation_id != operation_id:
                raise TelemetryError("attack step disappeared or is foreign")
            if (
                step.detection_outcome_id != outcome.id
                and step.detection_proof_status is not DetectionProofStatus.VERIFIED
            ):
                expected_version = step.version
                step.apply_detection_outcome(
                    outcome.id, outcome.verdict, outcome.result_artifact_id
                )
                self.redteam.update_step(
                    step,
                    expected_version,
                    OperationEvent(
                        operation_id=operation_id,
                        event_type="attack-step.detection",
                        payload={
                            "step_id": step.id,
                            "detection": outcome.verdict.value,
                            "detection_proof_status": "verified",
                            "detection_outcome_id": outcome.id,
                            "result_artifact_id": outcome.result_artifact_id,
                        },
                    ),
                )
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="telemetry.outcome.recorded",
                    payload={
                        "outcome_id": outcome.id,
                        "plan_id": plan.id,
                        "import_id": parsed.imported.id,
                        "step_id": plan.step_id,
                        "attack_run_id": plan.attack_run_id,
                        "verdict": verdict.value,
                        "reason": reason.value,
                        "result_artifact_id": result_artifact_id,
                    },
                )
            )
            return outcome

    def _record_source_alias(
        self,
        plan: TelemetryQueryPlan,
        imported: TelemetryImport,
        source_artifact_id: str,
    ) -> None:
        alias = TelemetrySourceAlias(
            id=telemetry_alias_id(plan.id, imported.id, source_artifact_id),
            operation_id=plan.operation_id,
            plan_id=plan.id,
            import_id=imported.id,
            source_artifact_id=source_artifact_id,
            source_sha256=imported.source_sha256,
            event_set_sha256=imported.event_set_sha256,
            parser_version=imported.parser_version,
        )
        if not self.telemetry.add_alias(alias):
            return
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=plan.operation_id,
                event_type="telemetry.source.aliased",
                payload={
                    "alias_id": alias.id,
                    "plan_id": plan.id,
                    "import_id": imported.id,
                    "source_artifact_id": source_artifact_id,
                    "source_sha256": imported.source_sha256,
                },
            )
        )

    def get_outcome(self, operation_id: str, outcome_id: str) -> DetectionOutcome:
        outcome = self.telemetry.get_outcome(operation_id, outcome_id)
        if outcome is None:
            raise TelemetryError("detection outcome is unavailable")
        return outcome

    def outcomes(self, operation_id: str) -> tuple[DetectionOutcome, ...]:
        self.operations.get(operation_id)
        return self.telemetry.outcomes(operation_id)

    def _resolve_attack_proof(
        self, operation_id: str, attack_run_id: str, refs: tuple[EvidenceRef, ...]
    ) -> None:
        if not any(
            ref.kind is EvidenceKind.RUN
            and ref.role is EvidenceRole.SOURCE
            and ref.id == attack_run_id
            for ref in refs
        ):
            raise TelemetryError("attack proof must name the planned run as SOURCE")
        try:
            self.evidence.resolve_source_reproduction(
                refs, operation_id=operation_id, positive=True
            )
        except EvidenceResolutionError as exc:
            raise TelemetryError("attack evidence is invalid") from exc

    def _resolve_capability(
        self, operation_id: str, attack_run_id: str, capability_id: str
    ) -> Capability:
        capability = next(
            (
                item
                for item in self.killchain.achievements(operation_id)
                if item.id == capability_id
            ),
            None,
        )
        if capability is None or not is_independent_actor(capability.created_by):
            raise TelemetryError("attack capability is missing or not independent")
        self._resolve_attack_proof(
            operation_id, attack_run_id, capability.evidence_refs
        )
        return capability

    def _action_is_proven(
        self, plan: TelemetryQueryPlan, invalidated: frozenset[str]
    ) -> bool:
        if not plan.attack_evidence_refs:
            return False
        if any(ref.id in invalidated for ref in plan.attack_evidence_refs):
            return False
        try:
            self._resolve_attack_proof(
                plan.operation_id, plan.attack_run_id, plan.attack_evidence_refs
            )
            if plan.capability_id is not None:
                capability = self._resolve_capability(
                    plan.operation_id, plan.attack_run_id, plan.capability_id
                )
                if any(ref.id in invalidated for ref in capability.evidence_refs):
                    return False
        except TelemetryError:
            return False
        return True

    def _build_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = SecretRedactor()
        if self.vault is not None:
            for metadata in self.vault.list_metadata(operation_id):
                redactor.register(self.vault.get(metadata.name, metadata.operation_id))
        return redactor


__all__ = ["TelemetryError", "TelemetryService"]
