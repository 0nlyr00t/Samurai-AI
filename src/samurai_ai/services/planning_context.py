"""Bounded, read-only snapshots for the structured exploration master."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated

from pydantic import AwareDatetime, Field, StringConstraints

from samurai_ai.domain.exploration import (
    BoundedId,
    BoundedLabel,
    BoundedReason,
    ExplorationMode,
    ObservationScope,
    PlanningWait,
    ReferenceIds,
    StrictModel,
)
from samurai_ai.domain.goal import MAX_OBJECTIVE, Goal
from samurai_ai.domain.graph import MAX_OPEN_INTENTS, GraphNode, NodeKind, NodeState
from samurai_ai.domain.observations import ObservationKind
from samurai_ai.domain.operations import OperationStatus
from samurai_ai.domain.time_governance import IntentTimeAssessment
from samurai_ai.services.completion import CompletionPolicy
from samurai_ai.services.coverage import CoverageService
from samurai_ai.services.ctf import CtfService
from samurai_ai.services.goals import GoalService
from samurai_ai.services.graph import GraphService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.time_governor import TimeGovernor
from samurai_ai.storage.observations import ObservationRepository

MAX_CONTEXT_ITEMS = 32
MAX_COVERAGE_DRAFTS = 16
MAX_HYPOTHESES = 16

ShortText = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]
ObjectiveText = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=MAX_OBJECTIVE),
]
LongText = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=MAX_OBJECTIVE)
]


class GoalContext(StrictModel):
    id: BoundedId
    objective: ObjectiveText
    finish_line: LongText = ""
    state: ShortText
    version: int = Field(ge=1)
    updated_at: AwareDatetime

    @classmethod
    def from_goal(cls, goal: Goal) -> GoalContext:
        return cls(
            id=goal.id,
            objective=goal.objective,
            finish_line=goal.finish_line,
            state=goal.state.value,
            version=goal.version,
            updated_at=goal.updated_at,
        )


class IntentContextItem(StrictModel):
    id: BoundedId
    task_id: BoundedId
    title: BoundedLabel
    state: ShortText
    priority: int = Field(ge=-1000, le=1000)
    parent_fact_ids: ReferenceIds = ()
    prerequisite_ids: ReferenceIds = ()
    goal_id: BoundedId | None = None
    coverage_id: BoundedId | None = None
    kind: ShortText = "exploration"
    dedup_key: str = Field(default="", max_length=64)
    next_test: ShortText = ""
    stop_condition: ShortText = ""
    revisit_condition: ShortText = ""
    not_before: AwareDatetime | None = None
    observation_scope: ObservationScope | None = None
    checkpoint: str = Field(default="", max_length=4000)
    attempt: int = Field(default=0, ge=0)
    prerequisite_without_fact: ReferenceIds = ()
    updated_at: AwareDatetime

    @classmethod
    def from_node(cls, node: GraphNode) -> IntentContextItem:
        raw_scope = node.payload.get("observation_scope")
        return cls(
            id=node.id,
            task_id=node.task_id,
            title=node.text(),
            state=node.state.value,
            priority=node.priority,
            parent_fact_ids=_strings(node.payload.get("parent_fact_ids")),
            prerequisite_ids=_strings(node.payload.get("prerequisite_ids")),
            goal_id=_optional_id(node.payload.get("goal_id")),
            coverage_id=_optional_id(node.payload.get("coverage_id")),
            kind=str(node.payload.get("kind", "exploration")),
            dedup_key=str(node.payload.get("dedup_key", "")),
            next_test=str(node.payload.get("next_test", ""))[:500],
            stop_condition=str(node.payload.get("stop_condition", ""))[:500],
            revisit_condition=str(node.payload.get("revisit_condition", ""))[:500],
            not_before=_optional_datetime(node.payload.get("not_before")),
            observation_scope=(
                ObservationScope.model_validate(raw_scope)
                if isinstance(raw_scope, dict) and raw_scope
                else None
            ),
            checkpoint=str(node.payload.get("checkpoint", ""))[:4000],
            attempt=_integer(node.payload.get("attempt", 0)),
            updated_at=node.updated_at,
        )


class FactContextItem(StrictModel):
    id: BoundedId
    task_id: BoundedId
    intent_id: BoundedId | None = None
    summary: str = Field(min_length=1, max_length=2000)
    state: ShortText
    result: ShortText
    revisit_condition: ShortText = ""
    run_ids: ReferenceIds = ()
    artifact_ids: ReferenceIds = ()
    created_at: AwareDatetime


class FindingContextItem(StrictModel):
    node_id: BoundedId
    finding_id: BoundedId
    task_id: BoundedId
    state: ShortText
    created_at: AwareDatetime


class HypothesisContextItem(StrictModel):
    id: BoundedId
    title: BoundedLabel
    status: ShortText
    category: ShortText = ""
    intent_id: BoundedId | None = None
    notes: ShortText = ""
    version: int = Field(ge=1)
    updated_at: AwareDatetime


class CoverageContextItem(StrictModel):
    coverage_id: BoundedId
    surface_node_id: BoundedId
    methodology_rule_id: BoundedId
    methodology_version: int = Field(ge=1)
    title: BoundedLabel
    prerequisites: ReferenceIds = ()
    next_test: BoundedReason
    stop_condition: BoundedReason
    required_auth: ShortText
    default_budget: int = Field(ge=1, le=1000)
    risk: ShortText


class ResearchContextItem(StrictModel):
    id: BoundedId
    task_id: BoundedId | None = None
    value: LongText
    created_at: AwareDatetime


class PlanningSnapshot(StrictModel):
    operation_id: BoundedId
    objective: ShortText = ""
    exploration_mode: ExplorationMode
    writer_epoch: int = Field(ge=1)
    operation_status: ShortText
    terminal: bool
    goals: Annotated[tuple[GoalContext, ...], Field(max_length=16)] = ()
    open_goal_ids: ReferenceIds = ()
    origin_ids: ReferenceIds = ()
    task_ids: ReferenceIds = ()
    intents: Annotated[tuple[IntentContextItem, ...], Field(max_length=MAX_CONTEXT_ITEMS)] = ()
    ready_intent_ids: ReferenceIds = ()
    running_intent_ids: ReferenceIds = ()
    ready_count: int = Field(default=0, ge=0)
    running_count: int = Field(default=0, ge=0)
    open_goal_count: int = Field(default=0, ge=0)
    open_intent_capacity: int = Field(default=0, ge=0)
    facts: Annotated[tuple[FactContextItem, ...], Field(max_length=MAX_CONTEXT_ITEMS)] = ()
    findings: Annotated[tuple[FindingContextItem, ...], Field(max_length=MAX_CONTEXT_ITEMS)] = ()
    hypotheses: Annotated[
        tuple[HypothesisContextItem, ...], Field(max_length=MAX_HYPOTHESES)
    ] = ()
    coverage_drafts: Annotated[
        tuple[CoverageContextItem, ...], Field(max_length=MAX_COVERAGE_DRAFTS)
    ] = ()
    coverage_gap_ids: ReferenceIds = ()
    research: Annotated[
        tuple[ResearchContextItem, ...], Field(max_length=16)
    ] = ()
    prerequisite_ids: ReferenceIds = ()
    time_assessments: Annotated[
        tuple[IntentTimeAssessment, ...], Field(max_length=MAX_CONTEXT_ITEMS)
    ] = ()
    available_capabilities: tuple[ShortText, ...] = ()
    max_observation_id: BoundedId | None = None
    max_fact_id: BoundedId | None = None
    max_finding_id: BoundedId | None = None
    completion_ready: bool = False
    goal_reached: bool = False
    fingerprint: str = Field(min_length=64, max_length=64)

    @property
    def has_active_work(self) -> bool:
        return self.ready_count > 0 or self.running_count > 0

    @property
    def has_open_goals(self) -> bool:
        return self.open_goal_count > 0

    @property
    def proven_complete(self) -> bool:
        return self.goal_reached and self.completion_ready and not self.has_open_goals


class PlanningContextService:
    """Read-only projection; no completion or graph mutation is reachable here."""

    def __init__(
        self,
        operations: OperationService,
        graph: GraphService,
        goals: GoalService,
        coverage: CoverageService,
        completion: CompletionPolicy,
        ctf: CtfService | None = None,
    ) -> None:
        self.operations = operations
        self.graph = graph
        self.goals = goals
        self.coverage = coverage
        self.completion = completion
        self.ctf = ctf
        self.observations = ObservationRepository(operations.repository.database)

    def load(
        self,
        operation_id: str,
        *,
        now: datetime | None = None,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> PlanningSnapshot:
        moment = now or datetime.now(UTC)
        operation = self.operations.get(operation_id)
        writer = self.operations.exploration_writer(operation_id)
        goals = self.goals.list(operation_id)
        nodes = self.graph.for_operation(operation_id)
        intents = [node for node in nodes if node.kind is NodeKind.INTENT]
        facts = [node for node in nodes if node.kind is NodeKind.FACT]
        findings = [node for node in nodes if node.kind is NodeKind.FINDING]
        raw_hypotheses = (
            self.ctf.list_hypotheses(operation_id) if self.ctf is not None else []
        )
        by_id = {node.id: node for node in nodes}
        if writer.exploration_mode is ExplorationMode.ENGINE:
            ready_ids = tuple(
                node.id
                for node in self.graph.ready_intents(
                    operation_id,
                    writer_epoch=writer.writer_epoch,
                    now=moment,
                    available_capabilities=available_capabilities,
                    busy_resources=busy_resources,
                )
            )
        else:
            ready_ids = tuple(
                node.id
                for node in intents
                if node.state is NodeState.OPEN
                and _not_before_due(node, moment)
                and self._legacy_prerequisites_met(node, by_id)
            )
        running_ids = tuple(node.id for node in intents if node.state is NodeState.RUNNING)
        events = self.operations.events(operation_id) if running_ids else []
        time_assessments = tuple(
            TimeGovernor.assess_intent(node, events, moment)
            for node in intents
            if node.state is NodeState.RUNNING
        )
        coverage_snapshot = self.coverage.snapshot(operation_id)
        drafts = self.coverage.drafts(operation_id, snapshot=coverage_snapshot)
        open_by_task: dict[str, int] = {}
        for node in intents:
            if node.open:
                open_by_task[node.task_id] = open_by_task.get(node.task_id, 0) + 1
        open_capacity = max(
            0, MAX_OPEN_INTENTS - max(open_by_task.values(), default=0)
        )
        open_goal_ids = tuple(goal.id for goal in goals if not goal.state.terminal)
        prerequisite_ids = tuple(
            dict.fromkeys(
                prerequisite
                for node in intents
                if node.id not in ready_ids and node.state in (NodeState.OPEN, NodeState.PAUSED)
                for prerequisite in _strings(node.payload.get("prerequisite_ids"))
            )
        )[:64]
        soft_prerequisite_cache: dict[str, bool] = {}

        def is_soft_prerequisite(prerequisite_id: str) -> bool:
            if prerequisite_id not in soft_prerequisite_cache:
                prerequisite = by_id.get(prerequisite_id)
                soft_prerequisite_cache[prerequisite_id] = bool(
                    prerequisite is not None
                    and prerequisite.kind is NodeKind.INTENT
                    and prerequisite.state
                    in (NodeState.DONE, NodeState.EXHAUSTED)
                    and not any(
                        fact.state is NodeState.CONFIRMED
                        for fact in self.graph.facts_of(prerequisite_id)
                    )
                )
            return soft_prerequisite_cache[prerequisite_id]
        completion = self.completion.snapshot(
            operation_id, coverage_snapshot=coverage_snapshot
        )
        latest_observation = self._latest_observation(operation_id)
        coverage_revisions = self._coverage_revisions(operation_id)
        fingerprint = _fingerprint(
            {
                "goals": [
                    [goal.id, goal.state.value, goal.version] for goal in goals
                ],
                "ready": ready_ids,
                "running": running_ids,
                "observation": latest_observation,
                "fact": facts[-1].id if facts else None,
                "finding": findings[-1].id if findings else None,
                "hypotheses": [
                    [item.id, item.status.value, item.version, item.intent_id]
                    for item in raw_hypotheses
                ],
                "coverage": coverage_revisions,
                "coverage_states": [
                    [item.id, item.state.value] for item in coverage_snapshot.items
                ],
                "coverage_gaps": list(coverage_snapshot.unresolved_ids),
                "open_intent_capacity": open_capacity,
                "prerequisites": prerequisite_ids,
                "operation": [operation.status.value, operation.version, operation.goal],
                "intents": [
                    [node.id, node.state.value, node.updated_at.isoformat()]
                    for node in intents
                ],
            }
        )
        fact_items = tuple(
            self._fact(node, nodes) for node in facts[-MAX_CONTEXT_ITEMS:]
        )
        research = tuple(
            ResearchContextItem(
                id=item.id,
                task_id=item.task_id,
                value=item.value,
                created_at=item.created_at,
            )
            for item in self.observations.for_operation(operation_id)
            if item.kind is ObservationKind.RESEARCH
        )[-16:]
        finding_items = tuple(
            FindingContextItem(
                node_id=node.id,
                finding_id=str(node.payload.get("finding_id", "")),
                task_id=node.task_id,
                state=node.state.value,
                created_at=node.created_at,
            )
            for node in findings[-MAX_CONTEXT_ITEMS:]
            if node.payload.get("finding_id")
        )
        return PlanningSnapshot(
            operation_id=operation_id,
            objective=operation.goal,
            exploration_mode=writer.exploration_mode,
            writer_epoch=writer.writer_epoch,
            operation_status=operation.status.value,
            terminal=operation.status is OperationStatus.COMPLETE,
            goals=tuple(GoalContext.from_goal(goal) for goal in goals[-16:]),
            open_goal_ids=open_goal_ids[:64],
            open_goal_count=len(open_goal_ids),
            open_intent_capacity=open_capacity,
            available_capabilities=tuple(sorted(available_capabilities)),
            origin_ids=tuple(
                node.id for node in nodes if node.kind is NodeKind.ORIGIN
            )[:64],
            task_ids=tuple(dict.fromkeys(node.task_id for node in nodes))[:64],
            intents=tuple(
                IntentContextItem.from_node(node).model_copy(
                    update={
                        "prerequisite_without_fact": tuple(
                            prerequisite
                            for prerequisite in _strings(
                                node.payload.get("prerequisite_ids")
                            )
                            if is_soft_prerequisite(prerequisite)
                        )
                    }
                )
                for node in intents[-MAX_CONTEXT_ITEMS:]
            ),
            ready_intent_ids=ready_ids[:64],
            running_intent_ids=running_ids[:64],
            ready_count=len(ready_ids),
            running_count=len(running_ids),
            facts=fact_items,
            findings=finding_items,
            hypotheses=tuple(
                HypothesisContextItem(
                    id=item.id,
                    title=item.title,
                    status=item.status.value,
                    category=item.category.value if item.category is not None else "",
                    intent_id=item.intent_id,
                    notes=item.notes[:500],
                    version=item.version,
                    updated_at=item.updated_at,
                )
                for item in raw_hypotheses[-MAX_HYPOTHESES:]
            ),
            coverage_drafts=tuple(
                CoverageContextItem(
                    coverage_id=draft.coverage_id,
                    surface_node_id=draft.surface_node_id,
                    methodology_rule_id=draft.methodology_rule_id,
                    methodology_version=draft.methodology_version,
                    title=draft.title,
                    prerequisites=draft.prerequisites,
                    next_test=draft.next_test[:500],
                    stop_condition=draft.stop_condition[:500],
                    required_auth=draft.required_auth,
                    default_budget=draft.default_budget,
                    risk=draft.risk.value,
                )
                for draft in drafts[:MAX_COVERAGE_DRAFTS]
            ),
            coverage_gap_ids=coverage_snapshot.unresolved_ids[:64],
            research=research,
            prerequisite_ids=prerequisite_ids,
            time_assessments=time_assessments,
            max_observation_id=latest_observation,
            max_fact_id=facts[-1].id if facts else None,
            max_finding_id=findings[-1].id if findings else None,
            completion_ready=completion.ready_to_complete,
            goal_reached=completion.goal_reached,
            fingerprint=fingerprint,
        )

    @staticmethod
    def _legacy_prerequisites_met(node: GraphNode, by_id: dict[str, GraphNode]) -> bool:
        for prerequisite_id in _strings(node.payload.get("prerequisite_ids")):
            prerequisite = by_id.get(prerequisite_id)
            if prerequisite is None:
                return False
            if prerequisite.kind is NodeKind.FACT:
                if prerequisite.state is not NodeState.CONFIRMED:
                    return False
            elif prerequisite.kind is NodeKind.INTENT and prerequisite.state is not NodeState.DONE:
                return False
        return True

    def _fact(self, node: GraphNode, nodes: list[GraphNode]) -> FactContextItem:
        parents = self.graph.graph.sources(node.id, "yields")
        return FactContextItem(
            id=node.id,
            task_id=node.task_id,
            intent_id=parents[0].id if parents else None,
            summary=node.text("summary"),
            state=node.state.value,
            result=str(node.payload.get("result", "success")),
            revisit_condition=str(node.payload.get("revisit_condition", ""))[:500],
            run_ids=_strings(node.payload.get("run_ids")),
            artifact_ids=_strings(node.payload.get("artifact_ids")),
            created_at=node.created_at,
        )

    def _latest_observation(self, operation_id: str) -> str | None:
        with self.operations.repository.database.connect() as connection:
            row = connection.execute(
                "SELECT id FROM observations WHERE operation_id = ? "
                "ORDER BY created_at DESC, id DESC LIMIT 1",
                (operation_id,),
            ).fetchone()
        return str(row["id"]) if row else None

    def _coverage_revisions(self, operation_id: str) -> list[list[object]]:
        with self.operations.repository.database.connect() as connection:
            rows = connection.execute(
                "SELECT id, revision FROM surface_nodes WHERE operation_id = ? "
                "ORDER BY id",
                (operation_id,),
            ).fetchall()
        return [[str(row["id"]), int(row["revision"])] for row in rows]


def validate_snapshot_wait(
    snapshot: PlanningSnapshot,
    wait: PlanningWait,
    *,
    now: datetime,
) -> bool:
    """Pure wait validation for shadow; no graph/service mutation is possible."""
    if snapshot.ready_count:
        return False
    if wait.next_wake_at is not None and wait.next_wake_at <= now:
        return False
    intents = {item.id: item for item in snapshot.intents}
    facts = {item.id: item for item in snapshot.facts}
    for prerequisite_id in wait.prerequisite_ids:
        intent = intents.get(prerequisite_id)
        if intent is not None:
            if not intent.revisit_condition:
                return False
            delayed = bool(intent.prerequisite_ids) or intent.not_before is not None
            if intent.state not in {"running", "paused", "blocked"} and not delayed:
                return False
            continue
        fact = facts.get(prerequisite_id)
        if fact is None or fact.state != "confirmed" or not fact.revisit_condition:
            return False
    return True


def _not_before_due(node: GraphNode, now: datetime) -> bool:
    value = node.payload.get("not_before")
    if not isinstance(value, str) or not value:
        return True
    return datetime.fromisoformat(value).astimezone(UTC) <= now


def _fingerprint(value: object) -> str:
    encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


def _optional_id(value: object) -> str | None:
    return str(value) if isinstance(value, str) and value else None


def _optional_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    parsed = datetime.fromisoformat(value)
    return parsed.astimezone(UTC) if parsed.tzinfo else None


def _integer(value: object) -> int:
    return value if isinstance(value, int) else 0


__all__ = [
    "CoverageContextItem",
    "FactContextItem",
    "GoalContext",
    "IntentContextItem",
    "PlanningContextService",
    "PlanningSnapshot",
    "validate_snapshot_wait",
]
