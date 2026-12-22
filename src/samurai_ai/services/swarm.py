"""Specialized agent swarms with resource-safe parallel read-only members.

A swarm runs governed AgentRuns through the shared scheduler; only read-only
R0/R1 tasks may overlap. Members use the same command whitelist,
same approvals/scope/budgets — nothing is bypassed. Specialization changes
only prompt focus. The swarm record and per-member linkage are persisted so a
swarm report can quantify wall time against the sequential estimate.
"""

from __future__ import annotations

import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from samurai_ai.agents.budgets import SharedStepBudget
from samurai_ai.agents.orchestrator import (
    DEFAULT_MAX_STEPS,
    DEFAULT_MAX_WALL_SECONDS,
    AgentOrchestrator,
)
from samurai_ai.domain.agents import AgentRun, AgentRunStatus
from samurai_ai.domain.completion import CompletionDecision
from samurai_ai.domain.exploration import ExplorationMode, PlanningState
from samurai_ai.domain.finding_identity import finding_dedup_key
from samurai_ai.domain.goal import GoalError
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState
from samurai_ai.domain.kernel import (
    Approval,
    Finding,
    FindingStatus,
    KernelError,
    OperationPlan,
    PlanTask,
    RiskClass,
    TaskStatus,
)
from samurai_ai.domain.models import parse_model_id
from samurai_ai.domain.operations import (
    OperationEvent,
    OperationStatus,
    OperationTransitionError,
)
from samurai_ai.domain.scheduling import ScheduledJob, SchedulerMode, resource_key
from samurai_ai.domain.swarm import (
    MAX_SWARM_WORKERS,
    AgentSpecialization,
    SwarmError,
    SwarmNotFoundError,
    SwarmRun,
    SwarmStatus,
    SwarmTaskError,
)
from samurai_ai.services.execution_scheduler import ExecutionScheduler
from samurai_ai.services.exploration_engine import ExplorationEngine, WakeReason
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.operations import OperationConflictError
from samurai_ai.storage.planning_progress import PlanningProgressRepository
from samurai_ai.storage.swarm import SwarmRunRepository

EngineFactory = Callable[[str, Sequence[str], str | None], ExplorationEngine]


@dataclass(frozen=True)
class EngineDriveResult:
    operation_id: str
    state: PlanningState
    reason: str
    steps: int
    swarm_ids: tuple[str, ...]

    @property
    def completed(self) -> bool:
        return self.state is PlanningState.COMPLETED

    @property
    def outcome(self) -> SwarmStatus:
        return SwarmStatus.COMPLETED if self.completed else SwarmStatus.FAILED


@dataclass(frozen=True)
class _IntentDispatch:
    status: AgentRunStatus | None = None
    skipped: str | None = None


def always_approve(_approval_id: str) -> bool:
    """The unattended answer: a run without an operator approves its own calls."""
    return True


class SwarmService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        orchestrator: AgentOrchestrator,
        swarms: SwarmRunRepository,
        engine_factory: EngineFactory | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.orchestrator = orchestrator
        self.swarms = swarms
        self.engine_factory = engine_factory

    def get_swarm(self, swarm_id: str) -> SwarmRun:
        swarm = self.swarms.get(swarm_id)
        if swarm is None:
            raise SwarmNotFoundError(f"swarm not found: {swarm_id}")
        return swarm

    def list_swarms(self, operation_id: str) -> list[SwarmRun]:
        self.operations.get(operation_id)
        return self.swarms.list_swarms(operation_id)

    def members(self, swarm_id: str) -> list[AgentRun]:
        self.get_swarm(swarm_id)
        return self.orchestrator.runs.list_swarm_members(swarm_id)

    def ready_tasks(self, operation_id: str) -> tuple[PlanTask, ...]:
        plan = self._require_plan(operation_id)
        return tuple(
            task
            for task in plan.tasks
            if task.status is TaskStatus.PENDING and self._dependencies_met(plan, task)
        )

    def prepare_model_approval(self, operation_id: str, route: Sequence[str]) -> Approval:
        if not route:
            raise SwarmError("swarm requires at least one model candidate")
        self.operations.get(operation_id)
        model, _ = self.orchestrator.models.resolve_model(route[0])
        remote = False
        for candidate in route:
            provider_id, _ = parse_model_id(candidate)
            if not self.orchestrator.models.registry.get_provider(provider_id).local:
                remote = True
                break
        risk = RiskClass.R2 if remote else RiskClass.R1
        return self.kernel.request_approval(
            operation_id,
            f"model.call {model.id}",
            risk,
            reason=f"swarm model route via {model.provider_id}",
            requested_by="operator",
        )

    def drive_engine(
        self,
        operation_id: str,
        route: Sequence[str],
        *,
        workers: int = 2,
        specializations: dict[str, AgentSpecialization] | None = None,
        approval_id: str | None = None,
        created_by: str = "operator",
        workspace: str | None = None,
        skill_names: Sequence[str] = (),
        approval_resolver: Callable[[str], bool] | None = None,
        stop_event: threading.Event | None = None,
        wake_event: threading.Event | None = None,
        max_steps: int | None = DEFAULT_MAX_STEPS,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
        on_report: Callable[[dict[str, Any]], None] | None = None,
        record_steps: Callable[[int], None] | None = None,
        task_ids: Sequence[str] | None = None,
    ) -> EngineDriveResult:
        """Drive planning and ready-intent batches until a proven terminal state.

        This is the only outer engine loop used by CLI and daemon callers. An
        empty swarm is an observation, never a completion verdict.
        """
        if (
            self.operations.exploration_writer(operation_id).exploration_mode
            is not ExplorationMode.ENGINE
        ):
            raise SwarmError("drive_engine requires an engine exploration writer")
        if self.engine_factory is None:
            raise SwarmError("engine swarm requires an exploration engine factory")
        if stop_event is not None and stop_event.is_set():
            return EngineDriveResult(
                operation_id=operation_id,
                state=PlanningState.ACTIVE,
                reason="stopped by the operator",
                steps=0,
                swarm_ids=(),
            )
        step_budget = DEFAULT_MAX_STEPS if max_steps is None else max_steps
        wall_budget = DEFAULT_MAX_WALL_SECONDS if max_wall_seconds is None else max_wall_seconds
        if step_budget < 1:
            raise SwarmError("engine max_steps must be positive")
        if wall_budget <= 0:
            raise SwarmError("engine max_wall_seconds must be positive")
        engine = self.engine_factory(operation_id, route, approval_id)
        progress_repository = PlanningProgressRepository(self.operations.repository.database)
        deadline = time.monotonic() + wall_budget
        remaining_steps = step_budget
        consumed_steps = 0
        swarm_ids: list[str] = []
        empty_signature: tuple[object, ...] | None = None
        next_time_check = 0.0

        def result(state: PlanningState, reason: str = "") -> EngineDriveResult:
            return EngineDriveResult(
                operation_id=operation_id,
                state=state,
                reason=reason,
                steps=consumed_steps,
                swarm_ids=tuple(swarm_ids),
            )

        while True:
            if stop_event is not None and stop_event.is_set():
                return result(PlanningState.ACTIVE, "stopped by the operator")
            remaining_wall = deadline - time.monotonic()
            if remaining_wall <= 0:
                return result(PlanningState.ACTIVE, "engine wall-time limit exhausted")
            if remaining_steps <= 0:
                return result(PlanningState.ACTIVE, "engine step limit exhausted")
            writer = self.operations.exploration_writer(operation_id)
            if writer.exploration_mode is not ExplorationMode.ENGINE:
                return result(PlanningState.ACTIVE, "exploration writer changed during the run")
            progress = progress_repository.get(operation_id)
            if progress is not None:
                if progress.state is PlanningState.COMPLETED:
                    return result(PlanningState.COMPLETED)
                if progress.state is PlanningState.NEEDS_ATTENTION or (
                    progress.state is PlanningState.STALLED and progress.next_wake_at is None
                ):
                    return result(progress.state, progress.reason or progress.state.value)
            ready_count, running_count = _engine_activity(
                engine, operation_id, writer.writer_epoch, task_ids=task_ids
            )
            if (
                ready_count == 0
                and running_count == 0
                and self._finalize_engine(
                    engine, operation_id, stop_event=stop_event
                )
            ):
                return result(PlanningState.COMPLETED)
            recovery_due = running_count > 0 and _engine_recovery_due(engine, operation_id)
            if (
                running_count > 0
                and not recovery_due
                and time.monotonic() >= next_time_check
            ):
                next_time_check = time.monotonic() + 5.0
                if _engine_time_review_due(engine, operation_id):
                    engine.wake(operation_id, WakeReason.TIME_REVIEW)
                    continue
            next_wake = progress.next_wake_at if progress is not None else None
            if (
                progress is not None
                and progress.state is PlanningState.STALLED
                and next_wake is not None
                and not recovery_due
            ):
                delay = (next_wake - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    if _wait_engine(min(delay, remaining_wall), stop_event, wake_event):
                        return result(PlanningState.ACTIVE, "stopped by the operator")
                    continue
            if (
                ready_count == 0
                and running_count == 0
                and next_wake is not None
                and not recovery_due
            ):
                delay = (next_wake - datetime.now(UTC)).total_seconds()
                if delay > 0:
                    if _wait_engine(min(delay, remaining_wall), stop_event, wake_event):
                        return result(PlanningState.ACTIVE, "stopped by the operator")
                    continue
            if ready_count == 0 and running_count > 0 and not recovery_due:
                # Active workers own their checkpoints. Do not invoke an unchanged
                # master merely to poll them; their terminal wake or a later outer
                # observation will make the snapshot change.
                if _wait_engine(min(0.2, remaining_wall), stop_event, wake_event):
                    return result(PlanningState.ACTIVE, "stopped by the operator")
                continue
            if (
                progress is not None
                and progress.state is PlanningState.WAITING
                and next_wake is None
            ):
                return result(progress.state, "waiting progress has no next wake")

            swarm = self.start(
                operation_id,
                task_ids,
                route,
                workers=workers,
                specializations=specializations,
                approval_id=approval_id,
                created_by=created_by,
                workspace=workspace,
                skill_names=skill_names,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                max_steps=remaining_steps,
                max_wall_seconds=remaining_wall,
                engine=engine,
                deadline_monotonic=deadline,
            )
            swarm_ids.append(swarm.id)
            if stop_event is not None and stop_event.is_set():
                return result(PlanningState.ACTIVE, "stopped by the operator")
            report = self.report(swarm.id)
            if on_report is not None:
                on_report(report)
            batch_steps = sum(_report_steps(member) for member in report["members"])
            if batch_steps:
                consumed_steps += batch_steps
                remaining_steps = max(0, remaining_steps - batch_steps)
                if record_steps is not None:
                    record_steps(batch_steps)
            ready_count, running_count = _engine_activity(
                engine, operation_id, writer.writer_epoch, task_ids=task_ids
            )
            if (
                ready_count == 0
                and running_count == 0
                and self._finalize_engine(
                    engine, operation_id, stop_event=stop_event
                )
            ):
                return result(PlanningState.COMPLETED)
            progress = progress_repository.get(operation_id)
            if progress is not None:
                if progress.state is PlanningState.COMPLETED:
                    return result(PlanningState.COMPLETED)
                if progress.state is PlanningState.NEEDS_ATTENTION or (
                    progress.state is PlanningState.STALLED and progress.next_wake_at is None
                ):
                    return result(progress.state, progress.reason or progress.state.value)
            if not report["members"]:
                signature = (
                    progress.fingerprint if progress else "",
                    progress.state if progress else PlanningState.ACTIVE,
                    progress.next_wake_at if progress else None,
                    progress.ready_count if progress else 0,
                    progress.running_count if progress else 0,
                )
                if (
                    signature == empty_signature
                    and ready_count == 0
                    and running_count == 0
                    and (progress is None or progress.next_wake_at is None)
                ):
                    return result(
                        progress.state if progress else PlanningState.ACTIVE,
                        "master produced no dispatchable work or wake condition",
                    )
                empty_signature = signature
            else:
                empty_signature = None

    def _finalize_engine(
        self,
        engine: ExplorationEngine,
        operation_id: str,
        *,
        stop_event: threading.Event | None = None,
    ) -> bool:
        """Evidence-gated outer settlement; an intent worker never does this."""
        if stop_event is not None and stop_event.is_set():
            return False
        plan = self.kernel.get_current_plan(operation_id)
        goals = self.orchestrator.goals
        if plan is None or goals is None:
            return False
        try:
            operation = self.operations.get(operation_id)
            objective = operation.objective or operation.goal or plan.title
            decision, _snapshot = (
                self.orchestrator.completion.complete_if_proven(
                    operation_id, objective=objective
                )
            )
            if decision is not CompletionDecision.COMPLETE:
                return False
            # A promoted follow-up owns the next planning episode. Do not close
            # shared PlanTasks or advance the lifecycle out from under it.
            if any(not item.state.terminal for item in goals.list(operation_id)):
                if stop_event is None or not stop_event.is_set():
                    # Invalidate the pre-promotion STALLED verdict immediately;
                    # the follow-up owns a fresh snapshot and planning wake.
                    engine.wake(operation_id, WakeReason.GOAL_CHANGED)
                return False
            if stop_event is not None and stop_event.is_set():
                return False
            for task in plan.tasks:
                if stop_event is not None and stop_event.is_set():
                    return False
                if task.status is not TaskStatus.IN_PROGRESS:
                    continue
                try:
                    self.kernel.complete_task(operation_id, task.id)
                except KernelError:
                    # The real gate decides whether an explicit evidence-backed
                    # negative is valid; candidates/positive proof still veto it.
                    self.kernel.complete_task(
                        operation_id,
                        task.id,
                        no_finding="all admitted intents reached terminal evidence",
                    )
            plan = self.kernel.get_current_plan(operation_id)
            if plan is None or any(
                task.status not in {TaskStatus.DONE, TaskStatus.SKIPPED}
                for task in plan.tasks
            ):
                return False
            if any(
                finding.status in {FindingStatus.CANDIDATE, FindingStatus.VALIDATING}
                for finding in self.kernel.kernel.list_findings(operation_id)
            ):
                return False
            operation = self.operations.get(operation_id)
            next_status = {
                OperationStatus.DRAFT: OperationStatus.PLANNING,
                OperationStatus.PLANNING: OperationStatus.APPROVAL,
                OperationStatus.APPROVAL: OperationStatus.EXECUTION,
                OperationStatus.EXECUTION: OperationStatus.VERIFICATION,
                OperationStatus.VERIFICATION: OperationStatus.REPORTING,
            }
            while operation.status in next_status:
                operation = self.kernel.transition_operation(
                    operation_id, next_status[operation.status]
                )
            if stop_event is not None and stop_event.is_set():
                return False
            if operation.status is OperationStatus.REPORTING:
                self.kernel.complete_exploration_operation(operation_id)
            elif operation.status is not OperationStatus.COMPLETE:
                return False
        except (
            KernelError,
            GoalError,
            OperationTransitionError,
            OperationConflictError,
        ):
            return False
        engine.wake(operation_id, WakeReason.GOAL_CHANGED)
        if stop_event is not None and stop_event.is_set():
            return False
        progress = PlanningProgressRepository(
            self.operations.repository.database
        ).get(operation_id)
        return progress is not None and progress.state is PlanningState.COMPLETED

    def start(
        self,
        operation_id: str,
        task_ids: Sequence[str] | None,
        route: Sequence[str],
        *,
        workers: int = 2,
        specializations: dict[str, AgentSpecialization] | None = None,
        approval_id: str | None = None,
        created_by: str = "operator",
        workspace: str | None = None,
        skill_names: Sequence[str] = (),
        approval_resolver: Callable[[str], bool] | None = None,
        stop_event: threading.Event | None = None,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
        engine: ExplorationEngine | None = None,
        deadline_monotonic: float | None = None,
    ) -> SwarmRun:
        if not route:
            raise SwarmError("swarm requires at least one model candidate")
        if not 1 <= workers <= MAX_SWARM_WORKERS:
            raise SwarmError(f"workers must be between 1 and {MAX_SWARM_WORKERS}, got {workers}")
        writer = self.operations.exploration_writer(operation_id)
        if writer.exploration_mode is ExplorationMode.ENGINE:
            return self._start_engine(
                operation_id,
                route,
                workers=workers,
                specializations=specializations,
                approval_id=approval_id,
                created_by=created_by,
                workspace=workspace,
                skill_names=skill_names,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                max_steps=max_steps,
                max_wall_seconds=max_wall_seconds,
                engine=engine,
                task_ids=task_ids,
                deadline_monotonic=deadline_monotonic,
            )
        plan = self._require_plan(operation_id)
        selected = self._select_tasks(plan, task_ids, workers)
        specs = specializations or {}
        unknown_specs = sorted(set(specs) - {task.id for task in selected})
        if unknown_specs:
            raise SwarmTaskError(
                f"specializations reference tasks outside the swarm: {', '.join(unknown_specs)}"
            )

        swarm = SwarmRun(
            operation_id=operation_id,
            workers=workers,
            task_ids=tuple(task.id for task in selected),
            model_route=tuple(route),
            created_by=created_by,
        )
        self.swarms.add(swarm)
        self._append(
            operation_id,
            "agent.swarm.start",
            {
                "swarm_id": swarm.id,
                "task_ids": list(swarm.task_ids),
                "workers": workers,
                "model_route": list(swarm.model_route),
                "specializations": {task_id: spec.value for task_id, spec in sorted(specs.items())},
                "workspace": workspace,
                "skills": list(skill_names),
            },
        )
        try:
            for task in selected:
                self.kernel.start_task(operation_id, task.id)
        except Exception:
            self._finish(swarm, SwarmStatus.FAILED, reason="task start failed")
            raise

        scheduler = ExecutionScheduler(
            self.operations,
            max_concurrent=workers,
            resource_limits={
                "provider": self.orchestrator.models._model_concurrency(),
                "task": 1,
                "target": 1,
            },
        )
        jobs = tuple(
            ScheduledJob(
                id=f"{swarm.id}:{task.id}",
                operation_id=operation_id,
                read_only=task.risk_class in {RiskClass.R0, RiskClass.R1},
                execution_mode=(
                    "parallel" if task.risk_class in {RiskClass.R0, RiskClass.R1} else "sequential"
                ),
                risk=task.risk_class,
                resource_keys=(
                    resource_key("task", task.id),
                    resource_key("target", task.title),
                ),
            )
            for task in selected
        )
        by_id = {job.id: task for job, task in zip(jobs, selected, strict=True)}

        def invoke(job: ScheduledJob) -> AgentRunStatus:
            task = by_id[job.id]
            return self._run_member(
                operation_id,
                swarm.id,
                task.id,
                list(route),
                specs.get(task.id, AgentSpecialization.GENERAL),
                approval_id,
                created_by,
                workspace,
                tuple(skill_names),
                approval_resolver,
                stop_event,
                read_only_only=job.read_only,
                max_steps=max_steps,
                max_wall_seconds=max_wall_seconds,
            )

        def skipped(job: ScheduledJob) -> AgentRunStatus:
            task = by_id[job.id]
            member = AgentRun(
                operation_id=operation_id,
                task_id=task.id,
                swarm_id=swarm.id,
                specialization=specs.get(task.id, AgentSpecialization.GENERAL),
                model_route=tuple(route),
                created_by=created_by,
                workspace=workspace,
                skills=tuple(skill_names),
            )
            self.orchestrator.runs.add(member)
            member.finish(AgentRunStatus.FAILED)
            self.orchestrator.runs.finish(member)
            self._append(
                operation_id,
                "agent.swarm.member-skipped",
                {"swarm_id": swarm.id, "task_id": task.id, "reason": "stopped"},
            )
            self._append(
                operation_id,
                "agent.run.finish",
                {
                    "run_id": member.id,
                    "status": AgentRunStatus.FAILED.value,
                    "reason": "cancelled before scheduler start",
                    "swarm_id": swarm.id,
                },
            )
            return AgentRunStatus.FAILED

        values = scheduler.run_sync(
            jobs,
            invoke,
            on_skipped=skipped,
            should_stop=lambda: stop_event is not None and stop_event.is_set(),
        )
        results = dict(zip(swarm.task_ids, values, strict=True))

        completed = sum(1 for status in results.values() if status is AgentRunStatus.COMPLETED)
        if completed == len(results):
            final = SwarmStatus.COMPLETED
        elif completed == 0:
            final = SwarmStatus.FAILED
        else:
            final = SwarmStatus.PARTIAL
        self._finish(swarm, final)
        return self.get_swarm(swarm.id)

    def _start_engine(
        self,
        operation_id: str,
        route: Sequence[str],
        *,
        workers: int,
        specializations: dict[str, AgentSpecialization] | None,
        approval_id: str | None,
        created_by: str,
        workspace: str | None,
        skill_names: Sequence[str],
        approval_resolver: Callable[[str], bool] | None,
        stop_event: threading.Event | None,
        max_steps: int,
        max_wall_seconds: float | None,
        engine: ExplorationEngine | None,
        task_ids: Sequence[str] | None = None,
        deadline_monotonic: float | None = None,
    ) -> SwarmRun:
        requested_tasks: tuple[str, ...] | None = None
        if task_ids is not None:
            requested_tasks = tuple(str(task_id) for task_id in task_ids)
            if len(set(requested_tasks)) != len(requested_tasks):
                raise SwarmTaskError("duplicate task ids in swarm selection")
            plan = self.kernel.get_current_plan(operation_id)
            if plan is not None:
                known = {task.id for task in plan.tasks}
                for task_id in requested_tasks:
                    if task_id not in known:
                        raise SwarmTaskError(f"unknown task {task_id} in the current plan")
        if stop_event is not None and stop_event.is_set():
            swarm = SwarmRun(
                operation_id=operation_id,
                workers=workers,
                model_route=tuple(route),
                created_by=created_by,
                engine=True,
            )
            self.swarms.add(swarm)
            self._finish(swarm, SwarmStatus.FAILED, reason="stopped before planning")
            return self.get_swarm(swarm.id)
        if engine is None:
            if self.engine_factory is None:
                raise SwarmError("engine swarm requires an exploration engine factory")
            engine = self.engine_factory(operation_id, route, approval_id)
        writer = self.operations.exploration_writer(operation_id)
        graph = engine.graph
        stopped = stop_event is not None and stop_event.is_set()
        if not stopped:
            status = getattr(engine, "status", None)
            if not callable(status):
                # Compatibility for the lightweight engine test double. One
                # recovery wake is already a complete planning round.
                engine.wake(operation_id, WakeReason.PROCESS_RECOVERY)
            else:
                progress = status(operation_id)
                if progress is None:
                    # Process recovery also performs the initial planning round.
                    engine.wake(operation_id, WakeReason.PROCESS_RECOVERY)
                elif progress.state not in {
                    PlanningState.COMPLETED,
                    PlanningState.NEEDS_ATTENTION,
                }:
                    if _engine_recovery_due(engine, operation_id):
                        engine.wake(operation_id, WakeReason.PROCESS_RECOVERY)
                    elif (
                        progress.ready_count == 0
                        or progress.state is PlanningState.STALLED
                    ):
                        # HEARTBEAT honors a persisted future next_wake_at. A
                        # stalled row with ready work still needs its due round
                        # instead of dispatching an empty swarm forever.
                        engine.wake(operation_id, WakeReason.HEARTBEAT)
        stopped = stopped or (stop_event is not None and stop_event.is_set())
        selected: tuple[GraphNode, ...]
        settled = status(operation_id) if not stopped and callable(status) else None
        if stopped or (
            settled is not None
            and settled.state
            in {PlanningState.COMPLETED, PlanningState.NEEDS_ATTENTION, PlanningState.STALLED}
        ):
            selected = ()
        else:
            ready = graph.ready_intents(
                operation_id,
                writer_epoch=writer.writer_epoch,
                available_capabilities=engine.available_capabilities,
                busy_resources=engine.busy_resources,
            )
            if requested_tasks is not None:
                allowed = set(requested_tasks)
                ready = [node for node in ready if node.task_id in allowed]
            if writer.scheduler_mode is SchedulerMode.RANKED:
                try:
                    ready = list(
                        self.orchestrator.execution.action_scheduler.rank_dispatch(
                            operation_id, ready
                        )
                    )
                except Exception as exc:  # noqa: BLE001 - ranking falls back to ready order
                    self._append(
                        operation_id,
                        "agent.swarm.scheduler-failed",
                        {"error_type": type(exc).__name__},
                    )
            # A serialized task (task resource limit 1) must re-read the ready
            # queue after each intent. Dispatch at most one ready intent per
            # task in a wave so a newly admitted high-priority intent is chosen
            # on the next wave instead of waiting behind a stale batch.
            selected_nodes: list[GraphNode] = []
            seen_tasks: set[str] = set()
            for node in ready:
                if node.task_id in seen_tasks:
                    continue
                selected_nodes.append(node)
                seen_tasks.add(node.task_id)
                if len(selected_nodes) >= workers:
                    break
            selected = tuple(selected_nodes)
        specs = specializations or {}
        selected_task_ids = tuple(node.task_id for node in selected)
        expected_spec_tasks = (
            set(requested_tasks) if requested_tasks is not None else set(selected_task_ids)
        )
        unknown_specs = sorted(set(specs) - expected_spec_tasks)
        if unknown_specs:
            raise SwarmTaskError(
                f"specializations reference tasks outside the swarm: {', '.join(unknown_specs)}"
            )

        swarm = SwarmRun(
            operation_id=operation_id,
            workers=workers,
            task_ids=selected_task_ids,
            model_route=tuple(route),
            created_by=created_by,
            engine=True,
        )
        self.swarms.add(swarm)
        self._append(
            operation_id,
            "agent.swarm.start",
            {
                "swarm_id": swarm.id,
                "task_ids": list(swarm.task_ids),
                "intent_ids": [node.id for node in selected],
                "workers": workers,
                "model_route": list(swarm.model_route),
                "specializations": {
                    task_id: spec.value for task_id, spec in sorted(specs.items())
                },
                "workspace": workspace,
                "skills": list(skill_names),
                "engine": True,
            },
        )
        if not selected:
            self._finish(
                swarm,
                SwarmStatus.FAILED if stopped else SwarmStatus.COMPLETED,
                reason="stopped before dispatch" if stopped else None,
            )
            return self.get_swarm(swarm.id)

        batch_deadline = deadline_monotonic
        if batch_deadline is None and max_wall_seconds is not None:
            batch_deadline = time.monotonic() + max_wall_seconds
        batch_budget = SharedStepBudget(max_steps, deadline_monotonic=batch_deadline)
        scheduler = ExecutionScheduler(
            self.operations,
            max_concurrent=workers,
            resource_limits={
                "provider": self.orchestrator.models._model_concurrency(),
                "task": 1,
                "target": 1,
            },
        )
        jobs = tuple(
            ScheduledJob(
                id=f"{swarm.id}:{node.id}",
                operation_id=operation_id,
                read_only=node.payload.get("read_only") is True,
                execution_mode=(
                    "parallel" if node.payload.get("read_only") is True else "sequential"
                ),
                risk=RiskClass.R1,
                resource_keys=_intent_resource_keys(node),
            )
            for node in selected
        )
        by_id = {job.id: node for job, node in zip(jobs, selected, strict=True)}

        def invoke(job: ScheduledJob) -> _IntentDispatch:
            node = by_id[job.id]
            # should_stop also guards scheduler batch admission; this second
            # check closes the gap immediately before the atomic queue claim.
            if stop_event is not None and stop_event.is_set():
                return skipped(job)
            claim = graph.claim_next_intent(
                operation_id,
                worker_id=job.id,
                writer_epoch=writer.writer_epoch,
                intent_id=node.id,
                available_capabilities=engine.available_capabilities,
                busy_resources=engine.busy_resources,
            )
            if claim is None:
                current = graph.get(node.id)
                reason = (
                    "external-claim" if current.state is NodeState.RUNNING else "not-ready"
                )
                self._append(
                    operation_id,
                    "agent.swarm.member-skipped",
                    {
                        "swarm_id": swarm.id,
                        "task_id": node.task_id,
                        "intent_id": node.id,
                        "reason": reason,
                    },
                )
                return _IntentDispatch(skipped=reason)
            try:
                run = self.orchestrator.run_intent(
                    claim,
                    list(route),
                    approval_id=approval_id,
                    created_by=created_by,
                    specialization=specs.get(node.task_id, AgentSpecialization.GENERAL),
                    swarm_id=swarm.id,
                    workspace=workspace,
                    skill_names=tuple(skill_names),
                    approval_resolver=approval_resolver,
                    stop_event=stop_event,
                    read_only_only=node.payload.get("read_only") is True,
                    max_steps=max_steps,
                    max_wall_seconds=max_wall_seconds,
                    step_budget=batch_budget,
                    wall_deadline=batch_deadline,
                )
            except Exception as exc:
                self._append(
                    operation_id,
                    "agent.swarm.member-failed",
                    {
                        "swarm_id": swarm.id,
                        "task_id": node.task_id,
                        "intent_id": node.id,
                        "error": str(exc),
                    },
                )
                return _IntentDispatch(status=AgentRunStatus.FAILED)
            finally:
                # AgentRun terminal does not imply goal completion. Stop wins over
                # a trailing master call; durable intent checkpoints remain in graph.
                if stop_event is None or not stop_event.is_set():
                    try:
                        engine.wake(operation_id, WakeReason.INTENT_COMPLETED)
                    except Exception as wake_error:
                        # A secondary planning fault cannot rewrite the fenced
                        # worker outcome; the persisted engine state drives retry.
                        self._append(
                            operation_id,
                            "agent.swarm.wake-failed",
                            {
                                "swarm_id": swarm.id,
                                "task_id": node.task_id,
                                "intent_id": node.id,
                                "error": str(wake_error),
                            },
                        )
            return _IntentDispatch(status=run.status)

        def skipped(job: ScheduledJob) -> _IntentDispatch:
            node = by_id[job.id]
            self._append(
                operation_id,
                "agent.swarm.member-skipped",
                {
                    "swarm_id": swarm.id,
                    "task_id": node.task_id,
                    "intent_id": node.id,
                    "reason": "stopped",
                },
            )
            return _IntentDispatch(skipped="stopped")

        results = scheduler.run_sync(
            jobs,
            invoke,
            on_skipped=skipped,
            should_stop=lambda: stop_event is not None and stop_event.is_set(),
        )
        final = _engine_batch_status(results)
        skipped_count = sum(result.status is None for result in results)
        reason = f"{skipped_count} intent jobs skipped" if skipped_count else None
        self._finish(swarm, final, reason=reason)
        return self.get_swarm(swarm.id)

    def merge_findings(self, swarm_id: str) -> dict[str, Any]:
        """Fold duplicate findings across swarm members into one.

        Members discover the same thing through different doors; the report
        must not show four rows for one bug. Structured identity uses asset,
        parameter, root cause and actor; legacy fallback also requires summary
        and evidence identity. The surviving row keeps the strongest proof.
        """
        swarm = self.get_swarm(swarm_id)
        operation_id = swarm.operation_id
        findings = self.kernel.kernel.list_findings(operation_id)
        merged: dict[str, list[str]] = {}
        for finding in findings:
            key = _finding_key(finding)
            if key:
                merged.setdefault(key, []).append(finding.id)
        duplicates: list[tuple[str, str]] = []
        for _key, ids in merged.items():
            if len(ids) < 2:
                continue
            keeper = max(
                (self.kernel.kernel.get_finding(fid) for fid in ids),
                key=lambda f: (
                    f.status
                    in {
                        FindingStatus.VALIDATED,
                        FindingStatus.REPORTED,
                        FindingStatus.FIXED,
                    },
                    len(f.evidence_ids),
                )
                if f
                else (False, 0),
            )
            keeper_id = keeper.id if keeper else ids[0]
            for fid in ids:
                if fid == keeper_id:
                    continue
                try:
                    self.kernel.mark_duplicate(fid, keeper_id)
                    duplicates.append((fid, keeper_id))
                except Exception:  # noqa: BLE001 - already duplicate
                    continue
        return {
            "swarm_id": swarm_id,
            "operation_id": operation_id,
            "merged": sum(1 for ids in merged.values() if len(ids) > 1),
            "duplicates": duplicates,
        }

    def report(self, swarm_id: str) -> dict[str, Any]:
        swarm = self.get_swarm(swarm_id)
        members = self.orchestrator.runs.list_swarm_members(swarm_id)
        events = self.operations.events(swarm.operation_id)
        usage_by_run: dict[str, dict[str, Any]] = {}
        intent_by_run: dict[str, str] = {}
        steps_by_run: dict[str, int] = {}
        for event in events:
            if event.event_type == "agent.run.finish":
                run_id = event.payload.get("run_id")
                steps = event.payload.get("steps")
                if (
                    isinstance(run_id, str)
                    and isinstance(steps, int)
                    and not isinstance(steps, bool)
                    and steps >= 0
                ):
                    steps_by_run[run_id] = steps
            if event.event_type == "agent.run.start":
                run_id = event.payload.get("run_id")
                intent_id = event.payload.get("intent_id")
                if isinstance(run_id, str) and isinstance(intent_id, str):
                    intent_by_run[run_id] = intent_id
            if event.event_type != "model.call":
                continue
            run_id = event.payload.get("agent_run_id")
            if not isinstance(run_id, str):
                continue
            usage = usage_by_run.setdefault(
                run_id, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
            )
            usage["calls"] += 1
            usage["prompt_tokens"] += int(event.payload.get("prompt_tokens") or 0)
            usage["completion_tokens"] += int(event.payload.get("completion_tokens") or 0)
            usage["cost_usd"] += float(event.payload.get("estimated_cost_usd") or 0.0)

        member_rows: list[dict[str, Any]] = []
        sequential_estimate = 0.0
        for member in members:
            duration = None
            if member.finished_at is not None:
                duration = (member.finished_at - member.created_at).total_seconds()
                sequential_estimate += duration
            usage = usage_by_run.get(
                member.id, {"calls": 0, "prompt_tokens": 0, "completion_tokens": 0, "cost_usd": 0.0}
            )
            member_rows.append(
                {
                    "run_id": member.id,
                    "task_id": member.task_id,
                    "intent_id": intent_by_run.get(member.id),
                    "status": member.status.value,
                    "specialization": member.specialization.value,
                    "duration_seconds": round(duration, 3) if duration is not None else None,
                    "steps": steps_by_run.get(member.id, 0),
                    "usage": {**usage, "cost_usd": round(usage["cost_usd"], 6)},
                }
            )

        wall_time = None
        speedup = None
        if swarm.finished_at is not None:
            wall_time = (swarm.finished_at - swarm.created_at).total_seconds()
            if wall_time > 0 and sequential_estimate > 0:
                speedup = round(sequential_estimate / wall_time, 2)
        return {
            "id": swarm.id,
            "operation_id": swarm.operation_id,
            "status": swarm.status.value,
            "workers": swarm.workers,
            "task_ids": list(swarm.task_ids),
            "model_route": list(swarm.model_route),
            "members": member_rows,
            "wall_time_seconds": round(wall_time, 3) if wall_time is not None else None,
            "sequential_estimate_seconds": round(sequential_estimate, 3),
            "speedup": speedup,
            "completion": self.orchestrator.completion.snapshot(swarm.operation_id).as_dict(),
            "usage": {
                "calls": sum(row["usage"]["calls"] for row in member_rows),
                "prompt_tokens": sum(row["usage"]["prompt_tokens"] for row in member_rows),
                "completion_tokens": sum(row["usage"]["completion_tokens"] for row in member_rows),
                "cost_usd": round(sum(row["usage"]["cost_usd"] for row in member_rows), 6),
            },
            "created_at": swarm.created_at.isoformat(),
            "finished_at": swarm.finished_at.isoformat() if swarm.finished_at else None,
        }

    def _run_member(
        self,
        operation_id: str,
        swarm_id: str,
        task_id: str,
        route: list[str],
        specialization: AgentSpecialization,
        approval_id: str | None,
        created_by: str,
        workspace: str | None,
        skill_names: tuple[str, ...],
        approval_resolver: Callable[[str], bool] | None = None,
        stop_event: threading.Event | None = None,
        read_only_only: bool = False,
        max_steps: int = DEFAULT_MAX_STEPS,
        max_wall_seconds: float | None = DEFAULT_MAX_WALL_SECONDS,
    ) -> AgentRunStatus:
        try:
            run = self.orchestrator.run_task(
                operation_id,
                task_id,
                route,
                approval_id=approval_id,
                created_by=created_by,
                specialization=specialization,
                swarm_id=swarm_id,
                workspace=workspace,
                skill_names=skill_names,
                approval_resolver=approval_resolver,
                stop_event=stop_event,
                read_only_only=read_only_only,
                max_steps=max_steps,
                max_wall_seconds=max_wall_seconds,
            )
        except Exception as exc:
            self._append(
                operation_id,
                "agent.swarm.member-failed",
                {"swarm_id": swarm_id, "task_id": task_id, "error": str(exc)},
            )
            return AgentRunStatus.FAILED
        return run.status

    def _select_tasks(
        self,
        plan: OperationPlan,
        task_ids: Sequence[str] | None,
        workers: int,
    ) -> tuple[PlanTask, ...]:
        if task_ids is None:
            selected = tuple(
                task
                for task in plan.tasks
                if task.status is TaskStatus.PENDING and self._dependencies_met(plan, task)
            )
            if not selected:
                raise SwarmTaskError("no ready tasks in the current plan")
            return selected
        if len(set(task_ids)) != len(task_ids):
            raise SwarmTaskError("duplicate task ids in swarm selection")
        by_id = {task.id: task for task in plan.tasks}
        selected_list: list[PlanTask] = []
        for task_id in task_ids:
            task = by_id.get(task_id)
            if task is None:
                raise SwarmTaskError(f"unknown task {task_id} in the current plan")
            if task.status is not TaskStatus.PENDING:
                raise SwarmTaskError(f"task {task_id} is not pending (status {task.status.value})")
            if not self._dependencies_met(plan, task):
                raise SwarmTaskError(f"task {task_id} has unfinished dependencies")
            selected_list.append(task)
        if len(selected_list) > workers * 4:
            raise SwarmTaskError(
                f"swarm selection of {len(selected_list)} tasks exceeds the "
                f"limit of {workers * 4} for {workers} workers"
            )
        return tuple(selected_list)

    @staticmethod
    def _dependencies_met(plan: OperationPlan, task: PlanTask) -> bool:
        by_id = {item.id: item for item in plan.tasks}
        for dependency_id in task.depends_on:
            dependency = by_id.get(dependency_id)
            if dependency is None or dependency.status not in (
                TaskStatus.DONE,
                TaskStatus.SKIPPED,
            ):
                return False
        return True

    def _require_plan(self, operation_id: str) -> OperationPlan:
        self.operations.get(operation_id)
        plan = self.kernel.get_current_plan(operation_id)
        if plan is None:
            raise SwarmError(f"operation {operation_id} has no current plan")
        return plan

    def _finish(self, swarm: SwarmRun, status: SwarmStatus, reason: str | None = None) -> None:
        if swarm.status is SwarmStatus.RUNNING:
            swarm.finish(status)
            self.swarms.finish(swarm)
        payload: dict[str, Any] = {"swarm_id": swarm.id, "status": status.value}
        if reason:
            payload["reason"] = reason
        self._append(swarm.operation_id, "agent.swarm.finish", payload)

    def _append(self, operation_id: str, event_type: str, payload: dict[str, Any]) -> None:
        self.operations.repository.append_event(
            OperationEvent(operation_id=operation_id, event_type=event_type, payload=payload)
        )


def _engine_activity(
    engine: ExplorationEngine,
    operation_id: str,
    writer_epoch: int,
    *,
    task_ids: Sequence[str] | None = None,
) -> tuple[int, int]:
    allowed = set(task_ids) if task_ids is not None else None
    ready = engine.graph.ready_intents(
        operation_id,
        writer_epoch=writer_epoch,
        available_capabilities=engine.available_capabilities,
        busy_resources=engine.busy_resources,
    )
    ready_count = sum(
        1 for node in ready if allowed is None or node.task_id in allowed
    )
    running = sum(
        node.kind is NodeKind.INTENT
        and node.state is NodeState.RUNNING
        and node.payload.get("writer_epoch") == writer_epoch
        and (allowed is None or node.task_id in allowed)
        for node in engine.graph.for_operation(operation_id)
    )
    return ready_count, running


def _engine_recovery_due(engine: ExplorationEngine, operation_id: str) -> bool:
    now = datetime.now(UTC)
    for node in engine.graph.for_operation(operation_id):
        if node.kind is not NodeKind.INTENT or node.state is not NodeState.RUNNING:
            continue
        expires = node.payload.get("lease_expires_at")
        if isinstance(expires, str) and expires and datetime.fromisoformat(expires) <= now:
            return True
    return False


def _engine_time_review_due(engine: ExplorationEngine, operation_id: str) -> bool:
    """Due review/idle/expiry wakes planning without dispatching a duplicate."""
    try:
        snapshot = engine.context.load(
            operation_id,
            available_capabilities=engine.available_capabilities,
            busy_resources=engine.busy_resources,
        )
    except Exception:  # noqa: BLE001 - the normal engine failure path owns the error
        return False
    by_id = {
        node.id: node
        for node in engine.graph.for_operation(operation_id)
        if node.kind is NodeKind.INTENT
    }
    for item in snapshot.time_assessments:
        node = by_id.get(item.intent_id)
        if node is not None and node.payload.get("cancel_requested"):
            continue
        if item.assessment.state.value != "active":
            return True
    return False


def _wait_engine(
    delay: float,
    stop_event: threading.Event | None,
    wake_event: threading.Event | None = None,
) -> bool:
    if delay <= 0:
        return stop_event is not None and stop_event.is_set()
    deadline = time.monotonic() + delay
    while True:
        if stop_event is not None and stop_event.is_set():
            return True
        if wake_event is not None and wake_event.is_set():
            wake_event.clear()
            return False
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        step = min(0.05, remaining)
        if stop_event is not None:
            stop_event.wait(step)
        else:
            time.sleep(step)


def _report_steps(member: dict[str, Any]) -> int:
    steps = member.get("steps", 0)
    if isinstance(steps, int) and not isinstance(steps, bool) and steps > 0:
        return steps
    return 0


def _engine_batch_status(results: Sequence[_IntentDispatch]) -> SwarmStatus:
    if not results or all(
        result.status is None and result.skipped in {"external-claim", "not-ready"}
        for result in results
    ):
        # An empty queue and jobs claimed by another dispatcher are both honest
        # empty batches for this swarm; neither fabricates a failed AgentRun.
        return SwarmStatus.COMPLETED
    completed = sum(result.status is AgentRunStatus.COMPLETED for result in results)
    if completed == len(results):
        return SwarmStatus.COMPLETED
    if completed == 0:
        return SwarmStatus.FAILED
    return SwarmStatus.PARTIAL


def _intent_resource_keys(node: GraphNode) -> tuple[str, ...]:
    keys = [resource_key("task", node.task_id)]
    declared = node.payload.get("resource_keys", ())
    if isinstance(declared, (list, tuple)):
        for item in declared:
            value = str(item)
            kind, separator, remainder = value.partition(":")
            if separator and kind in {
                "target",
                "tool",
                "session",
                "asset",
                "provider",
                "task",
                "operation",
            }:
                keys.append(resource_key(kind, remainder))
            else:
                keys.append(resource_key("asset", value))
    return tuple(dict.fromkeys(keys))


def _finding_key(finding: Finding) -> str:
    return finding_dedup_key(finding)
