"""Versioned telemetry correlation contracts and read-only SIEM query shapes."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from samurai_ai.domain.evidence import EvidenceRef

TELEMETRY_CONTRACT_VERSION = 1
OFFLINE_PARSER_VERSION = "offline-json-v1"
MAX_TELEMETRY_RESULTS = 5000

_TECHNIQUE = re.compile(r"T\d{4}(?:\.\d{3})?\Z")
_FIELD = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")
_CREDENTIAL = re.compile(r"sec_[a-f0-9]{12}\Z")
_INDEX = re.compile(r"[a-z][a-z0-9_.-]{0,63}\Z")


class DetectionStatus(StrEnum):
    PENDING = "pending"
    DETECTED = "detected"
    MISSED = "missed"
    NOT_OBSERVED = "not-observed"
    INCONCLUSIVE = "inconclusive"


class TelemetryConnectorKind(StrEnum):
    OFFLINE_JSON = "offline-json"


class TelemetrySourceHealth(StrEnum):
    HEALTHY = "healthy"
    UNHEALTHY = "unhealthy"
    GAPPED = "gapped"
    STALE = "stale"
    UNKNOWN = "unknown"


class TelemetryCoverage(StrEnum):
    COMPLETE = "complete"
    PARTIAL = "partial"
    NOT_APPLICABLE = "not-applicable"
    UNKNOWN = "unknown"


class DetectionReason(StrEnum):
    MATCH_DETECTED = "match-detected"
    NO_MATCH_HEALTHY_COMPLETE = "no-match-healthy-complete"
    ACTION_UNPROVEN = "action-unproven"
    COVERAGE_PARTIAL = "coverage-partial"
    COVERAGE_NOT_APPLICABLE = "coverage-not-applicable"
    COVERAGE_UNKNOWN = "coverage-unknown"
    SOURCE_UNHEALTHY = "source-unhealthy"
    SOURCE_GAPPED = "source-gapped"
    SOURCE_STALE = "source-stale"
    SOURCE_UNKNOWN = "source-unknown"
    SOURCE_TRUNCATED = "source-truncated"
    MALFORMED_INPUT = "malformed-input"
    AMBIGUOUS_EVENTS = "ambiguous-events"


class _WindowCorrelation(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    technique_id: str
    expected_event_types: tuple[str, ...] = Field(max_length=16)
    window_start: datetime
    window_end: datetime
    correlation: dict[str, str] = Field(default_factory=dict, max_length=16)

    @field_validator("technique_id")
    @classmethod
    def _technique(cls, value: str) -> str:
        if not _TECHNIQUE.fullmatch(value):
            raise ValueError("invalid ATT&CK technique ID")
        return value

    @field_validator("expected_event_types")
    @classmethod
    def _event_types(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not _FIELD.fullmatch(item) for item in value):
            raise ValueError("expected event types must be bounded field identifiers")
        return tuple(sorted(set(value)))


    @field_validator("correlation")
    @classmethod
    def _correlation(cls, value: dict[str, str]) -> dict[str, str]:
        for key, item in value.items():
            if not _FIELD.fullmatch(key):
                raise ValueError("correlation keys must be bounded field identifiers")
            if not item or len(item) > 256 or any(ord(c) < 32 for c in item):
                raise ValueError("correlation values must be bounded printable strings")
        return dict(sorted(value.items()))

    @model_validator(mode="after")
    def _window(self) -> _WindowCorrelation:
        if self.window_start.tzinfo is None or self.window_end.tzinfo is None:
            raise ValueError("telemetry window must be timezone-aware")
        if self.window_start >= self.window_end:
            raise ValueError("telemetry window must be nonempty")
        if self.window_end - self.window_start > timedelta(days=7):
            raise ValueError("telemetry window cannot exceed seven days")
        return self


class TelemetryQueryPlan(_WindowCorrelation):
    id: str
    operation_id: str
    step_id: str
    attack_run_id: str
    capability_id: str | None = None
    attack_evidence_refs: tuple[EvidenceRef, ...] = ()
    correlation_digests: dict[str, str] = Field(default_factory=dict, max_length=16)
    connector: TelemetryConnectorKind = TelemetryConnectorKind.OFFLINE_JSON
    version: int = TELEMETRY_CONTRACT_VERSION
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("correlation_digests")
    @classmethod
    def _digests(cls, value: dict[str, str]) -> dict[str, str]:
        for key, digest in value.items():
            if not _FIELD.fullmatch(key) or not re.fullmatch(r"[0-9a-f]{64}", digest):
                raise ValueError("correlation digests must be keyed SHA-256 values")
        return dict(sorted(value.items()))

    @model_validator(mode="after")
    def _digest_keys(self) -> TelemetryQueryPlan:
        if set(self.correlation_digests) - set(self.correlation):
            raise ValueError("correlation digest keys must match correlation fields")
        return self

    def expected_correlation_digests(self) -> dict[str, str]:
        return {
            key: self.correlation_digests.get(key) or _text_digest(value)
            for key, value in self.correlation.items()
        }


class TelemetryEvent(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    event_id: str = Field(min_length=1, max_length=256)
    timestamp: datetime
    technique_id: str = ""
    event_type: str = ""
    digest: str = Field(default="", max_length=64)
    correlation: dict[str, str] = Field(default_factory=dict, max_length=16)

    @field_validator("event_id")
    @classmethod
    def _printable_id(cls, value: str) -> str:
        if any(ord(character) < 32 for character in value):
            raise ValueError("event ID must be printable")
        return value

    @field_validator("timestamp")
    @classmethod
    def _aware(cls, value: datetime) -> datetime:
        if value.tzinfo is None:
            raise ValueError("event timestamp must be timezone-aware")
        return value

    @field_validator("technique_id")
    @classmethod
    def _event_technique(cls, value: str) -> str:
        if value and not _TECHNIQUE.fullmatch(value):
            raise ValueError("invalid event ATT&CK technique ID")
        return value

    @field_validator("event_type")
    @classmethod
    def _event_type(cls, value: str) -> str:
        if value and not _FIELD.fullmatch(value):
            raise ValueError("invalid event type")
        return value

    @field_validator("correlation")
    @classmethod
    def _event_correlation(cls, value: dict[str, str]) -> dict[str, str]:
        return _WindowCorrelation._correlation(value)


class TelemetrySourceAlias(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    operation_id: str
    plan_id: str
    import_id: str
    source_artifact_id: str
    source_sha256: str = Field(min_length=64, max_length=64)
    event_set_sha256: str = Field(min_length=64, max_length=64)
    parser_version: str = OFFLINE_PARSER_VERSION
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class TelemetryImport(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    operation_id: str
    plan_id: str
    source_artifact_id: str
    source_sha256: str = Field(min_length=64, max_length=64)
    event_set_sha256: str = Field(min_length=64, max_length=64)
    parser_version: str = OFFLINE_PARSER_VERSION
    source_health: TelemetrySourceHealth
    coverage: TelemetryCoverage
    truncated: bool = False
    events: tuple[TelemetryEvent, ...] = Field(
        default_factory=tuple, max_length=MAX_TELEMETRY_RESULTS
    )
    issues: tuple[str, ...] = Field(default_factory=tuple, max_length=32)
    raw_event_count: int = Field(default=0, ge=0)
    collected_at: datetime | None = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class DetectionOutcome(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str
    operation_id: str
    plan_id: str
    import_id: str
    step_id: str
    attack_run_id: str
    capability_id: str | None = None
    verdict: DetectionStatus
    reason: DetectionReason
    action_proven: bool
    attack_evidence_refs: tuple[EvidenceRef, ...] = ()
    telemetry_evidence_refs: tuple[EvidenceRef, ...] = Field(min_length=2, max_length=4)
    result_artifact_id: str
    matched_event_ids: tuple[str, ...] = Field(max_length=MAX_TELEMETRY_RESULTS)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @property
    def evidence_refs(self) -> tuple[EvidenceRef, ...]:
        return (*self.attack_evidence_refs, *self.telemetry_evidence_refs)


class SiemBackend(StrEnum):
    SPLUNK = "splunk"
    ELASTIC = "elastic"


class SiemQueryTemplate(StrEnum):
    ATTACK_WINDOW_EVENTS = "attack-window-events-v1"


class SiemQueryContract(_WindowCorrelation):
    operation_id: str
    backend: SiemBackend
    template: SiemQueryTemplate = SiemQueryTemplate.ATTACK_WINDOW_EVENTS
    credential_ref: str
    index: str = "telemetry"

    @field_validator("credential_ref")
    @classmethod
    def _credential(cls, value: str) -> str:
        if not _CREDENTIAL.fullmatch(value):
            raise ValueError("SIEM credential must be an opaque vault metadata ID")
        return value

    @field_validator("index")
    @classmethod
    def _index(cls, value: str) -> str:
        if not _INDEX.fullmatch(value):
            raise ValueError("SIEM index must be a bounded identifier")
        return value

    def render(self) -> RenderedSiemQuery:
        start = _utc_text(self.window_start)
        end = _utc_text(self.window_end)
        correlation = [
            {"term": {f"correlation.{key}": value}}
            for key, value in self.correlation.items()
        ]
        if self.backend is SiemBackend.SPLUNK:
            terms = " ".join(
                [f"technique_id={json.dumps(self.technique_id)}"]
                + [
                    f"correlation.{key}={json.dumps(value)}"
                    for key, value in self.correlation.items()
                ]
                + (
                    [
                        "event_type IN ("
                        + ",".join(
                            json.dumps(item) for item in self.expected_event_types
                        )
                        + ")"
                    ]
                    if self.expected_event_types
                    else []
                )
            )
            payload = {
                "search": (
                    f"search index={self.index} earliest={json.dumps(start)} "
                    f"latest={json.dumps(end)} {terms} | table _time event_id "
                    "technique_id event_type correlation"
                ),
                "output_mode": "json",
                "max_results": MAX_TELEMETRY_RESULTS,
            }
        else:
            filters: list[dict[str, Any]] = [
                {"term": {"technique_id": self.technique_id}},
                {"range": {"@timestamp": {"gte": start, "lte": end}}},
                *correlation,
            ]
            if self.expected_event_types:
                filters.append({"terms": {"event_type": list(self.expected_event_types)}})
            payload = {
                "query": {"bool": {"filter": filters}},
                "size": MAX_TELEMETRY_RESULTS,
                "_source": ["event_id", "@timestamp", "technique_id", "event_type", "correlation"],
                "track_total_hits": True,
            }
        return RenderedSiemQuery(
            backend=self.backend,
            template=self.template,
            credential_ref=self.credential_ref,
            payload=payload,
        )


class RenderedSiemQuery(BaseModel):
    model_config = ConfigDict(frozen=True)

    backend: SiemBackend
    template: SiemQueryTemplate
    credential_ref: str
    payload: dict[str, Any]


def telemetry_plan_id(plan: TelemetryQueryPlan) -> str:
    return "telplan_" + _digest(
        plan.operation_id,
        plan.step_id,
        plan.attack_run_id,
        plan.capability_id or "",
        json.dumps(
            [
                ref.model_dump(mode="json")
                for ref in sorted(
                    set(plan.attack_evidence_refs),
                    key=lambda ref: (ref.kind.value, ref.id, ref.role.value),
                )
            ],
            sort_keys=True,
        ),
        plan.technique_id,
        _utc_text(plan.window_start),
        _utc_text(plan.window_end),

        json.dumps(
            plan.expected_correlation_digests(),
            sort_keys=True,
        ),
        ",".join(sorted(set(plan.expected_event_types))),

        plan.connector.value,
        str(plan.version),
    )


def telemetry_import_id(plan_id: str, source_sha256: str, parser_version: str) -> str:
    return "telimp_" + _digest(plan_id, source_sha256, parser_version)


def telemetry_alias_id(
    plan_id: str, import_id: str, source_artifact_id: str
) -> str:
    return "telalias_" + _digest(plan_id, import_id, source_artifact_id)


def detection_outcome_id(plan_id: str, import_id: str) -> str:
    return "telout_" + _digest(plan_id, import_id)


def decide_detection(
    imported: TelemetryImport,
    *,
    action_proven: bool,
    matched_event_ids: tuple[str, ...],
) -> tuple[DetectionStatus, DetectionReason]:
    if imported.truncated or "size-truncated" in imported.issues:
        return DetectionStatus.INCONCLUSIVE, DetectionReason.SOURCE_TRUNCATED
    if "malformed-input" in imported.issues:
        return DetectionStatus.INCONCLUSIVE, DetectionReason.MALFORMED_INPUT
    if "ambiguous-events" in imported.issues:
        return DetectionStatus.INCONCLUSIVE, DetectionReason.AMBIGUOUS_EVENTS
    if imported.source_health is not TelemetrySourceHealth.HEALTHY:
        reason = {
            TelemetrySourceHealth.UNHEALTHY: DetectionReason.SOURCE_UNHEALTHY,
            TelemetrySourceHealth.GAPPED: DetectionReason.SOURCE_GAPPED,
            TelemetrySourceHealth.STALE: DetectionReason.SOURCE_STALE,
            TelemetrySourceHealth.UNKNOWN: DetectionReason.SOURCE_UNKNOWN,
            TelemetrySourceHealth.HEALTHY: DetectionReason.SOURCE_UNKNOWN,
        }[imported.source_health]
        return DetectionStatus.INCONCLUSIVE, reason
    if not action_proven:
        return DetectionStatus.NOT_OBSERVED, DetectionReason.ACTION_UNPROVEN
    if imported.coverage is not TelemetryCoverage.COMPLETE:
        reason = {
            TelemetryCoverage.PARTIAL: DetectionReason.COVERAGE_PARTIAL,
            TelemetryCoverage.NOT_APPLICABLE: DetectionReason.COVERAGE_NOT_APPLICABLE,
            TelemetryCoverage.UNKNOWN: DetectionReason.COVERAGE_UNKNOWN,
            TelemetryCoverage.COMPLETE: DetectionReason.COVERAGE_UNKNOWN,
        }[imported.coverage]
        return DetectionStatus.NOT_OBSERVED, reason
    if matched_event_ids:
        return DetectionStatus.DETECTED, DetectionReason.MATCH_DETECTED
    return DetectionStatus.MISSED, DetectionReason.NO_MATCH_HEALTHY_COMPLETE


def _text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _digest(*parts: str) -> str:
    return hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:20]


def _utc_text(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


__all__ = [
    "DetectionOutcome",
    "DetectionReason",
    "DetectionStatus",
    "MAX_TELEMETRY_RESULTS",
    "OFFLINE_PARSER_VERSION",
    "RenderedSiemQuery",
    "SiemBackend",
    "SiemQueryContract",
    "SiemQueryTemplate",
    "TELEMETRY_CONTRACT_VERSION",
    "TelemetryConnectorKind",
    "TelemetryCoverage",
    "TelemetryEvent",
    "TelemetryImport",
    "TelemetryQueryPlan",
    "TelemetrySourceAlias",
    "TelemetrySourceHealth",
    "decide_detection",
    "detection_outcome_id",
    "telemetry_alias_id",
    "telemetry_import_id",
    "telemetry_plan_id",
]
