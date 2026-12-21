"""`samurai run`: target, plan and execution in one command.

The short path is the point: an operator who just wants the harness to work on a
box should not have to assemble an operation, a plan file and an approval id.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from samurai_ai.config import serve_socket_path
from samurai_ai.domain.scope import ScopeContract, ScopeValidationError


def add_run_command(subcommands: Any, add_parser: Any) -> None:
    run = add_parser("run", help="Create the operation, the plan and start working")
    run.add_argument("name")
    from samurai_ai.domain.operations import OperationMode

    run.add_argument(
        "--mode", required=True, choices=[mode.value for mode in OperationMode]
    )
    run.add_argument("--include", action="append", dest="includes", required=True)
    run.add_argument("--exclude", action="append", dest="excludes", default=[])
    run.add_argument("--task", action="append", dest="tasks", default=[], metavar="TITLE")
    run.add_argument("--objective", default="")
    run.add_argument(
        "--exploration-mode",
        choices=["legacy", "shadow", "engine"],
        default=None,
        help="new operation writer; defaults to agent.exploration_mode",
    )
    run.add_argument(
        "--scheduler-mode",
        choices=["shadow", "ranked"],
        default=None,
        help="scheduler mode for new engine operations (default: shadow)",
    )
    run.add_argument(
        "--fallback",
        action="append",
        default=[],
        dest="fallbacks",
        metavar="MODEL_ID",
        help="try this model when the first one is unavailable",
    )
    run.add_argument(
        "--no-preflight",
        action="store_true",
        help="start even when no target answers",
    )
    run.add_argument(
        "--offline",
        action="store_true",
        help="the harness has no internet: local models only, no outside tools",
    )
    run.add_argument("--model", dest="model_id", required=True)
    run.add_argument("--workers", type=int, default=2)
    run.add_argument("--socket", default=argparse.SUPPRESS)
    run.add_argument(
        "--detach",
        action="store_true",
        help="start through the daemon and leave it running in the background",
    )
    run.set_defaults(handler=_run)


def _prepare(
    args: argparse.Namespace,
    operations: Any,
    kernel: Any,
    *,
    outcome: Any = None,
    settings: Any | None = None,
) -> tuple[str, str]:
    scope = ScopeContract(includes=tuple(args.includes), excludes=tuple(args.excludes))
    requested_exploration = getattr(args, "exploration_mode", None)
    requested_scheduler = getattr(args, "scheduler_mode", None)
    if settings is not None:
        exploration_mode, scheduler_mode = settings.resolve_new_operation_modes(
            requested_exploration, requested_scheduler
        )
    else:
        exploration_mode = _exploration_mode(requested_exploration or "engine")
        scheduler_mode = _scheduler_mode(requested_scheduler or "shadow")
        if (
            exploration_mode.value == "legacy"
            and scheduler_mode.value == "ranked"
        ):
            raise ValueError("ranked scheduler requires the engine exploration mode")
    operation = operations.create(
        args.name,
        _mode(args.mode),
        scope,
        objective=args.objective,
        offline=args.offline,
        exploration_mode=exploration_mode,
        scheduler_mode=scheduler_mode,
    )
    tasks = [title.strip() for title in args.tasks if title.strip()]
    if not tasks:
        raise ValueError("give at least one --task to work through")
    from samurai_ai.domain.kernel import PlanTask, TaskOutcomeKind

    selected_outcome = outcome if outcome is not None else TaskOutcomeKind.FINDING
    steps = [
        PlanTask(
            id=f"step{i}",
            title=title,
            outcome=selected_outcome,
            depends_on=(f"step{i - 1}",) if i > 1 else (),
        )
        for i, title in enumerate(tasks, start=1)
    ]
    plan = kernel.create_plan(operation.id, args.name, steps, [])
    kernel.approve_plan(operation.id)
    return operation.id, plan.id


def _require_model(models: Any, model_id: str) -> None:
    from samurai_ai.domain.models import ModelNotFoundError

    known = {model.id for model in models.list_models()}
    if model_id not in known:
        raise ModelNotFoundError(f"unknown model {model_id}")


def _mode(value: str) -> Any:
    from samurai_ai.domain.operations import OperationMode

    return OperationMode(value)


def _exploration_mode(value: str) -> Any:
    from samurai_ai.domain.exploration import ExplorationMode

    return ExplorationMode(value)


def _scheduler_mode(value: str) -> Any:
    from samurai_ai.domain.scheduling import SchedulerMode

    return SchedulerMode(value)


def _preflight(args: argparse.Namespace) -> bool:
    """Ask the cheap question first: does anything answer at all?"""
    from samurai_ai.services.reachability import preflight

    report = preflight(list(args.includes))
    for probe in report.silent:
        where = probe.address or probe.target
        print(f"warn: {where} does not answer on {_port_list()}", file=sys.stderr)
    if report.dead and not args.no_preflight:
        print(
            "error: no target answers — check the VPN/route, or start with "
            "--no-preflight",
            file=sys.stderr,
        )
        return False
    return True


def _port_list() -> str:
    from samurai_ai.services.reachability import PROBE_PORTS

    return "/".join(str(port) for port in PROBE_PORTS)


def _run(args: argparse.Namespace) -> int:
    from samurai_ai.cli import _make_services

    if not _preflight(args):
        return 2
    services = _make_services(getattr(args, "db", None))
    operations, kernel, swarms, models = services[0], services[1], services[14], services[7]
    from samurai_ai.domain.models import ModelNotFoundError

    try:
        # a bad model id should cost a second, not a half-built operation
        models.list_models()
        _require_model(models, args.model_id)
        for fallback in args.fallbacks:
            _require_model(models, fallback)
        operation_id, plan_id = _prepare(
            args, operations, kernel, settings=services[2]
        )
    except ModelNotFoundError as exc:
        print(
            f"error: {exc}\nregister it first: samurai model register … then model add …",
            file=sys.stderr,
        )
        return 2
    except (ScopeValidationError, ValueError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    socket_path = Path(getattr(args, "socket", None) or serve_socket_path())
    if socket_path.exists():
        return _through_daemon(args, socket_path, operation_id, plan_id)
    print(f"operation {operation_id}, plan {plan_id}")
    return _inline(args, swarms, operation_id)


def _through_daemon(
    args: argparse.Namespace, socket_path: Path, operation_id: str, plan_id: str
) -> int:
    from samurai_ai.services.rpc.client import Client, RpcFailure, format_event

    async def run() -> int:
        try:
            client = await Client.connect(socket_path, client="run")
        except RpcFailure as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        try:
            started = await client.call(
                "run.start",
                {"operation_id": operation_id, "model_id": args.model_id,
                 "workers": args.workers, "fallbacks": list(args.fallbacks)},
            )
            print(f"operation {operation_id}, plan {plan_id}, run {started['run_id']}")
            if args.detach:
                print(f"follow with: samurai attach {operation_id}")
                return 0
            await client.subscribe(operation_id, 0)
            async for frame in client.stream():
                print(format_event(frame), flush=True)
                if frame.get("event") == "agent.run.finish":
                    break
            return 0 if (await client.call("run.list", {"operation_id": operation_id}))[0][
                "state"
            ] == "done" else 1
        except RpcFailure as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 1
        finally:
            await client.close()

    return asyncio.run(run())


def _inline(
    args: argparse.Namespace,
    swarms: Any,
    operation_id: str,
    *,
    emit: Callable[[str], None] = print,
    stop_event: threading.Event | None = None,
    max_steps: int | None = None,
    max_wall_seconds: float | None = None,
    record_steps: Callable[[int], None] | None = None,
) -> int:
    route = [args.model_id, *args.fallbacks]
    approval = swarms.prepare_model_approval(operation_id, route)
    return _swarm_until_done(
        args,
        swarms,
        operation_id,
        approval.id,
        route,
        emit=emit,
        stop_event=stop_event,
        max_steps=max_steps,
        max_wall_seconds=max_wall_seconds,
        record_steps=record_steps,
    )


def _swarm_until_done(
    args: argparse.Namespace,
    swarms: Any,
    operation_id: str,
    approval_id: str,
    route: list[str],
    *,
    emit: Callable[[str], None] = print,
    stop_event: threading.Event | None = None,
    max_steps: int | None = None,
    max_wall_seconds: float | None = None,
    record_steps: Callable[[int], None] | None = None,
) -> int:
    """Drive the persisted writer; legacy plans retain their retry contract."""
    from samurai_ai.domain.exploration import ExplorationMode
    from samurai_ai.domain.kernel import ApprovalStatus, TaskStatus

    operations = getattr(swarms, "operations", None)
    if (
        operations is not None
        and operations.exploration_writer(operation_id).exploration_mode
        is ExplorationMode.ENGINE
    ):
        # The structured Planner cannot request its own approval. Inline `run` is
        # already unattended, so only this engine branch approves the model call
        # it just prepared; legacy approval behavior remains unchanged.
        approval = swarms.kernel.kernel.get_approval(approval_id)
        if approval is not None and approval.status is ApprovalStatus.PENDING:
            swarms.kernel.approve(approval_id, "operator")
        result = swarms.drive_engine(
            operation_id,
            route,
            workers=args.workers,
            approval_id=approval_id,
            approval_resolver=lambda _id: True,
            stop_event=stop_event,
            max_steps=max_steps,
            max_wall_seconds=max_wall_seconds,
            on_report=lambda report: emit(json.dumps(report, ensure_ascii=False, indent=2)),
            record_steps=record_steps,
        )
        emit(
            f"exploration {result.state.value} steps={result.steps}"
            + (f" reason={result.reason}" if result.reason else "")
        )
        return 0 if result.completed else 1

    done = 0
    failed = 0
    retried: set[str] = set()
    remaining_steps = max_steps
    deadline_at = (
        time.monotonic() + max_wall_seconds if max_wall_seconds is not None else None
    )
    while True:
        if stop_event is not None and stop_event.is_set():
            break
        if remaining_steps is not None and remaining_steps <= 0:
            break
        remaining_wall = (
            deadline_at - time.monotonic() if deadline_at is not None else None
        )
        if remaining_wall is not None and remaining_wall <= 0:
            break
        ready = swarms.ready_tasks(operation_id)
        if not ready:
            # a task the agent left blocked gets exactly one fresh attempt —
            # a second agent with the evidence notes is a different run
            plan = swarms.kernel.get_current_plan(operation_id)
            retryable = [
                task
                for task in (plan.tasks if plan else [])
                if task.status.value in ("blocked", "in-progress")
                and task.id not in retried
            ]
            if not retryable:
                break
            for task in retryable:
                retried.add(task.id)
                swarms.kernel.reset_task(operation_id, task.id)
            continue
        limits: dict[str, Any] = {}
        if remaining_steps is not None:
            limits["max_steps"] = remaining_steps
        if remaining_wall is not None:
            limits["max_wall_seconds"] = remaining_wall
        swarm = swarms.start(
            operation_id,
            [task.id for task in ready],
            route,
            workers=args.workers,
            approval_id=approval_id,
            approval_resolver=lambda _id: True,
            stop_event=stop_event,
            **limits,
        )
        report = swarms.report(swarm.id)
        emit(json.dumps(report, ensure_ascii=False, indent=2))
        consumed_steps = 0
        for member in swarms.members(swarm.id):
            checkpoint = (
                swarms.orchestrator.checkpoints.get(member.id)
                if swarms.orchestrator.checkpoints is not None
                else None
            )
            if checkpoint is not None:
                # Checkpoints store the zero-based step currently being attempted,
                # not the count of completed steps. Attempting it still spends budget.
                consumed_steps += checkpoint[1] + 1
        if consumed_steps and record_steps is not None:
            record_steps(consumed_steps)
        if remaining_steps is not None:
            remaining_steps = max(0, remaining_steps - consumed_steps)
        # the snapshot taken before the swarm is stale: read the plan again
        plan = swarms.kernel.get_current_plan(operation_id)
        by_id = {task.id: task for task in plan.tasks} if plan else {}
        for task in ready:
            if by_id.get(task.id) is not None and by_id[task.id].status is TaskStatus.DONE:
                done += 1
            else:
                failed += 1
        # a failed swarm is not the end: the loop retries blocked tasks once
    emit(f"tasks done={done} failed={failed}")
    return 0 if failed == 0 and done else 1


__all__ = ["add_run_command"]
