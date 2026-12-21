"""Single-flight exploration planning with read-only shadow and fenced engine modes."""

from __future__ import annotations

import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated
from uuid import uuid4

from pydantic import StringConstraints

from samurai_ai.agents.exploration_planner import (
    ExplorationPlanner,
    PlannerRefusalError,
    PlannerResponseError,
)
from samurai_ai.domain.execution import ApprovalRequiredError, redact_failure_detail
from samurai_ai.domain.exploration import (
    ExplorationMode,
    IntentDraft,
    PlannerDecision,
    PlanningProgress,
    PlanningRoundResult,
    PlanningState,
    StrictModel,
    intent_dedup_key,
    new_round_id,
)
from samurai_ai.domain.graph import MAX_OPEN_INTENTS, GraphError
from samurai_ai.domain.models import CapabilityError, ModelRoutingError
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.graph import GraphService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.planning_context import (
    PlanningContextService,
    PlanningSnapshot,
    validate_snapshot_wait,
)
from samurai_ai.storage.planning_progress import (
    PlanningConflictError,
    PlanningProgressRepository,
)

MAX_PROVIDER_FAILURES = 3
MAX_ROUND_ERRORS = 8
BoundedError = Annotated[str, StringConstraints(strip_whitespace=True, max_length=500)]


class WakeReason(StrEnum):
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
    baseline_fingerprint: str | None = None
    proposed_count: int = 0
    wait_accepted: bool = False
    errors: tuple[str, ...] = ()
    fingerprint_changed: bool = False


class ExplorationEngine:
    """A synchronous planning loop; it never owns a worker or a security tool."""

    def __init__(
        self,
        context: PlanningContextService,
        planner: ExplorationPlanner,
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
        self.planner = planner
        self.operations = operations
        self.graph = graph
        self.progress = progress
        self.owner_id = owner_id.strip() or f"planner_{uuid4().hex[:12]}"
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
                latest = self._run_round(
                    flight,
                    reasons=reasons,
                    recovery_errors=recovery_errors,
                    now=now,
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
                decision=PlannerDecision(),
                application=_Application(),
                error=None,
            )
            return _RoundOutcome(
                progress=settled,
                result=PlanningRoundResult.COMPLETED,
            )

        decision = PlannerDecision()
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
            episode_errors = application.errors or ("planner returned no actionable work",)
            reasons = (*reasons, WakeReason.EMPTY_RECOVERY.value)
        result = self._classify(after, application)
        baseline = application.baseline_fingerprint or before.fingerprint
        trailing = after.fingerprint != baseline
        next_wake = self._wait_deadline(decision, after, application, now)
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
    ) -> PlannerDecision:
        writer = self.operations.exploration_writer(before.operation_id)
        if writer.exploration_mode is ExplorationMode.SHADOW:
            return self.planner.decide(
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
            name=f"planner-heartbeat-{before.operation_id}",
            daemon=True,
        )
        thread.start()
        try:
            response = self.planner.decide(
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

    def _apply(
        self,
        mode: ExplorationMode,
        current: PlanningProgress,
        before: PlanningSnapshot,
        decision: PlannerDecision,
        now: datetime,
    ) -> _Application:
        if mode is ExplorationMode.SHADOW:
            return self._validate_shadow(before, decision, now)
        return self._apply_engine(current, before, decision, now)

    def _validate_shadow(
        self, before: PlanningSnapshot, decision: PlannerDecision, now: datetime
    ) -> _Application:
        errors: list[str] = []
        if decision.close_hypotheses:
            errors.append("close_hypotheses is not supported by this planning round")
        by_id = {item.id: item for item in before.intents}
        facts = {item.id: item for item in before.facts}
        existing_keys = {item.dedup_key for item in before.intents if item.dedup_key}
        batch_keys: set[str] = set()
        errors.extend(_coverage_draft_errors(before, decision.intents))
        for draft in decision.intents:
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
            key = intent_dedup_key(draft)
            if key in existing_keys or key in batch_keys:
                errors.append(f"duplicate intent: {draft.title}")
            batch_keys.add(key)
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
                len(decision.intents) + len(decision.reopen_hypotheses) if not errors else 0
            ),
            wait_accepted=wait_accepted,
            errors=tuple(errors[:MAX_ROUND_ERRORS]),
        )

    def _apply_engine(
        self,
        current: PlanningProgress,
        before: PlanningSnapshot,
        decision: PlannerDecision,
        now: datetime,
    ) -> _Application:
        if current.round_id is None or current.round_token is None:
            raise PlanningConflictError("engine application needs a claimed round")
        database = self.operations.repository.database
        moment = self._fresh(now)
        prepared, coverage_errors = _prepare_engine_intents(before, decision)
        if coverage_errors:
            return _Application(errors=tuple(coverage_errors[:MAX_ROUND_ERRORS]))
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
                if decision.close_hypotheses:
                    return _Application(
                        errors=("close_hypotheses is not supported by this planning round",)
                    )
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
                    if open_counts[task] >= MAX_OPEN_INTENTS:
                        deferred.append(f"open intent cap reached for task {task}")
                        continue
                    node = self.graph.admit_intent(
                        before.operation_id,
                        draft,
                        writer_epoch=current.writer_epoch,
                        round_id=current.round_id,
                        round_token=current.round_token,
                        now=moment,
                    )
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
                    baseline_fingerprint=applied.fingerprint,
                    wait_accepted=wait_accepted,
                    errors=tuple(deferred[:MAX_ROUND_ERRORS]),
                )
        except GraphError as exc:
            return _Application(errors=(str(exc)[:500],))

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
        decision: PlannerDecision | None = None,
        application: _Application | None = None,
    ) -> _RoundOutcome:
        now = self._fresh(now)
        failure_count = min(MAX_PROVIDER_FAILURES, current.failure_count + 1)
        refusal = isinstance(error, PlannerRefusalError)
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
            if isinstance(error, PlannerResponseError):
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
        decision: PlannerDecision,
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
            return "; ".join(application.errors) or "no actionable planner decision"
        if result is PlanningRoundResult.WAITING:
            return "waiting for blocking prerequisites"
        if result is PlanningRoundResult.DISPATCHED:
            return "planner proposed or admitted work"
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
        decision: PlannerDecision | None,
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


def _prepare_engine_intents(
    before: PlanningSnapshot, decision: PlannerDecision
) -> tuple[list[IntentDraft], tuple[str, ...]]:
    errors = _coverage_draft_errors(before, decision.intents)
    if errors:
        return [], errors
    drafts = {item.coverage_id: item for item in before.coverage_drafts}
    prepared: list[IntentDraft] = []
    for draft in decision.intents:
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
    return prepared, ()


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        raise ValueError("engine timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _error_reason(error: Exception) -> str:
    if isinstance(error, PlannerRefusalError):
        return "provider refusal; operator attention required"
    if isinstance(error, PlannerResponseError):
        return str(error)[:500]
    detail = redact_failure_detail(str(error))[:400]
    return f"{type(error).__name__}: {detail}"[:500]


__all__ = [
    "ExplorationEngine",
    "MAX_PROVIDER_FAILURES",
    "WakeOutcome",
    "WakeReason",
]
