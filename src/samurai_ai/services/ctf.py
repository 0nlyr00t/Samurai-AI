from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict

from samurai_ai.domain.ctf import (
    ChallengeCategory,
    ChallengeExistsError,
    ChallengeNotFoundError,
    CtfChallenge,
    CtfError,
    CtfModeError,
    CtfWriteup,
    DuplicateFlagError,
    FlagFormatError,
    FlagRecord,
    Hypothesis,
    HypothesisNotFoundError,
    HypothesisStateError,
    HypothesisStatus,
    WriteupNotFoundError,
    WriteupStateError,
    ctf_template,
)
from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceRole,
    ExpectedFailureRule,
    is_independent_actor,
)
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import ArtifactKind, OperationPlan
from samurai_ai.domain.operations import Operation, OperationEvent, OperationMode, OperationStatus
from samurai_ai.domain.reports import (
    ManifestFile,
    ReportFormat,
    ReportManifest,
    ReportStateError,
    ReportUnresolved,
)
from samurai_ai.execution.pdf import PdfPrinter
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.report_exports import ReportExportService
from samurai_ai.services.reporting import ReportComposer
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.ctf import CtfRepository
from samurai_ai.storage.playbooks import PlaybookRepository
from samurai_ai.storage.reports import ReportRepository

_ALLOWED_WRITEUP_STATUSES = (OperationStatus.VERIFICATION, OperationStatus.REPORTING)

HypothesisAction = Literal["testing", "confirm", "refute", "abandon"]


class CtfSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    hypotheses_open: int
    hypotheses_testing: int
    hypotheses_confirmed: int
    hypotheses_refuted: int
    hypotheses_abandoned: int
    flags_captured: int
    writeups: int


def _report_operation(operation: object) -> dict[str, Any]:
    """Stable operation metadata: lifecycle status/version/timestamps are noise."""
    data: dict[str, Any] = dict(operation.model_dump(mode="json"))  # type: ignore[attr-defined]
    for key in ("status", "version", "updated_at", "created_at"):
        data.pop(key, None)
    return data


class CtfService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        ctf: CtfRepository,
        vault: VaultService | None = None,
        pdf: PdfPrinter | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.ctf = ctf
        self.vault = vault
        self._pdf = pdf

    @property
    def pdf(self) -> PdfPrinter:
        if self._pdf is None:
            self._pdf = PdfPrinter()
        return self._pdf

    @property
    def writeup_root(self) -> Path:
        return self.ctf.database.path.parent / "reports"

    def init_ctf(
        self,
        operation_id: str,
        name: str,
        category: ChallengeCategory,
        description: str = "",
        win_condition: str = "",
        flag_format: str = "",
    ) -> OperationPlan:
        operation = self.operations.get(operation_id)
        if operation.mode is not OperationMode.CTF_HTB:
            raise CtfModeError(
                f"operation {operation_id} is in {operation.mode.value} mode, not ctf-htb"
            )
        if self.ctf.get_challenge(operation_id) is not None:
            raise ChallengeExistsError(
                f"operation {operation_id} already has a challenge; "
                "playbook init is one-shot"
            )
        challenge = CtfChallenge(
            operation_id=operation_id,
            name=name,
            category=category,
            description=description,
            win_condition=win_condition,
            flag_format=flag_format,
        )
        challenge_event = OperationEvent(
            operation_id=operation_id,
            event_type="challenge.set",
            payload={
                "playbook": "ctf-htb",
                "name": challenge.name,
                "category": challenge.category.value,
            },
        )
        self.ctf.save_challenge(challenge, None, challenge_event)
        template = ctf_template()
        plan = self.kernel.create_plan(
            operation_id, template.title, template.tasks, template.gates
        )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.NOTE,
            challenge.describe(),
            summary="CTF/HTB challenge brief",
            requirement="challenge-brief",
            gate_id="challenge-locked",
            created_by="operator",
        )
        return plan

    def get_challenge(self, operation_id: str) -> CtfChallenge:
        self.operations.get(operation_id)
        challenge = self.ctf.get_challenge(operation_id)
        if challenge is None:
            raise ChallengeNotFoundError(
                f"operation {operation_id} has no challenge; run challenge init first"
            )
        return challenge

    def propose_hypothesis(
        self,
        operation_id: str,
        title: str,
        category: ChallengeCategory | None = None,
        notes: str = "",
    ) -> Hypothesis:
        self.operations.get(operation_id)
        hypothesis = Hypothesis(
            operation_id=operation_id, title=title, category=category, notes=notes
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="hypothesis.proposed",
            payload={"hypothesis_id": hypothesis.id, "title": title},
        )
        self.ctf.add_hypothesis(hypothesis, event)
        return hypothesis

    def update_hypothesis(
        self,
        hypothesis_id: str,
        action: HypothesisAction,
        notes: str = "",
        *,
        evidence_refs: tuple[EvidenceRef, ...] = (),
        oracle: ExpectedFailureRule | None = None,
        actor: str = "operator",
    ) -> Hypothesis:
        hypothesis = self.ctf.get_hypothesis(hypothesis_id)
        if hypothesis is None:
            raise HypothesisNotFoundError(f"hypothesis {hypothesis_id} not found")
        self.operations.get(hypothesis.operation_id)
        expected_version = hypothesis.version
        if action in ("confirm", "refute"):
            if not is_independent_actor(actor):
                raise HypothesisStateError("hypothesis verdict requires an independent verifier")
            if not evidence_refs:
                raise HypothesisStateError(f"{action} requires evidence refs")
            EvidenceResolver(self.operations, self.kernel).resolve_many(
                evidence_refs,
                operation_id=hypothesis.operation_id,
                positive=action == "confirm",
                oracle=oracle,
            )
            hypothesis.evidence_refs = evidence_refs
        if action == "testing":
            hypothesis.begin_testing()
        elif action == "confirm":
            hypothesis.confirm(notes)
        elif action == "refute":
            hypothesis.refute(notes)
        else:
            hypothesis.abandon(notes)
            if actor in ("operator", "master") and notes.strip():
                hypothesis.operator_decision = "allowed"
        event = OperationEvent(
            operation_id=hypothesis.operation_id,
            event_type=f"hypothesis.{_action_event_suffix(action)}",
            payload={
                "hypothesis_id": hypothesis.id,
                "notes": notes,
                "evidence_refs": [
                    ref.model_dump(mode="json") for ref in hypothesis.evidence_refs
                ],
                "operator_decision": hypothesis.operator_decision,
                "actor": actor,
                "expected_failure": (
                    oracle.model_dump(mode="json") if oracle is not None else None
                ),
            },
        )
        self.ctf.update_hypothesis(hypothesis, expected_version, event)
        return hypothesis

    def allow_hypothesis_blocker(
        self, hypothesis_id: str, reason: str, *, actor: str = "operator"
    ) -> Hypothesis:
        if actor != "operator":
            raise HypothesisStateError("blocker allowance belongs to the operator")
        hypothesis = self.ctf.get_hypothesis(hypothesis_id)
        if hypothesis is None:
            raise HypothesisNotFoundError(f"hypothesis {hypothesis_id} not found")
        expected_version = hypothesis.version
        hypothesis.allow_blocker(reason)
        event = OperationEvent(
            operation_id=hypothesis.operation_id,
            event_type="hypothesis.blocker-allowed",
            payload={
                "hypothesis_id": hypothesis.id,
                "reason": reason.strip()[:500],
                "actor": actor,
            },
        )
        self.ctf.update_hypothesis(hypothesis, expected_version, event)
        return hypothesis

    def link_hypothesis(
        self, hypothesis_id: str, intent_id: str, graph: GraphService
    ) -> Hypothesis:
        hypothesis = self.ctf.get_hypothesis(hypothesis_id)
        if hypothesis is None:
            raise HypothesisNotFoundError(f"hypothesis {hypothesis_id} not found")
        intent = graph.get(intent_id)
        if intent.operation_id != hypothesis.operation_id or intent.kind is not NodeKind.INTENT:
            raise HypothesisStateError("hypothesis link needs an intent in the same operation")
        expected_version = hypothesis.version
        hypothesis.link_intent(intent.id)
        self.ctf.update_hypothesis(
            hypothesis,
            expected_version,
            OperationEvent(
                operation_id=hypothesis.operation_id,
                event_type="hypothesis.linked",
                payload={"hypothesis_id": hypothesis.id, "intent_id": intent.id},
            ),
        )
        return hypothesis

    def projection_issues(self, operation_id: str, graph: GraphService) -> tuple[str, ...]:
        issues: list[str] = []
        for hypothesis in self.ctf.list_hypotheses(operation_id):
            if hypothesis.intent_id is None:
                continue
            label = f"{hypothesis.id}:"
            try:
                intent = graph.get(hypothesis.intent_id)
            except Exception:
                issues.append(label + "missing-intent")
                continue
            if intent.operation_id != operation_id or intent.kind is not NodeKind.INTENT:
                issues.append(label + "foreign-intent")
                continue
            allowed = {
                HypothesisStatus.OPEN: {NodeState.OPEN},
                HypothesisStatus.TESTING: {NodeState.RUNNING, NodeState.PAUSED},
                HypothesisStatus.CONFIRMED: {NodeState.DONE},
                HypothesisStatus.REFUTED: {NodeState.DONE, NodeState.EXHAUSTED},
                HypothesisStatus.ABANDONED: {
                    NodeState.BLOCKED,
                    NodeState.EXHAUSTED,
                    NodeState.DELETED,
                },
            }[hypothesis.status]
            if intent.state not in allowed:
                issues.append(
                    f"{label}{hypothesis.status.value}!={intent.state.value}"
                )
        return tuple(issues)

    def list_hypotheses(
        self, operation_id: str, status: HypothesisStatus | None = None
    ) -> list[Hypothesis]:
        self.operations.get(operation_id)
        hypotheses = self.ctf.list_hypotheses(operation_id)
        if status is None:
            return hypotheses
        return [item for item in hypotheses if item.status is status]

    def record_flag(
        self,
        operation_id: str,
        name: str,
        value: str,
        proof_artifact_id: str | None = None,
        submitted_by: str = "operator",
    ) -> FlagRecord:
        self.operations.get(operation_id)
        challenge = self.get_challenge(operation_id)
        if not challenge.accepts_flag(value):
            event = OperationEvent(
                operation_id=operation_id,
                event_type="flag.rejected",
                payload={"name": name, "reason": "format-mismatch"},
            )
            self.operations.repository.append_event(event)
            raise FlagFormatError(
                f"flag {name} does not match the challenge flag format "
                f"{challenge.flag_format!r}"
            )
        if proof_artifact_id is not None:
            artifact = self.kernel.kernel.get_artifact(proof_artifact_id)
            if artifact is None or artifact.operation_id != operation_id:
                raise CtfError(
                    f"proof artifact {proof_artifact_id} not found "
                    f"in operation {operation_id}"
                )
        if self.ctf.get_flag(operation_id, name) is not None:
            event = OperationEvent(
                operation_id=operation_id,
                event_type="flag.duplicate",
                payload={"name": name},
            )
            self.operations.repository.append_event(event)
            raise DuplicateFlagError(f"flag {name} is already recorded")
        record = FlagRecord(
            operation_id=operation_id,
            name=name,
            value=value,
            proof_artifact_id=proof_artifact_id,
            submitted_by=submitted_by,
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="flag.captured",
            payload={"flag_id": record.id, "name": name},
        )
        self.ctf.add_flag(record, event)
        proof_summary = f"Flag {name} captured"
        if proof_artifact_id is not None:
            proof_summary += f" (proof {proof_artifact_id})"
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.NOTE,
            f"{record.name}: {record.value}",
            summary=proof_summary,
            requirement="flag-proof",
            task_id="flag-capture",
            gate_id="flag-captured",
            created_by=submitted_by,
        )
        return record

    def list_flags(self, operation_id: str) -> list[FlagRecord]:
        self.operations.get(operation_id)
        return self.ctf.list_flags(operation_id)

    def summary(self, operation_id: str) -> CtfSummary:
        self.operations.get(operation_id)
        hypotheses = self.ctf.list_hypotheses(operation_id)

        def count(status: HypothesisStatus) -> int:
            return sum(1 for item in hypotheses if item.status is status)

        return CtfSummary(
            operation_id=operation_id,
            hypotheses_open=count(HypothesisStatus.OPEN),
            hypotheses_testing=count(HypothesisStatus.TESTING),
            hypotheses_confirmed=count(HypothesisStatus.CONFIRMED),
            hypotheses_refuted=count(HypothesisStatus.REFUTED),
            hypotheses_abandoned=count(HypothesisStatus.ABANDONED),
            flags_captured=len(self.ctf.list_flags(operation_id)),
            writeups=len(self.ctf.list_writeups(operation_id)),
        )

    def replay(self, operation_id: str) -> str:
        operation = self.operations.get(operation_id)
        lines = [
            f"# Solution Replay: {operation.name}",
            "",
            f"- operation: {operation.id}",
        ]
        challenge = self.ctf.get_challenge(operation_id)
        if challenge is not None:
            lines.append(f"- challenge: {challenge.name} ({challenge.category.value})")
        lines.extend(["", "## Timeline", ""])
        events = [
            event
            for event in self.operations.repository.events(operation_id)
            if event.event_type.startswith(("hypothesis.", "flag.", "challenge."))
        ]
        for event in sorted(events, key=lambda item: item.created_at):
            detail = json.dumps(event.payload, ensure_ascii=False, separators=(",", ":"))
            lines.append(f"- {event.created_at.isoformat()} `{event.event_type}` {detail}")
        artifacts = [
            artifact
            for artifact in self.kernel.kernel.list_artifacts(operation_id)
            if not artifact.metadata.get("reporting")
        ]
        lines.extend(["", "## Artifacts", ""])
        if artifacts:
            for artifact in artifacts:
                lines.append(
                    f"- {artifact.id} [{artifact.kind.value}] {artifact.summary} "
                    f"sha256={self._composer()._external_digest(operation_id, artifact.sha256)}"
                )
        else:
            lines.append("(no artifacts)")
        lines.append("")
        return "\n".join(lines)

    def _composer(self) -> ReportComposer:
        return ReportComposer(
            self.operations,
            self.kernel,
            PlaybookService(
                self.operations,
                self.kernel,
                PlaybookRepository(self.ctf.database),
            ),
            vault=self.vault,
        )

    def reporting_sections(self, operation_id: str) -> dict[str, Any]:
        operation = self.operations.get(operation_id)
        challenge = self.get_challenge(operation_id)
        hypotheses = self.ctf.list_hypotheses(operation_id)
        flags = self.ctf.list_flags(operation_id)
        composer = self._composer()
        proof_refs = tuple(
            dict.fromkeys(
                (
                    *(ref for hypothesis in hypotheses for ref in hypothesis.evidence_refs),
                    *(
                        EvidenceRef(
                            kind=EvidenceKind.ARTIFACT,
                            id=flag.proof_artifact_id,
                            role=EvidenceRole.REPRODUCTION,
                        )
                        for flag in flags
                        if flag.proof_artifact_id
                    ),
                )
            )
        )
        replay_steps, replay_unresolved = composer.replay_projection(operation_id, proof_refs)
        unresolved = list(replay_unresolved)
        proof_flags = []
        for flag in flags:
            if not flag.proof_artifact_id:
                unresolved.append(
                    ReportUnresolved(
                        reason="flag-proof-missing",
                        detail="Flag has no run-backed proof artifact.",
                        related_ids=(flag.id,),
                        data=flag.model_dump(mode="json"),
                    )
                )
                continue
            ref = EvidenceRef(
                kind=EvidenceKind.ARTIFACT,
                id=flag.proof_artifact_id,
                role=EvidenceRole.REPRODUCTION,
            )
            steps, issues = composer.replay_projection(operation_id, (ref,))
            unresolved.extend(issues)
            positive = False
            artifact = self.kernel.kernel.get_artifact(flag.proof_artifact_id)
            if artifact is not None and artifact.source_run_id:
                source = EvidenceRef(
                    kind=EvidenceKind.RUN,
                    id=artifact.source_run_id,
                    role=EvidenceRole.SOURCE,
                )
                try:
                    composer.evidence.resolve_source_reproduction(
                        (source, ref), operation_id=operation_id, positive=True
                    )
                    _, content = self.kernel.read_artifact(
                        operation_id, artifact.id, max_bytes=1_048_576
                    )
                    positive = flag.value.encode("utf-8") in content
                except (ValueError, UnicodeError):
                    positive = False
            if positive and steps and all(step.replayable for step in steps):
                proof_flags.append(flag)
            else:
                unresolved.append(
                    ReportUnresolved(
                        reason="flag-proof-missing",
                        detail=(
                            "Flag needs positive run proof and the captured value "
                            "in proof bytes."
                        ),
                        related_ids=(flag.id,),
                        data=flag.model_dump(mode="json"),
                    )
                )
        proof_outcomes = len(proof_flags)
        for hypothesis in hypotheses:
            if hypothesis.status is not HypothesisStatus.CONFIRMED:
                continue
            confirmations = [
                event
                for event in self.operations.events(operation_id)
                if event.event_type == "hypothesis.confirmed"
                and event.payload.get("hypothesis_id") == hypothesis.id
            ]
            confirmed = bool(confirmations) and is_independent_actor(
                str(confirmations[-1].payload.get("actor") or "")
            )
            if confirmed:
                try:
                    oracle_payload = confirmations[-1].payload.get("expected_failure")
                    oracle = (
                        ExpectedFailureRule.model_validate(oracle_payload)
                        if isinstance(oracle_payload, dict)
                        else None
                    )
                    composer.evidence.resolve_many(
                        hypothesis.evidence_refs,
                        operation_id=operation_id,
                        positive=True,
                        oracle=oracle,
                    )
                except ValueError:
                    confirmed = False
            if not confirmed:
                unresolved.append(
                    ReportUnresolved(
                        reason="hypothesis-legacy-unverified",
                        detail="Hypothesis confirmation lacks independent current positive proof.",
                        related_ids=(hypothesis.id,),
                        data=hypothesis.model_dump(mode="json"),
                    )
                )
                continue
            steps, _ = composer.replay_projection(
                operation_id, hypothesis.evidence_refs
            )
            if steps and all(step.replayable for step in steps):
                proof_outcomes += 1
        return {
            "operation": _report_operation(operation),
            "challenge": challenge.model_dump(mode="json"),
            "hypotheses": [item.model_dump(mode="json") for item in hypotheses],
            "flags": [item.model_dump(mode="json") for item in proof_flags],
            "proof_outcomes": proof_outcomes,
            "replay": [item.model_dump(mode="json") for item in replay_steps],
            "replay_unresolved": [item.model_dump(mode="json") for item in unresolved],
            "event_log": [
                {
                    "event_type": event.event_type,
                    "created_at": event.created_at.isoformat(),
                    "payload": event.payload,
                }
                for event in self.operations.events(operation_id)
                if event.event_type.startswith(("hypothesis.", "flag.", "challenge."))
            ],
        }

    def generate_writeup(
        self,
        operation_id: str,
        format: ReportFormat = ReportFormat.MARKDOWN,
        created_by: str = "operator",
    ) -> CtfWriteup:
        operation = self.operations.get(operation_id)
        if operation.status not in _ALLOWED_WRITEUP_STATUSES:
            raise WriteupStateError(
                f"operation {operation_id} is in {operation.status.value}; "
                "writeups can be generated in verification or reporting"
            )
        challenge = self.get_challenge(operation_id)
        hypotheses = self.ctf.list_hypotheses(operation_id)
        flags = self.ctf.list_flags(operation_id)
        if not flags:
            raise WriteupStateError(
                f"operation {operation_id} has no captured flags to write up"
            )
        composer = self._composer()
        sections = self.reporting_sections(operation_id)
        if not sections["proof_outcomes"]:
            raise WriteupStateError(
                f"operation {operation_id} has no proof-backed CTF outcomes"
            )
        document = composer.compose(
            operation_id,
            title=f"CTF/HTB Writeup: {challenge.name}",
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
        ReportRepository(self.ctf.database).add_document(
            document,
            OperationEvent(
                operation_id=operation_id,
                event_type="report.documented",
                payload={"document_id": document.id, "sha256": document.sha256},
            ),
        )
        data = redacted.encode("utf-8")
        writeup_id = f"wr_{uuid4().hex[:12]}"
        suffix = {
            ReportFormat.JSON: "json",
            ReportFormat.HTML: "html",
            ReportFormat.MARKDOWN: "md",
        }.get(format, "pdf")
        if format is ReportFormat.PDF:
            data = self.pdf.print(redacted, f"pdf{writeup_id[-6:]}")
        writeup = CtfWriteup(
            id=writeup_id,
            operation_id=operation_id,
            format=format,
            sha256=hashlib.sha256(data).hexdigest(),
            size_bytes=len(data),
            path=f"reports/{operation_id}/{writeup_id}.{suffix}",
            flag_ids=tuple(flag["id"] for flag in sections["flags"]),
            hypothesis_count=len(hypotheses),
            created_by=created_by,
            document_id=document.id,
            document_sha256=document.sha256,
            evidence_fingerprint=document.evidence_fingerprint,
        )
        directory = self.writeup_root / operation_id
        directory.mkdir(parents=True, exist_ok=True)
        (directory / f"{writeup.id}.{suffix}").write_bytes(data)
        if format is ReportFormat.PDF:
            (directory / f"{writeup.id}.source.html").write_text(redacted, encoding="utf-8")
        event = OperationEvent(
            operation_id=operation_id,
            event_type="writeup.generated",
            payload={
                "writeup_id": writeup.id,
                "format": format.value,
                "flags": len(sections["flags"]),
            },
        )
        self.ctf.add_writeup(writeup, event)
        if format is ReportFormat.PDF:
            self.kernel.register_artifact(
                operation_id,
                ArtifactKind.FILE,
                "",
                data=data,
                summary=f"PDF CTF/HTB writeup {writeup.id}",
                created_by=created_by,
                extension="pdf",
                metadata={"reporting": True, "document_id": document.id},
            )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            document.model_dump_json(indent=2),
            summary=f"Canonical writeup document {document.id}",
            created_by=created_by,
            metadata={"reporting": True, "document_id": document.id},
        )
        self.kernel.register_artifact(
            operation_id,
            ArtifactKind.FILE,
            redacted,
            summary=f"CTF/HTB writeup {writeup.id}",
            requirement="final-writeup",
            task_id="writeup",
            gate_id="writeup-ready",
            created_by=created_by,
            metadata={"reporting": True, "document_id": document.id},
        )
        return writeup

    def list_writeups(self, operation_id: str) -> list[CtfWriteup]:
        self.operations.get(operation_id)
        return self.ctf.list_writeups(operation_id)

    def read_writeup(self, operation_id: str, writeup_id: str) -> str:
        self.operations.get(operation_id)
        writeup = self.ctf.get_writeup(writeup_id)
        if writeup is None or writeup.operation_id != operation_id:
            raise WriteupNotFoundError(
                f"writeup {writeup_id} not found in operation {operation_id}"
            )
        path = self.writeup_root.parent / writeup.path
        if writeup.format is ReportFormat.PDF:
            path = path.with_suffix(".source.html")
        return path.read_text(encoding="utf-8")

    def export_writeup(
        self,
        operation_id: str,
        writeup_id: str,
        dest_dir: Path,
        *,
        actor: str = "operator",
    ) -> ReportManifest:
        self.operations.get(operation_id)
        writeup = self.ctf.get_writeup(writeup_id)
        if writeup is None or writeup.operation_id != operation_id:
            raise WriteupNotFoundError(
                f"writeup {writeup_id} not found in operation {operation_id}"
            )
        if writeup.document_id is None:
            raise ReportStateError("legacy writeups require regeneration before export")
        repository = ReportRepository(self.ctf.database)
        document = repository.get_document(operation_id, writeup.document_id)
        if document is None or document.sha256 != writeup.document_sha256:
            raise ReportStateError("writeup document is missing or does not match the rendition")
        playbooks = PlaybookService(
            self.operations, self.kernel, PlaybookRepository(self.ctf.database)
        )
        return ReportExportService(
            self.operations, self.kernel, playbooks, repository, self.vault
        ).export(
            document=document,
            report_id=writeup.id,
            format=writeup.format,
            rendition_path=self.writeup_root.parent / writeup.path,
            rendition_sha256=writeup.sha256,
            finding_ids=writeup.flag_ids,
            sections=lambda: self.reporting_sections(operation_id),
            dest_dir=dest_dir,
            actor=actor,
            event_type="writeup.exported",
            rendition_name="writeup",
        )

    def _build_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = SecretRedactor()
        if self.vault is not None:
            for metadata in self.vault.list_metadata(operation_id):
                redactor.register(self.vault.get(metadata.name, operation_id))
        return redactor

    def _render_markdown(
        self,
        operation: Operation,
        challenge: CtfChallenge,
        hypotheses: list[Hypothesis],
        flags: list[FlagRecord],
        replay: str,
    ) -> str:
        lines = [
            f"# CTF/HTB Writeup: {challenge.name}",
            "",
            f"- operation: {operation.id}",
            f"- category: {challenge.category.value}",
            f"- win condition: {challenge.win_condition or '(not set)'}",
            "",
            "## Challenge",
            "",
            challenge.description or "(no description)",
            "",
            "## Hypothesis Log",
            "",
        ]
        if hypotheses:
            for hypothesis in hypotheses:
                lines.append(
                    f"- [{hypothesis.status.value}] {hypothesis.title} "
                    f"({hypothesis.id})"
                )
                if hypothesis.notes:
                    lines.append(f"  - notes: {hypothesis.notes}")
        else:
            lines.append("(no hypotheses recorded)")
        lines.extend(["", "## Flag Ledger", ""])
        for flag in flags:
            proof = f" proof={flag.proof_artifact_id}" if flag.proof_artifact_id else ""
            lines.append(f"- {flag.name}: `{flag.value}` ({flag.id}){proof}")
        lines.extend(["", replay, "## Retrospective", "", "(fill in lessons learned)", ""])
        return "\n".join(lines)

    def _render_json(
        self,
        operation: Operation,
        challenge: CtfChallenge,
        hypotheses: list[Hypothesis],
        flags: list[FlagRecord],
        replay: str,
    ) -> str:
        payload = {
            "operation": {
                "id": operation.id,
                "name": operation.name,
                "mode": operation.mode.value,
            },
            "challenge": challenge.model_dump(mode="json"),
            "hypotheses": [item.model_dump(mode="json") for item in hypotheses],
            "flags": [item.model_dump(mode="json") for item in flags],
            "replay": replay,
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


def _action_event_suffix(action: HypothesisAction) -> str:
    return {
        "testing": "testing",
        "confirm": "confirmed",
        "refute": "refuted",
        "abandon": "abandoned",
    }[action]
