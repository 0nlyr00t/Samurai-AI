"""Immutable, adapter-owned observations and deterministic prompt retrieval."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field


class ObservationKind(StrEnum):
    GENERIC = "generic"
    HOST = "host"
    SERVICE = "service"
    ENDPOINT = "endpoint"
    VERSION = "version"
    RESEARCH = "research"
    CANDIDATE = "candidate"


class ObservationDraft(BaseModel):
    """Structured adapter output; free-form errors never become semantic types."""

    model_config = ConfigDict(frozen=True)

    kind: ObservationKind
    value: str = Field(min_length=1, max_length=4000)
    asset_refs: tuple[str, ...] = ()
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    parser_version: str = Field(default="adapter-v1", min_length=1, max_length=100)


class Observation(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"obs_{uuid4().hex[:12]}")
    operation_id: str
    task_id: str | None = None
    intent_id: str | None = None
    run_id: str
    tool_id: str
    tool_version: int = Field(ge=1)
    asset_refs: tuple[str, ...] = ()
    kind: ObservationKind
    value: str = Field(min_length=1, max_length=4000)
    confidence: float = Field(ge=0.0, le=1.0)
    raw_artifact_id: str | None = None
    artifact_ids: tuple[str, ...] = ()
    fingerprint: str = Field(min_length=64, max_length=64)
    duplicate_of: str | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    parser_version: str = Field(min_length=1, max_length=100)


class ObservationQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    task_id: str | None = None
    intent_id: str | None = None
    asset_refs: tuple[str, ...] = ()
    text: str = ""
    limit: int = Field(default=8, ge=1, le=32)
    latest_run_id: str | None = None


class ObservationMatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    observation: Observation
    related_ids: tuple[str, ...] = ()
    score: float


class ObservationPrompt(BaseModel):
    model_config = ConfigDict(frozen=True)

    latest: Observation | None = None
    matches: tuple[ObservationMatch, ...] = ()

    def render(self) -> str:
        lines: list[str] = []
        if self.latest is not None:
            lines.append("Latest tool result (direct):")
            lines.append(_line(self.latest))
        if self.matches:
            lines.append("Relevant earlier observations (bounded, deduplicated):")
            for match in self.matches:
                related = ",".join(match.related_ids[:8])
                if len(match.related_ids) > 8:
                    related += f"(+{len(match.related_ids) - 8} more)"
                suffix = f" related={related}" if related else ""
                lines.append(_line(match.observation) + suffix)
        return "\n".join(lines)


def semantic_fingerprint(
    *,
    tool_id: str,
    kind: ObservationKind,
    value: str,
    asset_refs: tuple[str, ...],
) -> str:
    normalized = " ".join(value.casefold().split())
    payload = json.dumps(
        {
            "tool": tool_id,
            "kind": kind.value,
            "value": normalized,
            "assets": sorted({asset.strip().casefold() for asset in asset_refs if asset.strip()}),
        },
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def relevance_score(observation: Observation, query: ObservationQuery) -> float:
    score = 0.0
    if query.task_id is not None and observation.task_id == query.task_id:
        score += 4.0
    if query.intent_id is not None and observation.intent_id == query.intent_id:
        score += 3.0
    assets = {asset.casefold() for asset in observation.asset_refs}
    wanted = {asset.casefold() for asset in query.asset_refs}
    if wanted:
        score += 5.0 * len(assets & wanted) / len(wanted)
    tokens = _tokens(query.text)
    if tokens:
        haystack = _tokens(f"{observation.value} {' '.join(observation.asset_refs)}")
        score += 2.0 * len(tokens & haystack) / len(tokens)
    return score


def _tokens(text: str) -> set[str]:
    return {token for token in re.findall(r"[\w.-]+", text.casefold()) if len(token) > 2}


def _line(observation: Observation) -> str:
    artifact = observation.raw_artifact_id or "none"
    return (
        f"- {observation.id} kind={observation.kind.value} tool={observation.tool_id} "
        f"run={observation.run_id} artifact={artifact} "
        f"artifact_ids={','.join(observation.artifact_ids)} "
        f"value={observation.value[:1600]}"
    )


__all__ = [
    "Observation",
    "ObservationDraft",
    "ObservationKind",
    "ObservationMatch",
    "ObservationPrompt",
    "ObservationQuery",
    "relevance_score",
    "semantic_fingerprint",
]
