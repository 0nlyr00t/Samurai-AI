"""Versioned, deterministic parser output contracts and extraction metrics."""

from __future__ import annotations

from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.observations import ObservationDraft


class ParserId(StrEnum):
    NMAP = "nmap"
    NUCLEI = "nuclei"
    FFUF = "ffuf"
    HTTPX = "httpx"
    DNSX = "dnsx"
    SUBFINDER = "subfinder"
    WPSCAN = "wpscan"
    SHODAN = "shodan"
    CENSYS = "censys"
    RESEARCH = "research"


class ParserSchema(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: ParserId
    version: int = Field(default=1, ge=1)
    format: Literal["json", "jsonl", "xml", "text"]
    record_budget: int = Field(default=1000, ge=1, le=10000)
    byte_budget: int = Field(default=1_048_576, ge=1024, le=10_000_000)
    required_fields: tuple[str, ...] = ()


class ParseIssue(BaseModel):
    model_config = ConfigDict(frozen=True)

    record_index: int | None = Field(default=None, ge=0)
    code: Literal["malformed", "unsupported-schema", "record-budget", "truncated"]
    detail: str = Field(min_length=1, max_length=300)


class ExtractionMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    total: int = Field(default=0, ge=0)
    parsed: int = Field(default=0, ge=0)
    duplicates_collapsed: int = Field(default=0, ge=0)
    malformed: int = Field(default=0, ge=0)
    suppressed: int = Field(default=0, ge=0)
    observations: int = Field(default=0, ge=0)
    input_bytes: int = Field(default=0, ge=0)
    truncated: bool = False


class CorrelationGroup(BaseModel):
    model_config = ConfigDict(frozen=True)

    asset: str = Field(min_length=1, max_length=2048)
    kinds: tuple[str, ...] = ()
    values: tuple[str, ...] = Field(max_length=8)
    records: int = Field(ge=1)


class ParsedOutput(BaseModel):
    model_config = ConfigDict(frozen=True)

    parser: ParserSchema
    observations: tuple[ObservationDraft, ...] = ()
    issues: tuple[ParseIssue, ...] = ()
    metrics: ExtractionMetrics
    groups: tuple[CorrelationGroup, ...] = Field(default=(), max_length=32)
    raw_artifact_id: str | None = None

    @model_validator(mode="after")
    def _consistent_metrics(self) -> ParsedOutput:
        if self.metrics.observations != len(self.observations):
            raise ValueError("observation metric must match parsed drafts")
        if (
            self.metrics.parsed + self.metrics.malformed + self.metrics.suppressed
            != self.metrics.total
        ):
            raise ValueError("parsed + malformed + suppressed must equal total records")
        if self.metrics.truncated and self.observations:
            raise ValueError("truncated input cannot produce positive observations")
        return self

    def digest(self) -> str:
        metrics = self.metrics
        lines = [
            (
                f"parser={self.parser.id.value}@{self.parser.version} "
                f"parsed={metrics.parsed}/{metrics.total} observations={metrics.observations} "
                f"duplicates={metrics.duplicates_collapsed} malformed={metrics.malformed} "
                f"suppressed={metrics.suppressed} truncated={str(metrics.truncated).lower()}"
            )
        ]
        lines.extend(
            f"issue={issue.code} record={issue.record_index} detail={issue.detail}"
            for issue in self.issues[:16]
        )
        for group in self.groups[:32]:
            values = " | ".join(value[:240] for value in group.values[:4])
            lines.append(
                f"asset={group.asset} records={group.records} kinds={','.join(group.kinds)} "
                f"claims={values}"
            )
        if len(self.groups) > 32:
            lines.append(f"correlation truncated: {len(self.groups) - 32} more asset groups")
        return "\n".join(lines)[:60000]


__all__ = [
    "CorrelationGroup",
    "ExtractionMetrics",
    "ParseIssue",
    "ParsedOutput",
    "ParserId",
    "ParserSchema",
]
