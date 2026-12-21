"""Read-only efficiency summary for a long-running exploration operation."""

from __future__ import annotations

import json
from collections import Counter
from typing import Any

from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository


class EfficiencyService:
    """Builds an operator-facing report from graph and event counters only."""

    def __init__(self, operations: OperationService) -> None:
        self.operations = operations
        database = operations.repository.database
        self.graph = GraphRepository(database)
        self.runs = ToolRunRepository(database)

    def report(self, operation_id: str) -> dict[str, Any]:
        self.operations.get(operation_id)
        nodes = self.graph.for_operation(operation_id)
        intents = [node for node in nodes if node.kind is NodeKind.INTENT]
        facts = [node for node in nodes if node.kind is NodeKind.FACT]
        confirmed_facts = [node for node in facts if node.state is NodeState.CONFIRMED]
        events = self.operations.events(operation_id)
        runs = self.runs.list_runs(operation_id)

        duplicate_rejections = 0
        duplicate_reasons: list[str] = []
        stall_reasons: Counter[str] = Counter()
        last_round_at: str | None = None
        model_calls = 0
        prompt_tokens = 0
        completion_tokens = 0
        cost_usd = 0.0
        steps = 0
        budget_refusals_before_tool = 0
        tool_runs_before_refusal: set[str] = set()
        for event in events:
            payload = event.payload
            if event.event_type == "agent.step":
                steps += 1
            elif event.event_type in {"exploration.engine.round", "exploration.shadow.round"}:
                last_round_at = event.created_at.isoformat()
                rejected = payload.get("rejected_intents")
                if isinstance(rejected, list):
                    duplicate_rejections += len(rejected)
                    duplicate_reasons.extend(str(item) for item in rejected)
                errors = payload.get("errors")
                if isinstance(errors, list):
                    duplicate_reasons.extend(
                        str(item) for item in errors if "duplicate" in str(item)
                    )
                result = str(payload.get("result") or "")
                if result == "stalled":
                    reason = str(payload.get("error") or "")
                    progress = payload.get("progress")
                    if not reason and isinstance(progress, dict):
                        reason = str(progress.get("reason") or "")
                    stall_reasons[reason[:120] or "stalled"] += 1
            elif event.event_type == "model.budget.settled":
                calls = payload.get("actual_calls")
                model_calls += int(calls) if isinstance(calls, int) else 1
                tokens = payload.get("actual_tokens")
                if isinstance(tokens, int):
                    completion_tokens += tokens
                cost = payload.get("actual_cost_usd")
                if isinstance(cost, int | float):
                    cost_usd += float(cost)
            elif event.event_type == "tool.run.completed":
                run_id = payload.get("run_id")
                if isinstance(run_id, str):
                    tool_runs_before_refusal.add(run_id)
            elif event.event_type == "agent.command.rejected":
                reason = str(payload.get("reason") or "")
                if "budget exhausted: seconds" in reason and not tool_runs_before_refusal:
                    budget_refusals_before_tool += 1

        state_counts = Counter(node.state.value for node in intents)
        exhausted_reasons = Counter(
            (node.blocked_reason or "unspecified")[:120]
            for node in intents
            if node.state is NodeState.EXHAUSTED
        )
        total_facts = max(len(confirmed_facts), 1)
        return {
            "operation_id": operation_id,
            "confirmed_facts": len(confirmed_facts),
            "intents": dict(sorted(state_counts.items())),
            "intent_total": len(intents),
            "duplicate_rejections": duplicate_rejections,
            "duplicate_examples": duplicate_reasons[:8],
            "steps": steps,
            "steps_per_fact": round(steps / total_facts, 2),
            "exhausted_reasons": dict(exhausted_reasons.most_common()),
            "stall_reasons": dict(stall_reasons.most_common()),
            "model_calls": model_calls,
            "tokens": prompt_tokens + completion_tokens,
            "cost_usd": round(cost_usd, 6),
            "tool_runs": len(runs),
            "last_round_at": last_round_at,
            "budget_refusals_before_first_tool": budget_refusals_before_tool,
        }


def format_efficiency_report(report: dict[str, Any]) -> str:
    lines = [
        f"[metrics] {report['operation_id']} facts={report['confirmed_facts']} "
        f"steps={report['steps']} steps/fact={report['steps_per_fact']} "
        f"duplicates={report['duplicate_rejections']} "
        f"model_calls={report['model_calls']} tokens={report['tokens']} "
        f"cost={report['cost_usd']}",
        f"[metrics] intents={json.dumps(report['intents'], ensure_ascii=False)} "
        f"stalls={json.dumps(report['stall_reasons'], ensure_ascii=False)} "
        f"exhausted={json.dumps(report['exhausted_reasons'], ensure_ascii=False)}",
        f"[metrics] last_round={report['last_round_at'] or 'none'} "
        f"tool_runs={report['tool_runs']} "
        f"budget_refusals_before_first_tool={report['budget_refusals_before_first_tool']}",
    ]
    if report["duplicate_examples"]:
        lines.append(
            "[metrics] duplicate_examples=" + "; ".join(report["duplicate_examples"])
        )
    return "\n".join(lines)


__all__ = ["EfficiencyService", "format_efficiency_report"]
