"""Shared ordinal action ranking, persisted repetition history and intent budgets."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from statistics import median

from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    ToolExecutionError,
    ToolRun,
)
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.scheduling import (
    SCHEDULER_FORMULA_VERSION,
    BudgetUsage,
    HypothesisBudget,
    RankedAction,
    SchedulerMetrics,
    ScheduleSnapshot,
    ScoreComponents,
    SemanticAction,
    legacy_hypothesis_score,
    ordinal_impact,
    risk_units,
    semantic_action,
    semantic_repeat_kind,
)
from samurai_ai.execution.registry import ToolRegistry
from samurai_ai.services.coverage import CoverageService
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.surface import SurfaceRepository

_LIVE_STATES = frozenset({NodeState.OPEN, NodeState.RUNNING})
_NEGATIVE = "negative"


class ActionBudgetExceeded(ToolExecutionError):
    failure_class = FailureClass.BUDGET
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ActionAttributionError(ToolExecutionError):
    failure_class = FailureClass.VALIDATION
    external_outcome = ExternalOutcome.NOT_ATTEMPTED


class ActionScheduler:
    """Ranks existing work; shadow mode never selects or invokes a tool."""

    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        surfaces: SurfaceRepository,
        graph: GraphRepository,
        runs: ToolRunRepository,
        *,
        tools: ToolRegistry | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.graph = graph
        self.runs = runs
        self.tools = tools
        self.coverage = CoverageService(operations, kernel, surfaces, graph)

    def rank(
        self,
        operation_id: str,
        task_id: str,
        *,
        now: datetime | None = None,
        candidates: Sequence[GraphNode] | None = None,
    ) -> ScheduleSnapshot:
        self.operations.get(operation_id)
        moment = now or datetime.now(UTC)
        coverage = self.coverage.snapshot(operation_id)
        by_intent = {
            intent_id: item for item in coverage.items for intent_id in item.linked_intent_ids
        }
        nodes = self.graph.for_task(task_id, operation_id) if candidates is None else candidates
        intents = [node for node in nodes if node.kind is NodeKind.INTENT]
        all_runs = self.runs.list_runs(operation_id)
        achieved = self._achieved_capabilities(operation_id, intents)
        actions = [
            self._rank_intent(intent, by_intent.get(intent.id), all_runs, moment, achieved)
            for intent in intents
        ]
        actions.sort(
            key=lambda action: (
                not action.eligible,
                -action.score.total,
                action.intent_id,
            )
        )
        return ScheduleSnapshot(operation_id=operation_id, actions=tuple(actions))

    def _rank_intent(
        self,
        intent: GraphNode,
        coverage: object | None,
        all_runs: list[ToolRun],
        now: datetime,
        achieved: tuple[dict[str, object], ...],
    ) -> RankedAction:
        runs = [run for run in all_runs if run.intent_id == intent.id]
        facts = self.graph.targets(intent.id, "yields")
        support = sum(
            fact.kind is NodeKind.FACT
            and fact.state is NodeState.CONFIRMED
            and fact.payload.get("result") != _NEGATIVE
            for fact in facts
        )
        negative = sum(
            fact.kind is NodeKind.FACT
            and fact.state is NodeState.CONFIRMED
            and fact.payload.get("result") == _NEGATIVE
            for fact in facts
        )
        actions = [semantic_action(run.tool_id, run.parameters) for run in runs]
        exact_repeats = 0
        cosmetic_retries = 0
        same_site_variants = 0
        for index, current in enumerate(actions):
            kinds = {semantic_repeat_kind(previous, current) for previous in actions[:index]}
            if "exact_repeat" in kinds:
                exact_repeats += 1
            elif "cosmetic_retry" in kinds:
                cosmetic_retries += 1
            elif "same_site_different_payload" in kinds:
                same_site_variants += 1
        failures = sum(
            run.status.value in {"failed", "timeout", "unknown", "cancelled"} for run in runs
        )
        durations = [
            max(0.0, (run.finished_at - run.started_at).total_seconds())
            for run in runs
            if run.started_at is not None and run.finished_at is not None
        ]
        median_seconds = median(durations) if durations else 0.0
        budget = self.budget_usage(intent, runs=runs, now=now)
        rule_priority = float(getattr(getattr(coverage, "rule", None), "priority", 0.5))
        risk = getattr(getattr(coverage, "rule", None), "risk", RiskClass.R2)
        impact = ordinal_impact(intent.text()) + min(0.8, support * 0.2) - min(3.0, negative * 1.0)
        information = max(
            0.0, 2.0 * rule_priority - min(1.5, negative * 0.75) - min(0.5, support * 0.1)
        )
        repetition = min(
            4.0,
            exact_repeats * 0.75
            + cosmetic_retries * 0.5
            + same_site_variants * 0.25
            + len(runs) * 0.1,
        )
        staleness = min(1.0, max(0.0, (now - intent.updated_at).total_seconds()) / 86400.0)
        score = ScoreComponents.calculate(
            impact=impact,
            information_gain=information,
            model_cost=0.25,
            tool_cost=risk_units(risk) + failures * 0.15,
            time_cost=min(2.0, median_seconds / 60.0),
            risk=risk_units(risk),
            repetition_penalty=repetition,
            staleness_penalty=staleness,
        )
        reasons = [
            "ordinal-prior",
            f"supporting-facts={support}",
            f"negative-facts={negative}",
            f"attempts={len(runs)}",
            f"equivalent-repeats={exact_repeats + cosmetic_retries}",
            f"exact-repeats={exact_repeats}",
            f"cosmetic-retries={cosmetic_retries}",
            f"same-site-different-payload={same_site_variants}",
        ]
        eligible = intent.state in _LIVE_STATES
        if not eligible:
            reasons.append(f"state={intent.state.value}")
        coverage_state = getattr(coverage, "state", None)
        if coverage_state is not None and coverage_state.value not in {"pending", "covered"}:
            eligible = False
            reasons.append(f"coverage={coverage_state.value}")
        if budget.exhausted:
            eligible = False
            reasons.extend(f"budget={reason}" for reason in budget.exhausted_reasons)
        missing_capabilities = self._missing_capabilities(intent, achieved)
        if missing_capabilities:
            eligible = False
            reasons.append(f"missing-capabilities={missing_capabilities}")
        provenance = [fact.id for fact in facts[:4]]
        if coverage is not None:
            provenance.extend(getattr(coverage, "observation_ids", ())[:4])
        return RankedAction(
            candidate_id=f"action:{intent.id}",
            intent_id=intent.id,
            coverage_id=str(getattr(coverage, "id", "")),
            score=score,
            eligible=eligible,
            reasons=tuple(reasons),
            provenance_ids=tuple(dict.fromkeys(provenance))[:8],
        )

    def rank_dispatch(
        self,
        operation_id: str,
        candidates: Sequence[GraphNode],
        *,
        now: datetime | None = None,
    ) -> tuple[GraphNode, ...]:
        """Order existing ready intents only; never creates, claims or runs work."""
        if not candidates:
            return ()
        self.operations.get(operation_id)
        moment = now or datetime.now(UTC)
        coverage = self.coverage.snapshot(operation_id)
        by_intent = {
            intent_id: item for item in coverage.items for intent_id in item.linked_intent_ids
        }
        all_runs = self.runs.list_runs(operation_id)
        achieved = self._achieved_capabilities(operation_id, candidates)
        original = {node.id: index for index, node in enumerate(candidates)}
        ranked = [
            (node, self._rank_intent(node, by_intent.get(node.id), all_runs, moment, achieved))
            for node in candidates
        ]
        ranked.sort(
            key=lambda pair: (
                -pair[1].score.total,
                original[pair[0].id],
            )
        )
        return tuple(node for node, _action in ranked)

    def legacy_choice(self, operation_id: str, task_id: str) -> str | None:
        nodes = [
            node
            for node in self.graph.for_task(task_id, operation_id)
            if node.kind is NodeKind.INTENT and node.state in _LIVE_STATES
        ]
        if not nodes:
            return None
        facts = [
            str(node.payload.get("summary") or node.text())
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.FACT and node.state is NodeState.CONFIRMED
        ]
        scored = [
            (legacy_hypothesis_score(node.text(), facts), index, node)
            for index, node in enumerate(nodes)
        ]
        return max(scored, key=lambda item: (item[0], -item[1]))[2].id

    def record_shadow(
        self, operation_id: str, task_id: str, *, actual_intent_id: str | None = None
    ) -> OperationEvent | None:
        snapshot = self.rank(operation_id, task_id)
        if not snapshot.actions:
            return None
        legacy_id = self.legacy_choice(operation_id, task_id)
        selected_id = actual_intent_id if snapshot.get(actual_intent_id or "") else legacy_id
        selected = snapshot.get(selected_id or "")
        recommended = snapshot.recommended
        regret = (
            round(max(0.0, recommended.score.total - selected.score.total), 4)
            if recommended is not None and selected is not None
            else None
        )
        event = OperationEvent(
            operation_id=operation_id,
            event_type="agent.scheduler.shadow",
            payload={
                "task_id": task_id,
                "formula_version": SCHEDULER_FORMULA_VERSION,
                "mode": "shadow",
                "recommended_intent_id": recommended.intent_id if recommended else None,
                "legacy_intent_id": legacy_id,
                "actual_intent_id": selected_id,
                "regret": regret,
                "candidates": [
                    {
                        "intent_id": action.intent_id,
                        "coverage_id": action.coverage_id,
                        "eligible": action.eligible,
                        "score": action.score.model_dump(),
                        "reasons": list(action.reasons),
                        "provenance_ids": list(action.provenance_ids),
                    }
                    for action in snapshot.actions[:12]
                ],
            },
        )
        self.operations.repository.append_event(event)
        return event

    def record_shadow_safe(
        self, operation_id: str, task_id: str, *, actual_intent_id: str | None = None
    ) -> OperationEvent | None:
        """Telemetry can never change the legacy plan or block its next model call."""
        try:
            return self.record_shadow(operation_id, task_id, actual_intent_id=actual_intent_id)
        except Exception as exc:  # telemetry boundary: execution keeps its old plan
            event = OperationEvent(
                operation_id=operation_id,
                event_type="agent.scheduler.shadow-error",
                payload={
                    "task_id": task_id,
                    "formula_version": SCHEDULER_FORMULA_VERSION,
                    "error_type": type(exc).__name__,
                },
            )
            self.operations.repository.append_event(event)
            return None

    def metrics(self, operation_id: str) -> SchedulerMetrics:
        events = self.operations.events(operation_id)
        shadow = [event for event in events if event.event_type == "agent.scheduler.shadow"]
        regrets = [
            float(event.payload["regret"])
            for event in shadow
            if event.payload.get("regret") is not None
        ]
        divergences = 0
        for event in shadow:
            recommended = event.payload.get("recommended_intent_id")
            legacy = event.payload.get("legacy_intent_id")
            if recommended is not None and legacy is not None and recommended != legacy:
                divergences += 1
        repeats = sum(
            event.event_type == "agent.command.repeated"
            and event.payload.get("semantic") is not None
            for event in events
        )
        exhausted = sum(event.event_type == "agent.hypothesis.budget-exhausted" for event in events)
        errors = sum(event.event_type == "agent.scheduler.shadow-error" for event in events)
        return SchedulerMetrics(
            decisions=len(shadow),
            recommendation_divergences=divergences,
            measured_regret=len(regrets),
            mean_regret=round(sum(regrets) / len(regrets), 4) if regrets else None,
            max_regret=max(regrets) if regrets else None,
            semantic_repeat_events=repeats,
            budget_exhausted_events=exhausted,
            shadow_errors=errors,
        )

    def active_operation_intent(self, operation_id: str) -> GraphNode | None:
        running = [
            node
            for node in self.graph.for_operation(operation_id)
            if node.kind is NodeKind.INTENT and node.state is NodeState.RUNNING
        ]
        return running[0] if len(running) == 1 else None

    def active_intent(self, operation_id: str, task_id: str) -> GraphNode | None:
        running = [
            node
            for node in self.graph.for_task(task_id, operation_id)
            if node.kind is NodeKind.INTENT and node.state is NodeState.RUNNING
        ]
        return running[0] if len(running) == 1 else None

    def intent(self, operation_id: str, task_id: str, intent_id: str) -> GraphNode:
        node = self.graph.get(intent_id)
        if (
            node is None
            or node.kind is not NodeKind.INTENT
            or node.operation_id != operation_id
            or node.task_id != task_id
        ):
            raise ActionAttributionError("intent is unavailable for this operation task")
        return node

    def budget_usage(
        self,
        intent: GraphNode,
        *,
        runs: list[ToolRun] | None = None,
        now: datetime | None = None,
    ) -> BudgetUsage:
        moment = now or datetime.now(UTC)
        budget = HypothesisBudget.from_payload(intent.payload)
        selected = (
            [run for run in self.runs.list_runs(intent.operation_id) if run.intent_id == intent.id]
            if runs is None
            else [run for run in runs if run.intent_id == intent.id]
        )
        attempts = len(selected)
        # Queue wait is not work: an intent planned during an outage must not
        # land already past its seconds budget when a worker finally claims it.
        raw_started = intent.payload.get("budget_started_at")
        started_at = moment if intent.state is NodeState.OPEN else intent.created_at
        if isinstance(raw_started, str):
            try:
                parsed = datetime.fromisoformat(raw_started)
            except ValueError:
                parsed = None
            if parsed is not None:
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=UTC)
                started_at = parsed.astimezone(UTC)
        elapsed = max(0.0, (moment - started_at).total_seconds())
        requests = sum(self._is_network_request(run.tool_id) for run in selected)
        cost = sum(risk_units(self._risk(run.tool_id)) for run in selected)
        reasons: list[str] = []
        if attempts >= budget.max_attempts:
            reasons.append("attempts")
        if elapsed >= budget.max_seconds:
            reasons.append("seconds")
        if cost >= budget.max_cost_units:
            reasons.append("cost_units")
        if requests >= budget.max_requests:
            reasons.append("requests")
        return BudgetUsage(
            attempts=attempts,
            elapsed_seconds=round(elapsed, 3),
            cost_units=round(cost, 4),
            requests=requests,
            exhausted_reasons=tuple(reasons),
        )

    def check_tool_call(
        self,
        operation_id: str,
        task_id: str,
        intent_id: str,
        tool_id: str,
        params: dict[str, object],
    ) -> tuple[SemanticAction, BudgetUsage]:
        intent = self.intent(operation_id, task_id, intent_id)
        action = semantic_action(tool_id, params)
        usage = self.budget_usage(intent)
        if (
            usage.exhausted_reasons == ("seconds",)
            and usage.attempts == 0
            and intent.state is NodeState.RUNNING
        ):
            # A high-effort model call can take longer than the intent's
            # seconds budget before any tool executes. Exclude that latency by
            # restarting the wall timer when the first tool is admitted.
            moment = datetime.now(UTC)
            payload = dict(intent.payload)
            payload["budget_started_at"] = moment.isoformat()
            self.graph.set_payload(intent.id, payload, now=moment.isoformat())
            intent = intent.model_copy(update={"payload": payload})
            usage = self.budget_usage(intent, now=moment)
        if usage.exhausted:
            budget = HypothesisBudget.from_payload(intent.payload)
            raise ActionBudgetExceeded(
                f"hypothesis {intent.id} budget exhausted: "
                f"{', '.join(usage.exhausted_reasons)}; {budget.stop_condition}"
            )
        return action, usage

    def _achieved_capabilities(
        self, operation_id: str, intents: Sequence[GraphNode]
    ) -> tuple[dict[str, object], ...]:
        if not any(intent.payload.get("required_capabilities") for intent in intents):
            return ()
        return tuple(
            event.payload
            for event in self.operations.events(operation_id)
            if event.event_type == "capability.achieved"
        )

    def _missing_capabilities(
        self, intent: GraphNode, achieved: tuple[dict[str, object], ...]
    ) -> int:
        required = intent.payload.get("required_capabilities", ())
        if not isinstance(required, list | tuple):
            return 1
        missing = 0
        for item in required:
            kind, separator, subject = str(item).partition(":")
            if not any(
                event.get("kind") == kind and (not separator or event.get("subject", "") == subject)
                for event in achieved
            ):
                missing += 1
        return missing

    def _risk(self, tool_id: str) -> RiskClass:
        if self.tools is None:
            return RiskClass.R2
        try:
            return self.tools.get(tool_id).definition.risk_class
        except Exception:  # historical tool no longer in the registry
            return RiskClass.R2

    def _is_network_request(self, tool_id: str) -> bool:
        if self.tools is None:
            return True
        try:
            return self.tools.get(tool_id).definition.network.reaches_network
        except Exception:  # historical unknown tool gets conservative accounting
            return True


__all__ = ["ActionAttributionError", "ActionBudgetExceeded", "ActionScheduler"]
