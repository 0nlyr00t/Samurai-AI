"""Versioned methodology rules and surface-derived coverage snapshots."""

from __future__ import annotations

import hashlib
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.surface import SurfaceKind, SurfaceNode


class MethodologyRule(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    version: int = Field(ge=1)
    surface_kind: SurfaceKind
    prerequisites: tuple[str, ...] = ()
    technique: str
    required_auth: str = "none"
    expected_proof: tuple[EvidenceKind, ...] = (EvidenceKind.RUN, EvidenceKind.ARTIFACT)
    default_budget: int = Field(ge=1, le=1000)
    risk: RiskClass
    priority: float = Field(default=0.5, ge=0.0, le=1.0)


class CoverageStatus(StrEnum):
    COVERED = "covered"
    NEGATIVE = "negative"
    WAITING = "waiting"
    WAIVED = "waived"
    PENDING = "pending"
    STALE = "stale"
    BLOCKED = "blocked"
    NOT_APPLICABLE = "not-applicable"


_CLOSED_STATES = frozenset(
    {CoverageStatus.COVERED, CoverageStatus.NEGATIVE, CoverageStatus.WAIVED}
)

class CoverageItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    rule: MethodologyRule
    node: SurfaceNode
    state: CoverageStatus
    reason: str = ""
    blocker: str = ""
    linked_intent_ids: tuple[str, ...] = ()
    priority: float = Field(ge=0.0, le=1.0)

    @property
    def observation_ids(self) -> tuple[str, ...]:
        return self.node.observation_ids

    @property
    def evidence_refs(self) -> tuple[EvidenceRef, ...]:
        return self.node.evidence_refs

    @property
    def applicable(self) -> bool:
        return self.state is not CoverageStatus.NOT_APPLICABLE

    @property
    def closed(self) -> bool:
        return self.state in _CLOSED_STATES


class CoverageSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    items: tuple[CoverageItem, ...] = ()

    @property
    def covered(self) -> int:
        """Applicable cells closed by evidence (coverage or scoped negative)."""
        return sum(
            item.state in {CoverageStatus.COVERED, CoverageStatus.NEGATIVE}
            for item in self.items
        )

    @property
    def waived(self) -> int:
        return sum(item.state is CoverageStatus.WAIVED for item in self.items)

    @property
    def closed(self) -> int:
        return sum(item.closed for item in self.items)

    @property
    def total(self) -> int:
        return sum(item.applicable for item in self.items)

    @property
    def unresolved_ids(self) -> tuple[str, ...]:
        """Applicable cells without closed evidence or an operator waiver."""
        return tuple(
            item.id for item in self.items if item.applicable and not item.closed
        )

    @property
    def complete(self) -> bool:
        return not self.unresolved_ids

    def get(self, coverage_id: str) -> CoverageItem | None:
        return next((item for item in self.items if item.id == coverage_id), None)


class HypothesisDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    coverage_id: str
    operation_id: str
    surface_node_id: str
    methodology_rule_id: str
    methodology_version: int
    title: str
    prerequisites: tuple[str, ...]
    next_test: str
    stop_condition: str
    expected_evidence: tuple[EvidenceKind, ...]
    required_auth: str
    default_budget: int
    risk: RiskClass


METHODOLOGY_RULES: tuple[MethodologyRule, ...] = (
    MethodologyRule(
        id="host-service-discovery",
        version=1,
        surface_kind=SurfaceKind.HOST,
        technique="Confirm reachable services and their evidence",
        required_auth="none",
        default_budget=8,
        risk=RiskClass.R1,
        priority=0.4,
    ),
    MethodologyRule(
        id="service-configuration-review",
        version=1,
        surface_kind=SurfaceKind.SERVICE,
        prerequisites=("exposes",),
        technique="Test exposed service configuration and authentication",
        required_auth="none",
        default_budget=12,
        risk=RiskClass.R2,
        priority=0.55,
    ),
    MethodologyRule(
        id="endpoint-auth-context",
        version=1,
        surface_kind=SurfaceKind.ENDPOINT,
        prerequisites=("contains",),
        technique="Test endpoint authentication and object/function authorization",
        required_auth="unauthenticated-and-authenticated",
        default_budget=16,
        risk=RiskClass.R2,
        priority=0.8,
    ),
    MethodologyRule(
        id="endpoint-input-validation",
        version=1,
        surface_kind=SurfaceKind.ENDPOINT,
        prerequisites=("contains",),
        technique="Test endpoint inputs with a falsifiable vulnerability oracle",
        required_auth="as-required-by-endpoint",
        default_budget=20,
        risk=RiskClass.R2,
        priority=0.75,
    ),
    MethodologyRule(
        id="technology-version-review",
        version=1,
        surface_kind=SurfaceKind.TECHNOLOGY,
        prerequisites=("contains",),
        technique="Match exact technology version to a verified applicable advisory",
        required_auth="none",
        default_budget=8,
        risk=RiskClass.R2,
        priority=0.65,
    ),
)


def coverage_id(rule: MethodologyRule, node: SurfaceNode) -> str:
    payload = f"{rule.id}@{rule.version}\x1f{node.id}".encode()
    return "cov_" + hashlib.sha256(payload).hexdigest()[:20]


__all__ = [
    "CoverageItem",
    "CoverageSnapshot",
    "CoverageStatus",
    "HypothesisDraft",
    "METHODOLOGY_RULES",
    "MethodologyRule",
    "coverage_id",
]
