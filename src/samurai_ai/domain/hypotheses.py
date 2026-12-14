"""Completion coverage that distinguishes tested work from abandoned directions."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from samurai_ai.domain.ctf import Hypothesis, HypothesisStatus
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState

_GRAPH_OPEN = frozenset({NodeState.OPEN, NodeState.RUNNING, NodeState.PAUSED})
_GRAPH_TESTED = frozenset({NodeState.DONE})
_GRAPH_TERMINAL = frozenset(
    {NodeState.BLOCKED, NodeState.EXHAUSTED, NodeState.DELETED}
)
_CTF_TESTED = frozenset({HypothesisStatus.CONFIRMED, HypothesisStatus.REFUTED})


@dataclass(frozen=True)
class HypothesisCoverage:
    total: int
    closed: int
    open_ids: tuple[str, ...]
    testing_ids: tuple[str, ...]
    tested_ids: tuple[str, ...] = ()
    terminal_ids: tuple[str, ...] = ()
    unapproved_ids: tuple[str, ...] = ()

    @property
    def unfinished_ids(self) -> tuple[str, ...]:
        return (*self.open_ids, *self.testing_ids, *self.unapproved_ids)

    @property
    def unfinished(self) -> int:
        return len(self.unfinished_ids)

    @property
    def complete(self) -> bool:
        return self.unfinished == 0

    @property
    def tested(self) -> int:
        return len(self.tested_ids)

    @property
    def terminal(self) -> int:
        return len(self.terminal_ids)


def _graph_blocker_allowed(node: GraphNode) -> bool:
    reason = node.payload.get("operator_reason") or node.blocked_reason or node.delete_reason
    return node.payload.get("operator_decision") == "allowed" and bool(str(reason).strip())


def _ctf_blocker_allowed(hypothesis: Hypothesis) -> bool:
    return hypothesis.operator_decision == "allowed" and bool(hypothesis.notes.strip())


def hypothesis_coverage(
    graph_nodes: Iterable[GraphNode] = (), hypotheses: Iterable[Hypothesis] = ()
) -> HypothesisCoverage:
    """Tested and allowed-terminal work completes; abandoned alone does not."""
    total = 0
    open_ids: list[str] = []
    testing_ids: list[str] = []
    tested_ids: list[str] = []
    terminal_ids: list[str] = []
    unapproved_ids: list[str] = []
    for node in graph_nodes:
        if node.kind is not NodeKind.INTENT:
            continue
        total += 1
        if node.state in _GRAPH_OPEN:
            if node.state is NodeState.OPEN:
                open_ids.append(node.id)
            else:
                testing_ids.append(node.id)
        elif node.state in _GRAPH_TESTED:
            tested_ids.append(node.id)
        elif node.state in _GRAPH_TERMINAL:
            terminal_ids.append(node.id)
            if not _graph_blocker_allowed(node):
                unapproved_ids.append(node.id)
        else:
            testing_ids.append(node.id)
    for hypothesis in hypotheses:
        total += 1
        if hypothesis.status is HypothesisStatus.OPEN:
            open_ids.append(hypothesis.id)
        elif hypothesis.status is HypothesisStatus.TESTING:
            testing_ids.append(hypothesis.id)
        elif hypothesis.status in _CTF_TESTED and hypothesis.evidence_refs:
            tested_ids.append(hypothesis.id)
        elif hypothesis.status in _CTF_TESTED or hypothesis.status is HypothesisStatus.ABANDONED:
            terminal_ids.append(hypothesis.id)
            if not _ctf_blocker_allowed(hypothesis):
                unapproved_ids.append(hypothesis.id)
        else:
            testing_ids.append(hypothesis.id)
    return HypothesisCoverage(
        total=total,
        closed=len(tested_ids),
        open_ids=tuple(open_ids),
        testing_ids=tuple(testing_ids),
        tested_ids=tuple(tested_ids),
        terminal_ids=tuple(terminal_ids),
        unapproved_ids=tuple(unapproved_ids),
    )


__all__ = ["HypothesisCoverage", "hypothesis_coverage"]
