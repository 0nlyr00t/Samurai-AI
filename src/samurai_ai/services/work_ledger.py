"""Whether the work moved since the last checkpoint.

A step counter cannot tell "still working" from "going in circles": both spend
steps at the same rate. This reads the store instead and fingerprints what the
operation actually produced — proven facts, closed directions, findings, bound
artifacts. Notes, re-issued calls and intention do not move it, so a spent
tranche buys another only when something landed.

Counts, not timestamps: a re-read of an old fact must not look like new work.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from samurai_ai.domain.evidence import artifact_is_bound, fact_is_proven
from samurai_ai.domain.graph import NodeKind, NodeState

if TYPE_CHECKING:
    from samurai_ai.services.graph import GraphService
    from samurai_ai.services.kernel import KernelService

_CLOSED_INTENTS = frozenset(
    {NodeState.DONE, NodeState.BLOCKED, NodeState.EXHAUSTED, NodeState.DELETED}
)


class WorkLedger:
    def __init__(self, kernel: KernelService, graph: GraphService) -> None:
        self.kernel = kernel
        self.graph = graph

    def advance_token(self, operation_id: str) -> str:
        """A stable fingerprint of the proof the operation holds right now."""
        nodes = self.graph.for_operation(operation_id)
        facts = sum(1 for node in nodes if fact_is_proven(node))
        closed = sum(
            1
            for node in nodes
            if node.kind is NodeKind.INTENT and node.state in _CLOSED_INTENTS
        )
        findings = len(self.kernel.kernel.list_findings(operation_id))
        bound = sum(
            1
            for artifact in self.kernel.kernel.list_artifacts(operation_id)
            if artifact_is_bound(artifact)
        )
        return f"{facts}:{closed}:{findings}:{bound}"


__all__ = ["WorkLedger"]
