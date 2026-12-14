"""Pure projection and deterministic follow-ups for the capability journal."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass

from samurai_ai.domain.capability_graph import (
    AccessAchievement,
    AccessEdge,
    AccessEdgeKind,
    AccessGraphSnapshot,
    AccessHypothesisDraft,
    AccessHypothesisKind,
    AccessHypothesisStatus,
    AccessNode,
    AccessNodeKind,
    CurrentAccess,
    SessionHealthState,
    SessionHealthTransition,
    access_draft_id,
    access_edge_id,
    access_node_id,
)
from samurai_ai.domain.evidence import EvidenceRef
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.killchain import Capability, CapabilityKind
from samurai_ai.domain.surface import SurfaceKind, SurfaceNode, SurfaceStatus
from samurai_ai.domain.web import WebSessionStatus


@dataclass(frozen=True)
class DraftTarget:
    host: str
    surface_node_id: str | None = None
    service: str = ""


class AccessGraphProjector:
    def __init__(self, runtime_id: str) -> None:
        self.runtime_id = runtime_id

    def project(
        self,
        operation_id: str,
        capabilities: Iterable[Capability],
        health: Iterable[SessionHealthTransition],
        web_statuses: Mapping[str, WebSessionStatus],
        drafts: Iterable[AccessHypothesisDraft],
        *,
        current_capability_ids: frozenset[str],
        current_health_session_ids: frozenset[str],
        conflicted_session_ids: frozenset[str],
    ) -> AccessGraphSnapshot:
        nodes: dict[str, AccessNode] = {}
        edges: dict[str, AccessEdge] = {}
        achievements: list[AccessAchievement] = []
        candidates: list[tuple[Capability, str]] = []
        session_ids: set[str] = set()
        capability_history = tuple(capabilities)
        latest_privilege_all: dict[tuple[str, str], str] = {}
        for capability in capability_history:
            context = capability.access
            if (
                capability.kind is CapabilityKind.PRIVILEGE_LEVEL
                and context is not None
                and context.session_id
                and context.asset
            ):
                latest_privilege_all[(context.session_id, context.asset)] = capability.id
        for capability in capability_history:
            if capability.access is None:
                continue
            context = capability.access
            achievements.append(
                AccessAchievement(
                    id=capability.id,
                    kind=capability.kind.value,
                    phase=capability.phase,
                    subject=capability.subject,
                    evidence_refs=capability.evidence_refs,
                    context=context,
                    created_by=capability.created_by,
                    created_at=capability.created_at,
                )
            )
            self._project_capability(operation_id, capability, nodes, edges)
            if context.session_id:
                session_ids.add(context.session_id)
                if capability.id not in current_capability_ids:
                    continue
                if context.asset and context.identity_id:
                    candidates.append((capability, context.identity_id))
                elif (
                    capability.kind is CapabilityKind.PRIVILEGE_LEVEL
                    and context.asset
                    and context.after_identity_id
                ):
                    candidates.append((capability, context.after_identity_id))

        health_history = tuple(health)
        latest_health: dict[str, SessionHealthTransition] = {}
        for recorded in health_history:
            latest_health[recorded.session_id] = recorded
            session_ids.add(recorded.session_id)
        for session_id in session_ids:
            node_id = access_node_id(operation_id, AccessNodeKind.SESSION, session_id)
            node = nodes.get(node_id)
            latest = latest_health.get(session_id)
            if node is None:
                if latest is None:
                    continue
                node = _node(
                    operation_id,
                    AccessNodeKind.SESSION,
                    session_id,
                    (latest.capability_id,) if latest.capability_id else (),
                    latest.evidence_refs,
                )
            state = latest.state if latest else SessionHealthState.STALE
            reason = latest.reason if latest else "no session health evidence"
            current = bool(
                latest
                and latest.state is SessionHealthState.OPEN
                and latest.runtime_id == self.runtime_id
                and session_id in current_health_session_ids
            )
            if latest and latest.state is SessionHealthState.OPEN and not current:
                state = SessionHealthState.STALE
                reason = "live session authority belongs to an unavailable runtime"
            if session_id not in current_health_session_ids:
                state, current = SessionHealthState.STALE, False
                reason = "session health evidence is invalid or stale"
            if session_id in conflicted_session_ids:
                state, current = SessionHealthState.STALE, False
                reason = "session has conflicting authenticated identity or asset bindings"
            web_status = web_statuses.get(session_id)
            if web_status is WebSessionStatus.CLOSED:
                state, current = SessionHealthState.CLOSED, False
                reason = "persisted WebSession is closed"
            elif web_status is WebSessionStatus.EXPIRED:
                state, current = SessionHealthState.STALE, False
                reason = "persisted WebSession authority expired"
            nodes[node_id] = node.model_copy(
                update={
                    "health": state,
                    "health_reason": reason,
                    "current_access": current,
                }
            )

        current_by_asset: dict[str, CurrentAccess] = {}
        rank = {"read": 0, "user": 1, "write": 2, "root": 3}
        latest_privilege: dict[tuple[str, str], int] = {}
        blocked_privilege_keys = {
            key
            for key, capability_id in latest_privilege_all.items()
            if capability_id not in current_capability_ids
        }
        for index, (capability, _identity_id) in enumerate(candidates):
            privilege_context = capability.access
            if (
                capability.kind is CapabilityKind.PRIVILEGE_LEVEL
                and privilege_context is not None
                and privilege_context.session_id
                and privilege_context.asset
            ):
                latest_privilege[
                    (privilege_context.session_id, privilege_context.asset)
                ] = index
        for index, (capability, identity_id) in enumerate(candidates):
            current_context = capability.access
            if (
                current_context is None
                or not current_context.session_id
                or not current_context.asset
            ):
                continue
            session = nodes.get(
                access_node_id(
                    operation_id, AccessNodeKind.SESSION, current_context.session_id
                )
            )
            if session is None or not session.current_access:
                continue
            privilege_key = (current_context.session_id, current_context.asset)
            if privilege_key in blocked_privilege_keys:
                continue
            privilege_fold = latest_privilege.get(privilege_key)
            if privilege_fold is not None and index < privilege_fold:
                continue
            level = _access_level(capability)
            previous = current_by_asset.get(current_context.asset)
            if previous is not None and rank[previous.level] >= rank[level]:
                continue
            current_by_asset[current_context.asset] = CurrentAccess(
                asset=current_context.asset,
                level=level,
                session_id=current_context.session_id,
                identity_id=identity_id,
                capability_id=capability.id,
                evidence_refs=capability.evidence_refs,
            )
        for access in current_by_asset.values():
            node_id = access_node_id(operation_id, AccessNodeKind.ASSET, access.asset)
            node = nodes.get(node_id)
            if node is not None:
                nodes[node_id] = node.model_copy(update={"current_access": True})
        used_sessions = {access.session_id for access in current_by_asset.values()}
        for session_id in session_ids - used_sessions:
            node_id = access_node_id(operation_id, AccessNodeKind.SESSION, session_id)
            node = nodes.get(node_id)
            if node is not None and node.current_access:
                nodes[node_id] = node.model_copy(update={"current_access": False})

        return AccessGraphSnapshot(
            operation_id=operation_id,
            achievements=tuple(achievements),
            nodes=tuple(sorted(nodes.values(), key=lambda item: (item.kind.value, item.key))),
            edges=tuple(sorted(edges.values(), key=lambda item: (item.kind.value, item.id))),
            health=health_history,
            drafts=tuple(sorted(drafts, key=lambda item: item.id)),
            current=tuple(sorted(current_by_asset.values(), key=lambda item: item.asset)),
        )

    def _project_capability(
        self,
        operation_id: str,
        capability: Capability,
        nodes: dict[str, AccessNode],
        edges: dict[str, AccessEdge],
    ) -> None:
        context = capability.access
        if context is None:
            return
        refs = capability.evidence_refs
        cap_ids = (capability.id,)

        def add_node(kind: AccessNodeKind, key: str | None) -> str | None:
            if not key:
                return None
            draft = _node(operation_id, kind, key, cap_ids, refs)
            nodes[draft.id] = _merge_node(nodes.get(draft.id), draft)
            return draft.id

        def add_edge(
            kind: AccessEdgeKind, source_id: str | None, target_id: str | None
        ) -> None:
            if not source_id or not target_id or source_id == target_id:
                return
            draft = AccessEdge(
                id=access_edge_id(operation_id, kind, source_id, target_id),
                operation_id=operation_id,
                kind=kind,
                source_id=source_id,
                target_id=target_id,
                capability_ids=cap_ids,
                evidence_refs=refs,
            )
            edges[draft.id] = _merge_edge(edges.get(draft.id), draft)

        credential = add_node(AccessNodeKind.CREDENTIAL, context.credential_ref)
        identity = add_node(AccessNodeKind.IDENTITY, context.identity_id)
        session = add_node(AccessNodeKind.SESSION, context.session_id)
        asset = add_node(AccessNodeKind.ASSET, context.asset)
        add_edge(AccessEdgeKind.CREDENTIAL_FOR, credential, identity)
        add_edge(AccessEdgeKind.AUTHENTICATED_WITH, credential, session)
        add_edge(AccessEdgeKind.AUTHENTICATED_AS, identity, session)
        add_edge(AccessEdgeKind.ACCESSES, session, asset)
        if capability.kind is CapabilityKind.COMMAND_EXECUTION:
            add_edge(AccessEdgeKind.EXECUTED_AS, session, identity)
        elif capability.kind in (CapabilityKind.DATA_READ, CapabilityKind.DATA_WRITE):
            add_edge(AccessEdgeKind.OBSERVED_AS, session, identity)
        if capability.kind is CapabilityKind.PRIVILEGE_LEVEL:
            before_identity = add_node(
                AccessNodeKind.IDENTITY, context.before_identity_id
            )
            after_identity = add_node(AccessNodeKind.IDENTITY, context.after_identity_id)
            before_key = _privilege_key(
                context.asset, context.before_identity_id, context.before_privilege
            )
            after_key = _privilege_key(
                context.asset, context.after_identity_id, context.after_privilege
            )
            before = add_node(AccessNodeKind.PRIVILEGE, before_key)
            after = add_node(AccessNodeKind.PRIVILEGE, after_key)
            add_edge(AccessEdgeKind.PRIVILEGE_BEFORE, session, before)
            add_edge(AccessEdgeKind.PRIVILEGE_AFTER, session, after)
            add_edge(AccessEdgeKind.PRIVILEGE_TRANSITION, before, after)
            add_edge(AccessEdgeKind.EXECUTED_AS, session, before_identity)
            add_edge(AccessEdgeKind.EXECUTED_AS, session, after_identity)


def surface_targets(nodes: Iterable[SurfaceNode]) -> tuple[DraftTarget, ...]:
    targets: dict[str, DraftTarget] = {}
    for node in nodes:
        if node.status is not SurfaceStatus.CURRENT:
            continue
        host = str(node.attributes.get("host") or "").strip().casefold()
        if node.kind is SurfaceKind.HOST:
            host = host or node.key.casefold()
        if not host:
            continue
        service = node.key if node.kind is SurfaceKind.SERVICE else ""
        target = DraftTarget(host=host, surface_node_id=node.id, service=service)
        previous = targets.get(host)
        if previous is None or (service and not previous.service):
            targets[host] = target
    return tuple(
        sorted(targets.values(), key=lambda item: (item.host, item.surface_node_id or ""))[:32]
    )


def drafts_for_capability(
    capability: Capability,
    targets: tuple[DraftTarget, ...],
    *,
    scope_allowed: Callable[[str], bool],
) -> tuple[AccessHypothesisDraft, ...]:
    context = capability.access
    if context is None:
        return ()
    drafts: list[AccessHypothesisDraft] = []
    for target in targets:
        if target.host == context.asset:
            continue
        kinds: list[AccessHypothesisKind] = []
        if context.credential_ref:
            kinds.append(AccessHypothesisKind.CREDENTIAL_REUSE)
        if capability.kind in (
            CapabilityKind.AUTHENTICATED_SESSION,
            CapabilityKind.COMMAND_EXECUTION,
            CapabilityKind.PRIVILEGE_LEVEL,
        ):
            kinds.append(AccessHypothesisKind.PIVOT)
        for kind in kinds:
            allowed = bool(scope_allowed(target.host))
            drafts.append(
                _draft(
                    capability,
                    kind,
                    target.host,
                    surface_node_id=target.surface_node_id,
                    allowed=allowed,
                )
            )
    if context.asset:
        service_target = next(
            (target for target in targets if target.host == context.asset and target.service),
            None,
        )
        if capability.kind in (
            CapabilityKind.AUTHENTICATED_SESSION,
            CapabilityKind.COMMAND_EXECUTION,
        ) and service_target is not None:
            drafts.append(
                _draft(
                    capability,
                    AccessHypothesisKind.REACHABLE_SERVICE,
                    context.asset,
                    surface_node_id=service_target.surface_node_id,
                    allowed=bool(scope_allowed(context.asset)),
                )
            )
        if capability.kind is CapabilityKind.PRIVILEGE_LEVEL:
            drafts.append(
                _draft(
                    capability,
                    AccessHypothesisKind.PRIVILEGE_PATH,
                    context.asset,
                    allowed=bool(scope_allowed(context.asset)),
                )
            )
    return tuple(sorted(drafts, key=lambda item: item.id))


def _draft(
    capability: Capability,
    kind: AccessHypothesisKind,
    target: str,
    *,
    surface_node_id: str | None = None,
    allowed: bool,
) -> AccessHypothesisDraft:
    actions = {
        AccessHypothesisKind.CREDENTIAL_REUSE: (
            f"Test credential reference reuse on {target} with an independent benign verifier",
            "Stop after one governed authentication verdict, refusal, or budget exhaustion.",
        ),
        AccessHypothesisKind.REACHABLE_SERVICE: (
            f"Enumerate the observed service on {target} through the proven session",
            "Stop after service evidence is captured or the existing session becomes unavailable.",
        ),
        AccessHypothesisKind.PRIVILEGE_PATH: (
            f"Identify a falsifiable next privilege transition on {target}",
            "Stop after before/after privilege evidence, a negative control, or budget exhaustion.",
        ),
        AccessHypothesisKind.PIVOT: (
            f"Assess a governed pivot candidate from the proven asset to {target}",
            "Stop before any connection unless scope, ROE, and execution approval allow the test.",
        ),
    }
    next_test, stop = actions[kind]
    allowed_state = (
        AccessHypothesisStatus.READY if allowed else AccessHypothesisStatus.BLOCKED
    )
    return AccessHypothesisDraft(
        id=access_draft_id(capability.operation_id, kind, capability.id, target),
        operation_id=capability.operation_id,
        source_capability_id=capability.id,
        kind=kind,
        target=target,
        surface_node_id=surface_node_id,
        title=f"{kind.value}: {target}"[:200],
        next_test=next_test,
        stop_condition=stop,
        risk=(
            _risk_for(kind)
        ),
        status=allowed_state,
        reason="" if allowed else "outside current operation scope",
        evidence_refs=capability.evidence_refs,
    )


def _risk_for(kind: AccessHypothesisKind) -> RiskClass:
    return RiskClass.R1 if kind is AccessHypothesisKind.REACHABLE_SERVICE else RiskClass.R3


def _node(
    operation_id: str,
    kind: AccessNodeKind,
    key: str,
    capability_ids: tuple[str, ...],
    refs: tuple[EvidenceRef, ...],
) -> AccessNode:
    label = key
    if kind is AccessNodeKind.CREDENTIAL:
        label = f"vault:{key}"
    return AccessNode(
        id=access_node_id(operation_id, kind, key),
        operation_id=operation_id,
        kind=kind,
        key=key,
        label=label,
        capability_ids=capability_ids,
        evidence_refs=refs,
    )


def _merge_node(existing: AccessNode | None, draft: AccessNode) -> AccessNode:
    if existing is None:
        return draft
    return existing.model_copy(
        update={
            "capability_ids": tuple(
                dict.fromkeys((*existing.capability_ids, *draft.capability_ids))
            ),
            "evidence_refs": _merge_refs(existing.evidence_refs, draft.evidence_refs),
        }
    )


def _merge_edge(existing: AccessEdge | None, draft: AccessEdge) -> AccessEdge:
    if existing is None:
        return draft
    return existing.model_copy(
        update={
            "capability_ids": tuple(
                dict.fromkeys((*existing.capability_ids, *draft.capability_ids))
            ),
            "evidence_refs": _merge_refs(existing.evidence_refs, draft.evidence_refs),
        }
    )


def _merge_refs(
    left: tuple[EvidenceRef, ...], right: tuple[EvidenceRef, ...]
) -> tuple[EvidenceRef, ...]:
    return tuple(dict.fromkeys((*left, *right)))


def _privilege_key(asset: str | None, identity: str | None, privilege: str | None) -> str:
    return f"{asset or ''}|{identity or ''}|{privilege or ''}"


def _access_level(capability: Capability) -> str:
    if capability.kind is CapabilityKind.PRIVILEGE_LEVEL:
        privilege = (capability.access.after_privilege if capability.access else "") or ""
        if privilege.casefold() in {"root", "system", "administrator", "domain-admin"}:
            return "root"
        return "user"
    if capability.kind is CapabilityKind.DATA_READ:
        return "read"
    if capability.kind is CapabilityKind.DATA_WRITE:
        return "write"
    return "user"


__all__ = [
    "AccessGraphProjector",
    "DraftTarget",
    "drafts_for_capability",
    "surface_targets",
]
