"""Redacted, evidence-linked access capabilities and their derived graph."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef
from samurai_ai.domain.kernel import RiskClass

_CREDENTIAL_REF = re.compile(r"sec_[a-f0-9]{12}\Z")
_IDENTITY = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@\\/-]{0,127}\Z")
_SESSION = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}\Z")
_PRIVILEGE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.@\\/-]{0,127}\Z")

HEALTH_REASON_CODES = frozenset(
    {
        "authenticated_capability",
        "operator_opened",
        "operator_closed",
        "operator_revoked",
        "operator_stale",
        "web_session_closed",
        "evidence_stale",
    }
)


class AccessContext(BaseModel):
    """Typed references only; authentication material has no representation here."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    credential_ref: str | None = None
    identity_id: str | None = None
    session_id: str | None = None
    asset: str | None = Field(default=None, max_length=255)
    before_identity_id: str | None = None
    after_identity_id: str | None = None
    before_privilege: str | None = None
    after_privilege: str | None = None

    @model_validator(mode="after")
    def _typed_references(self) -> AccessContext:
        for field in ("credential_ref",):
            value = getattr(self, field)
            if value is not None and not _CREDENTIAL_REF.fullmatch(value):
                raise ValueError("credential_ref must be an opaque vault metadata ID")
        for field in ("identity_id", "before_identity_id", "after_identity_id"):
            value = getattr(self, field)
            if value is not None and not _IDENTITY.fullmatch(value):
                raise ValueError(f"{field} must be a bounded stable identity ID")
        if self.session_id is not None and not _SESSION.fullmatch(self.session_id):
            raise ValueError("session_id must be a bounded stable session ID")
        for field in ("before_privilege", "after_privilege"):
            value = getattr(self, field)
            if value is not None and not _PRIVILEGE.fullmatch(value):
                raise ValueError(f"{field} must be a bounded privilege identifier")
        if self.asset is not None:
            asset = self.asset.strip().casefold().rstrip(".")
            if (
                not asset
                or asset != self.asset
                or any(character.isspace() for character in asset)
                or any(character in asset for character in "/?#@")
            ):
                raise ValueError("asset must be a normalized host or IP literal")
        return self


class AccessNodeKind(StrEnum):
    CREDENTIAL = "credential-ref"
    IDENTITY = "identity"
    SESSION = "session"
    ASSET = "asset"
    PRIVILEGE = "privilege"


class AccessEdgeKind(StrEnum):
    CREDENTIAL_FOR = "credential-for"
    AUTHENTICATED_WITH = "authenticated-with"
    AUTHENTICATED_AS = "authenticated-as"
    ACCESSES = "accesses"
    EXECUTED_AS = "executed-as"
    OBSERVED_AS = "observed-as"
    PRIVILEGE_BEFORE = "privilege-before"
    PRIVILEGE_AFTER = "privilege-after"
    PRIVILEGE_TRANSITION = "privilege-transition"


class SessionHealthState(StrEnum):
    OPEN = "open"
    CLOSED = "closed"
    REVOKED = "revoked"
    STALE = "stale"


class SessionHealthTransition(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    operation_id: str
    session_id: str
    state: SessionHealthState
    evidence_refs: tuple[EvidenceRef, ...] = Field(min_length=1, max_length=12)
    runtime_id: str = Field(min_length=1, max_length=128)
    actor: str = Field(min_length=1, max_length=200)
    reason: str = Field(min_length=1, max_length=500)
    capability_id: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("reason")
    @classmethod
    def _closed_reason(cls, value: str) -> str:
        if value not in HEALTH_REASON_CODES:
            raise ValueError("session health reason must be a closed reason code")
        return value


class AccessHypothesisKind(StrEnum):
    CREDENTIAL_REUSE = "credential-reuse"
    REACHABLE_SERVICE = "reachable-service"
    PRIVILEGE_PATH = "privilege-path"
    PIVOT = "pivot"


class AccessHypothesisStatus(StrEnum):
    READY = "ready"
    BLOCKED = "blocked"


class AccessHypothesisDraft(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    operation_id: str
    source_capability_id: str
    kind: AccessHypothesisKind
    target: str
    surface_node_id: str | None = None
    title: str = Field(min_length=1, max_length=200)
    next_test: str = Field(min_length=1, max_length=500)
    stop_condition: str = Field(min_length=1, max_length=500)
    expected_evidence: tuple[EvidenceKind, ...] = (EvidenceKind.RUN, EvidenceKind.ARTIFACT)
    risk: RiskClass
    status: AccessHypothesisStatus
    reason: str = Field(default="", max_length=500)
    evidence_refs: tuple[EvidenceRef, ...] = Field(min_length=1, max_length=12)
    version: int = 1
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class AccessAchievement(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    kind: str
    phase: str
    subject: str
    evidence_refs: tuple[EvidenceRef, ...]
    context: AccessContext
    created_by: str
    created_at: datetime


class AccessNode(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    kind: AccessNodeKind
    key: str
    label: str
    capability_ids: tuple[str, ...]
    evidence_refs: tuple[EvidenceRef, ...]
    health: SessionHealthState | None = None
    health_reason: str = ""
    current_access: bool = False


class AccessEdge(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    kind: AccessEdgeKind
    source_id: str
    target_id: str
    capability_ids: tuple[str, ...]
    evidence_refs: tuple[EvidenceRef, ...]


class CurrentAccess(BaseModel):
    model_config = ConfigDict(frozen=True)

    asset: str
    level: str
    session_id: str
    identity_id: str
    capability_id: str
    evidence_refs: tuple[EvidenceRef, ...]


class AccessGraphSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    achievements: tuple[AccessAchievement, ...] = ()
    nodes: tuple[AccessNode, ...] = ()
    edges: tuple[AccessEdge, ...] = ()
    health: tuple[SessionHealthTransition, ...] = ()
    drafts: tuple[AccessHypothesisDraft, ...] = ()
    current: tuple[CurrentAccess, ...] = ()

    def node(self, node_id: str) -> AccessNode | None:
        return next((node for node in self.nodes if node.id == node_id), None)


def access_node_id(operation_id: str, kind: AccessNodeKind, key: str) -> str:
    return "access_" + _digest(operation_id, kind.value, key)


def access_edge_id(
    operation_id: str,
    kind: AccessEdgeKind,
    source_id: str,
    target_id: str,
) -> str:
    return "aedge_" + _digest(operation_id, kind.value, source_id, target_id)


def access_draft_id(
    operation_id: str,
    kind: AccessHypothesisKind,
    capability_id: str,
    target: str,
) -> str:
    return "ahyp_" + _digest(operation_id, kind.value, capability_id, target)


def health_transition_id(operation_id: str, session_id: str, capability_id: str) -> str:
    return "ahealth_" + _digest(operation_id, session_id, capability_id)


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def capability_event_fingerprint(capability: Any) -> str:
    """Semantic identity without created timestamps or generated event IDs."""
    access = getattr(capability, "access", None)
    access_payload = access.model_dump(mode="json") if access is not None else None
    payload = {
        "kind": capability.kind.value,
        "phase": capability.phase,
        "subject": capability.subject,
        "predicate": capability.predicate.value,
        "evidence_refs": [
            ref.model_dump(mode="json")
            for ref in sorted(
                set(capability.evidence_refs),
                key=lambda ref: (ref.kind.value, ref.id, ref.role.value),
            )
        ],
        "access": access_payload,
    }
    serialized = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return _digest(capability.operation_id, serialized)


__all__ = [
    "AccessAchievement",
    "AccessContext",
    "AccessEdge",
    "AccessEdgeKind",
    "AccessGraphSnapshot",
    "AccessHypothesisDraft",
    "AccessHypothesisKind",
    "AccessHypothesisStatus",
    "AccessNode",
    "AccessNodeKind",
    "CurrentAccess",
    "HEALTH_REASON_CODES",
    "SessionHealthState",
    "SessionHealthTransition",
    "access_draft_id",
    "access_edge_id",
    "access_node_id",
    "capability_event_fingerprint",
    "health_transition_id",
]
