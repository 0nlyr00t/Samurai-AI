"""Read-only, evidence-derived report projection shared by all operation modes."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    is_independent_actor,
    is_operator_actor,
)
from samurai_ai.domain.execution import SecretRedactor, ToolRun, ToolRunStatus
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.reports import (
    ReportAsset,
    ReportChain,
    ReportCleanup,
    ReportCleanupState,
    ReportDocument,
    ReportFact,
    ReportObservation,
    ReportReplayStep,
    ReportStateError,
    ReportUnresolved,
)
from samurai_ai.domain.retest import RetestVerdict
from samurai_ai.domain.web import request_template_is_redacted
from samurai_ai.services.impact import ImpactService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.playbooks import PlaybookService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.vault import (
    VaultService,
    keyed_projection_fingerprint,
    load_master_key,
)
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.replay import ReplayRepository
from samurai_ai.storage.retests import RetestRepository
from samurai_ai.storage.surface import SurfaceRepository
from samurai_ai.storage.traffic import TrafficRepository

_REPORTABLE = (FindingStatus.VALIDATED, FindingStatus.REPORTED, FindingStatus.FIXED)


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _refs(raw: object) -> tuple[EvidenceRef, ...]:
    if not isinstance(raw, list | tuple):
        return ()
    result: list[EvidenceRef] = []
    for item in raw:
        try:
            result.append(EvidenceRef.model_validate(item))
        except (TypeError, ValueError):
            continue
    return tuple(result)


class ReportComposer:
    """Projects existing evidence; never creates a verdict or executes a replay."""

    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        playbooks: PlaybookService,
        *,
        impact: ImpactService | None = None,
        capabilities: KillchainService | None = None,
        vault: VaultService | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.playbooks = playbooks
        self.impact = impact or ImpactService(operations, kernel)
        self.capabilities = capabilities or KillchainService(operations, kernel)
        self.vault = vault
        database = operations.repository.database
        self.evidence = self.impact.evidence
        self.runs = ToolRunRepository(database)
        self.observations = ObservationRepository(database)
        self.surface = SurfaceRepository(database)
        self.traffic = TrafficRepository(database)
        self.retests = RetestRepository(database)
        self.replay = ReplayRepository(database)

    def compose(
        self,
        operation_id: str,
        *,
        title: str | None = None,
        created_by: str = "operator",
        sections: dict[str, Any] | None = None,
    ) -> ReportDocument:
        operation = self.operations.get(operation_id)
        if operation is None:
            raise LookupError(f"operation not found: {operation_id}")
        events = self.operations.events(operation_id)
        projected = [
            self._chain(finding, events)
            for finding in self.kernel.kernel.list_findings(operation_id)
            if finding.status in _REPORTABLE
        ]
        chains = tuple(
            chain
            for chain in projected
            if not {
                "finding-proof-missing",
                "finding-proof-invalid",
            }.intersection(item.reason for item in chain.unresolved)
        )
        projected_verifications = {
            item.id for chain in chains for item in chain.verifications
        }
        unresolved = [
            item
            for chain in projected
            if chain not in chains
            for item in chain.unresolved
        ]
        unresolved.extend(
            self._unresolved_verification(event)
            for event in events
            if event.event_type.startswith("verification.")
            and str(event.payload.get("verification_id") or event.id)
            not in projected_verifications
        )
        capabilities = self._capabilities(operation_id)
        mode_sections = sections or {}
        evidence_payload = {
            "chains": [chain.model_dump(mode="json") for chain in chains],
            "capabilities": self._capability_evidence(
                capabilities, self.surface.invalidations(operation_id)
            ),
            "sections": mode_sections,
            "unresolved": [item.model_dump(mode="json") for item in unresolved],
        }
        redactor = self._build_redactor(operation_id)
        redacted_evidence = redact_json_value(evidence_payload, redactor)
        document = ReportDocument(
            operation_id=operation_id,
            mode=operation.mode.value,
            title=title or operation.name,
            created_by=created_by,
            chains=chains,
            capabilities=tuple(capabilities["achievements"]),
            capability_chain=capabilities,
            sections=mode_sections,
            unresolved=tuple(unresolved),
            evidence_fingerprint=self._projection_fingerprint(
                operation_id, "report-evidence-v1", redacted_evidence
            ),
            scope_fingerprint=self._projection_fingerprint(
                operation_id,
                "report-scope-v1",
                operation.scope.model_dump(mode="json"),
            ),
            redaction_fingerprint=self._redaction_fingerprint(operation_id),
        )
        try:
            raw_document = self._external_digests(
                operation_id, document.model_dump(mode="json")
            )
            sections = raw_document.pop("sections")
            redacted = redact_json_value(
                raw_document, redactor, exact_keys=True, schema_keys=True
            )
            redacted["sections"] = redact_json_value(
                sections, redactor, exact_keys=True, schema_keys=True
            )
            return ReportDocument.model_validate(redacted)
        except ValueError as exc:
            raise ReportStateError(str(exc)) from None

    def _external_digests(self, operation_id: str, value: Any) -> Any:
        if isinstance(value, list):
            return [self._external_digests(operation_id, item) for item in value]
        if not isinstance(value, dict):
            return value
        result: dict[str, Any] = {}
        for key, item in value.items():
            is_digest = (
                key == "sha256"
                or key == "fingerprint"
                or key.endswith("_sha256")
                or key.endswith("_fingerprint")
            ) and key not in {
                "evidence_fingerprint",
                "scope_fingerprint",
                "redaction_fingerprint",
            }
            result[key] = (
                self._external_digest_value(operation_id, item)
                if is_digest
                else self._external_digests(operation_id, item)
            )
        return result

    def _external_digest_value(self, operation_id: str, value: Any) -> Any:
        if isinstance(value, str) and len(value) == 64:
            return self._external_digest(operation_id, value)
        if isinstance(value, list):
            return [self._external_digest_value(operation_id, item) for item in value]
        if isinstance(value, dict):
            return {
                key: self._external_digest_value(operation_id, item)
                for key, item in value.items()
            }
        return value

    def _external_digest(self, operation_id: str, value: str) -> str:
        return self._projection_fingerprint(
            operation_id, "external-evidence-digest-v1", value
        )

    def replay_projection(
        self, operation_id: str, refs: tuple[EvidenceRef, ...]
    ) -> tuple[tuple[ReportReplayStep, ...], tuple[ReportUnresolved, ...]]:
        unresolved: list[ReportUnresolved] = []
        resolved = self._resolve_refs(operation_id, refs, unresolved)
        steps = self._replay(operation_id, refs, resolved, unresolved)
        return steps, tuple(unresolved)

    def _chain(self, finding: Finding, events: list[OperationEvent]) -> ReportChain:
        unresolved: list[ReportUnresolved] = []
        validation = [
            event
            for event in events
            if event.event_type == "finding.validated"
            and event.payload.get("finding_id") == finding.id
        ]
        proof_refs = _refs(validation[-1].payload.get("evidence_refs")) if validation else ()
        if not validation:
            unresolved.append(
                ReportUnresolved(
                    reason="finding-proof-missing",
                    detail="The finding has no persisted strict validation event.",
                    related_ids=(finding.id,),
                )
            )
        elif not self._current_proof(finding, validation[-1], proof_refs):
            unresolved.append(
                ReportUnresolved(
                    reason="finding-proof-invalid",
                    detail=(
                        "Finding proof is legacy, non-independent, incomplete, "
                        "unbound or invalid."
                    ),
                    related_ids=(finding.id,),
                )
            )
        verification_events = [
            event
            for event in events
            if event.event_type.startswith("verification.")
            and {
                (ref.kind, ref.id, ref.role)
                for ref in _refs(event.payload.get("evidence_refs"))
                if ref.role is EvidenceRole.REPRODUCTION
            }
            & {
                (ref.kind, ref.id, ref.role)
                for ref in proof_refs
                if ref.role is EvidenceRole.REPRODUCTION
            }
        ]
        verification_refs = tuple(
            dict.fromkeys(
                ref
                for event in verification_events
                for ref in _refs(event.payload.get("evidence_refs"))
            )
        )
        bound_refs = tuple(
            EvidenceRef(
                kind=EvidenceKind.TRAFFIC,
                id=binding.traffic_id,
                role=EvidenceRole.SUPPORTING,
            )
            for binding in self.traffic.bindings(finding.id)
        )
        verifications = tuple(
            self._verification(event, unresolved) for event in verification_events
        )
        impact_state = self.impact.state(finding.id)
        impacts = tuple(
            ReportFact(
                id=f"impact:{finding.id}:{index}",
                kind="impact",
                status=attempt.outcome,
                evidence_refs=attempt.evidence_refs,
                data={
                    "level": attempt.level.value,
                    "points": attempt.level.points,
                    "reportable": attempt.level.points >= 3,
                    "verifier": attempt.verifier,
                    "proof_status": attempt.proof_status,
                    "requests": attempt.requests,
                    "seconds": attempt.seconds,
                    "attempts": attempt.attempts,
                },
            )
            for index, attempt in enumerate(impact_state.attempts)
            if attempt.outcome == "confirmed"
        )
        for index, attempt in enumerate(impact_state.attempts):
            if attempt.outcome == "legacy_unverified":
                unresolved.append(
                    ReportUnresolved(
                        reason="impact-legacy-unverified",
                        detail="Historical impact lacks currently resolvable independent proof.",
                        related_ids=(finding.id, f"impact:{finding.id}:{index}"),
                    )
                )
        retest_rows = self.retests.for_finding(finding.id)
        verified_retests: list[Any] = []
        for retest in retest_rows:
            finished = [
                event
                for event in events
                if event.event_type == "retest.finished"
                and event.payload.get("retest_id") == retest.id
            ]
            verifier = (
                str(finished[-1].payload.get("verifier") or "") if finished else ""
            )
            eligible = (
                retest.verdict in (RetestVerdict.REPRODUCED, RetestVerdict.FIXED)
                and retest.proof_status in ("verified", "operator_override")
                and is_independent_actor(verifier)
                and (
                    retest.proof_status != "operator_override"
                    or is_operator_actor(verifier)
                )
                and self._retest_is_current(finding, retest)
            )
            if not eligible:
                reason = (
                    "retest-open"
                    if retest.verdict is None
                    else "retest-inconclusive"
                    if retest.verdict is RetestVerdict.INCONCLUSIVE
                    else "retest-legacy-unverified"
                )
                unresolved.append(
                    ReportUnresolved(
                        reason=reason,
                        detail="Retest is open, inconclusive or lacks independent verified proof.",
                        related_ids=(finding.id, retest.id),
                        data=retest.model_dump(mode="json"),
                    )
                )
            else:
                verified_retests.append(retest)
        retests = tuple(
            ReportFact(
                id=retest.id,
                kind="retest",
                status=retest.verdict.value if retest.verdict else "open",
                evidence_refs=(
                    *retest.verification_refs,
                    *retest.control_refs,
                    *retest.cleanup_refs,
                    *retest.cleanup_verification_refs,
                ),
                data={
                    "summary": retest.summary,
                    "proof_status": retest.proof_status,
                    "override_reason": retest.override_reason,
                    "created_by": retest.created_by,
                    "created_at": retest.created_at.isoformat(),
                    "finished_at": (
                        retest.finished_at.isoformat() if retest.finished_at else None
                    ),
                },
            )
            for retest in verified_retests
        )
        all_refs = tuple(
            dict.fromkeys(
                (
                    *proof_refs,
                    *verification_refs,
                    *bound_refs,
                    *(ref for item in impacts for ref in item.evidence_refs),
                    *(ref for item in retests for ref in item.evidence_refs),
                    *(
                        ref
                        for retest in retest_rows
                        for ref in (
                            *retest.cleanup_refs,
                            *retest.cleanup_verification_refs,
                        )
                    ),
                )
            )
        )
        resolved = self._resolve_refs(finding.operation_id, all_refs, unresolved)
        replay = self._replay(finding.operation_id, all_refs, resolved, unresolved)
        observations = self._observations(finding.operation_id, replay)
        assets = self._assets(finding, proof_refs, observations)
        if not assets:
            unresolved.append(
                ReportUnresolved(
                    reason="asset-provenance-missing",
                    detail=(
                        "No fingerprint or typed Surface provenance links this finding "
                        "to an asset."
                    ),
                    related_ids=(finding.id,),
                )
            )
        cleanup = self._cleanup(finding, impact_state, retest_rows, events, resolved, unresolved)
        return ReportChain(
            finding_id=finding.id,
            title=finding.title,
            status=finding.status.value,
            finding_version=finding.version,
            evidence_version=finding.evidence_version,
            summary=finding.summary,
            assets=assets,
            observations=observations,
            evidence_refs=tuple(
                dict.fromkeys((*proof_refs, *verification_refs, *bound_refs))
            ),
            replay=replay,
            verifications=verifications,
            impacts=impacts,
            retests=retests,
            cleanup=cleanup,
            unresolved=tuple(unresolved),
        )

    def _retest_is_current(self, finding: Finding, retest: Any) -> bool:
        if retest.proof_status == "operator_override":
            return bool(retest.override_reason)
        if not retest.verification_refs:
            return False
        if retest.verdict is RetestVerdict.FIXED and not retest.control_refs:
            return False
        try:
            resolved = self.evidence.resolve_many(
                (*retest.verification_refs, *retest.control_refs),
                operation_id=finding.operation_id,
                positive=True,
            )
        except EvidenceResolutionError:
            return False
        for item in resolved:
            expected = (
                EvidenceRole.CONTROL
                if item.ref in retest.control_refs
                else EvidenceRole.REPRODUCTION
            )
            if item.ref.role is not expected:
                return False
            if (
                item.ref.kind is not EvidenceKind.RUN
                and not self.evidence.is_bound(item.ref, finding)
            ):
                return False
            if item.ref.kind is not EvidenceKind.RUN and not item.source_run_id:
                return False
        return True

    def _current_proof(
        self,
        finding: Finding,
        event: OperationEvent,
        refs: tuple[EvidenceRef, ...],
    ) -> bool:
        if (
            event.payload.get("proof_status") != "verified"
            or not is_independent_actor(str(event.payload.get("verifier") or ""))
        ):
            return False
        reproductions = [
            ref
            for ref in refs
            if ref.role is EvidenceRole.REPRODUCTION
            and ref.kind in (EvidenceKind.ARTIFACT, EvidenceKind.TRAFFIC)
        ]
        if len(reproductions) != 1 or not self.evidence.is_bound(reproductions[0], finding):
            return False
        try:
            oracle = (
                ExpectedFailureRule.model_validate(event.payload["expected_failure"])
                if event.payload.get("expected_failure") is not None
                else None
            )
            self.evidence.resolve_source_reproduction(
                refs,
                operation_id=finding.operation_id,
                positive=True,
                oracle=oracle,
            )
            for ref in refs:
                if ref.role is EvidenceRole.CONTROL:
                    self.evidence.resolve(ref, operation_id=finding.operation_id)
        except (EvidenceResolutionError, ValueError):
            return False
        return True

    def _unresolved_verification(self, event: OperationEvent) -> ReportUnresolved:
        verification_id = str(event.payload.get("verification_id") or event.id)
        verdict = str(event.payload.get("verdict") or event.event_type)
        fingerprint = str(event.payload.get("plan_fingerprint") or "")
        plan = self.replay.plan(event.operation_id, fingerprint) if fingerprint else None
        reason = (
            "verification-blocked"
            if verdict == "blocked"
            else "verification-inconclusive"
            if verdict == "inconclusive"
            else "verification-unlinked"
        )
        return ReportUnresolved(
            reason=reason,
            detail=(
                f"Verification {verification_id} is {verdict}: "
                f"{event.payload.get('reason') or 'not linked to a validated finding'}"
            ),
            related_ids=(
                verification_id,
                *(
                    str(item.get("run_id"))
                    for item in event.payload.get("observations") or []
                    if isinstance(item, dict) and item.get("run_id")
                ),
            ),
            data={
                "verification_id": verification_id,
                "verdict": verdict,
                "plan_fingerprint": fingerprint,
                "plan": plan,
                "observations": event.payload.get("observations") or [],
                "evidence_refs": event.payload.get("evidence_refs") or [],
                "created_at": event.created_at.isoformat(),
            },
        )

    def _verification(
        self, event: OperationEvent, unresolved: list[ReportUnresolved]
    ) -> ReportFact:
        verification_id = str(event.payload.get("verification_id") or event.id)
        fingerprint = str(event.payload.get("plan_fingerprint") or "")
        plan = self.replay.plan(event.operation_id, fingerprint) if fingerprint else None
        if plan is None:
            unresolved.append(
                ReportUnresolved(
                    reason="verification-plan-missing",
                    detail="Historical verification has no durable redacted plan payload.",
                    related_ids=(verification_id,),
                )
            )
        return ReportFact(
            id=verification_id,
            kind="verification",
            status=str(event.payload.get("verdict") or event.event_type),
            evidence_refs=_refs(event.payload.get("evidence_refs")),
            data={
                "plan_fingerprint": fingerprint,
                "plan": plan,
                "reason": str(event.payload.get("reason") or ""),
                "observations": event.payload.get("observations") or [],
                "created_at": event.created_at.isoformat(),
            },
        )

    def _resolve_refs(
        self,
        operation_id: str,
        refs: tuple[EvidenceRef, ...],
        unresolved: list[ReportUnresolved],
    ) -> dict[tuple[str, str, str], Any]:
        resolved: dict[tuple[str, str, str], Any] = {}
        for ref in refs:
            key = (ref.kind.value, ref.id, ref.role.value)
            try:
                resolved[key] = self.evidence.resolve(ref, operation_id=operation_id)
            except EvidenceResolutionError:
                unresolved.append(
                    ReportUnresolved(
                        reason="evidence-invalid",
                        detail=(
                            "A cited evidence ref is missing, foreign, stale or not "
                            "proof-grade."
                        ),
                        related_ids=(ref.id,),
                    )
                )
        return resolved

    def _replay(
        self,
        operation_id: str,
        refs: tuple[EvidenceRef, ...],
        resolved: dict[tuple[str, str, str], Any],
        unresolved: list[ReportUnresolved],
    ) -> tuple[ReportReplayStep, ...]:
        run_ids: set[str] = set()
        artifact_ids: dict[str, set[str]] = {}
        for ref in refs:
            item = resolved.get((ref.kind.value, ref.id, ref.role.value))
            source_run_id = ref.id if ref.kind is EvidenceKind.RUN else (
                item.source_run_id if item is not None else None
            )
            if source_run_id:
                run_ids.add(source_run_id)
                if ref.kind is EvidenceKind.ARTIFACT:
                    artifact_ids.setdefault(source_run_id, set()).add(ref.id)
        steps: list[ReportReplayStep] = []
        operation_traffic = self.traffic.for_operation(operation_id)
        for run_id in sorted(run_ids):
            run = self.runs.get_run(run_id)
            if run is None or run.operation_id != operation_id:
                unresolved.append(
                    ReportUnresolved(
                        reason="run-provenance-missing",
                        detail="The cited governed run is unavailable.",
                        related_ids=(run_id,),
                    )
                )
                continue
            template = self.replay.template_for_run(operation_id, run.id)
            template_redacted = bool(
                template and request_template_is_redacted(template.template)
            )
            observed = run.external_outcome.value == "observed" and run.status in (
                ToolRunStatus.COMPLETED,
                ToolRunStatus.FAILED,
            )
            if run.tool_id == "web.session":
                replayable = observed and template is not None and not template_redacted
            else:
                # Non-web runs replay through their persisted governed run
                # parameters, not through request templates.
                replayable = observed
            if template_redacted:
                unresolved.append(
                    ReportUnresolved(
                        reason="replay-template-redacted",
                        detail="A secret-bearing template needs a new explicit operator request.",
                        related_ids=(run.id,),
                    )
                )
            if run.tool_id == "web.session" and template is None:
                unresolved.append(
                    ReportUnresolved(
                        reason="replay-provenance-missing",
                        detail="The WebSession run predates durable request-template snapshots.",
                        related_ids=(run.id,),
                    )
                )
            if not observed:
                unresolved.append(
                    ReportUnresolved(
                        reason="run-unobserved",
                        detail="Timeout, unknown or unfinished runs cannot form a replay step.",
                        related_ids=(run.id,),
                    )
                )
            run_traffic = tuple(
                pair for pair in operation_traffic if pair.source_run_id == run.id
            )
            run_artifacts = tuple(sorted({
                *artifact_ids.get(run.id, set()),
                *(
                    artifact_id
                    for observation in self.observations.for_run(operation_id, run.id)
                    for artifact_id in observation.artifact_ids
                ),
                *(
                    artifact_id
                    for artifact_id in (run.stdout_artifact_id, run.stderr_artifact_id)
                    if artifact_id
                ),
            }))
            artifact_hashes: dict[str, str] = {}
            for artifact_id in run_artifacts:
                artifact = self.kernel.kernel.get_artifact(artifact_id)
                if artifact is not None and artifact.operation_id == operation_id:
                    artifact_hashes[artifact_id] = artifact.sha256
            steps.append(
                ReportReplayStep(
                    run_id=run.id,
                    tool_id=run.tool_id,
                    tool_version=run.tool_version,
                    status=run.status.value,
                    external_outcome=run.external_outcome.value,
                    started_at=run.started_at or run.created_at,
                    finished_at=run.finished_at,
                    template_id=template.template.id if template else None,
                    template_version=template.template.version if template else None,
                    template_sha256=template.sha256 if template else None,
                    artifact_ids=run_artifacts,
                    artifact_sha256=artifact_hashes,
                    traffic_ids=tuple(pair.id for pair in run_traffic),
                    traffic_sha256={pair.id: pair.sha256 for pair in run_traffic},
                    replayable=replayable,
                )
            )
        if steps:
            unresolved.append(
                ReportUnresolved(
                    reason="runtime-version-not-recorded",
                    detail=(
                        "tool_version is the adapter contract; the runtime binary "
                        "version is not universally recorded."
                    ),
                )
            )
        return tuple(steps)

    def _observations(
        self, operation_id: str, replay: tuple[ReportReplayStep, ...]
    ) -> tuple[ReportObservation, ...]:
        rows = {
            observation.id: observation
            for step in replay
            for observation in self.observations.for_run(operation_id, step.run_id)
        }
        return tuple(
            ReportObservation(
                id=item.id,
                run_id=item.run_id,
                kind=item.kind.value,
                parser_version=item.parser_version,
                artifact_ids=item.artifact_ids,
                created_at=item.created_at,
            )
            for item in sorted(rows.values(), key=lambda row: (row.created_at, row.id))
        )

    def _assets(
        self,
        finding: Finding,
        refs: tuple[EvidenceRef, ...],
        observations: tuple[ReportObservation, ...],
    ) -> tuple[ReportAsset, ...]:
        observation_ids = {item.id for item in observations}
        ref_ids = {ref.id for ref in refs}
        linked = [
            node
            for node in self.surface.nodes(finding.operation_id)
            if observation_ids.intersection(node.observation_ids)
            or ref_ids.intersection(ref.id for ref in node.evidence_refs)
        ]
        assets = [
            ReportAsset(
                id=node.id,
                kind=node.kind.value,
                value=node.label,
                revision=node.revision,
                status=node.status.value,
                evidence_refs=node.evidence_refs,
            )
            for node in sorted(linked, key=lambda item: item.id)
        ]
        record = self.playbooks.playbooks.get_fingerprint_for_finding(finding.id)
        if record is not None:
            assets.append(
                ReportAsset(
                    id=f"fingerprint:{finding.id}",
                    kind="fingerprint",
                    value=record.asset,
                    evidence_refs=refs,
                )
            )
        return tuple(assets)

    def _cleanup(
        self,
        finding: Finding,
        impact_state: Any,
        retests: list[Any],
        events: list[OperationEvent],
        resolved: dict[tuple[str, str, str], Any],
        unresolved: list[ReportUnresolved],
    ) -> ReportCleanup:
        plans = tuple(dict.fromkeys(
            attempt.rollback
            for attempt in impact_state.attempts
            if attempt.outcome == "confirmed" and attempt.rollback
        ))
        historical_cleanup_refs = tuple(
            dict.fromkeys(ref for retest in retests for ref in retest.cleanup_refs)
        )

        def current(ref: EvidenceRef) -> bool:
            if (ref.kind.value, ref.id, ref.role.value) not in resolved:
                return False
            item = resolved[(ref.kind.value, ref.id, ref.role.value)]
            if not item.source_run_id:
                return False
            return ref.kind is EvidenceKind.RUN or self.evidence.is_bound(ref, finding)

        cleanup_refs = tuple(ref for ref in historical_cleanup_refs if current(ref))
        local_ids = {
            ref.id
            for ref in cleanup_refs
            if (run := self._source_run(finding.operation_id, ref, resolved)) is not None
            and run.tool_id == "exploit.cleanup"
            and run.status is ToolRunStatus.COMPLETED
        }
        local_refs = tuple(ref for ref in cleanup_refs if ref.id in local_ids)
        target_refs = tuple(ref for ref in cleanup_refs if ref.id not in local_ids)
        verified_events = []
        known_execution_ids = {ref.id for ref in historical_cleanup_refs}
        known_verification_ids = {
            ref.id for retest in retests for ref in retest.cleanup_verification_refs
        }
        for event in events:
            execution = _refs(event.payload.get("cleanup_execution_refs"))
            verification = _refs(event.payload.get("cleanup_verification_refs"))
            if (
                event.event_type == "retest.cleanup-verified"
                and event.payload.get("finding_id") == finding.id
                and is_independent_actor(str(event.payload.get("verifier") or ""))
                and execution
                and verification
                and not {ref.id for ref in execution} & {ref.id for ref in verification}
                and {ref.id for ref in execution}.issubset(known_execution_ids)
                and {ref.id for ref in verification}.issubset(known_verification_ids)
                and all(current(ref) for ref in (*execution, *verification))
            ):
                verified_events.append(event)
        verified_execution_ids = {
            ref.id
            for event in verified_events
            for ref in _refs(event.payload.get("cleanup_execution_refs"))
        }
        target_verified = bool(target_refs) and all(
            ref.id in verified_execution_ids for ref in target_refs
        )
        verification_refs = tuple(
            dict.fromkeys(
                ref
                for event in verified_events
                for ref in _refs(event.payload.get("cleanup_verification_refs"))
            )
        )
        local = (
            ReportCleanupState.VERIFIED
            if local_refs and all(ref.id in verified_execution_ids for ref in local_refs)
            else ReportCleanupState.EXECUTED
            if local_refs
            else ReportCleanupState.UNKNOWN
            if not target_refs
            else ReportCleanupState.NOT_APPLICABLE
        )
        target = (
            ReportCleanupState.VERIFIED
            if target_verified
            else ReportCleanupState.EXECUTED
            if target_refs
            else ReportCleanupState.INCOMPLETE
            if plans
            else ReportCleanupState.NOT_APPLICABLE
        )
        local_verified = bool(local_refs) and local is ReportCleanupState.VERIFIED
        complete_dimensions = (
            (not target_refs or target_verified)
            and (not local_refs or local_verified)
        )
        state = (
            ReportCleanupState.NOT_APPLICABLE
            if not plans and not cleanup_refs
            else ReportCleanupState.INCOMPLETE
            if target is ReportCleanupState.INCOMPLETE
            else ReportCleanupState.VERIFIED
            if cleanup_refs and complete_dimensions
            else ReportCleanupState.EXECUTED
            if cleanup_refs
            else ReportCleanupState.UNKNOWN
        )
        if (plans or cleanup_refs) and state is not ReportCleanupState.VERIFIED:
            unresolved.append(
                ReportUnresolved(
                    reason="cleanup-not-verified",
                    detail=(
                        "Cleanup lacks independent verification for every applicable "
                        "local-staging and target-rollback dimension."
                    ),
                    related_ids=(finding.id,),
                )
            )
        return ReportCleanup(
            state=state,
            plan="\n".join(plans),
            local_staging=local,
            target_rollback=target,
            execution_refs=cleanup_refs,
            verification_refs=verification_refs,
        )

    def _source_run(
        self,
        operation_id: str,
        ref: EvidenceRef,
        resolved: dict[tuple[str, str, str], Any],
    ) -> ToolRun | None:
        if ref.kind is EvidenceKind.RUN:
            run = self.runs.get_run(ref.id)
            return run if run is not None and run.operation_id == operation_id else None
        item = resolved.get((ref.kind.value, ref.id, ref.role.value))
        if item is None or not item.source_run_id:
            return None
        run = self.runs.get_run(item.source_run_id)
        return run if run is not None and run.operation_id == operation_id else None

    @staticmethod
    def _capability_evidence(
        chain: dict[str, Any], invalidations: frozenset[str]
    ) -> dict[str, Any]:
        return {
            "achievements": chain["achievements"],
            "health": chain["health"],
            "invalidations": sorted(invalidations),
            "nodes": [
                {
                    key: value
                    for key, value in node.items()
                    if key not in {"current_access", "health", "health_reason"}
                }
                for node in chain["nodes"]
            ],
            "edges": chain["edges"],
        }

    def _capabilities(self, operation_id: str) -> dict[str, Any]:
        chain = self.capabilities.access_snapshot(operation_id).model_dump(
            mode="json", exclude={"drafts"}
        )
        for health in chain["health"]:
            health.pop("runtime_id", None)
        return chain

    def _build_redactor(self, operation_id: str) -> SecretRedactor:
        redactor = SecretRedactor()
        if self.vault is not None:
            for value in self.vault.redaction_values(operation_id):
                redactor.register(value)
                redactor.register_json(value)
                redactor.register_url(value)
                redactor.register_sha256(value)
        return redactor

    def _projection_fingerprint(
        self, operation_id: str, purpose: str, value: Any
    ) -> str:
        if self.vault is not None:
            return self.vault.projection_fingerprint(operation_id, purpose, value)
        key = load_master_key(self.operations.repository.database.path.parent / "vault.key")
        return keyed_projection_fingerprint(key, operation_id, purpose, value)

    def _redaction_fingerprint(self, operation_id: str) -> str:
        if self.vault is not None:
            return self.vault.redaction_fingerprint(operation_id)
        return _digest({"policy": "secret-redactor-v1", "vault": "not-configured"})


__all__ = ["ReportComposer"]
