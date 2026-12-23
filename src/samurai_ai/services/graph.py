"""Exploration graph service: the invariants the model cannot talk its way past.

Every rule in `md/exploration-graph.md` is a check here, not a prompt line: a
fact needs an intent that was actually running, a `done` intent needs a
confirmed fact (one backed by a traceable run or artifact, see
`domain/evidence.py` — a bare sentence stays a claim), a finding needs a fact
that carries an artifact, a task cannot close over open
intents. State moves are compare-and-set, so an operator pressing stop while the
model works comes back to the model as text instead of being overwritten.
"""

from __future__ import annotations

from datetime import UTC, datetime

from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceResolutionError,
    EvidenceRole,
    ExpectedFailureRule,
    artifact_is_bound,
    fact_is_proven,
    fact_state,
    run_is_proof,
)
from samurai_ai.domain.exploration import (
    ExplorationMode,
    IntentCheckpoint,
    IntentClaim,
    IntentContext,
    IntentDraft,
    IntentKind,
    IntentLease,
    NodePage,
    ObservationScope,
    PlanningWait,
    intent_dedup_key,
    intent_direction_key,
 )
from samurai_ai.domain.graph import (
    FACT_SUMMARY_MAX,
    FRONTIER_MAX_CHARS,
    HINT_TEXT_MAX,
    INTENT_TITLE_MAX,
    MAX_ARTIFACT_REFS,
    MAX_INTENTS_PER_TASK,
    MAX_OPEN_INTENTS,
    EdgeRel,
    GraphConflictError,
    GraphInvariantError,
    GraphLimitError,
    GraphNode,
    GraphNotFoundError,
    NodeKind,
    NodeState,
    open_intent_limit,
)
from samurai_ai.domain.kernel import Finding, FindingStatus, TaskStatus
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.planning_progress import PlanningProgressRepository


def _now() -> str:
    return datetime.now(UTC).isoformat()


class GraphService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        graph: GraphRepository,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.graph = graph
        self.runs = ToolRunRepository(operations.repository.database)
        self.evidence = EvidenceResolver(operations, kernel, runs=self.runs)

    # --- reading ----------------------------------------------------------

    def get(self, node_id: str) -> GraphNode:
        node = self.graph.get(node_id)
        if node is None:
            raise GraphNotFoundError(f"graph node not found: {node_id}")
        return node

    def for_task(
        self, task_id: str, operation_id: str | None = None
    ) -> list[GraphNode]:
        return self.graph.for_task(task_id, operation_id)

    def for_operation(self, operation_id: str) -> list[GraphNode]:
        return self.graph.for_operation(operation_id)

    def list_facts(
        self,
        operation_id: str,
        *,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        task_id: str | None = None,
        intent_id: str | None = None,
    ) -> NodePage:
        return self.graph.list_facts(
            operation_id,
            before_id=before_id,
            limit=limit,
            query=query,
            task_id=task_id,
            intent_id=intent_id,
        )

    def list_continuations(
        self,
        operation_id: str,
        *,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        task_id: str | None = None,
    ) -> NodePage:
        return self.graph.list_continuations(
            operation_id,
            before_id=before_id,
            limit=limit,
            query=query,
            task_id=task_id,
        )

    def list_findings(
        self,
        operation_id: str,
        *,
        status: NodeState | None = None,
        before_id: str | None = None,
        limit: int = 50,
        query: str = "",
        intent_id: str | None = None,
    ) -> NodePage:
        return self.graph.list_findings(
            operation_id,
            status=status,
            before_id=before_id,
            limit=limit,
            query=query,
            intent_id=intent_id,
        )

    def get_intent_context(
        self,
        intent_id: str,
        *,
        fact_limit: int = 20,
        continuation_limit: int = 20,
        finding_limit: int = 20,
    ) -> IntentContext:
        intent = self.get(intent_id)
        if intent.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{intent.id} is not an intent")
        parents = tuple(
            self._require(parent_id, intent.operation_id, intent.task_id)
            for parent_id in dict.fromkeys(
                _string_ids(intent.payload.get("parent_fact_ids", ()))
            )
        )
        prerequisites = tuple(
            self._require(prerequisite_id, intent.operation_id, intent.task_id)
            for prerequisite_id in dict.fromkeys(
                _string_ids(intent.payload.get("prerequisite_ids", ()))
            )
        )
        already_run = tuple(
            run.id
            for run in self.runs.list_runs(intent.operation_id)
            if run.intent_id == intent.id
        )[-64:]
        return IntentContext(
            intent=intent,
            parent_facts=parents,
            prerequisites=prerequisites,
            facts=self.list_facts(
                intent.operation_id, intent_id=intent.id, limit=fact_limit
            ),
            findings=self.list_findings(
                intent.operation_id, intent_id=intent.id, limit=finding_limit
            ),
            continuations=self.list_continuations(
                intent.operation_id, task_id=intent.task_id, limit=continuation_limit
            ),
            checkpoint=self.graph.get_checkpoint(intent.id),
            already_run=already_run,
        )

    def blocking_intents(
        self, task_id: str, operation_id: str | None = None
    ) -> list[GraphNode]:
        """Intents that keep a task open — named in the refusal, not counted."""
        return [
            node
            for node in self.graph.for_task(task_id, operation_id)
            if node.open
        ]

    def facts_of(self, intent_id: str) -> list[GraphNode]:
        """The facts an intent yielded — its evidence, confirmed or not."""
        return self.graph.targets(intent_id, EdgeRel.YIELDS.value)

    def lineage(self, node_id: str) -> list[GraphNode]:
        """The chain from the node up to its origin, nearest ancestor first."""
        path: list[GraphNode] = []
        seen: set[str] = set()
        frontier = [node_id]
        while frontier:
            current = frontier.pop()
            if current in seen:
                continue
            seen.add(current)
            for parent in (
                *self.graph.sources(current, EdgeRel.SPAWNS.value),
                *self.graph.sources(current, EdgeRel.YIELDS.value),
                *self.graph.sources(current, EdgeRel.DERIVED_FROM.value),
            ):
                if parent.id in seen:
                    continue
                path.append(parent)
                frontier.append(parent.id)
        return path

    def frontier(self, task_id: str, operation_id: str | None = None) -> str:
        """The bounded prompt block: hints, open directions, newest results."""
        nodes = self.graph.for_task(task_id, operation_id)
        # Active hints steer; consumed ones stay a little longer, otherwise the
        # model loses the instruction one turn after it acted on it.
        active = [n for n in nodes if n.kind is NodeKind.HINT and n.state is NodeState.ACTIVE]
        spent = [n for n in nodes if n.kind is NodeKind.HINT and n.state is NodeState.CONSUMED][
            -2:
        ]
        hints = active + spent
        open_intents = [n for n in nodes if n.open]
        facts = [
            n
            for n in nodes
            if n.kind is NodeKind.FACT and n.state in (NodeState.CONFIRMED, NodeState.CLAIMED)
        ][-3:]
        if not (hints or open_intents or facts):
            return ""
        lines: list[str] = []
        if hints:
            lines.append("operator hints:")
            lines += [
                f"- {hint.text('text')}" + ("" if hint.state is NodeState.ACTIVE else " (done)")
                for hint in hints
            ]
        if open_intents:
            lines.append("open directions:")
            lines += [
                f"- [{node.state.value}] {node.id}: {node.text()}" for node in open_intents
            ]
        if facts:
            lines.append("latest results:")
            lines += [
                f"- {node.text('summary')[:200]}"
                f"{' (claim: cite a run or artifact)' if node.state is NodeState.CLAIMED else ''}"
                for node in facts
            ]
        text = "\n".join(lines)
        return text if len(text) <= FRONTIER_MAX_CHARS else text[:FRONTIER_MAX_CHARS] + "…"

    # --- writing ----------------------------------------------------------

    def origin(self, operation_id: str, task_id: str, title: str) -> GraphNode:
        """The root fact of a task; idempotent."""
        for node in self.graph.for_task(task_id, operation_id):
            if node.kind is NodeKind.ORIGIN:
                return node
        node = GraphNode(
            operation_id=operation_id,
            task_id=task_id,
            kind=NodeKind.ORIGIN,
            state=NodeState.ORIGIN,
            payload={"title": _clip(title, INTENT_TITLE_MAX)},
            created_by="system",
        )
        self.graph.add(node)
        self._event(operation_id, "graph.origin", node)
        return node

    def open_intent(
        self,
        operation_id: str,
        task_id: str,
        title: str,
        parent_fact_id: str,
        *,
        priority: int = 0,
        created_by: str = "agent",
        metadata: dict[str, object] | None = None,
    ) -> GraphNode:
        title = _clip(title.strip(), INTENT_TITLE_MAX)
        if not title:
            raise GraphInvariantError("an intent needs a title")
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is ExplorationMode.ENGINE:
            raise GraphInvariantError("engine operations admit structured intents only")
        parent = self._require(parent_fact_id, operation_id, task_id)
        # a claim is a lead worth following; it just cannot close anything
        live_fact = parent.kind is NodeKind.FACT and parent.state in (
            NodeState.CONFIRMED,
            NodeState.CLAIMED,
        )
        if not live_fact and parent.kind is not NodeKind.ORIGIN:
            raise GraphInvariantError(
                f"intent must hang on a recorded fact or the task origin, {parent.id} is "
                f"{parent.kind.value}/{parent.state.value}"
            )
        if self.graph.count_intents(task_id, operation_id) >= MAX_INTENTS_PER_TASK:
            raise GraphLimitError(f"task {task_id} already holds {MAX_INTENTS_PER_TASK} intents")
        if self.graph.count_open_intents(task_id, operation_id) >= MAX_OPEN_INTENTS:
            raise GraphLimitError(
                f"{MAX_OPEN_INTENTS} intents are already open — close one before opening another"
            )
        node = GraphNode(
            operation_id=operation_id,
            task_id=task_id,
            kind=NodeKind.INTENT,
            state=NodeState.OPEN,
            payload={**(metadata or {}), "title": title},
            priority=priority,
            created_by=created_by,
        )
        self.graph.add(node)
        node = self.get(node.id)
        self.graph.add_edge(operation_id, parent.id, node.id, EdgeRel.SPAWNS.value, _now())
        self.graph.consume_hints(task_id, _now(), operation_id)
        self._event(operation_id, "graph.intent.opened", node)
        return node

    def open_operator_intent(
        self,
        operation_id: str,
        task_id: str,
        text: str,
        *,
        created_by: str = "operator",
    ) -> GraphNode | None:
        """Queue an operator follow-up as an engine intent; no legacy writer."""
        self.operations.get(operation_id)
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is not ExplorationMode.ENGINE:
            return None
        message = " ".join(text.split()).strip()
        if not message:
            return None
        origin = self.origin(operation_id, task_id, task_id)
        database = self.operations.repository.database
        with database.transaction():
            for node in self.graph.for_task(task_id, operation_id):
                if (
                    node.kind is NodeKind.INTENT
                    and node.open
                    and node.payload.get("operator_message") == message
                ):
                    return node
            if self.graph.count_intents(task_id, operation_id) >= MAX_INTENTS_PER_TASK:
                raise GraphLimitError(
                    f"task {task_id} already holds {MAX_INTENTS_PER_TASK} intents"
                )
            if self.graph.count_open_intents(task_id, operation_id) >= MAX_OPEN_INTENTS:
                raise GraphLimitError(
                    f"task {task_id} already holds {MAX_OPEN_INTENTS} open intents"
                )
            draft = IntentDraft(
                title=f"Operator request: {message}"[:200],
                task_id=task_id,
                parent_fact_ids=(origin.id,),
                next_test=message[:500],
                stop_condition="Address the operator request with observed evidence",
                priority=50,
            )
            dedup_key = intent_dedup_key(draft)
            node = GraphNode(
                operation_id=operation_id,
                task_id=task_id,
                kind=NodeKind.INTENT,
                state=NodeState.OPEN,
                payload={
                    **draft.payload(
                        dedup_key,
                        writer_epoch=writer.writer_epoch,
                        round_id="operator:chat",
                    ),
                    "operator_message": message[:2000],
                },
                priority=draft.priority,
                created_by=created_by,
            )
            self.graph.add(node)
            event_time = _now()
            self.graph.add_edge(
                operation_id, origin.id, node.id, EdgeRel.SPAWNS.value, event_time
            )
            self.graph.consume_hints(task_id, event_time, operation_id)
            self._event(operation_id, "graph.intent.opened", node)
            return self.get(node.id)

    def admit_intent(
        self,
        operation_id: str,
        draft: IntentDraft,
        *,
        writer_epoch: int,
        round_id: str,
        round_token: str,
        now: datetime | None = None,
    ) -> GraphNode:
        """Validate and persist one master draft without enabling legacy execution."""
        if not round_id.strip():
            raise GraphInvariantError("an admitted intent needs a master round id")
        draft = self._bind_coverage(operation_id, draft)
        database = self.operations.repository.database
        with database.transaction():
            self.operations.repository.require_exploration_writer(
                operation_id, mode=ExplorationMode.ENGINE, writer_epoch=writer_epoch
            )
            PlanningProgressRepository(database).require_current_round(
                operation_id,
                writer_epoch=writer_epoch,
                round_id=round_id,
                round_token=round_token,
                now=now,
            )
            if not draft.parent_fact_ids:
                raise GraphInvariantError("an intent needs an origin or parent fact")
            parents = [
                self._require(parent_id, operation_id, draft.task_id)
                for parent_id in dict.fromkeys(draft.parent_fact_ids)
            ]
            for parent in parents:
                live_fact = parent.kind is NodeKind.FACT and parent.state in (
                    NodeState.CONFIRMED,
                    NodeState.CLAIMED,
                )
                if parent.kind is not NodeKind.ORIGIN and not live_fact:
                    raise GraphInvariantError(
                        f"invalid parent {parent.id}: {parent.kind.value}/{parent.state.value}"
                    )
            for fact_id in dict.fromkeys(draft.consumes):
                fact = self._require(fact_id, operation_id, draft.task_id)
                if fact.kind is not NodeKind.FACT or fact.state is not NodeState.CONFIRMED:
                    raise GraphInvariantError(f"consumed input {fact_id} is not a confirmed fact")
            for prerequisite_id in dict.fromkeys(draft.prerequisite_ids):
                prerequisite = self._require(prerequisite_id, operation_id, draft.task_id)
                if prerequisite.kind not in (NodeKind.INTENT, NodeKind.FACT):
                    raise GraphInvariantError(
                        f"prerequisite {prerequisite_id} is not an intent or fact"
                    )
                if prerequisite.state in (NodeState.DELETED, NodeState.DISMISSED):
                    raise GraphInvariantError(f"prerequisite {prerequisite_id} is deleted")
            dedup_key = intent_dedup_key(draft)
            direction_key = intent_direction_key(
                draft.title,
                kind=draft.kind.value,
                goal_id=draft.goal_id,
                coverage_id=draft.coverage_id,
                observation_scope=draft.observation_scope,
            )
            for existing in self.graph.for_task(draft.task_id, operation_id):
                if existing.kind is not NodeKind.INTENT:
                    continue
                if existing.open and (
                    _node_direction_key(existing) == direction_key
                ):
                    raise GraphInvariantError(f"active duplicate of intent {existing.id}")
                if existing.payload.get("dedup_key") != dedup_key:
                    continue
                if existing.open:
                    raise GraphInvariantError(f"active duplicate of intent {existing.id}")
                raise GraphInvariantError(
                    f"hypothesis {existing.id} already exists; reopen it with new evidence"
                )
            if self.graph.count_intents(draft.task_id, operation_id) >= MAX_INTENTS_PER_TASK:
                raise GraphLimitError(
                    f"task {draft.task_id} already holds {MAX_INTENTS_PER_TASK} intents"
                )
            limit = open_intent_limit(draft.priority)
            if self.graph.count_open_intents(draft.task_id, operation_id) >= limit:
                raise GraphLimitError(f"task {draft.task_id} already has {limit} open")
            node = GraphNode(
                operation_id=operation_id,
                task_id=draft.task_id,
                kind=NodeKind.INTENT,
                state=NodeState.OPEN,
                payload=draft.payload(
                    dedup_key, writer_epoch=writer_epoch, round_id=round_id
                ),
                priority=draft.priority,
                created_by="system" if draft.kind is IntentKind.VERIFICATION else "master",
            )
            self.graph.add(node)
            event_time = _now()
            for parent in parents:
                self.graph.add_edge(
                    operation_id, parent.id, node.id, EdgeRel.SPAWNS.value, event_time
                )
            for prerequisite_id in dict.fromkeys(draft.prerequisite_ids):
                self.graph.add_edge(
                    operation_id,
                    prerequisite_id,
                    node.id,
                    EdgeRel.DERIVED_FROM.value,
                    event_time,
                )
            for fact_id in dict.fromkeys(draft.consumes):
                self.graph.add_edge(
                    operation_id, fact_id, node.id, EdgeRel.DERIVED_FROM.value, event_time
                )
            self.graph.consume_hints(draft.task_id, event_time, operation_id)
            self._event(operation_id, "graph.intent.opened", node)
            return node

    def _bind_coverage(self, operation_id: str, draft: IntentDraft) -> IntentDraft:
        """Validate a selected coverage draft and bind its surface/rule identity."""
        if draft.coverage_id is None:
            return draft
        from samurai_ai.domain.coverage import CoverageStatus
        from samurai_ai.services.coverage import CoverageService
        from samurai_ai.storage.surface import SurfaceRepository

        snapshot = CoverageService(
            self.operations,
            self.kernel,
            SurfaceRepository(self.operations.repository.database),
            self.graph,
        ).snapshot(operation_id)
        item = snapshot.get(draft.coverage_id)
        if item is None:
            raise GraphInvariantError(f"unknown coverage item: {draft.coverage_id}")
        if item.state is not CoverageStatus.PENDING:
            raise GraphInvariantError(
                f"coverage item {draft.coverage_id} is {item.state.value}, not pending"
            )
        for node in self.graph.for_operation(operation_id):
            if (
                node.kind is NodeKind.INTENT
                and node.open
                and node.payload.get("coverage_id") == draft.coverage_id
            ):
                raise GraphInvariantError(
                    f"coverage item {draft.coverage_id} already has an active intent"
                )
        expected = {
            "surface_node_id": item.node.id,
            "methodology_rule_id": item.rule.id,
            "methodology_version": item.rule.version,
        }
        updates: dict[str, object] = {}
        for field, value in expected.items():
            provided = getattr(draft, field)
            if provided is not None and provided != value:
                raise GraphInvariantError(
                    f"coverage metadata mismatch for {draft.coverage_id}: {field}"
                )
            if provided is None:
                updates[field] = value
        return draft.model_copy(update=updates) if updates else draft

    def ensure_verification_intent(
        self,
        operation_id: str,
        finding_id: str,
        *,
        task_id: str | None = None,
        parent_fact_id: str | None = None,
        force_new: bool = False,
    ) -> GraphNode | None:
        """Queue the system verification intent for an engine finding.

        It is deliberately outside the master's direction caps and dedup: a
        finding must always be verifiable even when attack-direction work is
        full or already describes the same test. Legacy and shadow operations
        keep their existing inactive-verification behaviour.
        """
        self.operations.get(operation_id)
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is not ExplorationMode.ENGINE:
            return None
        finding = self.kernel.kernel.get_finding(finding_id)
        if finding is None or finding.operation_id != operation_id:
            return None
        existing = self._verification_intent_for(
            operation_id, finding_id, writer.writer_epoch
        )
        if existing is not None and (
            not force_new or self._verification_active(existing)
        ):
            return existing
        database = self.operations.repository.database
        with database.transaction():
            existing = self._verification_intent_for(
                operation_id, finding_id, writer.writer_epoch
            )
            if existing is not None and (
                not force_new or self._verification_active(existing)
            ):
                return existing
            resolved_task = self._verification_task(
                operation_id, finding, task_id or self._finding_task(finding)
            )
            if resolved_task is None:
                return None
            parent = self._verification_parent(
                operation_id, resolved_task, parent_fact_id
            )
            if parent is None:
                return None
            title = _clip(
                f"Verify finding: {finding.title}".strip(), INTENT_TITLE_MAX
            ).strip()
            draft = IntentDraft(
                title=title or f"Verify finding {finding.id}",
                task_id=resolved_task,
                parent_fact_ids=(parent.id,),
                next_test=f"Independently verify finding {finding.id} from saved evidence",
                stop_condition=(
                    "Independent reproduced/refuted verdict or a documented blocked reason"
                ),
                kind=IntentKind.VERIFICATION,
                finding_id=finding.id,
            )
            dedup_key = intent_dedup_key(draft)
            node = GraphNode(
                operation_id=operation_id,
                task_id=resolved_task,
                kind=NodeKind.INTENT,
                state=NodeState.OPEN,
                payload={
                    **draft.payload(
                        dedup_key,
                        writer_epoch=writer.writer_epoch,
                        round_id="system:finding.created",
                    ),
                    "system_created": True,
                },
                priority=draft.priority,
                created_by="system",
            )
            self.graph.add(node)
            self.graph.add_edge(
                operation_id, parent.id, node.id, EdgeRel.SPAWNS.value, _now()
            )
            self._event(operation_id, "graph.intent.opened", node)
            return self.get(node.id)

    def ensure_pending_verification_intents(self, operation_id: str) -> list[GraphNode]:
        """Backfill verification intents missed by direct finding writers."""
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is not ExplorationMode.ENGINE:
            return []
        queued: list[GraphNode] = []
        for finding in self.kernel.kernel.list_findings(operation_id):
            if finding.status not in (FindingStatus.CANDIDATE, FindingStatus.VALIDATING):
                continue
            node = self.ensure_verification_intent(operation_id, finding.id)
            if node is not None and self._verification_active(node):
                queued.append(node)
        return queued

    @staticmethod
    def _verification_active(node: GraphNode) -> bool:
        return node.state in (NodeState.OPEN, NodeState.RUNNING, NodeState.PAUSED)

    def _verification_intent_for(
        self, operation_id: str, finding_id: str, writer_epoch: int
    ) -> GraphNode | None:
        matches = [
            node
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.INTENT
            and node.payload.get("kind") == IntentKind.VERIFICATION.value
            and node.payload.get("finding_id") == finding_id
            and node.payload.get("writer_epoch") == writer_epoch
        ]
        for node in matches:
            if node.state in (NodeState.OPEN, NodeState.RUNNING, NodeState.PAUSED):
                return node
        return matches[-1] if matches else None

    def _finding_task(self, finding: Finding) -> str | None:
        for run_id in finding.proposing_run_ids:
            run = self.runs.get_run(run_id)
            if (
                run is not None
                and run.operation_id == finding.operation_id
                and run.task_id
            ):
                return run.task_id
        for artifact_id in finding.evidence_ids:
            artifact = self.kernel.kernel.get_artifact(artifact_id)
            if (
                artifact is not None
                and artifact.operation_id == finding.operation_id
                and artifact.source_run_id
            ):
                run = self.runs.get_run(artifact.source_run_id)
                if (
                    run is not None
                    and run.operation_id == finding.operation_id
                    and run.task_id
                ):
                    return run.task_id
        return None

    def _verification_task(
        self, operation_id: str, finding: Finding, preferred: str | None
    ) -> str | None:
        plan = self.kernel.get_current_plan(operation_id)
        if plan is None or not plan.tasks:
            return None
        runnable = [
            task
            for task in plan.tasks
            if task.status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS)
        ]
        valid = {task.id for task in runnable}
        if preferred and preferred in valid:
            return preferred
        candidates = [self._finding_task(finding)]
        intents = [
            node
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.INTENT and node.task_id in valid
        ]
        intents.sort(key=lambda node: (node.updated_at, node.created_at, node.id), reverse=True)
        candidates.extend(node.task_id for node in intents)
        candidates.extend(
            task.id for task in runnable if task.status is TaskStatus.IN_PROGRESS
        )
        candidates.extend(task.id for task in runnable)
        for candidate in candidates:
            if candidate and candidate in valid:
                return candidate
        return None

    def _verification_parent(
        self, operation_id: str, task_id: str, preferred: str | None
    ) -> GraphNode | None:
        if preferred:
            parent = self.graph.get(preferred)
            if (
                parent is not None
                and parent.operation_id == operation_id
                and parent.task_id == task_id
                and parent.kind is NodeKind.FACT
            ):
                return parent
        nodes = self.graph.for_task(task_id, operation_id)
        facts = [
            node
            for node in nodes
            if node.kind is NodeKind.FACT and node.state is NodeState.CONFIRMED
        ]
        if facts:
            return facts[-1]
        return self.origin(operation_id, task_id, task_id)

    def reopen_intent(
        self,
        node_id: str,
        *,
        new_evidence: tuple[str, ...],
        reason: str,
        writer_epoch: int,
        round_id: str,
        round_token: str,
        now: datetime | None = None,
    ) -> GraphNode:
        if not new_evidence or not reason.strip() or not round_id.strip():
            raise GraphInvariantError("reopen needs new evidence, a reason and a round")
        database = self.operations.repository.database
        with database.transaction():
            node = self.get(node_id)
            self.operations.repository.require_exploration_writer(
                node.operation_id, mode=ExplorationMode.ENGINE, writer_epoch=writer_epoch
            )
            PlanningProgressRepository(database).require_current_round(
                node.operation_id,
                writer_epoch=writer_epoch,
                round_id=round_id,
                round_token=round_token,
                now=now,
            )
            if node.kind is not NodeKind.INTENT or node.state not in (
                NodeState.DONE,
                NodeState.BLOCKED,
                NodeState.EXHAUSTED,
                NodeState.DELETED,
            ):
                raise GraphInvariantError("only a terminal intent can be reopened")
            previous = {item.id for item in self.lineage(node.id)}
            for evidence_id in dict.fromkeys(new_evidence):
                evidence = self._require(evidence_id, node.operation_id, node.task_id)
                if evidence.kind is not NodeKind.FACT or evidence.state is not NodeState.CONFIRMED:
                    raise GraphInvariantError("reopen evidence must be a confirmed fact")
                if evidence.id in previous or evidence.created_at <= node.updated_at:
                    raise GraphInvariantError("reopen evidence must be new to this hypothesis")
            dedup_key = str(node.payload.get("dedup_key", ""))
            if dedup_key:
                for other in self.graph.for_task(node.task_id, node.operation_id):
                    if (
                        other.id != node.id
                        and other.open
                        and other.payload.get("dedup_key") == dedup_key
                    ):
                        raise GraphInvariantError(f"active duplicate of intent {other.id}")
            if self.graph.count_open_intents(node.task_id, node.operation_id) >= MAX_OPEN_INTENTS:
                raise GraphLimitError(
                    f"task {node.task_id} already holds {MAX_OPEN_INTENTS} open intents"
                )
            reopened = self.graph.reopen(
                node,
                evidence_ids=tuple(dict.fromkeys(new_evidence)),
                reason=reason.strip(),
                writer_epoch=writer_epoch,
                round_id=round_id,
                now=datetime.now(UTC),
            )
            self._event(node.operation_id, "graph.intent.reopened", reopened)
            return reopened

    def ready_intents(
        self,
        operation_id: str,
        *,
        writer_epoch: int,
        now: datetime | None = None,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> list[GraphNode]:
        return self.graph.ready_intents(
            operation_id,
            writer_epoch=writer_epoch,
            now=now or datetime.now(UTC),
            available_capabilities=available_capabilities,
            busy_resources=busy_resources,
        )

    def validate_wait(
        self,
        operation_id: str,
        wait: PlanningWait,
        *,
        writer_epoch: int,
        now: datetime | None = None,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> bool:
        moment = now or datetime.now(UTC)
        ready = self.ready_intents(
            operation_id,
            writer_epoch=writer_epoch,
            now=moment,
            available_capabilities=available_capabilities,
            busy_resources=busy_resources,
        )
        if ready:
            return False
        prerequisites = set(wait.prerequisite_ids)
        for prerequisite_id in prerequisites:
            node = self.graph.get(prerequisite_id)
            if node is None or node.operation_id != operation_id:
                return False
            if node.kind is NodeKind.FACT:
                if node.state is not NodeState.CONFIRMED or not node.payload.get(
                    "revisit_condition"
                ):
                    return False
                continue
            if node.kind is not NodeKind.INTENT:
                return False
            delayed = bool(node.payload.get("not_before")) or bool(
                node.payload.get("prerequisite_ids")
            )
            if node.state not in (NodeState.RUNNING, NodeState.PAUSED, NodeState.BLOCKED) and not (
                node.state is NodeState.OPEN and delayed
            ):
                return False
            if not node.payload.get("revisit_condition"):
                return False
        return True

    def claim_next_intent(
        self,
        operation_id: str,
        *,
        worker_id: str,
        writer_epoch: int,
        intent_id: str | None = None,
        lease_seconds: int = 60,
        now: datetime | None = None,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
    ) -> IntentClaim | None:
        database = self.operations.repository.database
        with database.transaction():
            claim = self.graph.claim_next_intent(
                operation_id,
                worker_id=worker_id,
                now=now or datetime.now(UTC),
                lease_seconds=lease_seconds,
                writer_epoch=writer_epoch,
                intent_id=intent_id,
                available_capabilities=available_capabilities,
                busy_resources=busy_resources,
            )
            if claim is not None:
                self._event(operation_id, "graph.intent.claimed", claim.node)
            return claim

    def heartbeat_intent(
        self,
        lease: IntentLease,
        *,
        lease_seconds: int = 60,
        now: datetime | None = None,
    ) -> IntentLease:
        with self.operations.repository.database.transaction():
            renewed = self.graph.heartbeat(
                lease, now=now or datetime.now(UTC), lease_seconds=lease_seconds
            )
            self._event(lease.operation_id, "graph.intent.heartbeat", self.get(lease.intent_id))
            return renewed

    def save_intent_checkpoint(
        self,
        lease: IntentLease,
        *,
        checkpoint: str,
        completed_work: tuple[str, ...] = (),
        expected_version: int = 0,
        now: datetime | None = None,
    ) -> IntentCheckpoint:
        with self.operations.repository.database.transaction():
            saved = self.graph.save_checkpoint(
                lease,
                checkpoint=checkpoint,
                completed_work=completed_work,
                expected_version=expected_version,
                now=now,
            )
            self._event(lease.operation_id, "graph.intent.checkpoint", self.get(lease.intent_id))
            return saved

    def recover_expired_leases(
        self,
        operation_id: str,
        *,
        writer_epoch: int,
        now: datetime | None = None,
    ) -> list[GraphNode]:
        with self.operations.repository.database.transaction():
            recovered = self.graph.recover_expired_leases(
                operation_id, now=now or datetime.now(UTC), writer_epoch=writer_epoch
            )
            for node in recovered:
                self._event(operation_id, "graph.intent.recovered", node)
            return recovered

    def start_intent(self, node_id: str) -> GraphNode:
        node = self.get(node_id)
        if node.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{node.id} is a {node.kind.value}, not an intent")
        if _node_epoch(node) > 0:
            raise GraphInvariantError("engine intents start through an atomic lease claim")
        return self._move(node, NodeState.RUNNING)

    def close_intent(
        self,
        node_id: str,
        outcome: str,
        reason: str = "",
        *,
        lease: IntentLease | None = None,
    ) -> GraphNode:
        """Finish an intent; engine completion is fenced to its current worker."""
        with self.operations.repository.database.transaction():
            node = self.get(node_id)
            if _node_epoch(node) > 0:
                if lease is None:
                    raise GraphInvariantError("engine intent completion needs its lease")
                self.graph.assert_lease(node_id, lease)
            return self._close_intent(node_id, outcome, reason, lease=lease)

    def _close_intent(
        self,
        node_id: str,
        outcome: str,
        reason: str = "",
        *,
        lease: IntentLease | None = None,
    ) -> GraphNode:
        """Finish an intent: `done` needs a fact, the other outcomes need a reason."""
        node = self.get(node_id)
        if node.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{node.id} is a {node.kind.value}, not an intent")
        try:
            target = NodeState(outcome)
        except ValueError as exc:
            raise GraphInvariantError(f"unknown outcome {outcome!r}") from exc
        if target not in (NodeState.DONE, NodeState.BLOCKED, NodeState.EXHAUSTED):
            raise GraphInvariantError("an intent closes as done, blocked or exhausted")
        if target is NodeState.DONE:
            facts = self.graph.targets(node.id, EdgeRel.YIELDS.value)
            if not facts:
                raise GraphInvariantError(
                    f"intent {node.id} has no fact yet — record one before closing it as done"
                )
            if not any(fact.state is NodeState.CONFIRMED for fact in facts):
                inherited_from, runs, artifacts = self._inherited_parent_evidence(node)
                if runs or artifacts:
                    for fact in facts:
                        if fact.state is not NodeState.CLAIMED:
                            continue
                        payload = dict(fact.payload)
                        payload["run_ids"] = list(runs)
                        payload["artifact_ids"] = list(artifacts)
                        payload["accepted_artifact_ids"] = list(artifacts)
                        payload["inherited_from"] = list(inherited_from)
                        now = _now()
                        self.graph.set_payload(fact.id, payload, now=now)
                        self.graph.transition(
                            fact.id,
                            NodeState.CLAIMED,
                            NodeState.CONFIRMED,
                            now=now,
                        )
                    facts = self.graph.targets(node.id, EdgeRel.YIELDS.value)
            if not any(fact.state is NodeState.CONFIRMED for fact in facts):
                raise GraphInvariantError(
                    f"intent {node.id} has only claimed facts — record one that cites the "
                    "run_ids or artifact_ids proving it, or close it as blocked/exhausted "
                    "with a reason"
                )
        if target is not NodeState.DONE and not reason.strip():
            raise GraphInvariantError(f"closing {node.id} as {target.value} needs a reason")
        return self._move(
            node, target, reason=reason.strip() or None, completed=True, lease=lease
        )

    def stop_intent(self, node_id: str, reason: str = "stopped by the operator") -> GraphNode:
        """Operator stop outranks a worker lease and remains a CAS transition."""
        node = self.get(node_id)
        if node.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{node.id} is a {node.kind.value}, not an intent")
        if not reason.strip():
            raise GraphInvariantError("operator stop needs a reason")
        return self._move(node, NodeState.BLOCKED, reason=reason.strip(), completed=True)

    def allow_blocker(
        self, node_id: str, reason: str, *, actor: str = "operator"
    ) -> GraphNode:
        node = self.get(node_id)
        if actor != "operator":
            raise GraphInvariantError("blocker allowance belongs to the operator")
        if node.state not in (NodeState.BLOCKED, NodeState.EXHAUSTED, NodeState.DELETED):
            raise GraphInvariantError("only a terminal intent can be allowed as a blocker")
        if not reason.strip():
            raise GraphInvariantError("operator blocker allowance needs a reason")
        payload = dict(node.payload)
        payload["operator_decision"] = "allowed"
        payload["operator_reason"] = reason.strip()[:500]
        self.graph.set_payload(node.id, payload, now=_now())
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=node.operation_id,
                event_type="graph.intent.blocker-allowed",
                payload={
                    "intent_id": node.id,
                    "reason": payload["operator_reason"],
                    "actor": actor,
                },
            )
        )
        return self.get(node.id)

    def reset_intent(self, node_id: str) -> GraphNode:
        node = self.get(node_id)
        if _node_epoch(node) > 0:
            raise GraphInvariantError("engine reopen requires new evidence")
        if node.state is NodeState.OPEN:
            return node
        return self._move(node, NodeState.OPEN)

    def delete_intent(self, node_id: str, reason: str = "") -> GraphNode:
        node = self.get(node_id)
        return self._move(node, NodeState.DELETED, reason=reason.strip() or "deleted")

    def record_fact(
        self,
        node_id: str,
        summary: str,
        artifact_ids: tuple[str, ...] = (),
        *,
        negative: bool = False,
        run_ids: tuple[str, ...] = (),
        oracle: ExpectedFailureRule | None = None,
        lease: IntentLease | None = None,
        observation_scope: ObservationScope | None = None,
    ) -> GraphNode:
        with self.operations.repository.database.transaction():
            intent = self.get(node_id)
            if _node_epoch(intent) > 0:
                if lease is None:
                    raise GraphInvariantError("engine facts require the current lease")
                self.graph.assert_lease(node_id, lease)
                if negative:
                    if observation_scope is None:
                        raise GraphInvariantError("an engine negative needs an exact scope")
                    raw_scope = intent.payload.get("observation_scope")
                    if not isinstance(raw_scope, dict) or not raw_scope:
                        raise GraphInvariantError(
                            "an engine negative needs an intent observation scope"
                        )
                    intended = ObservationScope.model_validate(raw_scope)
                    if not observation_scope.same_boundaries(intended):
                        raise GraphInvariantError(
                            "negative evidence must match the intent observation scope"
                        )
            return self._record_fact(
                node_id,
                summary,
                artifact_ids,
                negative=negative,
                run_ids=run_ids,
                oracle=oracle,
                observation_scope=observation_scope,
            )

    def _record_fact(
        self,
        node_id: str,
        summary: str,
        artifact_ids: tuple[str, ...] = (),
        *,
        negative: bool = False,
        run_ids: tuple[str, ...] = (),
        oracle: ExpectedFailureRule | None = None,
        observation_scope: ObservationScope | None = None,
    ) -> GraphNode:
        """Attach a result to a running intent.

        Artifacts and runs are validated against the operation. The fact is
        ``confirmed`` only when a cited run actually executed or a cited artifact
        is bound to the harness (a tool wrote it, the operator supplied it);
        otherwise it is recorded as a ``claimed`` lead that cannot close an intent.

        A bad artifact id refuses the whole fact — the model just got that id
        back. A bad run id only costs its own citation and lands in
        ``rejected_runs``: run ids are copied from long output, so one stale one
        used to discard every summary of a closing round.
        """
        intent = self.get(node_id)
        if intent.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{intent.id} is a {intent.kind.value}, not an intent")
        if intent.state is not NodeState.RUNNING:
            raise GraphInvariantError(
                f"intent {intent.id} is {intent.state.value}; start it before recording a fact"
            )
        summary = _clip(summary.strip(), FACT_SUMMARY_MAX)
        if not summary:
            raise GraphInvariantError("a fact needs a summary")
        if len(artifact_ids) > MAX_ARTIFACT_REFS:
            raise GraphLimitError(f"at most {MAX_ARTIFACT_REFS} artifacts per fact")
        if len(run_ids) > MAX_ARTIFACT_REFS:
            raise GraphLimitError(f"at most {MAX_ARTIFACT_REFS} runs per fact")
        engine = _node_epoch(intent) > 0
        known = {
            artifact.id: artifact
            for artifact in self.kernel.kernel.list_artifacts(intent.operation_id)
        }
        inherited_runs: tuple[str, ...] = ()
        inherited_artifacts: tuple[str, ...] = ()
        inherited_from: tuple[str, ...] = ()
        if engine and not negative:
            inherited_from, inherited_runs, inherited_artifacts = (
                self._inherited_parent_evidence(intent)
            )
            if (inherited_runs or inherited_artifacts) and not run_ids and not artifact_ids:
                run_ids = inherited_runs
                artifact_ids = inherited_artifacts
        unknown = [artifact_id for artifact_id in artifact_ids if artifact_id not in known]
        if unknown:
            raise GraphInvariantError(f"unknown artifacts: {', '.join(unknown)}")
        proof_runs: list[str] = []
        rejected_runs: list[dict[str, str]] = []
        for run_id in dict.fromkeys(run_ids):
            run = self.runs.get_run(run_id)
            if run is None or run.operation_id != intent.operation_id:
                rejected_runs.append(
                    {"run_id": run_id, "reason": "no such run in this operation"}
                )
                continue
            if engine and (
                run.task_id != intent.task_id
                or (
                    run.intent_id != intent.id
                    and run_id not in inherited_runs
                )
            ):
                rejected_runs.append(
                    {
                        "run_id": run_id,
                        "reason": "run is not attributed to this task and intent",
                    }
                )
                continue
            if not run_is_proof(run, intent.operation_id):
                rejected_runs.append(
                    {
                        "run_id": run_id,
                        "reason": f"run is {run.status.value}; only a finished run proves a fact",
                    }
                )
                continue
            if not negative:
                try:
                    self.evidence.resolve(
                        EvidenceRef(
                            kind=EvidenceKind.RUN,
                            id=run_id,
                            role=EvidenceRole.SOURCE,
                        ),
                        operation_id=intent.operation_id,
                        positive=True,
                        oracle=oracle,
                    )
                except EvidenceResolutionError as exc:
                    rejected_runs.append({"run_id": run_id, "reason": str(exc)})
                    continue
            proof_runs.append(run_id)
        bound = 0
        accepted_artifacts: list[str] = []
        rejected_artifacts: list[dict[str, str]] = []
        for artifact_id in artifact_ids:
            artifact = known[artifact_id]
            if not artifact_is_bound(artifact):
                if engine:
                    rejected_artifacts.append(
                        {"artifact_id": artifact_id, "reason": "artifact is not bound"}
                    )
                continue
            if engine and artifact.source_run_id and artifact_id not in inherited_artifacts:
                source_run = self.runs.get_run(artifact.source_run_id)
                if (
                    source_run is None
                    or source_run.operation_id != intent.operation_id
                    or source_run.task_id != intent.task_id
                    or source_run.intent_id != intent.id
                ):
                    rejected_artifacts.append(
                        {
                            "artifact_id": artifact_id,
                            "reason": "source run is not attributed to this task and intent",
                        }
                    )
                    continue
                if not run_is_proof(source_run, intent.operation_id):
                    rejected_artifacts.append(
                        {
                            "artifact_id": artifact_id,
                            "reason": "source run has no observed terminal outcome",
                        }
                    )
                    continue
            if not negative and artifact.source_run_id:
                try:
                    self.evidence.resolve(
                        EvidenceRef(
                            kind=EvidenceKind.ARTIFACT,
                            id=artifact_id,
                            role=EvidenceRole.REPRODUCTION,
                        ),
                        operation_id=intent.operation_id,
                        positive=True,
                        oracle=oracle,
                    )
                except EvidenceResolutionError as exc:
                    rejected_artifacts.append({"artifact_id": artifact_id, "reason": str(exc)})
                    continue
            bound += 1
            accepted_artifacts.append(artifact_id)
        node = GraphNode(
            operation_id=intent.operation_id,
            task_id=intent.task_id,
            kind=NodeKind.FACT,
            state=fact_state(bound_artifacts=bound, proof_runs=len(proof_runs)),
            payload={
                "summary": summary,
                "artifact_ids": (
                    accepted_artifacts if engine else list(artifact_ids)
                ),
                "accepted_artifact_ids": accepted_artifacts,
                "run_ids": proof_runs,
                # a stale or still-running id costs its own citation, not the
                # whole fact: the summary is worth more than a bad reference, and
                # a fact with no proof keeps the claim state that cannot close an
                # intent anyway
                "rejected_runs": rejected_runs,
                "rejected_artifacts": rejected_artifacts,
                "inherited_from": list(inherited_from),
                "expected_failure": (
                    oracle.model_dump(mode="json") if oracle is not None else None
                ),
                "result": "negative" if negative else "success",
                "observation_scope": (
                    observation_scope.model_dump(mode="json") if observation_scope else None
                ),
            },
        )
        self.graph.add(node)
        self.graph.add_edge(
            intent.operation_id, intent.id, node.id, EdgeRel.YIELDS.value, _now()
        )
        self._event(intent.operation_id, "graph.fact.recorded", node)
        return node

    def _inherited_parent_evidence(
        self, intent: GraphNode
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        parent_facts: dict[str, GraphNode] = {}
        for parent in (
            *self.graph.sources(intent.id, EdgeRel.SPAWNS.value),
            *self.graph.sources(intent.id, EdgeRel.DERIVED_FROM.value),
        ):
            if parent.kind is NodeKind.FACT and parent.state is NodeState.CONFIRMED:
                parent_facts[parent.id] = parent
        for parent_id in (
            *_string_ids(intent.payload.get("parent_fact_ids", ())),
            *_string_ids(intent.payload.get("consumes", ())),
        ):
            if parent_id in parent_facts:
                continue
            found = self.graph.get(parent_id)
            if (
                found is not None
                and found.operation_id == intent.operation_id
                and found.kind is NodeKind.FACT
                and found.state is NodeState.CONFIRMED
            ):
                parent_facts[found.id] = found
        if not parent_facts:
            return (), (), ()
        runs = tuple(
            dict.fromkeys(
                run_id
                for parent in parent_facts.values()
                for run_id in _string_ids(parent.payload.get("run_ids", ()))
            )
        )
        artifacts = tuple(
            dict.fromkeys(
                artifact_id
                for parent in parent_facts.values()
                for artifact_id in _string_ids(parent.payload.get("artifact_ids", ()))
            )
        )
        return tuple(sorted(parent_facts)), runs, artifacts

    def attach_finding(self, fact_id: str, finding_id: str) -> GraphNode:
        """A finding proves a fact, and only a fact with an artifact can carry it."""
        fact = self.get(fact_id)
        if not fact_is_proven(fact):
            raise GraphInvariantError(
                f"a finding hangs on a confirmed fact, {fact.id} is "
                f"{fact.kind.value}/{fact.state.value}"
            )
        if not fact.payload.get("artifact_ids"):
            raise GraphInvariantError(f"fact {fact.id} has no artifact — evidence first")
        node = GraphNode(
            operation_id=fact.operation_id,
            task_id=fact.task_id,
            kind=NodeKind.FINDING,
            state=NodeState.CONFIRMED,
            payload={"finding_id": finding_id},
        )
        self.graph.add(node)
        self.graph.add_edge(
            fact.operation_id, fact.id, node.id, EdgeRel.PROVES.value, _now()
        )
        self._event(fact.operation_id, "graph.finding.attached", node)
        return node

    def add_hint(self, operation_id: str, task_id: str, text: str) -> GraphNode:
        text = _clip(text.strip(), HINT_TEXT_MAX)
        if not text:
            raise GraphInvariantError("a hint needs text")
        node = GraphNode(
            operation_id=operation_id,
            task_id=task_id,
            kind=NodeKind.HINT,
            state=NodeState.ACTIVE,
            payload={"text": text},
            created_by="operator",
        )
        self.graph.add(node)
        self._event(operation_id, "graph.hint.added", node)
        return node

    def dismiss(self, node_id: str) -> GraphNode:
        node = self.get(node_id)
        if node.kind not in (NodeKind.FACT, NodeKind.FINDING):
            raise GraphInvariantError(f"{node.id} is a {node.kind.value}, not a fact or finding")
        dismissed = self.graph.dismiss(node_id, _now())
        if dismissed is None:
            raise GraphConflictError(f"{node.id} is already dismissed")
        self._event(node.operation_id, "graph.dismissed", dismissed)
        return dismissed

    # --- internals --------------------------------------------------------

    def annotate_intent(self, node_id: str, fields: dict[str, str]) -> GraphNode:
        """Attach the next test and the stop condition to a hypothesis.

        They are plan lines, not state: the verdict still needs facts, but a
        hypothesis now says how it could be falsified before the work starts.
        """
        node = self.get(node_id)
        if node.kind is not NodeKind.INTENT:
            raise GraphInvariantError(f"{node.id} is a {node.kind.value}, not an intent")
        payload = dict(node.payload)
        for key, value in fields.items():
            if key in ("next_test", "stop_condition") and value.strip():
                payload[key] = value.strip()[:200]
        self.graph.set_payload(node.id, payload, now=_now())
        self._event(node.operation_id, "graph.intent.annotated", self.get(node.id))
        return self.get(node.id)

    def _move(
        self,
        node: GraphNode,
        target: NodeState,
        *,
        reason: str | None = None,
        completed: bool = False,
        lease: IntentLease | None = None,
    ) -> GraphNode:
        moved = self.graph.transition(
            node.id,
            node.state,
            target,
            reason=reason,
            completed=completed,
            now=_now(),
            lease=lease,
        )
        self._event(node.operation_id, "graph.state", moved)
        return moved

    def _require(self, node_id: str, operation_id: str, task_id: str) -> GraphNode:
        node = self.get(node_id)
        if node.operation_id != operation_id:
            raise GraphInvariantError(f"{node_id} belongs to another operation")
        if node.task_id != task_id:
            raise GraphInvariantError(f"{node_id} belongs to another task")
        return node

    def _event(self, operation_id: str, event_type: str, node: GraphNode) -> None:
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type=event_type,
                payload={"node_id": node.id, "kind": node.kind.value, "state": node.state.value},
            )
        )


def _node_epoch(node: GraphNode) -> int:
    value = node.payload.get("writer_epoch", 0)
    return int(value) if isinstance(value, (str, int)) else 0


def _node_direction_key(node: GraphNode) -> str:
    raw_scope = node.payload.get("observation_scope")
    scope = (
        ObservationScope.model_validate(raw_scope)
        if isinstance(raw_scope, dict) and raw_scope
        else None
    )
    return intent_direction_key(
        node.text(),
        kind=str(node.payload.get("kind", "exploration")),
        goal_id=(
            str(node.payload["goal_id"]) if node.payload.get("goal_id") else None
        ),
        coverage_id=(
            str(node.payload["coverage_id"]) if node.payload.get("coverage_id") else None
        ),
        observation_scope=scope,
    )


def _string_ids(value: object) -> tuple[str, ...]:
    if not isinstance(value, (list, tuple)):
        return ()
    return tuple(str(item) for item in value)


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"
