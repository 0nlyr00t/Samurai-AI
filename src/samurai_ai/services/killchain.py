"""Phase overrides: when the operator knows the rail is wrong.

The rail itself is derived from proven state, so an override is the exception —
it is journaled with actor and reason, and it is not a second source of phase
truth: clearing it puts the derived phase back in charge.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from uuid import uuid4

from pydantic import ValidationError

from samurai_ai.domain.capability_graph import (
    HEALTH_REASON_CODES,
    AccessContext,
    AccessGraphSnapshot,
    AccessHypothesisDraft,
    AccessHypothesisStatus,
    SessionHealthState,
    SessionHealthTransition,
    capability_event_fingerprint,
)
from samurai_ai.domain.evidence import EvidenceRef, is_independent_actor
from samurai_ai.domain.graph import GraphNode
from samurai_ai.domain.kernel import FindingStatus, KernelError
from samurai_ai.domain.killchain import (
    Capability,
    CapabilityKind,
    CapabilityPredicate,
    chains_for,
)
from samurai_ai.domain.operations import Operation, OperationEvent
from samurai_ai.domain.web import WebSessionStatus
from samurai_ai.services.capability_graph import (
    AccessGraphProjector,
    drafts_for_capability,
    surface_targets,
)
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.surface import SurfaceRepository
from samurai_ai.storage.vault import VaultRepository
from samurai_ai.storage.web_sessions import WebSessionRepository

_ACTOR_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@:/-]{0,127}\Z")


class PhaseOverrideError(KernelError):
    """The phase is not one of the mode's phases."""


class KillchainService:
    """Operator phase overrides on top of the evidence-derived rail."""

    def __init__(self, operations: OperationService, kernel: KernelService) -> None:
        self.operations = operations
        self.kernel = kernel
        self.surfaces = SurfaceRepository(operations.repository.database)
        self.vault = VaultRepository(operations.repository.database)
        self.web_sessions = WebSessionRepository(operations.repository.database)
        self.graph = GraphRepository(operations.repository.database)
        self.runtime_id = f"runtime_{uuid4().hex[:16]}"
        self._evidence: EvidenceResolver | None = None

    @property
    def evidence(self) -> EvidenceResolver:
        if self._evidence is None:
            self._evidence = EvidenceResolver(self.operations, self.kernel)
        return self._evidence

    def phases(self, operation_id: str) -> tuple[str, ...]:
        operation = self.operations.get(operation_id)
        return chains_for(operation.mode)

    def override(self, operation_id: str, phase: str, reason: str, actor: str = "operator") -> None:
        """Put the rail on a phase the operator names, with the reason recorded."""
        phases = self.phases(operation_id)
        if phase not in phases:
            raise PhaseOverrideError(
                f"phase {phase!r} is not in this mode's chain: {', '.join(phases)}"
            )
        if not reason.strip():
            raise PhaseOverrideError("an override needs a reason")
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="killchain.phase.override",
                payload={"phase": phase, "reason": reason.strip()[:200], "actor": actor},
            )
        )

    def clear(self, operation_id: str, actor: str = "operator") -> None:
        """Drop the override and hand the phase back to the evidence."""
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="killchain.phase.auto",
                payload={"actor": actor},
            )
        )

    def achieve(
        self,
        operation_id: str,
        kind: CapabilityKind,
        phase: str,
        refs: tuple[EvidenceRef, ...],
        predicate: CapabilityPredicate,
        *,
        subject: str = "",
        actor: str = "operator",
    ) -> Capability:
        refs = tuple(dict.fromkeys(refs))
        self._validate_achievement_actor(operation_id, phase, actor)
        self.evidence.resolve_source_reproduction(
            refs, operation_id=operation_id, positive=True
        )
        capability = Capability(
            operation_id=operation_id,
            kind=kind,
            phase=phase,
            predicate=predicate,
            evidence_refs=refs,
            subject=subject.strip()[:200],
            created_by=actor.strip()[:200],
        )
        return self._persist_legacy_capability(capability)

    def _persist_legacy_capability(self, capability: Capability) -> Capability:
        with self.operations.repository.database.transaction():
            self._validate_achievement_actor(
                capability.operation_id, capability.phase, capability.created_by
            )
            self.evidence.resolve_source_reproduction(
                capability.evidence_refs,
                operation_id=capability.operation_id,
                positive=True,
            )
            existing = next(
                (
                    item
                    for item in self.achievements(capability.operation_id)
                    if capability_event_fingerprint(item)
                    == capability_event_fingerprint(capability)
                ),
                None,
            )
            if existing is not None:
                return existing
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=capability.operation_id,
                    event_type="capability.achieved",
                    payload=capability.model_dump(mode="json"),
                )
            )
            return capability

    def achieve_access(
        self,
        operation_id: str,
        kind: CapabilityKind,
        phase: str,
        refs: tuple[EvidenceRef, ...],
        predicate: CapabilityPredicate,
        access: AccessContext,
        *,
        actor: str = "operator",
    ) -> Capability:
        """Journal one typed access capability and its derived non-executable work."""
        refs = tuple(dict.fromkeys(refs))
        self._validate_achievement_actor(operation_id, phase, actor)
        self.evidence.resolve_source_reproduction(refs, operation_id=operation_id, positive=True)
        self._validate_access(operation_id, kind, access)
        subject = access.asset or access.credential_ref or access.session_id or kind.value
        capability = Capability(
            operation_id=operation_id,
            kind=kind,
            phase=phase,
            predicate=predicate,
            evidence_refs=refs,
            subject=subject,
            access=access,
            created_by=actor.strip()[:200],
        )
        return self._persist_access_capability(capability)

    def _persist_access_capability(self, capability: Capability) -> Capability:
        with self.operations.repository.database.transaction():
            self._validate_achievement_actor(
                capability.operation_id, capability.phase, capability.created_by
            )
            self.evidence.resolve_source_reproduction(
                capability.evidence_refs,
                operation_id=capability.operation_id,
                positive=True,
            )
            if capability.access is None:
                raise PhaseOverrideError("typed access capability requires access context")
            self._validate_access(
                capability.operation_id, capability.kind, capability.access
            )
            existing = next(
                (
                    item
                    for item in self.achievements(capability.operation_id)
                    if capability_event_fingerprint(item)
                    == capability_event_fingerprint(capability)
                ),
                None,
            )
            if existing is not None:
                return existing
            events = [
                OperationEvent(
                    operation_id=capability.operation_id,
                    event_type="capability.achieved",
                    payload=capability.model_dump(mode="json"),
                )
            ]
            if (
                capability.kind is CapabilityKind.AUTHENTICATED_SESSION
                and capability.access is not None
                and capability.access.session_id
            ):
                transition = SessionHealthTransition(
                    operation_id=capability.operation_id,
                    session_id=capability.access.session_id,
                    state=SessionHealthState.OPEN,
                    evidence_refs=capability.evidence_refs,
                    runtime_id=self.runtime_id,
                    actor=capability.created_by,
                    reason="authenticated_capability",
                    capability_id=capability.id,
                )
                events.append(self._health_event(transition))
            drafts = drafts_for_capability(
                capability,
                surface_targets(self.surfaces.nodes(capability.operation_id)),
                scope_allowed=lambda target: self._scope_allows_target(
                    self.operations.get(capability.operation_id), target
                ),
            )
            events.extend(
                OperationEvent(
                    operation_id=capability.operation_id,
                    event_type="capability.hypothesis.drafted",
                    payload=draft.model_dump(mode="json"),
                )
                for draft in drafts
            )
            self.operations.repository.append_events(tuple(events))
            return capability

    def record_session_health(
        self,
        operation_id: str,
        session_id: str,
        state: SessionHealthState,
        refs: tuple[EvidenceRef, ...],
        *,
        actor: str = "operator",
        reason: str,
    ) -> SessionHealthTransition:
        refs = tuple(dict.fromkeys(refs))
        if reason not in HEALTH_REASON_CODES:
            raise PhaseOverrideError("session health transition requires a closed reason code")
        if state is SessionHealthState.OPEN:
            raise PhaseOverrideError(
                "OPEN requires a new authenticated capability in the owning runtime"
            )
        self._validate_actor(actor)
        self.evidence.resolve_source_reproduction(refs, operation_id=operation_id, positive=True)
        record = self.web_sessions.get(operation_id, session_id)
        known = record is not None or any(
            item.access is not None and item.access.session_id == session_id
            for item in self.achievements(operation_id)
        )
        if not known or (session_id.startswith("web_") and record is None):
            raise PhaseOverrideError("session health requires an owned known session")
        transition = SessionHealthTransition(
            operation_id=operation_id,
            session_id=session_id,
            state=state,
            evidence_refs=refs,
            runtime_id=self.runtime_id,
            actor=actor.strip()[:200],
            reason=reason.strip(),
        )
        self.operations.repository.append_event(self._health_event(transition))
        return transition

    def access_snapshot(self, operation_id: str) -> AccessGraphSnapshot:
        with self.operations.repository.database.transaction():
            return self._access_snapshot(operation_id)

    def _access_snapshot(self, operation_id: str) -> AccessGraphSnapshot:
        operation = self.operations.get(operation_id)
        achievements = self.achievements(operation_id)
        health = self._health_history(operation_id)
        invalidations = self.surfaces.invalidations(operation_id)
        current_capability_ids = frozenset(
            capability.id
            for capability in achievements
            if capability.access is not None
            and self._independent_actor(capability.created_by)
            and (
                capability.access.asset is None
                or self._scope_allows_target(operation, capability.access.asset)
            )
            and self._refs_are_current(
                capability.evidence_refs, operation_id, invalidations
            )
        )
        latest_health: dict[str, SessionHealthTransition] = {}
        for transition in health:
            latest_health[transition.session_id] = transition
        current_health_session_ids = frozenset(
            session_id
            for session_id, transition in latest_health.items()
            if self._independent_actor(transition.actor)
            and self._refs_are_current(
                transition.evidence_refs, operation_id, invalidations
            )
        )
        bindings: dict[str, set[tuple[str | None, str | None]]] = {}
        for capability in achievements:
            if (
                capability.kind is CapabilityKind.AUTHENTICATED_SESSION
                and capability.access is not None
                and capability.access.session_id
            ):
                bindings.setdefault(capability.access.session_id, set()).add(
                    (capability.access.identity_id, capability.access.asset)
                )
        conflicted = frozenset(
            session_id for session_id, values in bindings.items() if len(values) > 1
        )
        drafts = tuple(self._access_drafts(operation_id))
        refreshed = tuple(
            draft.model_copy(
                update={
                    "status": (
                        AccessHypothesisStatus.READY
                        if self._scope_allows_target(operation, draft.target)
                        else AccessHypothesisStatus.BLOCKED
                    ),
                    "reason": (
                        ""
                        if self._scope_allows_target(operation, draft.target)
                        else "outside current operation scope"
                    ),
                }
            )
            for draft in drafts
        )
        return AccessGraphProjector(self.runtime_id).project(
            operation_id,
            achievements,
            health,
            {record.id: record.status for record in self.web_sessions.list(operation_id)},
            refreshed,
            current_capability_ids=current_capability_ids,
            current_health_session_ids=current_health_session_ids,
            conflicted_session_ids=conflicted,
        )

    def create_access_hypothesis(
        self, operation_id: str, task_id: str, draft_id: str
    ) -> GraphNode:
        with self.operations.repository.database.transaction():
            return self._create_access_hypothesis(operation_id, task_id, draft_id)

    def _create_access_hypothesis(
        self, operation_id: str, task_id: str, draft_id: str
    ) -> GraphNode:
        """Open a persisted draft without executing its next test."""
        operation = self.operations.get(operation_id)
        draft = next(
            (item for item in self.access_snapshot(operation_id).drafts if item.id == draft_id),
            None,
        )
        if draft is None:
            raise PhaseOverrideError("capability hypothesis draft is unavailable")
        if (
            draft.status is not AccessHypothesisStatus.READY
            or not self._scope_allows_target(operation, draft.target)
        ):
            raise PhaseOverrideError("capability hypothesis is outside current operation scope")
        graph = GraphService(self.operations, self.kernel, self.graph)
        existing = next(
            (
                node
                for node in graph.for_operation(operation_id)
                if node.payload.get("capability_draft_id") == draft.id
            ),
            None,
        )
        if existing is not None:
            return existing
        origin = graph.origin(operation_id, task_id, f"Access: {draft.target}")
        return graph.open_intent(
            operation_id,
            task_id,
            draft.title,
            origin.id,
            created_by="capability-graph",
            metadata={
                "capability_draft_id": draft.id,
                "source_capability_id": draft.source_capability_id,
                "capability_hypothesis_kind": draft.kind.value,
                "capability_hypothesis_version": draft.version,
                "target": draft.target,
                "surface_node_id": draft.surface_node_id,
                "next_test": draft.next_test,
                "stop_condition": draft.stop_condition,
                "expected_evidence": [kind.value for kind in draft.expected_evidence],
                "risk": draft.risk.value,
                "evidence_refs": [ref.model_dump(mode="json") for ref in draft.evidence_refs],
            },
        )

    def _validate_achievement_actor(self, operation_id: str, phase: str, actor: str) -> None:
        if phase not in self.phases(operation_id):
            raise PhaseOverrideError(f"phase {phase!r} is not in this operation's chain")
        self._validate_actor(actor)

    @staticmethod
    def _independent_actor(actor: str) -> bool:
        normalized = actor.strip().lower()
        if not normalized or not _ACTOR_ID.fullmatch(actor.strip()):
            return False
        return is_independent_actor(actor)

    @classmethod
    def _validate_actor(cls, actor: str) -> None:
        if not cls._independent_actor(actor):
            raise PhaseOverrideError("capability achievement requires a verifier or operator")

    @staticmethod
    def _scope_allows_target(operation: Operation, target: str) -> bool:
        decision = operation.scope.evaluate(target)
        return decision.allowed and decision.matched_rule is not None

    def _refs_are_current(
        self,
        refs: tuple[EvidenceRef, ...],
        operation_id: str,
        invalidations: frozenset[str],
    ) -> bool:
        if any(ref.id in invalidations for ref in refs):
            return False
        try:
            self.evidence.resolve_source_reproduction(
                refs, operation_id=operation_id, positive=True
            )
        except ValueError:
            return False
        return True

    def _validate_access(
        self, operation_id: str, kind: CapabilityKind, access: AccessContext
    ) -> None:
        required: dict[CapabilityKind, frozenset[str]] = {
            CapabilityKind.CREDENTIAL_ACQUIRED: frozenset({"credential_ref"}),
            CapabilityKind.AUTHENTICATED_SESSION: frozenset(
                {"identity_id", "session_id", "asset"}
            ),
            CapabilityKind.COMMAND_EXECUTION: frozenset(
                {"identity_id", "session_id", "asset"}
            ),
            CapabilityKind.PRIVILEGE_LEVEL: frozenset(
                {
                    "session_id",
                    "asset",
                    "before_identity_id",
                    "after_identity_id",
                    "before_privilege",
                    "after_privilege",
                }
            ),
            CapabilityKind.DATA_READ: frozenset({"identity_id", "session_id", "asset"}),
            CapabilityKind.DATA_WRITE: frozenset({"identity_id", "session_id", "asset"}),
        }
        allowed: dict[CapabilityKind, frozenset[str]] = {
            CapabilityKind.CREDENTIAL_ACQUIRED: frozenset(
                {"credential_ref", "identity_id", "asset"}
            ),
            CapabilityKind.AUTHENTICATED_SESSION: frozenset(
                {"credential_ref", "identity_id", "session_id", "asset"}
            ),
            CapabilityKind.COMMAND_EXECUTION: frozenset(
                {"credential_ref", "identity_id", "session_id", "asset"}
            ),
            CapabilityKind.PRIVILEGE_LEVEL: frozenset(
                {
                    "session_id",
                    "asset",
                    "before_identity_id",
                    "after_identity_id",
                    "before_privilege",
                    "after_privilege",
                }
            ),
            CapabilityKind.DATA_READ: frozenset(
                {"credential_ref", "identity_id", "session_id", "asset"}
            ),
            CapabilityKind.DATA_WRITE: frozenset(
                {"credential_ref", "identity_id", "session_id", "asset"}
            ),
        }
        if kind not in required:
            raise PhaseOverrideError(f"{kind.value} does not support typed access context")
        values = {
            field
            for field in AccessContext.model_fields
            if getattr(access, field) is not None
        }
        missing = sorted(required[kind] - values)
        unexpected = sorted(values - allowed[kind])
        if missing or unexpected:
            raise PhaseOverrideError(
                f"invalid {kind.value} access fields; missing={missing}, unexpected={unexpected}"
            )
        if access.asset is not None and not self._scope_allows_target(
            self.operations.get(operation_id), access.asset
        ):
            raise PhaseOverrideError("capability asset is outside operation scope")
        if (
            access.credential_ref is not None
            and self.vault.visible_metadata_by_id(operation_id, access.credential_ref)
            is None
        ):
            raise PhaseOverrideError("credential reference is missing or not visible to operation")
        if access.session_id and access.session_id.startswith("web_"):
            record = self.web_sessions.get(operation_id, access.session_id)
            if record is None:
                raise PhaseOverrideError("WebSession is missing or foreign")
            if (
                kind is CapabilityKind.AUTHENTICATED_SESSION
                and record.status is not WebSessionStatus.OPEN
            ):
                raise PhaseOverrideError("closed or expired WebSession cannot prove current access")
        if kind is CapabilityKind.PRIVILEGE_LEVEL and (
            access.before_identity_id,
            access.before_privilege,
        ) == (
            access.after_identity_id,
            access.after_privilege,
        ):
            raise PhaseOverrideError("privilege transition must change identity or privilege")

    @staticmethod
    def _health_event(transition: SessionHealthTransition) -> OperationEvent:
        return OperationEvent(
            operation_id=transition.operation_id,
            event_type="capability.session.health",
            payload=transition.model_dump(mode="json"),
        )

    def _health_history(self, operation_id: str) -> tuple[SessionHealthTransition, ...]:
        transitions: list[SessionHealthTransition] = []
        for event in self.operations.events(operation_id):
            if event.event_type != "capability.session.health":
                continue
            try:
                transitions.append(SessionHealthTransition.model_validate(event.payload))
            except ValidationError as exc:
                raise PhaseOverrideError("invalid capability session health event") from exc
        return tuple(transitions)

    def _access_drafts(self, operation_id: str) -> tuple[AccessHypothesisDraft, ...]:
        drafts: list[AccessHypothesisDraft] = []
        for event in self.operations.events(operation_id):
            if event.event_type != "capability.hypothesis.drafted":
                continue
            try:
                drafts.append(AccessHypothesisDraft.model_validate(event.payload))
            except ValidationError as exc:
                raise PhaseOverrideError("invalid capability hypothesis event") from exc
        return tuple(drafts)

    def achievements(self, operation_id: str) -> tuple[Capability, ...]:
        achievements: list[Capability] = []
        for event in self.operations.events(operation_id):
            if event.event_type != "capability.achieved":
                continue
            try:
                achievements.append(Capability.model_validate(event.payload))
            except ValidationError as exc:
                raise PhaseOverrideError("invalid capability event") from exc
        return tuple(achievements)

    def achieved_phase(
        self, operation_id: str, phases: Sequence[str] | None = None
    ) -> str | None:
        chain = tuple(phases or self.phases(operation_id))
        achieved = [item.phase for item in self.achievements(operation_id) if item.phase in chain]
        return max(achieved, key=chain.index) if achieved else None

    def reported_phase(
        self, operation_id: str, phases: Sequence[str] | None = None
    ) -> str | None:
        chain = tuple(phases or self.phases(operation_id))
        if "report" not in chain:
            return None
        findings = self.kernel.kernel.list_findings(operation_id)
        if any(
            finding.status in (FindingStatus.REPORTED, FindingStatus.FIXED)
            for finding in findings
        ):
            return "report"
        return None

    def active(self, operation_id: str) -> tuple[str, str] | None:
        """The override still in force, as (phase, reason); None when derived."""
        latest: tuple[str, str] | None = None
        for event in self.operations.repository.events(operation_id):
            if event.event_type == "killchain.phase.override":
                latest = (str(event.payload.get("phase", "")), str(event.payload.get("reason", "")))
            elif event.event_type == "killchain.phase.auto":
                latest = None
        return latest
