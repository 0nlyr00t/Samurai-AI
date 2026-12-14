"""Versioned tool retrieval snapshots with always-on governed discovery."""

from __future__ import annotations

import hashlib
from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field

RETRIEVAL_POLICY_VERSION = "stage-capability-v1"
DISCOVERY_TOOL_IDS = frozenset({"catalog.list", "catalog.schema", "catalog_list", "catalog_schema"})


class RetrievalMode(StrEnum):
    FULL = "full"
    SHADOW = "shadow"
    SHORTLIST = "shortlist"


class RetrievalQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    phase: str = "recon"
    specialization: str = "general"
    asset_kinds: tuple[str, ...] = ()
    authenticated: bool = False
    offline: bool = False
    limit: int = Field(default=12, ge=1, le=100)


class RetrievalItem(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    capabilities: tuple[str, ...] = ()
    risk: str = "r1"
    read_only: bool = True
    network: bool = False
    core: bool = False
    schema_chars: int = Field(ge=0)


class RetrievalResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    policy_version: str = RETRIEVAL_POLICY_VERSION
    mode: RetrievalMode
    included_ids: tuple[str, ...]
    recommended_ids: tuple[str, ...]
    omitted_ids: tuple[str, ...]
    reasons: dict[str, str]
    full_schema_chars: int = Field(ge=0)
    selected_schema_chars: int = Field(ge=0)
    recommended_schema_chars: int = Field(ge=0)
    surface_fingerprint: str

    @property
    def estimated_saved_chars(self) -> int:
        return max(0, self.full_schema_chars - self.recommended_schema_chars)

    @property
    def actual_saved_chars(self) -> int:
        return max(0, self.full_schema_chars - self.selected_schema_chars)

    @property
    def journal_view(self) -> dict[str, object]:
        return {
            **self.model_dump(mode="json"),
            "estimated_saved_chars": self.estimated_saved_chars,
            "actual_saved_chars": self.actual_saved_chars,
        }


def retrieval_fingerprint(
    query: RetrievalQuery, items: tuple[RetrievalItem, ...], surface: tuple[str, ...]
) -> str:
    material = {
        "version": RETRIEVAL_POLICY_VERSION,
        "query": query.model_dump(mode="json"),
        "items": [item.model_dump(mode="json") for item in items],
        "surface": sorted(surface),
    }
    encoded = repr(material).encode()
    return hashlib.sha256(encoded).hexdigest()[:20]


__all__ = [
    "DISCOVERY_TOOL_IDS",
    "RETRIEVAL_POLICY_VERSION",
    "RetrievalItem",
    "RetrievalMode",
    "RetrievalQuery",
    "RetrievalResult",
    "retrieval_fingerprint",
]
