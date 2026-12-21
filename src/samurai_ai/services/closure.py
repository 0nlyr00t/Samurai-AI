"""What a turn leaves behind, derived from the operation itself.

A turn can end for a dozen reasons and on most of them the operator used to get
nothing: the cheapest terminal path wrote no text at all, so a run that died in
its closing round looked exactly like a freeze. The report is collected from the
store — new evidence, the work still open, the concrete blockers — before any
model prose, so a refused, truncated or failed closing round cannot take the
summary with it.

Nothing here decides anything. It reads what the services already hold and hands
the operator a truthful frame for a stop the harness has just pronounced.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING

from samurai_ai.domain.execution import ToolRunStatus
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import TaskStatus

if TYPE_CHECKING:
    from samurai_ai.domain.execution import ToolRun
    from samurai_ai.services.ctf import CtfService
    from samurai_ai.services.execution import ToolExecutionService
    from samurai_ai.services.graph import GraphService
    from samurai_ai.services.kernel import KernelService
    from samurai_ai.services.operations import OperationService

#: a closing frame is a frame: enough to be true, short enough to read
_MAX_LINES = 6
_FACT_LIMIT = 120


@dataclass(frozen=True)
class TurnOutcome:
    """Three things the operator needs, and never used to receive."""

    did: tuple[str, ...]
    remaining: tuple[str, ...]
    blockers: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return not (self.did or self.remaining or self.blockers)


@dataclass(frozen=True)
class TerminalReport:
    """The frame a finished turn leaves: why, what now, and what to do next."""

    reason: str
    code: str
    outcome: TurnOutcome
    next_action: str


class ClosureService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        graph: GraphService,
        ctf: CtfService,
        execution: ToolExecutionService,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.graph = graph
        self.ctf = ctf
        self.execution = execution

    def collect(
        self,
        operation_id: str,
        *,
        since: datetime | None = None,
        unfinished_ids: tuple[str, ...] = (),
        missing_proof: tuple[str, ...] = (),
        pending_approvals: tuple[str, ...] = (),
        pending_execution: tuple[str, ...] = (),
        projection_issues: tuple[str, ...] = (),
        pending_coverage: tuple[str, ...] = (),
        candidate_findings: tuple[str, ...] = (),
    ) -> TurnOutcome:
        """The turn's own result, the work still open, and what blocks it."""
        return TurnOutcome(
            did=self._did(operation_id, since),
            remaining=self._remaining(operation_id),
            blockers=self._blockers(
                unfinished_ids,
                missing_proof,
                pending_approvals,
                pending_execution,
                projection_issues,
                pending_coverage,
                candidate_findings,
            ),
        )

    def _did(self, operation_id: str, since: datetime | None) -> tuple[str, ...]:
        """What this turn actually got, newest last — nothing when it got nothing."""
        proven: list[str] = []
        for node in self.graph.for_operation(operation_id):
            if node.kind is not NodeKind.FACT:
                continue
            if node.state not in (NodeState.CONFIRMED, NodeState.CLAIMED):
                continue
            if since is not None and node.created_at < since:
                continue
            # a claim is still something the turn produced: name it as one
            prefix = "fact" if node.state is NodeState.CONFIRMED else "claim"
            proven.append(f"{prefix}: " + _clip(str(node.text("summary"))))
        for finding in self.kernel.kernel.list_findings(operation_id):
            if since is not None and finding.created_at < since:
                continue
            proven.append(f"finding [{finding.severity.value}]: {_clip(finding.title)}")
        for run in self._runs(operation_id):
            if since is not None and run.created_at < since:
                continue
            command = str(run.parameters.get("command", "") or run.tool_id)
            proven.append(f"run ok: {_clip(command)}")
        return tuple(proven[-_MAX_LINES:])

    def _remaining(self, operation_id: str) -> tuple[str, ...]:
        """Open attack directions from both registries and the plan."""
        open_work: list[str] = []
        for node in self.graph.for_operation(operation_id):
            if node.kind is not NodeKind.INTENT:
                continue
            if node.state not in (NodeState.OPEN, NodeState.RUNNING, NodeState.PAUSED):
                continue
            open_work.append(f"intent {node.state.value}: {_clip(str(node.text('title')))}")
        for hypothesis in self.ctf.list_hypotheses(operation_id):
            if hypothesis.status.value in ("open", "testing"):
                open_work.append(f"hypothesis {hypothesis.status.value}: {_clip(hypothesis.title)}")
        plan = self.kernel.get_current_plan(operation_id)
        for task in plan.tasks if plan is not None else ():
            if task.status in (TaskStatus.PENDING, TaskStatus.IN_PROGRESS):
                open_work.append(f"plan task {task.status.value}: {_clip(task.title)}")
        return tuple(open_work[:_MAX_LINES])

    @staticmethod
    def _blockers(
        unfinished_ids: tuple[str, ...],
        missing_proof: tuple[str, ...],
        pending_approvals: tuple[str, ...],
        pending_execution: tuple[str, ...],
        projection_issues: tuple[str, ...] = (),
        pending_coverage: tuple[str, ...] = (),
        candidate_findings: tuple[str, ...] = (),
    ) -> tuple[str, ...]:
        blockers = [f"unfinished work: {item}" for item in unfinished_ids[:_MAX_LINES]]
        blockers += [f"missing proof: {_clip(item)}" for item in missing_proof]
        blockers += [f"waiting for approval: {item}" for item in pending_approvals[:_MAX_LINES]]
        blockers += [f"still executing: {item}" for item in pending_execution[:_MAX_LINES]]
        blockers += [f"projection mismatch: {item}" for item in projection_issues]
        blockers += [f"unresolved coverage: {item}" for item in pending_coverage[:_MAX_LINES]]
        blockers += [f"candidate finding: {item}" for item in candidate_findings[:_MAX_LINES]]
        return tuple(blockers[:_MAX_LINES])

    def _runs(self, operation_id: str) -> list[ToolRun]:
        """Finished runs only: a running one proves nothing yet."""
        try:
            runs = self.execution.list_runs(operation_id, ToolRunStatus.COMPLETED)
        except Exception:  # noqa: BLE001 - a closing frame must never raise
            return []
        return list(runs)


def _clip(text: str, limit: int = _FACT_LIMIT) -> str:
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1] + "…"


__all__ = ["ClosureService", "TerminalReport", "TurnOutcome"]
