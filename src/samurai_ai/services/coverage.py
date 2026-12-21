"""Compute methodology coverage from SurfaceGraph and evidence-backed work."""

from __future__ import annotations

from samurai_ai.domain.coverage import (
    METHODOLOGY_RULES,
    CoverageItem,
    CoverageSnapshot,
    CoverageStatus,
    HypothesisDraft,
    MethodologyRule,
    coverage_id,
)
from samurai_ai.domain.exploration import ObservationScope
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.surface import (
    SurfaceEdge,
    SurfaceKind,
    SurfaceNode,
    SurfaceStatus,
    VersionConfidence,
)
from samurai_ai.services.graph import GraphService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.surface import SurfaceRepository


class CoverageError(ValueError):
    pass


class CoverageService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        surfaces: SurfaceRepository,
        graph: GraphRepository,
        *,
        rules: tuple[MethodologyRule, ...] = METHODOLOGY_RULES,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.surfaces = surfaces
        self.graph = graph
        self.rules = rules

    def snapshot(self, operation_id: str) -> CoverageSnapshot:
        operation = self.operations.get(operation_id)
        nodes = self.surfaces.nodes(operation_id)
        edges = self.surfaces.edges(operation_id)
        intents = [
            node
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.INTENT
        ]
        waivers = self._waivers(operation_id)
        items: list[CoverageItem] = []
        for node in nodes:
            for rule in self.rules:
                if rule.surface_kind is not node.kind:
                    continue
                item_id = coverage_id(rule, node)
                linked = tuple(
                    intent
                    for intent in intents
                    if intent.payload.get("coverage_id") == item_id
                    or (
                        intent.payload.get("surface_node_id") == node.id
                        and intent.payload.get("methodology_rule_id") == rule.id
                        and intent.payload.get("methodology_version") == rule.version
                    )
                )
                linked_ids = tuple(intent.id for intent in linked)
                target = _scope_target(node)
                if target and not operation.scope.evaluate(target).allowed:
                    state = CoverageStatus.NOT_APPLICABLE
                    reason = "outside operation scope"
                    blocker = "scope"
                elif node.status is SurfaceStatus.STALE:
                    state = CoverageStatus.STALE
                    reason = "surface evidence was invalidated"
                    blocker = "evidence"
                elif missing := _missing_prerequisites(rule, node, edges):
                    state = CoverageStatus.NOT_APPLICABLE
                    reason = "prerequisite not observed: " + ", ".join(missing)
                    blocker = "evidence"
                else:
                    state, reason, blocker = _linked_outcome(linked, self.graph)
                waiver = waivers.get(item_id)
                if (
                    waiver is not None
                    and state not in {
                        CoverageStatus.NOT_APPLICABLE,
                        CoverageStatus.COVERED,
                        CoverageStatus.NEGATIVE,
                    }
                ):
                    state = CoverageStatus.WAIVED
                    reason = f"operator waived: {waiver}"[:500]
                    blocker = ""
                items.append(
                    CoverageItem(
                        id=item_id,
                        operation_id=operation_id,
                        rule=rule,
                        node=node,
                        state=state,
                        reason=reason,
                        blocker=blocker,
                        linked_intent_ids=linked_ids,
                        priority=_priority(rule, node),
                    )
                )
        order = {
            CoverageStatus.STALE: 0,
            CoverageStatus.BLOCKED: 1,
            CoverageStatus.PENDING: 2,
            CoverageStatus.WAITING: 3,
            CoverageStatus.NEGATIVE: 4,
            CoverageStatus.COVERED: 5,
            CoverageStatus.WAIVED: 6,
            CoverageStatus.NOT_APPLICABLE: 7,
        }
        items.sort(
            key=lambda item: (
                order[item.state],
                -item.priority,
                item.node.kind.value,
                item.node.key,
                item.rule.id,
            )
        )
        return CoverageSnapshot(operation_id=operation_id, items=tuple(items))

    def drafts(
        self, operation_id: str, *, snapshot: CoverageSnapshot | None = None
    ) -> tuple[HypothesisDraft, ...]:
        """Only pending cells that are not already represented by an intent."""
        current = snapshot or self.snapshot(operation_id)
        return tuple(
            self._draft(item)
            for item in current.items
            if item.state is CoverageStatus.PENDING and not item.linked_intent_ids
        )

    def waive(
        self,
        operation_id: str,
        coverage_id_value: str,
        reason: str,
        *,
        actor: str = "operator",
    ) -> CoverageItem:
        """Record an explicit operator waiver for one applicable cell."""
        if actor != "operator":
            raise CoverageError("a coverage waiver belongs to the operator")
        reason = reason.strip()
        if not reason:
            raise CoverageError("a coverage waiver needs a reason")
        item = self.snapshot(operation_id).get(coverage_id_value)
        if item is None:
            raise CoverageError("coverage item is unavailable")
        if item.state is CoverageStatus.NOT_APPLICABLE:
            raise CoverageError("not-applicable coverage item needs no waiver")
        if item.state in {
            CoverageStatus.WAIVED,
            CoverageStatus.COVERED,
            CoverageStatus.NEGATIVE,
        }:
            return item
        with self.operations.repository.database.transaction():
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="coverage.waived",
                    payload={
                        "coverage_id": item.id,
                        "rule_id": item.rule.id,
                        "rule_version": item.rule.version,
                        "surface_node_id": item.node.id,
                        "reason": reason[:500],
                        "actor": actor,
                    },
                )
            )
            graph = GraphService(self.operations, self.kernel, self.graph)
            for intent in self.graph.for_operation(operation_id):
                if (
                    intent.kind is NodeKind.INTENT
                    and intent.payload.get("coverage_id") == item.id
                    and intent.state in _TERMINAL_STATES
                    and intent.payload.get("operator_decision") != "allowed"
                ):
                    graph.allow_blocker(intent.id, f"coverage waived: {reason}")
        updated = self.snapshot(operation_id).get(coverage_id_value)
        if updated is None:
            raise CoverageError("coverage item disappeared")
        return updated

    def _waivers(self, operation_id: str) -> dict[str, str]:
        waived: dict[str, str] = {}
        for payload in self.operations.repository.events_of_type(
            operation_id, "coverage.waived"
        ):
            if payload.get("actor") != "operator":
                continue
            coverage_id_value = str(payload.get("coverage_id") or "")
            reason = str(payload.get("reason") or "")
            if coverage_id_value and reason:
                waived[coverage_id_value] = reason
        return waived

    def create_hypothesis(
        self, operation_id: str, task_id: str, coverage_id_value: str
    ) -> GraphNode:
        """Explicitly open a draft; this never executes its next test."""
        snapshot = self.snapshot(operation_id)
        for node in self.graph.for_operation(operation_id):
            if (
                node.kind is NodeKind.INTENT
                and node.payload.get("coverage_id") == coverage_id_value
            ):
                return node
        item = snapshot.get(coverage_id_value)
        if item is None:
            raise CoverageError("coverage item is unavailable")
        if item.state is not CoverageStatus.PENDING:
            raise CoverageError(f"coverage item is {item.state.value}, not pending")
        draft = self._draft(item)
        graph = GraphService(self.operations, self.kernel, self.graph)
        origin = graph.origin(operation_id, task_id, f"Surface: {item.node.label}")
        return graph.open_intent(
            operation_id,
            task_id,
            draft.title,
            origin.id,
            priority=round(item.priority * 100),
            created_by="surface-coverage",
            metadata={
                "coverage_id": draft.coverage_id,
                "surface_node_id": draft.surface_node_id,
                "methodology_rule_id": draft.methodology_rule_id,
                "methodology_version": draft.methodology_version,
                "prerequisites": list(draft.prerequisites),
                "next_test": draft.next_test,
                "stop_condition": draft.stop_condition,
                "expected_evidence": [kind.value for kind in draft.expected_evidence],
                "required_auth": draft.required_auth,
                "default_budget": draft.default_budget,
                "risk": draft.risk.value,
                "observation_ids": list(item.observation_ids),
                "evidence_refs": [
                    ref.model_dump(mode="json") for ref in item.evidence_refs
                ],
            },
        )

    @staticmethod
    def _draft(item: CoverageItem) -> HypothesisDraft:
        rule = item.rule
        return HypothesisDraft(
            coverage_id=item.id,
            operation_id=item.operation_id,
            surface_node_id=item.node.id,
            methodology_rule_id=rule.id,
            methodology_version=rule.version,
            title=f"{rule.technique}: {item.node.label}"[:200],
            prerequisites=rule.prerequisites,
            next_test=f"{rule.technique}; target={item.node.label}",
            stop_condition=(
                "Stop after the expected proof is resolved, a falsifying result is "
                "recorded, or the default budget is exhausted."
            ),
            expected_evidence=rule.expected_proof,
            required_auth=rule.required_auth,
            default_budget=rule.default_budget,
            risk=rule.risk,
        )


_OPEN_STATES = frozenset({NodeState.OPEN, NodeState.RUNNING, NodeState.PAUSED})
_TERMINAL_STATES = frozenset({NodeState.BLOCKED, NodeState.EXHAUSTED, NodeState.DELETED})


def _linked_outcome(
    linked: tuple[GraphNode, ...], graph: GraphRepository
) -> tuple[CoverageStatus, str, str]:
    if not linked:
        return CoverageStatus.PENDING, "applicable check is not in the plan", ""
    outcomes = [
        _intent_outcome(intent, graph.targets(intent.id, "yields"))
        for intent in linked
    ]
    rank = {
        CoverageStatus.COVERED: 0,
        CoverageStatus.NEGATIVE: 1,
        CoverageStatus.WAITING: 2,
        CoverageStatus.PENDING: 3,
        CoverageStatus.BLOCKED: 4,
    }
    return min(outcomes, key=lambda outcome: rank[outcome[0]])


def _intent_outcome(
    intent: GraphNode, facts: list[GraphNode]
) -> tuple[CoverageStatus, str, str]:
    confirmed = [
        fact
        for fact in facts
        if fact.kind is NodeKind.FACT and fact.state is NodeState.CONFIRMED
    ]
    if intent.state is NodeState.DONE:
        if not confirmed:
            return CoverageStatus.BLOCKED, "closed without confirmed work evidence", "evidence"
        if any(fact.payload.get("result") != "negative" for fact in confirmed):
            return CoverageStatus.COVERED, "closed with resolved work evidence", ""
        if any(_scoped_negative(fact, intent) for fact in confirmed):
            return CoverageStatus.NEGATIVE, "closed with scoped negative evidence", ""
        return (
            CoverageStatus.BLOCKED,
            "negative evidence lacks an exact observation scope",
            "evidence",
        )
    if intent.state in _OPEN_STATES:
        if _is_waiting(intent):
            return (
                CoverageStatus.WAITING,
                f"waiting for prerequisite; revisit: {intent.text('revisit_condition')}"[:500],
                "",
            )
        return CoverageStatus.PENDING, "linked hypothesis is not closed", ""
    if intent.state in _TERMINAL_STATES:
        if _is_waiting(intent):
            return (
                CoverageStatus.WAITING,
                f"waiting for prerequisite; revisit: {intent.text('revisit_condition')}"[:500],
                "",
            )
        return CoverageStatus.BLOCKED, _terminal_reason((intent,)), "policy"
    return CoverageStatus.PENDING, "linked hypothesis is not closed", ""


def _is_waiting(intent: GraphNode) -> bool:
    payload = intent.payload
    revisit = str(payload.get("revisit_condition") or "").strip()
    if not revisit:
        return False
    prerequisites = payload.get("prerequisite_ids")
    not_before = payload.get("not_before")
    return bool(prerequisites) or bool(not_before)


def _scoped_negative(fact: GraphNode, intent: GraphNode) -> bool:
    raw = fact.payload.get("observation_scope")
    if not isinstance(raw, dict) or not raw:
        return False
    try:
        scope = ObservationScope.model_validate(raw)
    except ValueError:
        return False
    raw_intent = intent.payload.get("observation_scope")
    if isinstance(raw_intent, dict) and raw_intent:
        try:
            intended = ObservationScope.model_validate(raw_intent)
        except ValueError:
            return False
        return scope.same_boundaries(intended)
    return True


def _scope_target(node: SurfaceNode) -> str:
    return str(node.attributes.get("url") or node.attributes.get("host") or "")


def _missing_prerequisites(
    rule: MethodologyRule, node: SurfaceNode, edges: list[SurfaceEdge]
) -> tuple[str, ...]:
    return tuple(
        prerequisite
        for prerequisite in rule.prerequisites
        if not any(
            edge.kind.value == prerequisite
            and edge.target_id == node.id
            and edge.status is SurfaceStatus.CURRENT
            for edge in edges
        )
    )


def _terminal_reason(intents: tuple[GraphNode, ...]) -> str:
    terminal = [intent for intent in intents if intent.state in _TERMINAL_STATES]
    selected = terminal or list(intents)
    reasons = [
        str(intent.blocked_reason or intent.payload.get("reason") or intent.state.value)
        for intent in selected
    ]
    return "; ".join(dict.fromkeys(reasons))[:500] or "linked hypothesis is terminal"


def _priority(rule: MethodologyRule, node: SurfaceNode) -> float:
    confidence = {
        VersionConfidence.EXACT: 1.0,
        VersionConfidence.INFERRED: 0.5,
        VersionConfidence.UNKNOWN: 0.2,
    }
    factor = confidence[node.version_confidence] if node.kind is SurfaceKind.TECHNOLOGY else 1.0
    return round(rule.priority * factor, 4)


__all__ = ["CoverageError", "CoverageService"]
