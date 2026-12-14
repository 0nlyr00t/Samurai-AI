from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.evidence import EvidenceRef


class ReportError(ValueError):
    pass


class ReportStateError(ReportError):
    pass


class ReportScopeViolationError(ReportError):
    pass


class ReportNotFoundError(LookupError):
    pass


class ReportFormat(StrEnum):
    MARKDOWN = "markdown"
    JSON = "json"
    HTML = "html"
    #: the HTML document printed by the pinned browser, with the HTML kept next
    #: to it so the PDF can always be reproduced
    PDF = "pdf"


class ReportDocumentStatus(StrEnum):
    CURRENT = "current"
    STALE = "stale"
    LEGACY = "legacy"


class ReportCleanupState(StrEnum):
    NOT_APPLICABLE = "not_applicable"
    PLANNED = "planned"
    EXECUTED = "executed"
    VERIFIED = "verified"
    INCOMPLETE = "incomplete"
    UNKNOWN = "unknown"


class ReportUnresolved(BaseModel):
    model_config = ConfigDict(frozen=True)

    reason: str = Field(min_length=1, max_length=96, pattern=r"^[a-z0-9][a-z0-9-]*$")
    detail: str = Field(min_length=1, max_length=1000)
    related_ids: tuple[str, ...] = Field(default=(), max_length=64)
    data: dict[str, Any] = Field(default_factory=dict)


class ReportAsset(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    kind: str
    value: str
    revision: int = Field(default=0, ge=0)
    status: str = "unknown"
    evidence_refs: tuple[EvidenceRef, ...] = ()


class ReportObservation(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    run_id: str
    kind: str
    parser_version: str
    artifact_ids: tuple[str, ...] = ()
    created_at: datetime


class ReportReplayStep(BaseModel):
    model_config = ConfigDict(frozen=True)

    run_id: str
    tool_id: str
    tool_version: int = Field(ge=1)
    status: str
    external_outcome: str
    started_at: datetime
    finished_at: datetime | None = None
    template_id: str | None = None
    template_version: int | None = Field(default=None, ge=1)
    template_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    artifact_ids: tuple[str, ...] = ()
    artifact_sha256: dict[str, str] = Field(default_factory=dict)
    traffic_ids: tuple[str, ...] = ()
    traffic_sha256: dict[str, str] = Field(default_factory=dict)
    replayable: bool = False


class ReportFact(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    kind: str
    status: str
    evidence_refs: tuple[EvidenceRef, ...] = ()
    data: dict[str, Any] = Field(default_factory=dict)


class ReportCleanup(BaseModel):
    model_config = ConfigDict(frozen=True)

    state: ReportCleanupState = ReportCleanupState.UNKNOWN
    plan: str = ""
    local_staging: ReportCleanupState = ReportCleanupState.UNKNOWN
    target_rollback: ReportCleanupState = ReportCleanupState.UNKNOWN
    execution_refs: tuple[EvidenceRef, ...] = ()
    verification_refs: tuple[EvidenceRef, ...] = ()


class ReportChain(BaseModel):
    model_config = ConfigDict(frozen=True)

    finding_id: str
    title: str
    status: str
    finding_version: int = Field(default=1, ge=1)
    evidence_version: int = Field(default=0, ge=0)
    summary: str = ""
    assets: tuple[ReportAsset, ...] = ()
    observations: tuple[ReportObservation, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()
    replay: tuple[ReportReplayStep, ...] = ()
    verifications: tuple[ReportFact, ...] = ()
    impacts: tuple[ReportFact, ...] = ()
    retests: tuple[ReportFact, ...] = ()
    cleanup: ReportCleanup = ReportCleanup()
    unresolved: tuple[ReportUnresolved, ...] = ()


class ReportDocument(BaseModel):
    """The canonical, redacted projection shared by every report renderer."""

    model_config = ConfigDict(frozen=True)

    schema_version: int = Field(default=1, ge=1, le=1)
    id: str = Field(default_factory=lambda: f"doc_{uuid4().hex[:16]}")
    operation_id: str
    mode: str
    title: str
    created_by: str
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    chains: tuple[ReportChain, ...] = ()
    capabilities: tuple[dict[str, Any], ...] = ()
    capability_chain: dict[str, Any] = Field(default_factory=dict)
    sections: dict[str, Any] = Field(default_factory=dict)
    unresolved: tuple[ReportUnresolved, ...] = ()
    evidence_fingerprint: str = Field(min_length=64, max_length=64)
    scope_fingerprint: str = Field(min_length=64, max_length=64)
    redaction_fingerprint: str = Field(min_length=64, max_length=64)

    @property
    def sha256(self) -> str:
        raw = json.dumps(
            self.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class ReportSignoff(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"sig_{uuid4().hex[:16]}")
    operation_id: str
    document_id: str
    document_sha256: str = Field(min_length=64, max_length=64)
    evidence_fingerprint: str = Field(min_length=64, max_length=64)
    scope_fingerprint: str = Field(min_length=64, max_length=64)
    redaction_fingerprint: str = Field(min_length=64, max_length=64)
    actor: str = Field(min_length=1, max_length=128)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ReportExportRecord(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"exp_{uuid4().hex[:16]}")
    operation_id: str
    document_id: str
    manifest_sha256: str = Field(min_length=64, max_length=64)
    actor: str = Field(min_length=1, max_length=128)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ManifestFile(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str = Field(min_length=1)
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    source_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    source_digest: str | None = Field(default=None, min_length=64, max_length=64)
    derivation: str = "canonical"


class ManifestExclusion(BaseModel):
    model_config = ConfigDict(frozen=True)

    source_id: str
    source_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    source_digest: str | None = Field(default=None, min_length=64, max_length=64)
    reason: str = Field(min_length=1, max_length=96)


class ReportManifest(BaseModel):
    model_config = ConfigDict(frozen=True)

    report_id: str
    operation_id: str
    files: tuple[ManifestFile, ...]
    finding_ids: tuple[str, ...]
    document_id: str | None = None
    #: canonical digest of the exact signed document (verifiable without the DB)
    document_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    signoff_id: str | None = None
    signoff_actor: str | None = None
    evidence_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    exclusions: tuple[ManifestExclusion, ...] = ()
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class BountyReport(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"rep_{uuid4().hex[:12]}")
    operation_id: str
    format: ReportFormat
    sha256: str = Field(min_length=64, max_length=64)
    size_bytes: int = Field(ge=0)
    path: str = Field(min_length=1)
    finding_ids: tuple[str, ...]
    asset_count: int = Field(ge=0)
    created_by: str = "system"
    document_id: str | None = None
    document_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    evidence_fingerprint: str | None = Field(default=None, min_length=64, max_length=64)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
