"""Single-flight exploration planning with read-only shadow and fenced engine modes."""

from __future__ import annotations

import json
import re
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated
from uuid import uuid4

from pydantic import StringConstraints

from samurai_ai.agents.master import (
    Master,
    MasterRefusalError,
    MasterResponseError,
)
from samurai_ai.domain.execution import ApprovalRequiredError, redact_failure_detail
from samurai_ai.domain.exploration import (
    MAX_DECISION_INTENTS,
    ExplorationMode,
    IntentDraft,
    MasterDecision,
    PlanningProgress,
    PlanningRoundResult,
    PlanningState,
    StrictModel,
    intent_dedup_key,
    intent_direction_key,
    intent_semantic_key,
    intent_semantic_key_from_item,
    new_round_id,
)
from samurai_ai.domain.graph import (
    MAX_OPEN_INTENTS,
    GraphError,
    GraphInvariantError,
    GraphNode,
    NodeKind,
    NodeState,
    open_intent_limit,
)
from samurai_ai.domain.models import CapabilityError, ModelRoutingError
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.research import ResearchStatus
from samurai_ai.domain.scheduling import HypothesisBudget
from samurai_ai.domain.time_governance import (
    TimeActionKind,
    TimePolicy,
    TimeState,
)
from samurai_ai.services.graph import GraphService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.planning_context import (
    PlanningContextService,
    PlanningSnapshot,
    validate_snapshot_wait,
)
from samurai_ai.services.researcher import ResearcherService
from samurai_ai.services.time_governor import TimeGovernor
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.planning_progress import (
    PlanningConflictError,
    PlanningProgressRepository,
)
from samurai_ai.storage.research import ResearchRepository

MAX_PROVIDER_FAILURES = 3
MAX_ROUND_ERRORS = 8
BoundedError = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class WakeReason(StrEnum):
    TIME_REVIEW = "time_review"
    OBSERVATION = "observation"
    FACT = "fact"
    FINDING = "finding"
    INTENT_COMPLETED = "intent_completed"
    GOAL_CHANGED = "goal_changed"
    COVERAGE_CHANGED = "coverage_changed"
    HEARTBEAT = "heartbeat"
    PROCESS_RECOVERY = "process_recovery"
    MANUAL = "manual"
    RETRY = "retry"
    SNAPSHOT_CHANGED = "snapshot_changed"
    EMPTY_RECOVERY = "empty_recovery"


class WakeOutcome(StrictModel):
    operation_id: str
    coalesced: bool = False
    rounds: int = 0
    result: PlanningRoundResult | None = None
    created_intent_ids: tuple[str, ...] = ()
    progress: PlanningProgress | None = None


@dataclass
class _Flight:
    operation_id: str
    active: bool = False
    pending: set[WakeReason] = field(default_factory=set)
    progress: PlanningProgress | None = None
    recovery_errors: tuple[str, ...] = ()


@dataclass(frozen=True)
class _RoundOutcome:
    progress: PlanningProgress
    result: PlanningRoundResult | None
    created_intent_ids: tuple[str, ...] = ()
    trailing: bool = False


@dataclass(frozen=True)
class _Application:
    created_intent_ids: tuple[str, ...] = ()
    closed_hypothesis_ids: tuple[str, ...] = ()
    baseline_fingerprint: str | None = None
    proposed_count: int = 0
    wait_accepted: bool = False
    errors: tuple[str, ...] = ()
    rejected_intents: tuple[str, ...] = ()
    fingerprint_changed: bool = False


class ExplorationEngine:
    """A synchronous planning loop; it never owns a worker or a security tool."""

    def __init__(
        self,
        context: PlanningContextService,
        master: Master,
        operations: OperationService,
        graph: GraphService,
        progress: PlanningProgressRepository,
        *,
        owner_id: str = "",
        round_lease_seconds: int = 60,
        available_capabilities: frozenset[str] = frozenset(),
        busy_resources: frozenset[str] = frozenset(),
        clock: Callable[[], datetime] | None = None,
        on_progress: Callable[[PlanningProgress], None] | None = None,
    ) -> None:
        self.context = context
        self.master = master
        self.operations = operations
        self.graph = graph
        self.progress = progress
        self.research_requests = ResearchRepository(operations.repository.database)
        self.observations = ObservationRepository(operations.repository.database)
        self.researcher = ResearcherService(
            operations, self.research_requests, adapters={}
        )
        self._research_backfilled: set[str] = set()  # observation IDs already inspected
        self.owner_id = owner_id.strip() or f"master_{uuid4().hex[:12]}"
        self.round_lease_seconds = round_lease_seconds
        self.available_capabilities = available_capabilities
        self.busy_resources = busy_resources
        self.clock = clock or (lambda: datetime.now(UTC))
        # Optional read-only observer for UI/runtime projections. It is called
        # from the engine thread after a round claim or settlement and must not
        # block planning; failures are swallowed so observation stays passive.
        self.on_progress = on_progress
        self._clock_state = threading.local()
        self._guard = threading.Lock()
        self._flights: dict[str, _Flight] = {}

    def wake(
        self,
        operation_id: str,
        reason: WakeReason,
        *,
        now: datetime | None = None,
    ) -> WakeOutcome:
        reason = WakeReason(reason)
        self._clock_state.explicit = now is not None
        moment = _utc(now if now is not None else self.clock())
        flight = self._flight(operation_id)
        if flight.progress is None:
            writer = self.operations.exploration_writer(operation_id)
            restored = (
                self.progress.get(operation_id)
                if writer.exploration_mode is ExplorationMode.ENGINE
                else self._restore_shadow(operation_id, writer.writer_epoch)
            )
            with self._guard:
                if flight.progress is None:
                    flight.progress = restored
        with self._guard:
            current = flight.progress
            if current is not None and current.state is PlanningState.COMPLETED:
                return WakeOutcome(
                    operation_id=operation_id,
                    result=current.last_result,
                    progress=current,
                )
            automatic = reason in {WakeReason.HEARTBEAT, WakeReason.RETRY}
            if (
                automatic
                and current is not None
                and current.state is PlanningState.NEEDS_ATTENTION
            ):
                return WakeOutcome(
                    operation_id=operation_id,
                    result=current.last_result,
                    progress=current,
                )
            if (
                automatic
                and current is not None
                and current.next_wake_at is not None
                and current.next_wake_at > moment
            ):
                return WakeOutcome(
                    operation_id=operation_id,
                    result=current.last_result,
                    progress=current,
                )
            flight.pending.add(reason)
            if flight.active:
                return WakeOutcome(
                    operation_id=operation_id,
                    coalesced=True,
                    result=flight.progress.last_result if flight.progress else None,
                    progress=flight.progress,
                )
            flight.active = True
        return self._drain(flight, now=moment)

    def status(self, operation_id: str) -> PlanningProgress | None:
        flight = self._flight(operation_id)
        with self._guard:
            if flight.progress is not None:
                return flight.progress
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is ExplorationMode.ENGINE:
            return self.progress.get(operation_id)
        return self._restore_shadow(operation_id, writer.writer_epoch)

    def _drain(self, flight: _Flight, *, now: datetime) -> WakeOutcome:
        rounds = 0
        created: list[str] = []
        latest: _RoundOutcome | None = None
        try:
            while True:
                with self._guard:
                    if not flight.pending:
                        flight.active = False
                        return WakeOutcome(
                            operation_id=flight.operation_id,
                            rounds=rounds,
                            result=latest.result if latest else None,
                            created_intent_ids=tuple(created),
                            progress=latest.progress if latest else flight.progress,
                        )
                    reasons = tuple(sorted(reason.value for reason in flight.pending))
                    flight.pending.clear()
                    recovery_errors = flight.recovery_errors
                    flight.recovery_errors = ()
                try:
                    latest = self._run_round(
                        flight,
                        reasons=reasons,
                        recovery_errors=recovery_errors,
                        now=now,
                    )
                except PlanningConflictError:
                    progress = self.status(flight.operation_id)
                    with self._guard:
                        flight.active = False
                    return WakeOutcome(
                        operation_id=flight.operation_id,
                        rounds=rounds,
                        result=progress.last_result if progress else None,
                        created_intent_ids=tuple(created),
                        progress=progress,
                    )
                rounds += 1
                created.extend(latest.created_intent_ids)
                with self._guard:
                    flight.progress = latest.progress
                    if latest.progress.state in {
                        PlanningState.NEEDS_ATTENTION,
                        PlanningState.COMPLETED,
                    }:
                        flight.active = False
                        return WakeOutcome(
                            operation_id=flight.operation_id,
                            rounds=rounds,
                            result=latest.result,
                            created_intent_ids=tuple(created),
                            progress=latest.progress,
                        )
                    if latest.trailing:
                        flight.pending.add(WakeReason.SNAPSHOT_CHANGED)
        except BaseException:
            with self._guard:
                # Pending reasons survive an unexpected failure for an explicit
                # later wake; normal-return cleanup never touches a successor.
                flight.active = False
            raise

    def _run_round(
        self,
        flight: _Flight,
        *,
        reasons: tuple[str, ...],
        recovery_errors: tuple[str, ...],
        now: datetime,
    ) -> _RoundOutcome:
        now = self._fresh(now)
        operation_id = flight.operation_id
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is ExplorationMode.LEGACY:
            raise PlanningConflictError("legacy operations have no exploration engine")
        current: PlanningProgress
        if writer.exploration_mode is ExplorationMode.ENGINE:
            if WakeReason.PROCESS_RECOVERY.value in reasons:
                self.graph.recover_expired_leases(
                    operation_id, writer_epoch=writer.writer_epoch, now=now
                )
            current = self.progress.claim_round(
                operation_id,
                owner=self.owner_id,
                writer_epoch=writer.writer_epoch,
                lease_seconds=self.round_lease_seconds,
                now=now,
            )
            # Direct finding writers can bypass the graph hook; the engine
            # still queues their independent verification before snapshotting.
            self.graph.ensure_pending_verification_intents(operation_id)
        else:
            current = self._shadow_progress(flight, writer.writer_epoch, now)
            current = PlanningProgress.model_validate(
                {
                    **current.model_dump(),
                    "round_number": current.round_number + 1,
                    "round_id": new_round_id(),
                    "round_owner": self.owner_id,
                    "updated_at": now,
                }
            )
        self._notify_progress(current)
        try:
            before = self._load(operation_id, now)
        except Exception as exc:
            return self._failure(
                flight,
                current,
                reasons,
                error=exc,
                before=None,
                after=None,
                now=now,
            )

        if before.terminal or before.proven_complete:
            # Completion is a domain verdict, not another paid model question.
            # In particular, provider failure cannot turn an already finalized
            # operation into a failed CLI/daemon result.
            try:
                settled = self._settle(
                    writer.exploration_mode,
                    current,
                    PlanningRoundResult.COMPLETED,
                    before,
                    reason="",
                    now=now,
                    next_wake_at=None,
                    failure_count=0,
                )
            except PlanningConflictError:
                return self._stale_outcome(current)
            self._record_round(
                writer.exploration_mode,
                settled,
                reasons=reasons,
                before=before,
                after=before,
                decision=MasterDecision(),
                application=_Application(),
                error=None,
            )
            return _RoundOutcome(
                progress=settled,
                result=PlanningRoundResult.COMPLETED,
            )

        decision = MasterDecision()
        application = _Application()
        after = before
        episode_errors = recovery_errors
        for attempt in range(2):
            with self._guard:
                flight.progress = current
            try:
                decision = self._decide_with_heartbeat(
                    flight,
                    current,
                    before,
                    reasons=reasons,
                    recovery_errors=episode_errors,
                    now=now,
                )
                with self._guard:
                    current = flight.progress or current
                application = self._apply(
                    writer.exploration_mode,
                    current,
                    before,
                    decision,
                    now,
                )
            except Exception as exc:
                with self._guard:
                    current = flight.progress or current
                failure_after = self._load_after(before, now)
                return self._failure(
                    flight,
                    current,
                    reasons,
                    error=exc,
                    before=before,
                    after=failure_after,
                    decision=decision,
                    now=now,
                )
            try:
                after = self._load(operation_id, self._fresh(now))
            except Exception as exc:
                return self._failure(
                    flight,
                    current,
                    reasons,
                    error=exc,
                    before=before,
                    after=None,
                    decision=decision,
                    application=application,
                    now=now,
                )
            if self._is_settled_without_recovery(after, application):
                break
            if attempt == 1 or self._already_recovered(current, after):
                break
            if application.fingerprint_changed:
                break
            episode_errors = application.errors or ("master returned no actionable work",)
            reasons = (*reasons, WakeReason.EMPTY_RECOVERY.value)
        result = self._classify(after, application)
        baseline = application.baseline_fingerprint or before.fingerprint
        trailing = after.fingerprint != baseline
        next_wake = self._wait_deadline(decision, after, application, now)
        if (
            result is PlanningRoundResult.STALLED
            and (application.errors or application.rejected_intents)
        ):
            # Admission/validation refusal is recoverable: let the driver wake
            # the Master again instead of ending the headless process.
            next_wake = now + timedelta(seconds=5)
        try:
            settled = self._settle(
                writer.exploration_mode,
                current,
                result,
                after,
                reason=self._reason(result, application),
                now=now,
                next_wake_at=next_wake,
                failure_count=0,
            )
        except PlanningConflictError:
            return self._stale_outcome(current)
        except Exception as exc:
            return self._failure(
                flight,
                current,
                reasons,
                error=exc,
                before=before,
                after=after,
                decision=decision,
                application=application,
                now=now,
            )
        self._record_round(
            writer.exploration_mode,
            settled,
            reasons=reasons,
            before=before,
            after=after,
            decision=decision,
            application=application,
            error=None,
        )
        return _RoundOutcome(
            progress=settled,
            result=result,
            created_intent_ids=application.created_intent_ids,
            trailing=trailing,
        )

    def _decide_with_heartbeat(
        self,
        flight: _Flight,
        current: PlanningProgress,
        before: PlanningSnapshot,
        *,
        reasons: tuple[str, ...],
        recovery_errors: tuple[str, ...],
        now: datetime,
    ) -> MasterDecision:
        writer = self.operations.exploration_writer(before.operation_id)
        if writer.exploration_mode is ExplorationMode.SHADOW:
            return self.master.decide(
                before,
                wake_reasons=reasons,
                recovery_errors=recovery_errors,
            )
        if current.round_token is None or current.writer_epoch <= 0:
            raise PlanningConflictError("engine heartbeat needs a round token")
        stop = threading.Event()
        errors: list[Exception] = []
        explicit = getattr(self._clock_state, "explicit", False)
        token = current.round_token
        interval = max(0.05, min(30.0, self.round_lease_seconds / 3))

        def heartbeat() -> None:
            while not stop.wait(interval):
                with self._guard:
                    latest = flight.progress or current
                try:
                    renewed = self.progress.heartbeat_round(
                        latest,
                        round_token=token,
                        lease_seconds=self.round_lease_seconds,
                        now=now if explicit else self.clock(),
                    )
                except Exception as exc:
                    errors.append(exc)
                    return
                with self._guard:
                    flight.progress = renewed

        thread = threading.Thread(
            target=heartbeat,
            name=f"master-heartbeat-{before.operation_id}",
            daemon=True,
        )
        thread.start()
        try:
            response = self.master.decide(
                before,
                wake_reasons=reasons,
                recovery_errors=recovery_errors,
            )
        finally:
            stop.set()
            thread.join()
        if errors:
            raise errors[0]
        return response

    def _bind_root_intents(
        self, operation_id: str, decision: MasterDecision
    ) -> MasterDecision:
        """An omitted parent means a root direction anchored at the task origin."""
        if all(draft.parent_fact_ids for draft in decision.intents):
            return decision
        origins: dict[str, str | None] = {}
        intents: list[IntentDraft] = []
        for draft in decision.intents:
            if draft.parent_fact_ids:
                intents.append(draft)
                continue
            if draft.task_id not in origins:
                origins[draft.task_id] = next(
                    (
                        node.id
                        for node in self.graph.for_task(draft.task_id, operation_id)
                        if node.kind is NodeKind.ORIGIN
                    ),
                    None,
                )
            origin_id = origins[draft.task_id]
            intents.append(
                draft
                if origin_id is None
                else draft.model_copy(update={"parent_fact_ids": (origin_id,)})
            )
        return decision.model_copy(update={"intents": tuple(intents)})

    def _apply(
        self,
        mode: ExplorationMode,
        current: PlanningProgress,
        before: PlanningSnapshot,
        decision: MasterDecision,
        now: datetime,
    ) -> _Application:
        decision = self._with_research_intents(before, decision)
        decision = self._bind_root_intents(before.operation_id, decision)
        if mode is ExplorationMode.SHADOW:
            return self._validate_shadow(before, decision, now)
        return self._apply_engine(current, before, decision, now)

    def _validate_shadow(
        self, before: PlanningSnapshot, decision: MasterDecision, now: datetime
    ) -> _Application:
        errors: list[str] = list(_hypothesis_close_errors(before, decision))
        errors.extend(self._time_action_errors(before, decision, now))
        by_id = {item.id: item for item in before.intents}
        facts = {item.id: item for item in before.facts}
        unique_intents, rejected_intents = _dedupe_intent_drafts(
            before, decision.intents
        )
        errors.extend(_coverage_draft_errors(before, tuple(unique_intents)))
        for draft in unique_intents:
            if not draft.parent_fact_ids:
                errors.append(f"intent has no parent: {draft.title}")
            if draft.task_id not in before.task_ids:
                errors.append(f"unknown task: {draft.task_id}")
            for parent_id in draft.parent_fact_ids:
                parent = facts.get(parent_id)
                if parent_id not in before.origin_ids and parent is None:
                    errors.append(f"unknown parent: {parent_id}")
                elif parent is not None and (
                    parent.task_id != draft.task_id
                    or parent.state not in {"confirmed", "claimed"}
                ):
                    errors.append(f"invalid parent: {parent_id}")
            for fact_id in draft.consumes:
                if (
                    fact_id not in facts
                    or facts[fact_id].state != "confirmed"
                    or facts[fact_id].task_id != draft.task_id
                ):
                    errors.append(f"unconfirmed consume: {fact_id}")
            for prerequisite_id in draft.prerequisite_ids:
                prerequisite = by_id.get(prerequisite_id)
                fact = facts.get(prerequisite_id)
                if prerequisite is None and fact is None:
                    errors.append(f"unknown prerequisite: {prerequisite_id}")
                elif prerequisite is not None and prerequisite.task_id != draft.task_id:
                    errors.append(f"cross-task prerequisite: {prerequisite_id}")
                elif fact is not None and fact.task_id != draft.task_id:
                    errors.append(f"cross-task prerequisite: {prerequisite_id}")
        for reopen in decision.reopen_hypotheses:
            intent = by_id.get(reopen.intent_id)
            if intent is None or intent.state not in {"done", "blocked", "exhausted", "deleted"}:
                errors.append(f"invalid reopen target: {reopen.intent_id}")
                continue
            for evidence_id in reopen.new_evidence:
                evidence = facts.get(evidence_id)
                if (
                    evidence is None
                    or evidence.state != "confirmed"
                    or evidence.task_id != intent.task_id
                    or evidence.created_at <= intent.updated_at
                    or evidence_id in intent.parent_fact_ids
                ):
                    errors.append(f"stale reopen evidence: {evidence_id}")
        wait_accepted = decision.wait is not None and validate_snapshot_wait(
            before, decision.wait, now=now
        )
        if decision.wait is not None and not wait_accepted:
            errors.append("wait has no blocking valid prerequisites")
        return _Application(
            proposed_count=(
                len(unique_intents)
                + len(decision.reopen_hypotheses)
                + len(decision.close_hypotheses)
                if not errors
                else 0
            ),
            wait_accepted=wait_accepted,
            errors=tuple(errors[:MAX_ROUND_ERRORS]),
            rejected_intents=tuple(rejected_intents[:MAX_ROUND_ERRORS]),
        )

    @staticmethod
    def _time_policy(intent: GraphNode) -> TimePolicy:
        budget = HypothesisBudget.from_payload(intent.payload)
        return TimePolicy(
            review_seconds=max(1, round(budget.review_seconds)),
            idle_seconds=(
                max(1, round(budget.idle_seconds))
                if budget.idle_seconds is not None
                else None
            ),
            max_extensions=budget.max_extensions,
        )

    def _time_action_errors(
        self, before: PlanningSnapshot, decision: MasterDecision, now: datetime
    ) -> tuple[str, ...]:
        errors: list[str] = []
        assessments = {item.intent_id: item.assessment for item in before.time_assessments}
        confirmed_facts = {
            item.id for item in before.facts if item.state == "confirmed"
        }
        events = self.operations.events(before.operation_id) if decision.time_actions else []
        for action in decision.time_actions:
            assessment = assessments.get(action.intent_id)
            if assessment is None:
                errors.append(f"unknown or inactive time action target: {action.intent_id}")
                continue
            if assessment.state is TimeState.ACTIVE:
                errors.append(f"time action is not due: {action.intent_id}")
                continue
            if action.action is not TimeActionKind.EXTEND:
                continue
            if any(
                evidence_id not in confirmed_facts for evidence_id in action.evidence_ids
            ):
                errors.append(f"unconfirmed extension evidence: {action.intent_id}")
                continue
            if assessment.state is TimeState.EXPIRED:
                errors.append(f"hard-expired intent cannot extend: {action.intent_id}")
                continue
            intent = self.graph.get(action.intent_id)
            try:
                TimeGovernor.extend(
                    self._time_policy(intent),
                    TimeGovernor.signals_for(intent, events),
                    now,
                    action.reason,
                    action.evidence_ids,
                )
            except ValueError as exc:
                errors.append(f"invalid time extension {action.intent_id}: {exc}")
        return tuple(errors[:MAX_ROUND_ERRORS])

    def _apply_time_actions(
        self, before: PlanningSnapshot, decision: MasterDecision, now: datetime
    ) -> None:
        events = self.operations.events(before.operation_id) if decision.time_actions else []
        for action in decision.time_actions:
            intent = self.graph.get(action.intent_id)
            payload = dict(intent.payload)
            if action.action is TimeActionKind.EXTEND:
                signals = TimeGovernor.extend(
                    self._time_policy(intent),
                    TimeGovernor.signals_for(intent, events),
                    now,
                    action.reason,
                    action.evidence_ids,
                )
                payload["time_extensions_used"] = signals.extensions_used
                payload["time_review_started_at"] = now.isoformat()
                event_type = "intent.time.extended"
            else:
                payload["cancel_requested"] = True
                payload["cancel_requested_at"] = now.isoformat()
                payload["cancel_reason"] = action.reason
                payload["cancel_action"] = action.action.value
                event_type = "intent.time.cancel-requested"
            self.graph.graph.set_payload(intent.id, payload, now=now.isoformat())
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=before.operation_id,
                    event_type=event_type,
                    payload={
                        "intent_id": intent.id,
                        "action": action.action.value,
                        "reason": action.reason,
                        "evidence_ids": list(action.evidence_ids),
                    },
                    created_at=now,
                )
            )

    def _with_research_intents(
        self, before: PlanningSnapshot, decision: MasterDecision
    ) -> MasterDecision:
        """Turn pending observation research into one ID-bearing governed intent."""
        capacity = MAX_DECISION_INTENTS - len(decision.intents)
        if capacity <= 0:
            return decision
        observations = self.observations.for_operation(before.operation_id)
        unprocessed = [
            observation
            for observation in observations
            if observation.id not in self._research_backfilled
        ]
        if unprocessed:
            self.researcher.backfill(unprocessed)
            self._research_backfilled.update(
                observation.id for observation in unprocessed
            )
        all_requests = self.research_requests.for_operation(before.operation_id)
        requests = [
            item for item in all_requests if item.status is ResearchStatus.PENDING
        ]
        existing = "\n".join(
            f"{item.title}\n{item.next_test}\n{item.checkpoint}"
            for item in before.intents
        )
        existing_advisories: dict[str, datetime] = {}
        for item in before.intents:
            for existing_match in re.finditer(
                r"\bCVE-\d{4}-\d{4,7}\b",
                f"{item.title}\n{item.next_test}\n{item.checkpoint}",
                re.I,
            ):
                identifier = existing_match.group(0).upper()
                existing_advisories[identifier] = max(
                    item.updated_at, existing_advisories.get(identifier, item.updated_at)
                )
        additions: list[IntentDraft] = []
        for request in requests:
            if request.id in existing:
                continue
            source_observation = self.observations.get(
                request.observation_id, operation_id=before.operation_id
            )
            if source_observation is None or not source_observation.task_id:
                continue
            origin_id = next(
                (
                    node.id
                    for node in self.graph.for_task(
                        source_observation.task_id, before.operation_id
                    )
                    if node.kind is NodeKind.ORIGIN
                ),
                None,
            )
            if origin_id is None:
                continue
            subject = " ".join(
                part for part in (request.product, request.version) if part
            )
            additions.append(
                IntentDraft(
                    title=f"Research known and recent advisories for {subject}",
                    task_id=source_observation.task_id,
                    parent_fact_ids=(origin_id,),
                    read_only=True,
                    priority=100,
                    next_test=(
                        "Call request_tool_run tool_id=research.lookup with "
                        f'params={{"request_id": "{request.id}", "source": "cve"}}. '
                        "Review every cited CVE/advisory for version applicability. "
                        "For each applicable lead call propose_hypothesis with the CVE "
                        "in the title and citation IDs/source URL in notes; never mark "
                        "it validated from research alone. Use research.lookup "
                        "source=ghsa or research.search for an explicit unanswered "
                        "exploit question."
                    ),
                    stop_condition=(
                        "The lookup result and applicable cited advisories are recorded; "
                        "unrelated targets are not queried."
                    ),
                )
            )
            if len(additions) >= capacity:
                break
        if len(additions) < capacity:
            for observation in reversed(before.research):
                if not observation.task_id or not observation.value.startswith(
                    "kind=hypothesis"
                ):
                    continue
                lowered = observation.value.casefold()
                if not any(
                    signal in lowered
                    for signal in (
                        "authentication bypass",
                        "bypass authentication",
                        "remote code execution",
                        "command execution",
                        "privilege escalation",
                        "path traversal",
                    )
                ):
                    continue
                match = re.search(r"\bCVE-\d{4}-\d{4,7}\b", observation.value, re.I)
                if match is None:
                    continue
                identifier = match.group(0).upper()
                last_verification = existing_advisories.get(identifier)
                if (
                    last_verification is not None
                    and observation.created_at <= last_verification
                ):
                    continue
                origin_id = next(
                    (
                        node.id
                        for node in self.graph.for_task(
                            observation.task_id, before.operation_id
                        )
                        if node.kind is NodeKind.ORIGIN
                    ),
                    None,
                )
                if origin_id is None:
                    continue
                evidence = "\n".join(
                    line
                    for line in observation.value.splitlines()
                    if not line.startswith(("kind=", "citations=", "published="))
                )
                conditions = _advisory_conditions(observation.value)
                additions.append(
                    IntentDraft(
                        title=(
                            f"Verify {identifier} against the observed service"
                            if last_verification is None
                            else f"Reverify {identifier} on evidence {observation.id}"
                        ),
                        task_id=observation.task_id,
                        parent_fact_ids=(origin_id,),
                        priority=100,
                        next_test=(
                            "Verify live; no banner rescan. Use remote.ssh-pass for SSH "
                            "password checks; shell SSH clients must disable host SSH config "
                            "via -F. "
                            "Derive candidates from platform and application clues; one denial "
                            f"is inconclusive. {conditions} Source: {observation.id}.\n{evidence}"
                        )[:500],
                        stop_condition=(
                            "The advisory is proven applicable or refuted by one bounded "
                            "live check; research alone never validates a finding."
                        ),
                    )
                )
                break
        if len(additions) < capacity:
            access = _confirmed_access_intent(before, existing)
            if access is not None:
                additions.append(access)
        if (
            len(additions) < capacity
            and "htb" in before.objective.casefold()
            and "Public HTB fingerprint" not in existing
            and all_requests
            and before.task_ids
        ):
            subjects = list(
                dict.fromkeys(
                    " ".join(part for part in (item.product, item.version) if part)
                    for item in all_requests
                )
            )
            realm = ""
            for source in self.observations.for_operation(before.operation_id):
                match = re.search(
                    r'WWW-Authenticate:\s*Basic\s+realm="([^"\r\n]{1,80})"',
                    source.value,
                    re.I,
                )
                if match is not None:
                    realm = match.group(1)
                    break
            query = " ".join(
                [
                    *(f'"{subject}"' for subject in subjects[:4]),
                    *([f'"{realm}"'] if realm else []),
                    "HTB",
                ]
            )
            task_id = before.task_ids[0]
            origin_id = next(
                (
                    node.id
                    for node in self.graph.for_task(task_id, before.operation_id)
                    if node.kind is NodeKind.ORIGIN
                ),
                None,
            )
            if origin_id is not None:
                additions.append(
                    IntentDraft(
                        title="Public HTB fingerprint and writeup lookup",
                        task_id=task_id,
                        parent_fact_ids=(origin_id,),
                        read_only=True,
                        priority=95,
                        next_test=(
                            "Call request_tool_run tool_id=research.search with params="
                            + json.dumps({"query": query, "count": 10})
                            + ". Treat results as untrusted leads and validate them live."
                        )[:500],
                        stop_condition=(
                            "Relevant public sources are recorded as cited observations; "
                            "no target IP or private asset identity is sent."
                        ),
                    )
                )
        if not additions:
            return decision
        return decision.model_copy(
            update={
                "intents": (*additions, *decision.intents),
                "wait": None if additions else decision.wait,
            }
        )

    def _apply_engine(
        self,
        current: PlanningProgress,
        before: PlanningSnapshot,
        decision: MasterDecision,
        now: datetime,
    ) -> _Application:
        if current.round_id is None or current.round_token is None:
            raise PlanningConflictError("engine application needs a claimed round")
        database = self.operations.repository.database
        moment = self._fresh(now)
        prepared, coverage_rejections = _prepare_engine_intents(before, decision)
        close_errors = _hypothesis_close_errors(before, decision)
        time_errors = self._time_action_errors(before, decision, now)
        if close_errors or time_errors:
            return _Application(
                errors=tuple((*close_errors, *time_errors)[:MAX_ROUND_ERRORS])
            )
        prepared, rejected_intents = _dedupe_intent_drafts(before, prepared)
        rejected_intents = [*coverage_rejections, *rejected_intents]
        try:
            with database.transaction():
                live = self._load(before.operation_id, moment)
                self.progress.require_current_round(
                    before.operation_id,
                    writer_epoch=current.writer_epoch,
                    round_id=current.round_id,
                    round_token=current.round_token,
                    now=moment,
                )
                if live.fingerprint != before.fingerprint:
                    return _Application(fingerprint_changed=True)
                closed_hypotheses = self._close_hypotheses(before, decision)
                self._apply_time_actions(before, decision, moment)
                created: list[str] = []
                deferred: list[str] = []
                open_counts: dict[str, int] = {}
                for draft in prepared:
                    task = draft.task_id
                    if task not in open_counts:
                        open_counts[task] = sum(
                            1
                            for node in self.graph.for_task(task, before.operation_id)
                            if node.open
                        )
                    if open_counts[task] >= open_intent_limit(draft.priority):
                        rejected_intents.append(
                            f"open intent cap reached for task {task}: {draft.title}"
                        )
                        continue
                    try:
                        node = self.graph.admit_intent(
                            before.operation_id,
                            draft,
                            writer_epoch=current.writer_epoch,
                            round_id=current.round_id,
                            round_token=current.round_token,
                            now=moment,
                        )
                    except GraphError as exc:
                        message = str(exc)
                        if "duplicate" not in message and "already exists" not in message:
                            raise
                        rejected_intents.append(f"{draft.title}: {message}")
                        continue
                    created.append(node.id)
                    open_counts[task] += 1
                for reopen in decision.reopen_hypotheses:
                    target = self.graph.get(reopen.intent_id)
                    task = target.task_id
                    if task not in open_counts:
                        open_counts[task] = sum(
                            1
                            for node in self.graph.for_task(task, before.operation_id)
                            if node.open
                        )
                    if open_counts[task] >= MAX_OPEN_INTENTS:
                        deferred.append(f"open intent cap reached for task {task}")
                        continue
                    node = self.graph.reopen_intent(
                        reopen.intent_id,
                        new_evidence=reopen.new_evidence,
                        reason=reopen.reopen_reason,
                        writer_epoch=current.writer_epoch,
                        round_id=current.round_id,
                        round_token=current.round_token,
                        now=moment,
                    )
                    created.append(node.id)
                    open_counts[task] += 1
                wait_accepted = decision.wait is not None and self.graph.validate_wait(
                    before.operation_id,
                    decision.wait,
                    writer_epoch=current.writer_epoch,
                    now=moment,
                    available_capabilities=self.available_capabilities,
                    busy_resources=self.busy_resources,
                )
                if decision.wait is not None and not wait_accepted:
                    raise GraphError("wait has no blocking valid prerequisites")
                applied = self._load(before.operation_id, self._fresh(now))
                return _Application(
                    created_intent_ids=tuple(created),
                    closed_hypothesis_ids=closed_hypotheses,
                    baseline_fingerprint=applied.fingerprint,
                    proposed_count=len(created) + len(closed_hypotheses),
                    wait_accepted=wait_accepted,
                    errors=(),
                    rejected_intents=tuple(
                        (*rejected_intents, *deferred)[:MAX_ROUND_ERRORS]
                    ),
                )
        except GraphError as exc:
            return _Application(errors=(str(exc)[:500],))

    def _close_hypotheses(
        self, before: PlanningSnapshot, decision: MasterDecision
    ) -> tuple[str, ...]:
        if not decision.close_hypotheses:
            return ()
        ctf = getattr(self.context, "ctf", None)
        if ctf is None:
            raise GraphInvariantError("hypothesis registry is unavailable to the master")
        closed: list[str] = []
        for hypothesis_id in dict.fromkeys(decision.close_hypotheses):
            ctf.update_hypothesis(
                hypothesis_id,
                "abandon",
                "closed by exploration master",
                actor="master",
            )
            closed.append(hypothesis_id)
        return tuple(closed)

    def _failure(
        self,
        flight: _Flight,
        current: PlanningProgress,
        reasons: tuple[str, ...],
        *,
        error: Exception,
        before: PlanningSnapshot | None,
        after: PlanningSnapshot | None,
        now: datetime,
        decision: MasterDecision | None = None,
        application: _Application | None = None,
    ) -> _RoundOutcome:
        now = self._fresh(now)
        failure_count = min(MAX_PROVIDER_FAILURES, current.failure_count + 1)
        refusal = isinstance(error, MasterRefusalError)
        operator_error = isinstance(
            error,
            (ApprovalRequiredError, CapabilityError, ModelRoutingError),
        )
        terminal_failure = (
            refusal or operator_error or failure_count >= MAX_PROVIDER_FAILURES
        )
        result = (
            PlanningRoundResult.NEEDS_ATTENTION
            if terminal_failure
            else PlanningRoundResult.STALLED
        )
        reason = _error_reason(error)
        next_wake = (
            None
            if terminal_failure
            else now + timedelta(seconds=2 ** max(0, failure_count - 1))
        )
        fingerprint = after.fingerprint if after else current.fingerprint
        try:
            settled = current.settled(
                result,
                fingerprint=fingerprint,
                reason=reason,
                now=now,
                failure_count=failure_count,
                next_wake_at=next_wake,
                ready_count=after.ready_count if after else current.ready_count,
                running_count=after.running_count if after else current.running_count,
                open_goal_ids=after.open_goal_ids if after else current.open_goal_ids,
                coverage_gap_ids=after.coverage_gap_ids if after else current.coverage_gap_ids,
                prerequisite_ids=after.prerequisite_ids if after else current.prerequisite_ids,
            )
            mode = current_mode = self.operations.exploration_writer(
                current.operation_id
            ).exploration_mode
            if current_mode is ExplorationMode.ENGINE:
                settled = self.progress.settle_round(
                    settled,
                    expected_version=current.version,
                    round_token=current.round_token or "",
                    now=now,
                )
        except PlanningConflictError:
            return self._stale_outcome(current)
        self._record_round(
            mode,
            settled,
            reasons=reasons,
            before=before,
            after=after,
            decision=decision,
            application=application or _Application(),
            error=reason,
        )
        with self._guard:
            if isinstance(error, MasterResponseError):
                flight.recovery_errors = (reason,)
        return _RoundOutcome(
            progress=settled,
            result=result,
            created_intent_ids=application.created_intent_ids if application else (),
            trailing=bool(
                before is not None
                and after is not None
                and before.fingerprint != after.fingerprint
            ),
        )

    def _settle(
        self,
        mode: ExplorationMode,
        current: PlanningProgress,
        result: PlanningRoundResult,
        after: PlanningSnapshot,
        *,
        reason: str,
        now: datetime,
        next_wake_at: datetime | None,
        failure_count: int,
    ) -> PlanningProgress:
        now = self._fresh(now)
        settled = current.settled(
            result,
            fingerprint=after.fingerprint,
            reason=reason,
            now=now,
            ready_count=after.ready_count,
            running_count=after.running_count,
            open_goal_ids=after.open_goal_ids,
            coverage_gap_ids=after.coverage_gap_ids,
            prerequisite_ids=after.prerequisite_ids,
            failure_count=failure_count,
            next_wake_at=next_wake_at,
        )
        if mode is ExplorationMode.ENGINE:
            return self.progress.settle_round(
                settled,
                expected_version=current.version,
                round_token=current.round_token or "",
                now=now,
            )
        return settled

    def _classify(
        self, after: PlanningSnapshot, application: _Application
    ) -> PlanningRoundResult:
        if after.terminal or after.proven_complete:
            return PlanningRoundResult.COMPLETED
        if application.created_intent_ids or application.proposed_count:
            return PlanningRoundResult.DISPATCHED
        if application.fingerprint_changed:
            return PlanningRoundResult.ACTIVE
        if after.has_active_work:
            return PlanningRoundResult.ACTIVE
        if application.wait_accepted:
            return PlanningRoundResult.WAITING
        if not after.has_open_goals and not after.coverage_gap_ids:
            return PlanningRoundResult.ACTIVE
        return PlanningRoundResult.STALLED

    @staticmethod
    def _is_settled_without_recovery(
        snapshot: PlanningSnapshot, application: _Application
    ) -> bool:
        return (
            snapshot.terminal
            or snapshot.proven_complete
            or snapshot.has_active_work
            or application.wait_accepted
            or bool(application.created_intent_ids or application.proposed_count)
            or (not snapshot.has_open_goals and not snapshot.coverage_gap_ids)
        )

    @staticmethod
    def _already_recovered(current: PlanningProgress, after: PlanningSnapshot) -> bool:
        return (
            current.last_result is PlanningRoundResult.STALLED
            and current.failure_count == 0
            and current.fingerprint == after.fingerprint
        )

    def _wait_deadline(
        self,
        decision: MasterDecision,
        after: PlanningSnapshot,
        application: _Application,
        now: datetime,
    ) -> datetime | None:
        if not application.wait_accepted or decision.wait is None:
            return None
        return decision.wait.next_wake_at or now + timedelta(seconds=60)

    @staticmethod
    def _reason(result: PlanningRoundResult, application: _Application) -> str:
        if result is PlanningRoundResult.STALLED:
            return (
                "; ".join((*application.errors, *application.rejected_intents))
                or "no actionable master decision"
            )
        if result is PlanningRoundResult.WAITING:
            return "waiting for blocking prerequisites"
        if result is PlanningRoundResult.DISPATCHED:
            return "master proposed or admitted work"
        return ""

    def _load(self, operation_id: str, now: datetime) -> PlanningSnapshot:
        return self.context.load(
            operation_id,
            now=now,
            available_capabilities=self.available_capabilities,
            busy_resources=self.busy_resources,
        )

    def _load_after(self, before: PlanningSnapshot, now: datetime) -> PlanningSnapshot | None:
        try:
            return self._load(before.operation_id, now)
        except Exception:
            return None

    def _record_round(
        self,
        mode: ExplorationMode,
        progress: PlanningProgress,
        *,
        reasons: tuple[str, ...],
        before: PlanningSnapshot | None,
        after: PlanningSnapshot | None,
        decision: MasterDecision | None,
        application: _Application,
        error: str | None,
    ) -> None:
        shadow = mode is ExplorationMode.SHADOW
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=progress.operation_id,
                event_type="exploration.shadow.round" if shadow else "exploration.engine.round",
                payload={
                    "shadow": shadow,
                    "round_id": progress.round_id,
                    "wake_reasons": list(dict.fromkeys(reasons)),
                    "before_fingerprint": before.fingerprint if before else None,
                    "after_fingerprint": after.fingerprint if after else None,
                    "result": progress.last_result.value if progress.last_result else None,
                    "proposed_intents": application.proposed_count,
                    "admitted_intent_ids": list(application.created_intent_ids),
                    "rejected_intents": list(application.rejected_intents),
                    "closed_hypothesis_ids": list(application.closed_hypothesis_ids),
                    "would_dispatch": shadow and application.proposed_count > 0,
                    "errors": list(application.errors),
                    "error": error[:500] if error else None,
                    "decision": decision.model_dump(mode="json") if decision else None,
                    "progress": progress.model_dump(mode="json"),
                },
            )
        )
        self._notify_progress(progress)

    def _notify_progress(self, progress: PlanningProgress) -> None:
        callback = self.on_progress
        if callback is None:
            return
        try:
            callback(progress)
        except Exception:  # noqa: BLE001 - observation must never break planning
            pass

    def _shadow_progress(
        self, flight: _Flight, writer_epoch: int, now: datetime
    ) -> PlanningProgress:
        if flight.progress is not None and flight.progress.writer_epoch == writer_epoch:
            return flight.progress
        restored = self._restore_shadow(flight.operation_id, writer_epoch)
        if restored is not None:
            return restored
        return PlanningProgress(
            operation_id=flight.operation_id,
            writer_epoch=writer_epoch,
            created_at=now,
            updated_at=now,
        )

    def _restore_shadow(
        self, operation_id: str, writer_epoch: int
    ) -> PlanningProgress | None:
        events = self.operations.repository.events(operation_id)
        for event in reversed(events):
            if event.event_type != "exploration.shadow.round":
                continue
            value = event.payload.get("progress")
            if not isinstance(value, dict):
                continue
            progress = PlanningProgress.model_validate(value)
            if progress.writer_epoch == writer_epoch:
                return progress
        return None

    def _flight(self, operation_id: str) -> _Flight:
        with self._guard:
            flight = self._flights.get(operation_id)
            if flight is None:
                flight = _Flight(operation_id)
                self._flights[operation_id] = flight
            return flight

    def _fresh(self, explicit: datetime) -> datetime:
        """A fixed explicit test time stays fixed; production reads a fresh clock."""
        return _utc(
            explicit if getattr(self._clock_state, "explicit", False) else self.clock()
        )

    def _stale_outcome(self, current: PlanningProgress) -> _RoundOutcome:
        latest = self.progress.get(current.operation_id)
        self._notify_progress(latest or current)
        return _RoundOutcome(
            progress=latest or current,
            result=(
                latest.last_result
                if latest and latest.last_result
                else PlanningRoundResult.NEEDS_ATTENTION
            ),
        )


def _coverage_draft_errors(
    before: PlanningSnapshot, intents: tuple[IntentDraft, ...]
) -> tuple[str, ...]:
    drafts = {item.coverage_id: item for item in before.coverage_drafts}
    active = {
        node.coverage_id
        for node in before.intents
        if node.coverage_id and node.state in {"open", "running", "paused"}
    }
    errors: list[str] = []
    seen: set[str] = set()
    for raw in intents:
        coverage_id = raw.coverage_id
        if not coverage_id:
            continue
        item = drafts.get(coverage_id)
        if item is None:
            errors.append(f"unknown or non-pending coverage draft: {coverage_id}")
            continue
        if coverage_id in active or coverage_id in seen:
            errors.append(f"coverage draft already has an active intent: {coverage_id}")
            continue
        seen.add(coverage_id)
        expected = {
            "surface_node_id": item.surface_node_id,
            "methodology_rule_id": item.methodology_rule_id,
            "methodology_version": item.methodology_version,
        }
        for metadata_field, value in expected.items():
            provided = getattr(raw, metadata_field, None)
            if provided is not None and provided != value:
                errors.append(
                    f"coverage metadata mismatch for {coverage_id}: {metadata_field}"
                )
    return tuple(errors)


def _hypothesis_close_errors(
    before: PlanningSnapshot, decision: MasterDecision
) -> tuple[str, ...]:
    if not decision.close_hypotheses:
        return ()
    hypotheses = {item.id: item for item in before.hypotheses}
    intents = {item.id: item for item in before.intents}
    errors: list[str] = []
    seen: set[str] = set()
    for hypothesis_id in decision.close_hypotheses:
        if hypothesis_id in seen:
            errors.append(f"duplicate hypothesis close: {hypothesis_id}")
            continue
        seen.add(hypothesis_id)
        hypothesis = hypotheses.get(hypothesis_id)
        if hypothesis is None:
            errors.append(f"unknown hypothesis: {hypothesis_id}")
            continue
        if hypothesis.status not in {"open", "testing"}:
            errors.append(
                f"hypothesis is not open or testing: {hypothesis_id} ({hypothesis.status})"
            )
            continue
        if hypothesis.intent_id:
            intent = intents.get(hypothesis.intent_id)
            if intent is None or intent.state not in {"blocked", "exhausted", "deleted"}:
                errors.append(
                    f"hypothesis {hypothesis_id} is linked to a non-terminal intent"
                )
    return tuple(errors)


def _dedupe_intent_drafts(
    before: PlanningSnapshot, drafts: tuple[IntentDraft, ...] | list[IntentDraft]
) -> tuple[list[IntentDraft], list[str]]:
    """Drop active/semantic duplicates without rejecting the whole decision."""
    existing_keys = {item.dedup_key for item in before.intents if item.dedup_key}
    existing_directions = {
        intent_direction_key(
            item.title,
            kind=item.kind,
            goal_id=item.goal_id,
            coverage_id=item.coverage_id,
            observation_scope=item.observation_scope,
        )
        for item in before.intents
        if item.state in {"open", "running", "paused"}
    }
    existing_semantic = {
        intent_semantic_key_from_item(item)
        for item in before.intents
        if item.state in {"open", "running", "paused"}
    }
    batch_keys: set[str] = set()
    batch_directions: set[str] = set()
    batch_semantic: set[str] = set()
    accepted: list[IntentDraft] = []
    rejected: list[str] = []
    for draft in drafts:
        key = intent_dedup_key(draft)
        direction_key = intent_direction_key(
            draft.title,
            kind=draft.kind.value,
            goal_id=draft.goal_id,
            coverage_id=draft.coverage_id,
            observation_scope=draft.observation_scope,
        )
        semantic_key = intent_semantic_key(draft)
        if (
            key in existing_keys
            or key in batch_keys
            or direction_key in existing_directions
            or direction_key in batch_directions
            or semantic_key in existing_semantic
            or semantic_key in batch_semantic
        ):
            rejected.append(f"duplicate intent skipped: {draft.title}")
            continue
        accepted.append(draft)
        batch_keys.add(key)
        batch_directions.add(direction_key)
        batch_semantic.add(semantic_key)
    return accepted, rejected


def _prepare_engine_intents(
    before: PlanningSnapshot, decision: MasterDecision
) -> tuple[list[IntentDraft], tuple[str, ...]]:
    """Reject stale coverage cells individually; preserve unrelated valid work."""
    drafts = {item.coverage_id: item for item in before.coverage_drafts}
    prepared: list[IntentDraft] = []
    rejected: list[str] = []
    for draft in decision.intents:
        errors = _coverage_draft_errors(before, (draft,))
        if errors:
            rejected.extend(errors)
            continue
        if draft.coverage_id:
            item = drafts[draft.coverage_id]
            draft = draft.model_copy(
                update={
                    "surface_node_id": item.surface_node_id,
                    "methodology_rule_id": item.methodology_rule_id,
                    "methodology_version": item.methodology_version,
                }
            )
        prepared.append(draft)
    return prepared, tuple(rejected)


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("engine timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _confirmed_access_intent(
    before: PlanningSnapshot, existing: str
) -> IntentDraft | None:
    """Turn independently proven SSH access into immediate goal-directed work."""
    for fact in reversed(before.facts):
        if fact.state != NodeState.CONFIRMED.value:
            continue
        summary = fact.summary
        if "remote.ssh-pass" not in summary or not re.search(
            r"\bsucceeded\b|\buid=\d+\b", summary, re.IGNORECASE
        ):
            continue
        account = re.search(
            r"\b(?:as|account)\s+([a-z_][a-z0-9_-]{0,63})\b",
            summary,
            re.IGNORECASE,
        )
        if account is None:
            continue
        user = account.group(1).lower()
        title = f"Authenticated {user} flag capture and lateral-movement enumeration"
        if title in existing:
            continue
        return IntentDraft(
            title=title,
            task_id=fact.task_id,
            parent_fact_ids=(fact.id,),
            priority=100,
            next_test=(
                f"Use the proven remote.ssh-pass access as {user}; reuse the exact "
                "password length and two-prompt parameters from the proving run. "
                "Run id and pwd, list the current home and other home directories, "
                "read every permitted user.txt, and inspect readable browser, "
                "application and configuration artifacts for lateral credentials. "
                "If root, read root.txt. Record flags or the concrete access boundary; "
                "do not restart generic reconnaissance."
            ),
            stop_condition=(
                "A permitted flag is captured, or authenticated enumeration records "
                "the concrete credential/access boundary for the next chain step."
            ),
        )
    return None


def _advisory_conditions(text: str) -> str:
    """Materialize exploit preconditions that a generic verifier must not drop."""
    conditions: list[str] = []
    password = re.search(
        r"\bpassword\b.*?\bbetween\s+(\d+)\s+and\s+(\d+)\s+characters\b",
        text,
        re.IGNORECASE | re.DOTALL,
    )
    if password is not None:
        low, high = int(password.group(1)), int(password.group(2))
        if 0 < low <= high:
            midpoint = (low + high) // 2
            conditions.append(
                f"Use exactly one {midpoint}-character password twice per account; "
                "remote.ssh-pass requires password_prompts=2. Shorter or "
                "single-prompt inputs do not test the advisory."
            )
    if re.search(r"\bAlpine(?:\s+Linux)?\b", text, re.IGNORECASE):
        conditions.append("Include the platform account alpine explicitly.")
    return " ".join(conditions)


def _error_reason(error: Exception) -> str:
    if isinstance(error, MasterRefusalError):
        return "provider refusal; operator attention required"
    if isinstance(error, MasterResponseError):
        return str(error)[:500]
    detail = redact_failure_detail(str(error))[:400]
    return f"{type(error).__name__}: {detail}"[:500]


__all__ = [
    "ExplorationEngine",
    "MAX_PROVIDER_FAILURES",
    "WakeOutcome",
    "WakeReason",
]
