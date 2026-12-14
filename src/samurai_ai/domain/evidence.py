"""What counts as proof — one definition for facts, tasks, findings and goals.

A model's sentence is a claim. Proof is something the harness itself produced
or can trace: a tool run it executed, an artifact that run wrote, or evidence the
operator supplied. Every completion check (an intent closing as ``done``, a task
completing, a goal reaching its finish line) reads these predicates instead of
growing its own idea of "proven".
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.execution import ToolRun, ToolRunStatus
from samurai_ai.domain.graph import GraphNode, NodeKind, NodeState
from samurai_ai.domain.kernel import Artifact


def is_operator_actor(actor: str) -> bool:
    """Human/operator authority, stricter than independent evidence production."""
    normalized = actor.strip().lower()
    if normalized in {"tool", "adapter", "system", "web-session-adapter", "telemetry.offline"}:
        return False
    if any(
        normalized.startswith(prefix + separator)
        for prefix in ("tool", "adapter")
        for separator in (":", "/", "-", ".")
    ):
        return False
    return is_independent_actor(actor)


#: an artifact the agent wrote or imported itself, with no run behind it
UNBOUND_CREATOR = "agent"


class EvidenceResolutionError(ValueError):
    pass


class EvidenceKind(StrEnum):
    ARTIFACT = "artifact"
    TRAFFIC = "traffic"
    RUN = "run"
    CONTROL = "control"


class EvidenceRole(StrEnum):
    SOURCE = "source"
    REPRODUCTION = "reproduction"
    CONTROL = "control"
    CLEANUP = "cleanup"
    SUPPORTING = "supporting"
    OPERATOR_OVERRIDE = "operator_override"


class EvidenceRef(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: EvidenceKind
    id: str = Field(min_length=1, max_length=256)
    role: EvidenceRole

    @classmethod
    def parse(cls, value: str) -> EvidenceRef:
        kind, separator, remainder = value.strip().partition(":")
        ref_id, role_separator, role = remainder.rpartition(":")
        if not separator or not role_separator or not ref_id:
            raise ValueError("evidence ref must be kind:id:role")
        return cls(kind=EvidenceKind(kind), id=ref_id, role=EvidenceRole(role))


class ExpectedFailureRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str = Field(min_length=1, max_length=256)
    assertion: str = Field(min_length=1, max_length=500)
    exit_code: int | None = None
    output_contains: str | None = Field(default=None, min_length=1, max_length=500)

    @model_validator(mode="after")
    def _executable_predicate(self) -> ExpectedFailureRule:
        if self.exit_code is None and self.output_contains is None:
            raise ValueError("expected-failure oracle needs an exit code or output predicate")
        return self


class FindingProof(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: EvidenceRef
    reproduction: EvidenceRef
    control: EvidenceRef | None = None
    oracle: ExpectedFailureRule | None = None

    @model_validator(mode="after")
    def _roles(self) -> FindingProof:
        if self.source.kind is not EvidenceKind.RUN or self.source.role is not EvidenceRole.SOURCE:
            raise ValueError("finding source must be a run with role=source")
        if self.reproduction.kind not in (EvidenceKind.ARTIFACT, EvidenceKind.TRAFFIC):
            raise ValueError("finding reproduction must be an artifact or traffic pair")
        if self.reproduction.role is not EvidenceRole.REPRODUCTION:
            raise ValueError("finding reproduction must have role=reproduction")
        if self.control is not None and self.control.role is not EvidenceRole.CONTROL:
            raise ValueError("finding control must have role=control")
        if self.oracle is not None and self.oracle.run_id != self.source.id:
            raise ValueError("expected-failure oracle must name the source run")
        return self


class EvidenceAudit(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int = Field(default=0, ge=0)
    valid: int = Field(default=0, ge=0)
    invalid_ids: tuple[str, ...] = ()

    @property
    def ratio(self) -> float | None:
        return round(self.valid / self.total, 4) if self.total else None


@dataclass(frozen=True)
class ResolvedEvidence:
    ref: EvidenceRef
    operation_id: str
    source_run_id: str | None
    positive: bool


#: a run that actually executed; its output is evidence either way
PROOF_RUN_STATUSES = frozenset({ToolRunStatus.COMPLETED, ToolRunStatus.FAILED})

_MODEL_ACTORS = frozenset({"agent", "model", "assistant", "subagent", "agent-proposal"})
_MODEL_NAMESPACES = ("agent", "model", "assistant", "subagent")


def is_independent_actor(actor: str) -> bool:
    """Whether an actor identity is outside the model/agent proposal namespace."""
    normalized = actor.strip().lower()
    if not normalized or normalized in _MODEL_ACTORS:
        return False
    return not any(
        normalized.startswith(prefix + separator)
        for prefix in _MODEL_NAMESPACES
        for separator in (":", "/", "-", ".")
    )


def artifact_is_bound(artifact: Artifact) -> bool:
    """Harness-produced, operator-supplied, or traced to the run that wrote it."""
    return bool(artifact.source_run_id) or artifact.created_by != UNBOUND_CREATOR


def run_is_proof(run: ToolRun, operation_id: str) -> bool:
    return run.operation_id == operation_id and run.status in PROOF_RUN_STATUSES


def fact_state(*, bound_artifacts: int, proof_runs: int) -> NodeState:
    """A fact is confirmed only by something the harness can trace."""
    return NodeState.CONFIRMED if bound_artifacts or proof_runs else NodeState.CLAIMED


def fact_is_proven(node: GraphNode) -> bool:
    return node.kind is NodeKind.FACT and node.state is NodeState.CONFIRMED


def fact_is_positive(node: GraphNode) -> bool:
    return fact_is_proven(node) and node.payload.get("result", "success") != "negative"


def fact_has_artifacts(node: GraphNode) -> bool:
    return fact_is_proven(node) and bool(node.payload.get("artifact_ids"))


def proven_facts(
    nodes: Iterable[GraphNode], *, since: datetime | None = None
) -> tuple[GraphNode, ...]:
    """Confirmed facts, optionally only those recorded at or after ``since``."""
    return tuple(
        node
        for node in nodes
        if fact_is_proven(node) and (since is None or node.created_at >= since)
    )


__all__ = [
    "PROOF_RUN_STATUSES",
    "UNBOUND_CREATOR",
    "EvidenceKind",
    "EvidenceRef",
    "EvidenceResolutionError",
    "EvidenceRole",
    "ExpectedFailureRule",
    "FindingProof",
    "ResolvedEvidence",
    "artifact_is_bound",
    "fact_has_artifacts",
    "fact_is_positive",
    "fact_is_proven",
    "fact_state",
    "is_independent_actor",
    "is_operator_actor",
    "proven_facts",
    "run_is_proof",
]
