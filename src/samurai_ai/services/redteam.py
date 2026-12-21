from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import (
    ArtifactKind,
    Finding,
    FindingStatus,
    OperationPlan,
    RiskClass,
)
from samurai_ai.domain.operations import (
    Operation,
    OperationEvent,
    OperationMode,
    OperationStatus,
)
from samurai_ai.domain.redteam import (
    ROE_APPROVAL_ACTION,
    AttackPathError,
    AttackStep,
    AttackStepNotFoundError,
    AttackStepStatus,
    Checkpoint,
    CheckpointNotFoundError,
    CheckpointStatus,
    Debrief,
    DebriefNotFoundError,
    DebriefStateError,
    DetectionProofStatus,
    DetectionStatus,
    RedTeamModeError,
    RoeDocument,
    RoeExistsError,
    RoeNotFoundError,
    red_team_template,
)
from samurai_ai.domain.reports import (
    ManifestFile,
    ReportFormat,
    ReportManifest,
    ReportStateError,
)
from samurai_ai.domain.telemetry import DetectionReason
from samurai_ai.execution.pdf import PdfPrinter
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.report_exports import ReportExportService
from samurai_ai.services.reporting import ReportComposer
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.playbooks import PlaybookRepository
from samurai_ai.storage.redteam import RedTeamRepository
from samurai_ai.storage.reports import ReportRepository
from samurai_ai.storage.telemetry import TelemetryRepository

_ALLOWED_DEBRIEF_STATUSES = (OperationStatus.VERIFICATION, OperationStatus.REPORTING)

StepAction = Literal["start", "complete", "block", "skip"]


class RedTeamSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    steps_planned: int
    steps_executing: int
    steps_executed: int
    steps_blocked: int
    steps_skipped: int
    detections_detected: int
    detections_missed: int
    detections_not_observed: int = 0
    detections_inconclusive: int = 0
    detections_legacy: int = 0
    checkpoints_reached: int
    checkpoints_total: int
    debriefs: int


def _report_operation(operation: object) -> dict[str, Any]:
    """Stable operation metadata: lifecycle status/version/timestamps are noise."""
    data: dict[str, Any] = dict(operation.model_dump(mode="json"))  # type: ignore[attr-defined]
    for key in ("status", "version", "updated_at", "created_at"):
        data.pop(key, None)
    return data


class RedTeamService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        redteam: RedTeamRepository,
        vault: VaultService | None = None,
        telemetry: TelemetryRepository | None = None,
        pdf: PdfPrinter | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.redteam = redteam
        self.vault = vault
        self.telemetry = telemetry or TelemetryRepository(redteam.database)
        self._pdf = pdf

    @property
    def pdf(self) -> PdfPrinter:
        if self._pdf is None:
            self._pdf = PdfPrinter()
        return self._pdf

    @property
    def debrief_root(self) -> Path:
        return self.redteam.database.path.parent / "reports"

    def init_red_team(
        self,
        operation_id: str,
        threat_profile: str,
        objectives: tuple[str, ...],
        constraints: str = "",
        success_criteria: str = "",
    ) -> OperationPlan:
        operation = self.operations.get(operation_id)
        if operation.mode is not OperationMode.RED_TEAM:
            raise RedTeamModeError(
                f"operation {operation_id} is in {operation.mode.value} mode, "
                "not red-team"
            )
        if self.redteam.get_roe(operation_id) is not None:
            raise RoeExistsError(
                f"operation {operation_id} already has an ROE; "
                "playbook init is one-shot"
            )
        roe = RoeDocument(
            operation_id=operation_id,
            threat_profile=threat_profile,
            objectives=objectives,
            constraints=constraints,
            success_criteria=success_criteria,
        )
        roe_event = OperationEvent(
            operation_id=operation_id,
            event_type="roe.set",
            payload={
                "playbook": "red-team",
                "threat_profile": roe.threat_profile,
                "objectives": list(roe.objectives),
            },
        )
        self.redteam.save_roe(roe, None, roe_event)
        template = red_team_template()
        plan = self.kernel.create_plan(
            operation_id, template.title, template.tasks, template.gates
        )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.NOTE,
            roe.describe(),
            summary="Rules of engagement",
            requirement="roe",
            task_id="path-planning",
            gate_id="roe-approved",
            created_by="operator",
        )
        self.kernel.request_approval(
            operation_id,
            ROE_APPROVAL_ACTION,
            RiskClass.R3,
            reason=f"threat profile: {roe.threat_profile}",
            requested_by="operator",
        )
        return plan

    def get_roe(self, operation_id: str) -> RoeDocument:
        self.operations.get(operation_id)
        roe = self.redteam.get_roe(operation_id)
        if roe is None:
            raise RoeNotFoundError(
                f"operation {operation_id} has no ROE; run roe init first"
            )
        return roe

    def add_step(
        self,
        operation_id: str,
        name: str,
        technique_id: str,
        expected_telemetry: str = "",
        detection_criteria: str = "",
        depends_on: tuple[str, ...] = (),
        notes: str = "",
        tactic: str | None = None,
    ) -> AttackStep:
        self.operations.get(operation_id)
        existing = {step.id for step in self.redteam.list_steps(operation_id)}
        unknown = [dependency for dependency in depends_on if dependency not in existing]
        if unknown:
            raise AttackPathError(
                f"attack step dependencies not found: {', '.join(unknown)}"
            )
        step = AttackStep(
            operation_id=operation_id,
            name=name,
            technique_id=technique_id,
            tactic=tactic,
            expected_telemetry=expected_telemetry,
            detection_criteria=detection_criteria,
            depends_on=depends_on,
            notes=notes,
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="attack-step.added",
            payload={
                "step_id": step.id,
                "name": name,
                "technique_id": technique_id,
                "depends_on": list(step.depends_on),
            },
        )
        self.redteam.add_step(step, event)
        return step

    def link_step(
        self, step_id: str, intent_id: str, graph: GraphService
    ) -> AttackStep:
        step = self.redteam.get_step(step_id)
        if step is None:
            raise AttackStepNotFoundError(f"attack step {step_id} not found")
        intent = graph.get(intent_id)
        if intent.operation_id != step.operation_id or intent.kind is not NodeKind.INTENT:
            raise AttackPathError("attack step link needs an intent in the same operation")
        expected_version = step.version
        step.link_intent(intent.id)
        self.redteam.update_step(
            step,
            expected_version,
            OperationEvent(
                operation_id=step.operation_id,
                event_type="attack-step.linked",
                payload={"step_id": step.id, "intent_id": intent.id},
            ),
        )
        return step

    def projection_issues(self, operation_id: str, graph: GraphService) -> tuple[str, ...]:
        issues: list[str] = []
        for step in self.redteam.list_steps(operation_id):
            if step.intent_id is None:
                continue
            label = f"{step.id}:"
            try:
                intent = graph.get(step.intent_id)
            except Exception:
                issues.append(label + "missing-intent")
                continue
            if intent.operation_id != operation_id or intent.kind is not NodeKind.INTENT:
                issues.append(label + "foreign-intent")
                continue
            allowed = {
                AttackStepStatus.PLANNED: {NodeState.OPEN},
                AttackStepStatus.EXECUTING: {NodeState.RUNNING, NodeState.PAUSED},
                AttackStepStatus.EXECUTED: {NodeState.DONE},
                AttackStepStatus.BLOCKED: {NodeState.BLOCKED, NodeState.EXHAUSTED},
                AttackStepStatus.SKIPPED: {NodeState.DELETED},
            }[step.status]
            if intent.state not in allowed:
                issues.append(f"{label}{step.status.value}!={intent.state.value}")
        return tuple(issues)

    def update_step(
        self, step_id: str, action: StepAction, notes: str = ""
    ) -> AttackStep:
        step = self.redteam.get_step(step_id)
        if step is None:
            raise AttackStepNotFoundError(f"attack step {step_id} not found")
        self.operations.get(step.operation_id)
        expected_version = step.version
        if action == "start":
            step.begin_execution()
            suffix = "executing"
        elif action == "complete":
            step.complete(notes)
            suffix = "executed"
        elif action == "block":
            step.block(notes)
            suffix = "blocked"
        else:
            step.skip(notes)
            suffix = "skipped"
        event = OperationEvent(
            operation_id=step.operation_id,
            event_type=f"attack-step.{suffix}",
            payload={"step_id": step.id, "notes": notes},
        )
        self.redteam.update_step(step, expected_version, event)
        return step

    def record_detection(
        self, step_id: str, status: DetectionStatus, notes: str = ""
    ) -> AttackStep:
        step = self.redteam.get_step(step_id)
        if step is None:
            raise AttackStepNotFoundError(f"attack step {step_id} not found")
        self.operations.get(step.operation_id)
        expected_version = step.version
        step.record_detection(status, notes)
        event = OperationEvent(
            operation_id=step.operation_id,
            event_type="attack-step.detection",
            payload={"step_id": step.id, "detection": status.value, "notes": notes},
        )
        self.redteam.update_step(step, expected_version, event)
        return step

    def attach_step_evidence(self, step_id: str, artifact_id: str) -> AttackStep:
        step = self.redteam.get_step(step_id)
        if step is None:
            raise AttackStepNotFoundError(f"attack step {step_id} not found")
        artifact = self.kernel.kernel.get_artifact(artifact_id)
        if artifact is None or artifact.operation_id != step.operation_id:
            raise AttackPathError(
                f"evidence artifact {artifact_id} not found "
                f"in operation {step.operation_id}"
            )
        expected_version = step.version
        step.attach_evidence(artifact_id)
        event = OperationEvent(
            operation_id=step.operation_id,
            event_type="attack-step.evidence",
            payload={"step_id": step.id, "artifact_id": artifact_id},
        )
        self.redteam.update_step(step, expected_version, event)
        return step

    def list_steps(
        self, operation_id: str, status: AttackStepStatus | None = None
    ) -> list[AttackStep]:
        self.operations.get(operation_id)
        steps = self.redteam.list_steps(operation_id)
        if status is None:
            return steps
        return [step for step in steps if step.status is status]

    def add_checkpoint(
        self, operation_id: str, name: str, criterion: str = ""
    ) -> Checkpoint:
        self.operations.get(operation_id)
        checkpoint = Checkpoint(
            operation_id=operation_id, name=name, criterion=criterion
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="checkpoint.added",
            payload={"checkpoint_id": checkpoint.id, "name": name},
        )
        self.redteam.add_checkpoint(checkpoint, event)
        return checkpoint

    def reach_checkpoint(self, checkpoint_id: str, notes: str = "") -> Checkpoint:
        checkpoint = self.redteam.get_checkpoint(checkpoint_id)
        if checkpoint is None:
            raise CheckpointNotFoundError(f"checkpoint {checkpoint_id} not found")
        self.operations.get(checkpoint.operation_id)
        expected_version = checkpoint.version
        checkpoint.reach(notes)
        event = OperationEvent(
            operation_id=checkpoint.operation_id,
            event_type="checkpoint.reached",
            payload={"checkpoint_id": checkpoint.id, "notes": notes},
        )
        self.redteam.update_checkpoint(checkpoint, expected_version, event)
        return checkpoint

    def list_checkpoints(self, operation_id: str) -> list[Checkpoint]:
        self.operations.get(operation_id)
        return self.redteam.list_checkpoints(operation_id)

    def attack_path(self, operation_id: str) -> str:
        operation = self.operations.get(operation_id)
        steps = self._topological_steps(operation_id)
        lines = [f"# Attack Path: {operation.name}", ""]
        if not steps:
            lines.append("(no attack steps planned)")
        for index, step in enumerate(steps, start=1):
            lines.append(
                f"{index}. [{step.status.value}] {step.name} "
                f"({step.technique_id}) — detection: {step.detection.value}"
            )
            if step.depends_on:
                lines.append(f"   depends on: {', '.join(step.depends_on)}")
            if step.expected_telemetry:
                lines.append(f"   expected telemetry: {step.expected_telemetry}")
        lines.append("")
        return "\n".join(lines)

    def summary(self, operation_id: str) -> RedTeamSummary:
        self.operations.get(operation_id)
        steps = self.redteam.list_steps(operation_id)
        checkpoints = self.redteam.list_checkpoints(operation_id)

        def steps_in(status: AttackStepStatus) -> int:
            return sum(1 for step in steps if step.status is status)

        outcomes = self.telemetry.outcomes(operation_id)
        projected_ids = {
            step.detection_outcome_id for step in steps if step.detection_outcome_id
        }
        projected = [outcome for outcome in outcomes if outcome.id in projected_ids]
        legacy = [
            step
            for step in steps
            if step.detection is not DetectionStatus.PENDING
            and step.detection_proof_status is not DetectionProofStatus.VERIFIED
        ]

        return RedTeamSummary(
            operation_id=operation_id,
            steps_planned=steps_in(AttackStepStatus.PLANNED),
            steps_executing=steps_in(AttackStepStatus.EXECUTING),
            steps_executed=steps_in(AttackStepStatus.EXECUTED),
            steps_blocked=steps_in(AttackStepStatus.BLOCKED),
            steps_skipped=steps_in(AttackStepStatus.SKIPPED),
            detections_detected=sum(
                1 for outcome in projected if outcome.verdict is DetectionStatus.DETECTED
            ),
            detections_missed=sum(
                1 for outcome in projected if outcome.verdict is DetectionStatus.MISSED
            ),
            detections_not_observed=sum(
                1
                for outcome in projected
                if outcome.verdict is DetectionStatus.NOT_OBSERVED
            ),
            detections_inconclusive=sum(
                1
                for outcome in projected
                if outcome.verdict is DetectionStatus.INCONCLUSIVE
            ),
            detections_legacy=len(legacy),
            checkpoints_reached=sum(
                1 for item in checkpoints if item.status is CheckpointStatus.REACHED
            ),
            checkpoints_total=len(checkpoints),
            debriefs=len(self.redteam.list_debriefs(operation_id)),
        )

    def reporting_sections(self, operation_id: str) -> dict[str, Any]:
        operation = self.operations.get(operation_id)
        roe = self.get_roe(operation_id)
        steps = self._topological_steps(operation_id)
        checkpoints = self.redteam.list_checkpoints(operation_id)
        findings = self.kernel.kernel.list_findings(
            operation_id, status=FindingStatus.VALIDATED
        )
        accepted = {
            chain.finding_id
            for chain in self._composer().compose(operation_id).chains
        }
        findings = [finding for finding in findings if finding.id in accepted]
        outcomes = self._detection_outcomes(operation_id)
        open_gaps = tuple(self._open_gaps(steps, outcomes))
        projected_ids = {
            step.detection_outcome_id for step in steps if step.detection_outcome_id
        }
        projected = [item for item in outcomes if item["id"] in projected_ids]
        efficacy = {
            status.value: sum(1 for item in projected if item["verdict"] == status.value)
            for status in (
                DetectionStatus.DETECTED,
                DetectionStatus.MISSED,
                DetectionStatus.NOT_OBSERVED,
                DetectionStatus.INCONCLUSIVE,
            )
        }
        replay_refs = tuple(
            dict.fromkeys(
                (
                    *(
                        EvidenceRef(
                            kind=EvidenceKind.ARTIFACT,
                            id=artifact_id,
                            role=EvidenceRole.SUPPORTING,
                        )
                        for step in steps
                        for artifact_id in step.evidence_ids
                    ),
                    *(
                        EvidenceRef.model_validate(ref)
                        for outcome in outcomes
                        for ref in outcome["evidence_refs"]
                    ),
                )
            )
        )
        replay_steps, replay_unresolved = self._composer().replay_projection(
            operation_id, replay_refs
        )
        attack_path: list[dict[str, Any]] = []
        for step in steps:
            evidence = []
            for artifact_id in step.evidence_ids:
                artifact = self.kernel.kernel.get_artifact(artifact_id)
                if artifact is not None and artifact.operation_id == operation_id:
                    evidence.append(artifact.model_dump(mode="json"))
            attack_path.append({**step.model_dump(mode="json"), "evidence": evidence})
        return {
            "operation": _report_operation(operation),
            "roe": roe.model_dump(mode="json"),
            "attack_path": attack_path,
            "checkpoints": [item.model_dump(mode="json") for item in checkpoints],
            "findings": [item.model_dump(mode="json") for item in findings],
            "open_gaps": list(open_gaps),
            "detection_outcomes": outcomes,
            "detection_efficacy": efficacy,
            "replay": [item.model_dump(mode="json") for item in replay_steps],
            "replay_unresolved": [item.model_dump(mode="json") for item in replay_unresolved],
        }

    def _composer(self) -> ReportComposer:
        return ReportComposer(
            self.operations,
            self.kernel,
            PlaybookService(
                self.operations,
                self.kernel,
                PlaybookRepository(self.redteam.database),
            ),
            vault=self.vault,
        )

    def generate_debrief(
        self,
        operation_id: str,
        format: ReportFormat = ReportFormat.MARKDOWN,
        created_by: str = "operator",
    ) -> Debrief:
        operation = self.operations.get(operation_id)
        if operation.status not in _ALLOWED_DEBRIEF_STATUSES:
            raise DebriefStateError(
                f"operation {operation_id} is in {operation.status.value}; "
                "debriefs can be generated in verification or reporting"
            )
        self.get_roe(operation_id)
        steps = self._topological_steps(operation_id)
        if not steps:
            raise DebriefStateError(
                f"operation {operation_id} has no attack steps to debrief"
            )
        detection_outcomes = self._detection_outcomes(operation_id)
        open_gaps = tuple(self._open_gaps(steps, detection_outcomes))
        composer = self._composer()
        sections = self.reporting_sections(operation_id)
        document = composer.compose(
            operation_id,
            title=f"Red Team Debrief: {operation.name}",
            created_by=created_by,
            sections=sections,
        )
        from samurai_ai.services.report_rendering import ReportRenderer

        if format is ReportFormat.JSON:
            redacted = ReportRenderer.render_json(document)
        elif format in (ReportFormat.HTML, ReportFormat.PDF):
            redacted = ReportRenderer.render_html(document)
        else:
            redacted = ReportRenderer.render_markdown(document)
        ReportRepository(self.redteam.database).add_document(
            document,
            OperationEvent(
                operation_id=operation_id,
                event_type="report.documented",
                payload={"document_id": document.id, "sha256": document.sha256},
            ),
        )
        data = redacted.encode("utf-8")
        debrief_id = f"deb_{uuid4().hex[:12]}"
        suffix = {
            ReportFormat.JSON: "json",
            ReportFormat.HTML: "html",
            ReportFormat.MARKDOWN: "md",
        }.get(format, "pdf")
        if format is ReportFormat.PDF:
            data = self.pdf.print(redacted, f"pdf{debrief_id[-6:]}")
        debrief = Debrief(
            id=debrief_id,
            operation_id=operation_id,
            format=format,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            path=f"reports/{operation_id}/{debrief_id}.{suffix}",
            step_count=len(steps),
            open_gaps=open_gaps,
            created_by=created_by,
            document_id=document.id,
            document_sha256=document.sha256,
            evidence_fingerprint=document.evidence_fingerprint,
        )
        directory = self.debrief_root / operation_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{debrief.id}.{suffix}").write_bytes(data)
        if format is ReportFormat.PDF:
            (directory / f"{debrief.id}.source.html").write_text(redacted, encoding="utf-8")
        event = OperationEvent(
            operation_id=operation_id,
            event_type="debrief.generated",
            payload={
                "debrief_id": debrief.id,
                "format": format.value,
                "steps": len(steps),
                "open_gaps": len(open_gaps),
            },
        )
        self.redteam.add_debrief(debrief, event)
        if format is ReportFormat.PDF:
            self.kernel.register_artifact(
                operation_id,
                ArtifactKind.FILE,
                "",
                data=data,
                summary=f"PDF Red team debrief {debrief.id}",
                created_by=created_by,
                extension="pdf",
            )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            document.model_dump_json(indent=2),
            summary=f"Canonical debrief document {document.id}",
            created_by=created_by,
        )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            redacted,
            summary=f"Red team debrief {debrief.id}",
            requirement="final-debrief",
            task_id="debrief",
            gate_id="debrief-ready",
            created_by=created_by,
        )
        return debrief

    def list_debriefs(self, operation_id: str) -> list[Debrief]:
        self.operations.get(operation_id)
        return self.redteam.list_debriefs(operation_id)

    def read_debrief(self, operation_id: str, debrief_id: str) -> str:
        self.operations.get(operation_id)
        debrief = self.redteam.get_debrief(debrief_id)
        if debrief is None or debrief.operation_id != operation_id:
            raise DebriefNotFoundError(
                f"debrief {debrief_id} not found in operation {operation_id}"
            )
        path = self.debrief_root.parent / debrief.path
        if debrief.format is ReportFormat.PDF:
            path = path.with_suffix(".source.html")
        return path.read_text(encoding="utf-8")

    def export_debrief(
        self,
        operation_id: str,
        debrief_id: str,
        dest_dir: Path,
        *,
        actor: str = "operator",
    ) -> ReportManifest:
        self.operations.get(operation_id)
        debrief = self.redteam.get_debrief(debrief_id)
        if debrief is None or debrief.operation_id != operation_id:
            raise DebriefNotFoundError(
                f"debrief {debrief_id} not found in operation {operation_id}"
            )
        if debrief.document_id is None:
            raise ReportStateError("legacy debriefs require regeneration before export")
        repository = ReportRepository(self.redteam.database)
        document = repository.get_document(operation_id, debrief.document_id)
        if document is None or document.sha256 != debrief.document_sha256:
            raise ReportStateError("debrief document is missing or does not match the rendition")
        playbooks = PlaybookService(
            self.operations, self.kernel, PlaybookRepository(self.redteam.database)
        )
        return ReportExportService(
            self.operations,
            self.kernel,
            playbooks,
            repository,
            self.vault,
            telemetry=self.telemetry,
        ).export(
            document=document,
            report_id=debrief.id,
            format=debrief.format,
            rendition_path=self.debrief_root.parent / debrief.path,
            rendition_sha256=debrief.sha256,
            finding_ids=tuple(chain.finding_id for chain in document.chains),
            sections=lambda: self.reporting_sections(operation_id),
            dest_dir=dest_dir,
            actor=actor,
            event_type="debrief.exported",
            rendition_name="debrief",
        )

    def _topological_steps(self, operation_id: str) -> list[AttackStep]:
        steps = self.redteam.list_steps(operation_id)
        ordered: list[AttackStep] = []
        placed: set[str] = set()
        remaining = list(steps)
        while remaining:
            progressed = False
            for step in list(remaining):
                if all(dependency in placed for dependency in step.depends_on):
                    ordered.append(step)
                    placed.add(step.id)
                    remaining.remove(step)
                    progressed = True
            if not progressed:
                ordered.extend(remaining)
                break
        return ordered

    def _detection_outcomes(self, operation_id: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        for outcome in self.telemetry.outcomes(operation_id):
            imported = self.telemetry.get_import(operation_id, outcome.import_id)
            plan = self.telemetry.get_plan(operation_id, outcome.plan_id)
            result = self.kernel.kernel.get_artifact(outcome.result_artifact_id)
            if imported is None or plan is None or result is None:
                raise DebriefStateError("telemetry outcome evidence is incomplete")
            records.append(
                {
                    "id": outcome.id,
                    "step_id": outcome.step_id,
                    "attack_run_id": outcome.attack_run_id,
                    "capability_id": outcome.capability_id,
                    "technique_id": plan.technique_id,
                    "window_start": plan.window_start.isoformat(),
                    "window_end": plan.window_end.isoformat(),
                    "verdict": outcome.verdict.value,
                    "reason": outcome.reason.value,
                    "action_proven": outcome.action_proven,
                    "matched_event_ids": list(outcome.matched_event_ids),
                    "source": {
                        "artifact_id": imported.source_artifact_id,
                        "sha256": imported.source_sha256,
                        "health": imported.source_health.value,
                        "coverage": imported.coverage.value,
                        "truncated": imported.truncated,
                        "issues": list(imported.issues),
                        "collected_at": (
                            imported.collected_at.isoformat()
                            if imported.collected_at
                            else None
                        ),
                    },
                    "source_aliases": [
                        {
                            "artifact_id": alias.source_artifact_id,
                            "sha256": alias.source_sha256,
                        }
                        for alias in self.telemetry.aliases(
                            operation_id, outcome.import_id
                        )
                    ],
                    "result": {
                        "artifact_id": result.id,
                        "sha256": result.sha256,
                    },
                    "evidence_refs": [
                        ref.model_dump(mode="json") for ref in outcome.evidence_refs
                    ],
                    "created_at": outcome.created_at.isoformat(),
                }
            )
        return records

    @staticmethod
    def _open_gaps(
        steps: list[AttackStep], detection_outcomes: list[dict[str, Any]]
    ) -> list[str]:
        by_id = {outcome["id"]: outcome for outcome in detection_outcomes}
        gaps: list[str] = []
        for step in steps:
            if step.status in (AttackStepStatus.BLOCKED, AttackStepStatus.SKIPPED):
                gaps.append(f"step {step.name} ({step.technique_id}) {step.status.value}")
                continue
            outcome = by_id.get(step.detection_outcome_id or "")
            if outcome is not None:
                reason = DetectionReason(outcome["reason"])
                if outcome["verdict"] == DetectionStatus.MISSED.value:
                    gaps.append(
                        f"step {step.name} ({step.technique_id}) detection improvement missed"
                    )
                elif reason is DetectionReason.ACTION_UNPROVEN:
                    gaps.append(
                        f"step {step.name} ({step.technique_id}) action proof not-observed"
                    )
                elif reason in {
                    DetectionReason.COVERAGE_PARTIAL,
                    DetectionReason.COVERAGE_NOT_APPLICABLE,
                    DetectionReason.COVERAGE_UNKNOWN,
                }:
                    gaps.append(
                        f"step {step.name} ({step.technique_id}) telemetry coverage not-observed"
                    )
                elif outcome["verdict"] == DetectionStatus.INCONCLUSIVE.value:
                    gaps.append(
                        f"step {step.name} ({step.technique_id}) source gap {reason.value}"
                    )
            elif (
                step.detection is not DetectionStatus.PENDING
                and step.detection_proof_status is DetectionProofStatus.LEGACY_UNVERIFIED
            ):
                gaps.append(
                    f"step {step.name} ({step.technique_id}) detection "
                    f"{step.detection.value} (legacy-unverified)"
                )
        return gaps

    def _build_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = SecretRedactor()
        if self.vault is not None:
            for metadata in self.vault.list_metadata(operation_id):
                redactor.register(self.vault.get(metadata.name, metadata.operation_id))
        return redactor

    def _render_markdown(
        self,
        operation: Operation,
        roe: RoeDocument,
        steps: list[AttackStep],
        checkpoints: list[Checkpoint],
        findings: list[Finding],
        open_gaps: tuple[str, ...],
        detection_outcomes: list[dict[str, Any]],
        detection_efficacy: dict[str, int],
    ) -> str:
        lines = [
            f"# Red Team Debrief: {operation.name}",
            "",
            f"- operation: {operation.id}",
            "",
            "## Rules of Engagement",
            "",
            "```",
            roe.describe(),
            "```",
            "",
            "## Attack Path",
            "",
        ]
        for index, step in enumerate(steps, start=1):
            lines.append(
                f"{index}. [{step.status.value}] **{step.name}** "
                f"({step.technique_id}) — detection: {step.detection.value} "
                f"({step.detection_proof_status.value})"
            )
            if step.notes:
                lines.append(f"   - notes: {step.notes}")
            if step.expected_telemetry:
                lines.append(f"   - expected telemetry: {step.expected_telemetry}")
            if step.detection_criteria:
                lines.append(f"   - detection criteria: {step.detection_criteria}")
            for evidence_id in step.evidence_ids:
                artifact = self.kernel.kernel.get_artifact(evidence_id)
                if artifact is not None:
                    lines.append(
                        f"   - evidence: {artifact.id} sha256={artifact.sha256}"
                    )
        lines.extend(["", "## Detection Outcomes", ""])
        lines.append(
            "Projected strict efficacy: "
            + ", ".join(
                f"{status}={count}" for status, count in detection_efficacy.items()
            )
        )
        lines.append("")
        if not detection_outcomes:
            lines.append("(no strict telemetry outcomes)")
        for outcome in detection_outcomes:
            source = outcome["source"]
            result = outcome["result"]
            lines.append(
                f"- `{outcome['id']}` step={outcome['step_id']} "
                f"run={outcome['attack_run_id']} verdict={outcome['verdict']} "
                f"reason={outcome['reason']} action_proven={outcome['action_proven']}"
            )
            lines.append(
                f"  - source: {source['artifact_id']} sha256={source['sha256']} "
                f"health={source['health']} coverage={source['coverage']}"
            )
            lines.append(
                f"  - result: {result['artifact_id']} sha256={result['sha256']}"
            )
        lines.extend(["", "## Checkpoints", ""])
        if checkpoints:
            for checkpoint in checkpoints:
                lines.append(
                    f"- [{checkpoint.status.value}] {checkpoint.name}"
                    + (f" — {checkpoint.notes}" if checkpoint.notes else "")
                )
        else:
            lines.append("(no checkpoints)")
        lines.extend(["", "## Validated Findings", ""])
        if findings:
            for finding in findings:
                lines.append(f"- {finding.title} ({finding.id})")
        else:
            lines.append("(none)")
        lines.extend(["", "## Open Gaps", ""])
        if open_gaps:
            for gap in open_gaps:
                lines.append(f"- {gap}")
        else:
            lines.append("(none)")
        lines.append("")
        return "\n".join(lines)

    def _render_json(
        self,
        operation: Operation,
        roe: RoeDocument,
        steps: list[AttackStep],
        checkpoints: list[Checkpoint],
        findings: list[Finding],
        open_gaps: tuple[str, ...],
        detection_outcomes: list[dict[str, Any]],
        detection_efficacy: dict[str, int],
    ) -> str:
        payload = {
            "operation": {
                "id": operation.id,
                "name": operation.name,
                "mode": operation.mode.value,
            },
            "roe": roe.model_dump(mode="json"),
            "attack_path": [step.model_dump(mode="json") for step in steps],
            "detection_outcomes": detection_outcomes,
            "detection_efficacy": detection_efficacy,
            "checkpoints": [item.model_dump(mode="json") for item in checkpoints],
            "validated_findings": [
                {"id": finding.id, "title": finding.title} for finding in findings
            ],
            "open_gaps": list(open_gaps),
        }
        return json.dumps(payload, ensure_ascii=False, indent=2)

    @staticmethod
    def _manifest_entry(path: Path, name: str) -> ManifestFile:
        data = path.read_bytes()
        return ManifestFile(
            path=name,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
        )
