"""Compatibility adapter for the pre-engine fixed-step task planner.

``AgentOrchestrator.run_task`` and ``resume`` remain supported compatibility
APIs for persisted legacy operations and rollout rollback. New production work
is planned by ``ExplorationEngine`` and executed by ``run_intent``; this module
keeps the old single-shot ``_plan`` prompt/step contract without keeping the
production orchestrator tied to it.
"""

from __future__ import annotations

import threading
from typing import Any, cast

from samurai_ai.agents.blackboard import Blackboard
from samurai_ai.agents.parser import parse_planner_output
from samurai_ai.agents.specializations import profile_for
from samurai_ai.domain.agents import AgentRun

LEGACY_MAX_BLACKBOARD_ITEMS = 20

PLANNER_INSTRUCTION = (
    "You are the planner of a governed security operation. Decompose the "
    "task into at most 4 concrete steps. Respond with exactly one JSON "
    'object: {"steps": ["step one", "step two"]}. No prose.'
)


def plan_legacy_task(
    orchestrator: Any,
    operation_id: str,
    run: AgentRun,
    task_title: str,
    approval_id: str | None,
    extra_context: str,
    *,
    approval_resolver: Any = None,
    model_approvals: dict[str, str] | None = None,
    stop_event: threading.Event | None = None,
) -> tuple[str, ...]:
    """Plan one legacy fixed-step task through the orchestrator's model seam."""
    blackboard = Blackboard.from_events(orchestrator.operations.events(operation_id))
    context = orchestrator._blackboard_excerpt(blackboard, run.id)
    observations = orchestrator._observation_excerpt(
        operation_id, run, task_title, LEGACY_MAX_BLACKBOARD_ITEMS
    )
    core = orchestrator.execution.context.core(operation_id, run.task_id)
    frontier = orchestrator.work.graph.frontier(run.task_id, operation_id)
    prompt = (
        f"{PLANNER_INSTRUCTION}{profile_for(run.specialization).planner_focus}\n"
        f"{core.content}\n"
        f"Current work:\n{frontier or '(none)'}\n"
        f"{orchestrator._genes_excerpt()}"
        f"Task: {task_title}\n"
        f"Blackboard:\n{context or '(empty)'}\n"
        f"Observations:\n{observations or '(empty)'}"
    )
    if extra_context:
        prompt += f"\n\n{extra_context}"
    output = orchestrator._call_model(
        operation_id,
        run,
        prompt,
        parse_planner_output,
        approval_id,
        approval_resolver=approval_resolver,
        model_approvals=model_approvals,
        stop_event=stop_event,
    )
    orchestrator._append(
        operation_id,
        "agent.step",
        {"run_id": run.id, "step": "plan", "steps": list(output.steps)},
    )
    return cast("tuple[str, ...]", output.steps)


__all__ = ["LEGACY_MAX_BLACKBOARD_ITEMS", "PLANNER_INSTRUCTION", "plan_legacy_task"]
