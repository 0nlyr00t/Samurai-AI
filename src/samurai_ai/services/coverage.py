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
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState
from samurai_ai.domain.hypotheses import hypothesis_coverage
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
                elif any(
                    intent.id in hypothesis_coverage([intent]).tested_ids for intent in linked
                ):
                    state = CoverageStatus.COVERED
                    reason = "closed with resolved work evidence"
                    blocker = ""
                elif any(intent.state in _OPEN_STATES for intent in linked):
                    state = CoverageStatus.PENDING
                    reason = "linked hypothesis is not closed"
                    blocker = ""
                elif linked:
                    state = CoverageStatus.BLOCKED
                    reason = _terminal_reason(linked)
                    blocker = "policy"
                else:
                    state = CoverageStatus.PENDING
                    reason = "applicable check is not in the plan"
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
            CoverageStatus.COVERED: 3,
            CoverageStatus.NOT_APPLICABLE: 4,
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

    def drafts(self, operation_id: str) -> tuple[HypothesisDraft, ...]:
        return tuple(
            self._draft(item)
            for item in self.snapshot(operation_id).items
            if item.state is CoverageStatus.PENDING
        )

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
