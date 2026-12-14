"""Typed, evidence-backed capabilities that drive the achieved kill-chain phase."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.capability_graph import AccessContext
from samurai_ai.domain.evidence import EvidenceRef
from samurai_ai.domain.operations import OperationMode

DEFAULT_CHAINS: dict[OperationMode, tuple[str, ...]] = {
    OperationMode.CTF_HTB: ("recon", "foothold", "privesc", "loot"),
    OperationMode.RED_TEAM: (
        "recon",
        "initial-access",
        "execution",
        "persistence",
        "lateral",
        "impact",
    ),
    OperationMode.BUG_BOUNTY: ("recon", "surface", "exploit", "validate", "report"),
    OperationMode.OPERATION_PLAN: ("recon", "surface", "exploit", "report"),
}


def chains_for(mode: OperationMode) -> tuple[str, ...]:
    return DEFAULT_CHAINS.get(mode, ())


class CapabilityKind(StrEnum):
    SERVICE_OBSERVED = "service_observed"
    CREDENTIAL_ACQUIRED = "credential_acquired"
    AUTHENTICATED_SESSION = "authenticated_session"
    COMMAND_EXECUTION = "command_execution"
    PRIVILEGE_LEVEL = "privilege_level"
    DATA_ACCESS = "data_access"
    DATA_READ = "data_read"
    DATA_WRITE = "data_write"
    IMPACT = "impact"
    CLEANUP = "cleanup"


class CapabilityPredicate(StrEnum):
    SERVICE_RESPONSE = "service_response"
    CREDENTIAL_OBSERVED = "credential_observed"
    SESSION_OPEN = "session_open"
    COMMAND_SUCCEEDED = "command_succeeded"
    PRIVILEGE_PROVEN = "privilege_proven"
    DATA_OBSERVED = "data_observed"
    DATA_READ_OBSERVED = "data_read_observed"
    DATA_WRITE_OBSERVED = "data_write_observed"
    IMPACT_VERIFIED = "impact_verified"
    CLEANUP_VERIFIED = "cleanup_verified"


_COMPATIBLE_PREDICATES = {
    CapabilityKind.SERVICE_OBSERVED: CapabilityPredicate.SERVICE_RESPONSE,
    CapabilityKind.CREDENTIAL_ACQUIRED: CapabilityPredicate.CREDENTIAL_OBSERVED,
    CapabilityKind.AUTHENTICATED_SESSION: CapabilityPredicate.SESSION_OPEN,
    CapabilityKind.COMMAND_EXECUTION: CapabilityPredicate.COMMAND_SUCCEEDED,
    CapabilityKind.PRIVILEGE_LEVEL: CapabilityPredicate.PRIVILEGE_PROVEN,
    CapabilityKind.DATA_ACCESS: CapabilityPredicate.DATA_OBSERVED,
    CapabilityKind.DATA_READ: CapabilityPredicate.DATA_READ_OBSERVED,
    CapabilityKind.DATA_WRITE: CapabilityPredicate.DATA_WRITE_OBSERVED,
    CapabilityKind.IMPACT: CapabilityPredicate.IMPACT_VERIFIED,
    CapabilityKind.CLEANUP: CapabilityPredicate.CLEANUP_VERIFIED,
}


class Capability(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"cap_{uuid4().hex[:12]}")
    operation_id: str
    kind: CapabilityKind
    phase: str = Field(min_length=1, max_length=64)
    predicate: CapabilityPredicate
    evidence_refs: tuple[EvidenceRef, ...] = Field(min_length=1, max_length=12)
    subject: str = Field(default="", max_length=200)
    access: AccessContext | None = None
    created_by: str = "operator"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _compatible_predicate(self) -> Capability:
        if _COMPATIBLE_PREDICATES[self.kind] is not self.predicate:
            raise ValueError(f"predicate {self.predicate.value} does not prove {self.kind.value}")
        return self


__all__ = [
    "DEFAULT_CHAINS",
    "Capability",
    "CapabilityKind",
    "CapabilityPredicate",
    "chains_for",
]
