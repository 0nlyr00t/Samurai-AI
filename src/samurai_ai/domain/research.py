"""Event-driven research queue, source citations and freshness-aware results."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.execution import ExternalOutcome, FailureClass


class ResearchSource(StrEnum):
    CVE = "cve"
    GHSA = "ghsa"
    OSV = "osv"
    KEV = "kev"
    EXPLOIT_DB = "exploit-db"
    WEB = "web"


class ResearchStatus(StrEnum):
    PENDING = "pending"
    COMPLETED = "completed"
    STALE = "stale"
    BLOCKED = "blocked"


class ResearchPolicy(BaseModel):
    model_config = ConfigDict(frozen=True)

    allowed_sources: frozenset[ResearchSource] = frozenset(
        {
            ResearchSource.CVE,
            ResearchSource.GHSA,
            ResearchSource.OSV,
            ResearchSource.KEV,
            ResearchSource.EXPLOIT_DB,
        }
    )
    freshness_ttl_seconds: int = Field(default=86400, ge=60, le=30 * 86400)
    queue_budget: int = Field(default=32, ge=1, le=256)
    max_response_bytes: int = Field(default=262144, ge=1024, le=2_000_000)


class ResearchRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"rsh_{uuid4().hex[:12]}")
    operation_id: str
    observation_id: str
    fingerprint: str = Field(min_length=64, max_length=64)
    product: str = Field(min_length=1, max_length=200)
    version: str = Field(default="", max_length=200)
    confidence: float = Field(ge=0.0, le=1.0)
    asset_refs: tuple[str, ...] = ()
    status: ResearchStatus = ResearchStatus.PENDING
    reason: str = ""
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def query(self) -> str:
        """Third-party lookup fields deliberately exclude target identity."""
        return " ".join(part for part in (self.product.strip(), self.version.strip()) if part)


class Citation(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"cit_{uuid4().hex[:12]}")
    request_id: str
    source: ResearchSource
    url: str = Field(min_length=1, max_length=2048)
    retrieved_at: datetime
    content_hash: str = Field(min_length=64, max_length=64)


class ResearchSourceResponse(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: ResearchSource
    url: str
    method: Literal["GET", "POST"] = "GET"
    status: int = Field(default=200, ge=0, le=999)
    request_body: str = Field(default="", max_length=20000)
    retrieved_at: datetime
    content_hash: str = Field(min_length=64, max_length=64)
    text: str = Field(max_length=20000)
    citations: tuple[Citation, ...] = Field(min_length=1, max_length=16)


class ResearchDraft(BaseModel):
    model_config = ConfigDict(frozen=True)

    kind: Literal["hypothesis", "context"]
    title: str = Field(min_length=1, max_length=300)
    detail: str = Field(default="", max_length=2000)
    confidence: float = Field(ge=0.0, le=1.0)
    citations: tuple[Citation, ...] = Field(min_length=1, max_length=16)


class ResearchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    request_id: str
    source: ResearchSource
    status: ResearchStatus
    cache_hit: bool = False
    drafts: tuple[ResearchDraft, ...] = ()
    citations: tuple[Citation, ...] = ()
    warnings: tuple[str, ...] = ()
    reason: str = ""
    response: ResearchSourceResponse | None = None
    failure_class: FailureClass | None = None
    external_outcome: ExternalOutcome = ExternalOutcome.OBSERVED

    @model_validator(mode="after")
    def _completed_has_citations(self) -> ResearchResult:
        if self.status is ResearchStatus.COMPLETED and not self.citations:
            raise ValueError("completed research requires machine-readable citations")
        if any(draft.citations == () for draft in self.drafts):
            raise ValueError("research drafts require citations")
        return self


def cache_is_fresh(
    response: ResearchSourceResponse, policy: ResearchPolicy, *, now: datetime
) -> bool:
    current = now.astimezone(UTC)
    retrieved = response.retrieved_at.astimezone(UTC)
    return timedelta(0) <= current - retrieved <= timedelta(seconds=policy.freshness_ttl_seconds)


__all__ = [
    "Citation",
    "ResearchDraft",
    "ResearchPolicy",
    "ResearchRequest",
    "ResearchResult",
    "ResearchSource",
    "ResearchSourceResponse",
    "ResearchStatus",
    "cache_is_fresh",
]
