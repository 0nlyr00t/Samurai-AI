"""Stable attack-surface entities with explicit evidence and version confidence."""

from __future__ import annotations

import hashlib
import urllib.parse
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.evidence import EvidenceRef


class SurfaceKind(StrEnum):
    HOST = "host"
    SERVICE = "service"
    ENDPOINT = "endpoint"
    TECHNOLOGY = "technology"
    IDENTITY = "identity"
    CREDENTIAL = "credential-ref"
    SESSION = "session"
    PRIVILEGE = "privilege"


class SurfaceEdgeKind(StrEnum):
    EXPOSES = "exposes"
    REACHABLE_FROM = "reachable_from"
    AUTHENTICATES = "authenticates"
    CONTAINS = "contains"
    DERIVED_FROM = "derived_from"


class VersionConfidence(StrEnum):
    EXACT = "exact"
    INFERRED = "inferred"
    UNKNOWN = "unknown"


class SurfaceStatus(StrEnum):
    CURRENT = "current"
    STALE = "stale"


class SurfaceNode(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    kind: SurfaceKind
    key: str = Field(min_length=1, max_length=1000)
    label: str = Field(min_length=1, max_length=1000)
    attributes: dict[str, Any] = Field(default_factory=dict)
    observation_ids: tuple[str, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()
    version: str | None = Field(default=None, max_length=200)
    version_confidence: VersionConfidence = VersionConfidence.UNKNOWN
    status: SurfaceStatus = SurfaceStatus.CURRENT
    revision: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _provenance(self) -> SurfaceNode:
        if not self.observation_ids and not self.evidence_refs:
            raise ValueError("surface node requires Observation or EvidenceRef provenance")
        return self


class SurfaceEdge(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    kind: SurfaceEdgeKind
    source_id: str
    target_id: str
    observation_ids: tuple[str, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()
    status: SurfaceStatus = SurfaceStatus.CURRENT
    revision: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def _provenance(self) -> SurfaceEdge:
        if not self.observation_ids and not self.evidence_refs:
            raise ValueError("surface edge requires Observation or EvidenceRef provenance")
        if self.source_id == self.target_id:
            raise ValueError("surface edge cannot point to itself")
        return self


def surface_node_id(operation_id: str, kind: SurfaceKind, key: str) -> str:
    return "surf_" + _digest(operation_id, kind.value, key)


def surface_edge_id(
    operation_id: str,
    kind: SurfaceEdgeKind,
    source_id: str,
    target_id: str,
) -> str:
    return "sedge_" + _digest(operation_id, kind.value, source_id, target_id)


def _digest(*parts: str) -> str:
    payload = "\x1f".join(parts).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()[:20]


def canonical_endpoint(url: str) -> str:
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("endpoint requires an absolute HTTP(S) URL")
    if parsed.username or parsed.password:
        raise ValueError("endpoint must not contain userinfo")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("endpoint has an invalid port") from exc
    host = parsed.hostname.casefold()
    default_port = 443 if parsed.scheme == "https" else 80
    host_literal = f"[{host}]" if ":" in host else host
    netloc = host_literal if port == default_port else f"{host_literal}:{port}"
    return urllib.parse.urlunsplit(
        (parsed.scheme.casefold(), netloc, parsed.path or "/", parsed.query, "")
    )


__all__ = [
    "SurfaceEdge",
    "SurfaceEdgeKind",
    "SurfaceKind",
    "SurfaceNode",
    "SurfaceStatus",
    "canonical_endpoint",
    "VersionConfidence",
    "surface_edge_id",
    "surface_node_id",
]
