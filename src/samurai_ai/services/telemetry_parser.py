"""Deterministic, bounded offline JSON/JSONL telemetry parser."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from pydantic import ValidationError

from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.kernel import Artifact
from samurai_ai.domain.telemetry import (
    MAX_TELEMETRY_RESULTS,
    OFFLINE_PARSER_VERSION,
    TelemetryCoverage,
    TelemetryEvent,
    TelemetryImport,
    TelemetryQueryPlan,
    TelemetrySourceHealth,
    telemetry_import_id,
)

_MAX_DEPTH = 16
_MAX_FIELDS = 64
_MAX_LINE_BYTES = 65_536
_MAX_INPUT_STRING = 4096


@dataclass(frozen=True)
class ParsedTelemetry:
    imported: TelemetryImport
    matched_event_ids: tuple[str, ...]


@dataclass(frozen=True)
class _RawEvent:
    event_id: str
    timestamp: datetime
    technique_id: str
    event_type: str
    correlation: dict[str, str]
    digest: str


class _Malformed(ValueError):
    pass


class OfflineTelemetryParser:
    def parse(
        self,
        plan: TelemetryQueryPlan,
        artifact: Artifact,
        data: bytes | None,
        *,
        oversized: bool,
        invalidated: bool = False,
        redactor: SecretRedactor,
    ) -> ParsedTelemetry:
        try:
            if oversized:
                return self._empty(
                    plan,
                    artifact,
                    truncated=True,
                    issues=("size-truncated",),
                    redactor=redactor,
                )
            if data is None:
                raise _Malformed("missing input")
            text = data.decode("utf-8", errors="strict")
            metadata, raw_events = self._decode(text)
            imported, matched = self._convert(
                plan, artifact, metadata, raw_events, redactor, invalidated=invalidated
            )
            return ParsedTelemetry(imported=imported, matched_event_ids=matched)
        except (
            _Malformed,
            UnicodeError,
            json.JSONDecodeError,
            RecursionError,
            ValidationError,
        ):
            return self._empty(
                plan,
                artifact,
                truncated=False,
                issues=("malformed-input",),
                redactor=redactor,
            )

    def _decode(self, text: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        stripped = text.strip()
        if not stripped:
            raise _Malformed("empty input")
        if stripped.startswith("{") and not stripped.endswith("}\n{"):
            try:
                document = _loads(stripped)
            except json.JSONDecodeError:
                document = None
            if isinstance(document, dict) and "events" in document:
                _check_shape(document)
                events = document.get("events")
                if not isinstance(events, list):
                    raise _Malformed("events must be a list")
                document_metadata = {
                    key: document[key]
                    for key in ("source_health", "coverage", "as_of", "truncated", "log_gaps")
                    if key in document
                }
                return document_metadata, _event_objects(events)
        metadata: dict[str, Any] = {}
        records: list[dict[str, Any]] = []
        lines = text.splitlines()
        if len(lines) > MAX_TELEMETRY_RESULTS + 1:
            raise _Malformed("too many lines")
        for index, line in enumerate(lines):
            if len(line.encode("utf-8")) > _MAX_LINE_BYTES:
                raise _Malformed("line too long")
            if not line.strip():
                continue
            record = _loads(line)
            if not isinstance(record, dict):
                raise _Malformed("JSONL records must be objects")
            _check_shape(record)
            if index == 0 and "event_id" not in record and any(
                key in record for key in ("source_health", "coverage", "as_of")
            ):
                metadata = {
                    key: record[key]
                    for key in ("source_health", "coverage", "as_of", "truncated", "log_gaps")
                    if key in record
                }
                continue
            records.append(record)
        if len(records) > MAX_TELEMETRY_RESULTS:
            raise _Malformed("too many events")
        return metadata, _event_objects(records)

    def _convert(
        self,
        plan: TelemetryQueryPlan,
        artifact: Artifact,
        metadata: dict[str, Any],
        records: list[dict[str, Any]],
        redactor: SecretRedactor,
        *,
        invalidated: bool,
    ) -> tuple[TelemetryImport, tuple[str, ...]]:
        try:
            health = TelemetrySourceHealth(metadata.get("source_health", "unknown"))
            coverage = TelemetryCoverage(metadata.get("coverage", "unknown"))
        except ValueError as exc:
            raise _Malformed("unknown source metadata") from exc
        truncated = metadata.get("truncated", False)
        if not isinstance(truncated, bool):
            raise _Malformed("truncated must be boolean")
        gaps = metadata.get("log_gaps", [])
        if not isinstance(gaps, list) or any(not isinstance(gap, dict) for gap in gaps):
            raise _Malformed("invalid log gaps")
        if gaps and health is TelemetrySourceHealth.HEALTHY:
            health = TelemetrySourceHealth.GAPPED
        if invalidated:
            health = TelemetrySourceHealth.STALE
        collected_at = _timestamp(metadata["as_of"]) if "as_of" in metadata else None
        expected_digests = plan.expected_correlation_digests()
        groups: dict[str, list[_RawEvent]] = {}
        for record in records:
            raw = self._raw_event(record, plan)
            if plan.window_start <= raw.timestamp <= plan.window_end:
                groups.setdefault(raw.event_id, []).append(raw)
        events: dict[str, _RawEvent] = {}
        ambiguous_ids: set[str] = set()
        for event_id, candidates in groups.items():
            if len({candidate.digest for candidate in candidates}) > 1:
                ambiguous_ids.add(event_id)
            events[event_id] = min(candidates, key=lambda candidate: candidate.digest)
        matched: list[str] = []
        ambiguous = bool(ambiguous_ids)
        for event_id, raw in sorted(events.items()):
            if event_id in ambiguous_ids or raw.technique_id != plan.technique_id:
                continue
            if plan.expected_event_types and raw.event_type not in plan.expected_event_types:
                continue
            if any(key not in raw.correlation for key in expected_digests):
                ambiguous = True
                continue
            if all(
                _text_digest(raw.correlation[key]) == digest
                for key, digest in expected_digests.items()
            ):
                matched.append(event_id)
        issues = ("ambiguous-events",) if ambiguous else ()
        event_models = tuple(
            _redacted_event(event, plan, redactor)
            for _event_id, event in sorted(events.items())
        )
        event_set = _event_set_digest(
            health, coverage, truncated, issues, collected_at, events.values()
        )
        import_id = telemetry_import_id(plan.id, event_set, OFFLINE_PARSER_VERSION)
        imported = TelemetryImport(
            id=import_id,
            operation_id=plan.operation_id,
            plan_id=plan.id,
            source_artifact_id=artifact.id,
            source_sha256=artifact.sha256,
            event_set_sha256=event_set,
            source_health=health,
            coverage=coverage,
            truncated=truncated,
            events=event_models,
            issues=issues,
            raw_event_count=len(records),
            collected_at=collected_at,
        )
        redacted_matches = tuple(
            dict.fromkeys(redactor.redact(event_id).text for event_id in matched)
        )
        return imported, redacted_matches

    def _raw_event(self, record: dict[str, Any], plan: TelemetryQueryPlan) -> _RawEvent:
        event_id = record.get("event_id")
        timestamp = record.get("timestamp")
        technique = record.get("technique_id", "")
        event_type = record.get("event_type", "")
        correlation = record.get("correlation", {})
        if (
            not isinstance(event_id, str)
            or not event_id
            or not isinstance(timestamp, str)
            or not isinstance(technique, str)
            or not isinstance(event_type, str)
            or not isinstance(correlation, dict)
            or any(
                not isinstance(key, str) or not isinstance(value, str)
                for key, value in correlation.items()
            )
        ):
            raise _Malformed("invalid event fields")
        for value in (event_id, timestamp, technique, event_type, *correlation.values()):
            if len(value) > _MAX_INPUT_STRING:
                raise _Malformed("event string too long")
        event = TelemetryEvent(
            event_id=event_id,
            timestamp=_timestamp(timestamp),
            technique_id=technique,
            event_type=event_type,
            correlation={key: correlation[key] for key in plan.correlation if key in correlation},
        )
        digest_payload = {
            "event_id": event_id,
            "timestamp": event.timestamp.isoformat(),
            "technique_id": technique,
            "event_type": event_type,
            "correlation": event.correlation,
        }
        return _RawEvent(
            event_id=event_id,
            timestamp=event.timestamp,
            technique_id=technique,
            event_type=event_type,
            correlation=correlation,
            digest=_canonical_digest(digest_payload),
        )

    def _empty(
        self,
        plan: TelemetryQueryPlan,
        artifact: Artifact,
        *,
        truncated: bool,
        issues: tuple[str, ...],
        redactor: SecretRedactor,
    ) -> ParsedTelemetry:
        del redactor
        health = TelemetrySourceHealth.UNKNOWN
        coverage = TelemetryCoverage.UNKNOWN
        event_set = _event_set_digest(
            health,
            coverage,
            truncated,
            issues,
            None,
            (),
            source_discriminator=artifact.sha256,
        )
        imported = TelemetryImport(
            id=telemetry_import_id(plan.id, event_set, OFFLINE_PARSER_VERSION),
            operation_id=plan.operation_id,
            plan_id=plan.id,
            source_artifact_id=artifact.id,
            source_sha256=artifact.sha256,
            event_set_sha256=event_set,
            source_health=health,
            coverage=coverage,
            truncated=truncated,
            issues=issues,
        )
        return ParsedTelemetry(imported=imported, matched_event_ids=())


def _loads(text: str) -> Any:
    def object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise _Malformed("duplicate JSON key")
            result[key] = value
        return result

    def constant(_value: str) -> None:
        raise _Malformed("non-finite JSON number")

    return json.loads(text, object_pairs_hook=object_pairs, parse_constant=constant)


def _check_shape(value: Any, depth: int = 0) -> None:
    if depth > _MAX_DEPTH:
        raise _Malformed("JSON nesting too deep")
    if isinstance(value, dict):
        if len(value) > _MAX_FIELDS:
            raise _Malformed("too many JSON fields")
        for key, item in value.items():
            if not isinstance(key, str):
                raise _Malformed("JSON keys must be strings")
            _check_shape(item, depth + 1)
    elif isinstance(value, list):
        if len(value) > MAX_TELEMETRY_RESULTS:
            raise _Malformed("JSON array too long")
        for item in value:
            _check_shape(item, depth + 1)


def _event_objects(events: list[Any]) -> list[dict[str, Any]]:
    if any(not isinstance(event, dict) for event in events):
        raise _Malformed("events must be objects")
    return events


def _timestamp(value: object) -> datetime:
    if not isinstance(value, str):
        raise _Malformed("timestamp must be a string")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise _Malformed("invalid timestamp") from exc
    if parsed.tzinfo is None:
        raise _Malformed("timestamp must be timezone-aware")
    return parsed.astimezone(UTC)


def _redacted_event(
    event: _RawEvent, plan: TelemetryQueryPlan, redactor: SecretRedactor
) -> TelemetryEvent:
    return TelemetryEvent(
        event_id=redactor.redact(event.event_id).text,
        timestamp=event.timestamp,
        technique_id=event.technique_id,
        event_type=event.event_type,
        digest=event.digest,
        correlation={
            key: redactor.redact(event.correlation[key]).text
            for key in plan.correlation
            if key in event.correlation
        },
    )


def _event_set_digest(
    health: TelemetrySourceHealth,
    coverage: TelemetryCoverage,
    truncated: bool,
    issues: tuple[str, ...],
    collected_at: datetime | None,
    events: Any,
    *,
    source_discriminator: str | None = None,
) -> str:
    payload = {
        "health": health.value,
        "coverage": coverage.value,
        "truncated": truncated,
        "issues": issues,
        "collected_at": collected_at.isoformat() if collected_at else None,
        "events": sorted(event.digest for event in events),
        "source_discriminator": source_discriminator,
    }
    return _canonical_digest(payload)


def _canonical_digest(value: Any) -> str:
    serialized = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(serialized.encode("utf-8")).hexdigest()


def _text_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


__all__ = ["OfflineTelemetryParser", "ParsedTelemetry"]
