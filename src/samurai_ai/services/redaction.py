"""Structured redaction with schema-aware keys and bounded nested JSON decoding."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from samurai_ai.domain.evidence import EvidenceRef
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.reports import (
    ReportAsset,
    ReportChain,
    ReportCleanup,
    ReportDocument,
    ReportFact,
    ReportObservation,
    ReportReplayStep,
    ReportUnresolved,
)
from samurai_ai.domain.web import RequestTemplate, RequestTemplateRecord

_SCHEMA_KEYS = frozenset(
    key
    for model in (
        ReportAsset,
        ReportChain,
        ReportCleanup,
        ReportDocument,
        ReportFact,
        ReportObservation,
        ReportReplayStep,
        ReportUnresolved,
        EvidenceRef,
        RequestTemplate,
        RequestTemplateRecord,
    )
    for key in model.model_fields
)
_MAX_JSON_DEPTH = 8
_MAX_CONTAINER_DEPTH = 64
_MAX_NODES = 262_144
_MAX_SPANS = 2_097_152
_JSON_DECODER = json.JSONDecoder()
_FREEFORM_KEYS = frozenset(
    {
        "data", "metadata", "payload", "parameters", "plan",
        "request_body", "response_body", "body",
    }
)
#: schema keys whose values are harness-generated constrained strings (enums,
#: IDs, digests, timestamps). They are never free prose: substring redaction
#: would corrupt the document rather than protect a secret.
_CONSTRAINED_VALUE_KEYS = frozenset(
    {
        "kind", "status", "state", "mode", "role", "external_outcome",
        "failure_class", "proof_status", "derivation", "event_type",
        "parser_version", "tool_version", "template_version",
        "finding_version", "evidence_version", "revision",
        "sha256", "template_sha256", "artifact_sha256", "traffic_sha256",
        "source_sha256", "source_digest", "document_sha256",
        "evidence_fingerprint", "scope_fingerprint", "redaction_fingerprint",
        "manifest_sha256", "plan_fingerprint", "replayable", "reportable",
        "actor", "signoff_actor", "signoff_id", "created_by",
        "local_staging", "target_rollback", "schema_version",
        "reason", "id", "run_id", "finding_id", "document_id", "report_id",
        "operation_id", "tool_id", "session_id", "template_id",
        "source_id", "related_ids", "artifact_ids",
        "traffic_ids", "evidence_ids", "finding_ids", "signoff_ids",
    }
)
_TEMPORAL_KEYS = frozenset(
    {
        "created_at", "updated_at", "started_at", "finished_at", "timestamp",
        "window_start", "window_end", "collected_at",
    }
)
#: structural provenance fields whose values are IDs/digests/paths, not prose
_STRUCTURAL_PROVENANCE_KEYS = frozenset(
    {
        "id", "evidence_ids", "artifact_ids", "traffic_ids", "related_ids",
        "finding_ids", "signoff_ids", "path", "sha256", "run_id",
        "source_run_id", "finding_id", "document_id", "operation_id",
        "report_id", "tool_id", "session_id", "template_id", "source_id",
    }
)
_SENSITIVE_KEY_SHAPE = re.compile(
    r"[{\"]\s*[a-zA-Z_][a-zA-Z0-9_-]{0,63}\s*\"\s*:"
)
_SENSITIVE_KEY_NAME = re.compile(
    r"(?i)(?:password|passwd|secret|token|credentials?|private[_-]?key|"
    r"api[_-]?key|apikey|csrf|session[_-]?key|authorization|proxy-authorization|"
    r"cookie|set-cookie)"
)
_SENSITIVE_QUOTED_KEY = re.compile(
    r"[\"']\s*([a-zA-Z_][a-zA-Z0-9_-]{0,63})\s*[\"']\s*:"
)


def _decode_plain_escapes(value: str) -> str:
    normalized = value
    for _ in range(8):
        updated = normalized.replace("\\\\", "\\")
        updated = re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda match: chr(int(match.group(1), 16)),
            updated,
        ).replace("\\/", "/")
        if updated == normalized:
            break
        normalized = updated
    residual = normalized.replace("\\\\", "\\")
    residual = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda match: chr(int(match.group(1), 16)),
        residual,
    ).replace("\\/", "/")
    if residual != normalized:
        raise ValueError("plain JSON escapes exceed the bounded decoding depth")
    return normalized


def _decode_variants(value: str) -> tuple[str, ...]:
    """Bounded escape-decoded views; the original prose is never rewritten."""
    variants = [value]
    current = value
    for _ in range(8):
        updated = current.replace("\\\\", "\\")
        updated = re.sub(
            r"\\u([0-9a-fA-F]{4})",
            lambda match: chr(int(match.group(1), 16)),
            updated,
        ).replace("\\/", "/")
        if updated == current:
            break
        variants.append(updated)
        current = updated
    residual = current.replace("\\\\", "\\")
    residual = re.sub(
        r"\\u([0-9a-fA-F]{4})",
        lambda match: chr(int(match.group(1), 16)),
        residual,
    ).replace("\\/", "/")
    if residual != current:
        raise ValueError("plain JSON escapes exceed the bounded decoding depth")
    return tuple(variants)


def _looks_like_json(value: str) -> bool:
    return value.strip().startswith(("{", "[", '"'))


def _fragment_is_malformed_json(fragment: str) -> bool:
    """A truncated JSON object carrying a quoted key, not benign brackets."""
    return bool(re.match(r'\{\s*"', fragment))


def _has_sensitive_json_key(fragment: str) -> bool:
    """Sensitive key *shape* (quoted name + colon), never a prose substring."""
    return any(
        _SENSITIVE_KEY_NAME.search(match.group(1))
        for match in _SENSITIVE_QUOTED_KEY.finditer(fragment)
    )


def _decode_json_spans(value: str, depth: int = 0, span_limit: int = 32) -> str:
    if depth > _MAX_JSON_DEPTH or re.search(r"\\{16,}", value):
        raise ValueError("nested JSON evidence exceeds the bounded escaping depth")
    stripped = value.strip()
    if _looks_like_json(stripped):
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            pass
        else:
            return json.dumps(
                _normalize_decoded_json(decoded, depth),
                ensure_ascii=False,
                separators=(",", ":"),
            )
    output: list[str] = []
    cursor = 0
    spans = 0
    while cursor < len(value):
        starts = [
            index
            for index in (value.find("{", cursor), value.find("[", cursor))
            if index >= 0
        ]
        if not starts:
            output.append(_decode_plain_escapes(value[cursor:]))
            break
        start = min(starts)
        output.append(_decode_plain_escapes(value[cursor:start]))
        try:
            # raw_decode returns an ABSOLUTE end index when given a start.
            decoded, end = _JSON_DECODER.raw_decode(value, start)
        except json.JSONDecodeError:
            fragment = value[start : start + 4096]
            # Fail closed only on JSON-object-shaped truncated spans; benign
            # prose with brackets and escapes keeps its original bytes.
            if re.match(r'\{\s*"', fragment) and re.search(
                r"\\(?:u[0-9a-fA-F]{4}|/)", fragment
            ):
                raise ValueError("malformed embedded JSON evidence") from None
            output.append(_decode_plain_escapes(value[start]))
            cursor = start + 1
            continue
        normalized = _normalize_decoded_json(decoded, depth)
        output.append(json.dumps(normalized, ensure_ascii=False, separators=(",", ":")))
        cursor = end
        spans += 1
        if spans > span_limit:
            raise ValueError("embedded JSON evidence exceeds the span limit")
    if spans:
        return "".join(output)
    if re.match(r'\s*\{\s*"', value) and re.search(
        r"\\(?:u[0-9a-fA-F]{4}|/)", value
    ):
        raise ValueError("embedded JSON evidence cannot be decoded safely")
    return _decode_plain_escapes(value)


def _normalize_decoded_json(value: Any, depth: int, budget: list[int] | None = None) -> Any:
    if budget is None:
        budget = [_MAX_NODES]
    budget[0] -= 1
    if budget[0] < 0:
        raise ValueError("JSON evidence exceeds the structural node limit")
    if depth > _MAX_CONTAINER_DEPTH:
        raise ValueError("JSON evidence exceeds the structural depth limit")
    if isinstance(value, str):
        return (
            _decode_json_spans(value, depth + 1)
            if _looks_like_json(value)
            else _decode_plain_escapes(value)
        )
    if isinstance(value, list):
        return [_normalize_decoded_json(item, depth + 1, budget) for item in value]
    if isinstance(value, dict):
        return {
            key: _normalize_decoded_json(item, depth + 1, budget)
            for key, item in value.items()
        }
    return value


def _redact_embedded_json(
    value: str,
    redactor: SecretRedactor,
    *,
    redact_keys: bool,
    exact_keys: bool,
    schema_keys: bool,
    depth: int,
) -> str:
    # Spans are found on the ORIGINAL text: redacting an embedded literal
    # (`true`, `null`, a number) textually would break the JSON syntax, so a
    # span is parsed first and only then redacted structurally.
    variants = _decode_variants(value)
    if any(character in "{}[]" for item in redactor._values for character in item):
        # A secret containing brackets opens/closes a span that is not JSON:
        # mask it textually first so the span loop cannot split it.
        value = redactor.redact(value).text
        variants = _decode_variants(value)
    if any(redactor.is_registered_secret(item) for item in variants):
        # The whole value IS the secret: a quote inside it would otherwise
        # split the span and never match.
        return SecretRedactor.PLACEHOLDER
    carried = any(
        redactor.contains_registered_secret(item, ignore_case=True)
        for item in variants
    )
    output: list[str] = []
    cursor = 0
    spans = 0
    while cursor < len(value):
        starts = [
            index
            for index in (
                value.find("{", cursor),
                value.find("[", cursor),
            )
            if index >= 0
        ]
        if not starts:
            output.append(redactor.redact(value[cursor:]).text)
            break
        start = min(starts)
        output.append(redactor.redact(value[cursor:start]).text)
        try:
            decoded, end = _JSON_DECODER.raw_decode(value, start)
        except json.JSONDecodeError:
            # Bound the fail-closed inspection window; a truncated span never
            # rescans the remaining megabyte.
            fragment = value[start : start + 4096]
            undecodable = re.search(r"\\(?:u[0-9a-fA-F]{4}|/)", fragment) and any(
                character in fragment for character in "{}[]\""
            )
            if carried and undecodable:
                # Residual escapes plus a known secret: the text redaction is
                # not guaranteed to reach the escaped form.
                raise ValueError("malformed embedded JSON evidence") from None
            if undecodable and re.match(r'\{\s*"', fragment):
                # Truncated JSON object with residual escapes cannot be
                # guaranteed redaction-safe even without a registered secret.
                raise ValueError("malformed embedded JSON evidence") from None
            if not carried and _fragment_is_malformed_json(fragment) and (
                _has_sensitive_json_key(fragment)
            ):
                raise ValueError("malformed embedded JSON evidence") from None
            output.append(redactor.redact(value[start]).text)
            cursor = start + 1
            continue
        nested = redact_json_value(
            decoded,
            redactor,
            redact_keys=redact_keys,
            exact_keys=exact_keys,
            schema_keys=schema_keys,
            _depth=depth + 1,
        )
        rendered = json.dumps(nested, ensure_ascii=False, separators=(",", ":"))
        if SecretRedactor.PLACEHOLDER not in rendered:
            # Nothing sensitive inside: preserve the original bytes verbatim.
            output.append(value[start:end])
        else:
            output.append(rendered)
        cursor = end
        spans += 1
        if spans > _MAX_SPANS:
            raise ValueError("embedded JSON evidence exceeds the span limit")
    result = "".join(output)
    if SecretRedactor.PLACEHOLDER in result or result != value:
        return result
    if _has_sensitive_json_key(value):
        raise ValueError("embedded JSON evidence cannot be safely redacted")
    return result


def normalized_json_text(value: str, *, spans: int = 32_768) -> str:
    """Decode direct and prose-embedded JSON for scope/digest inspection."""
    return _decode_json_spans(value, span_limit=spans)


def redact_json_value(
    value: Any,
    redactor: SecretRedactor,
    *,
    redact_keys: bool = True,
    exact_keys: bool = False,
    schema_keys: bool = False,
    _depth: int = 0,
    _budget: list[int] | None = None,
) -> Any:
    if _budget is None:
        _budget = [_MAX_NODES]
    _budget[0] -= 1
    if _budget[0] < 0:
        raise ValueError("JSON evidence exceeds the structural node limit")
    if isinstance(value, str):
        if re.search(r"\\{16,}", value):
            raise ValueError("nested JSON evidence exceeds the bounded escaping depth")
        if _depth >= _MAX_CONTAINER_DEPTH:
            raise ValueError("JSON evidence exceeds the structural depth limit")
        stripped = value.strip()
        if not stripped.startswith(("{", "[", '"')):
            return _redact_embedded_json(
                value,
                redactor,
                redact_keys=redact_keys,
                exact_keys=exact_keys,
                schema_keys=schema_keys,
                depth=_depth,
            )
        if _depth >= _MAX_CONTAINER_DEPTH:
            raise ValueError("nested JSON redaction exceeds the decoding-depth limit")
        try:
            decoded = json.loads(stripped)
        except json.JSONDecodeError:
            return _redact_embedded_json(
                value,
                redactor,
                redact_keys=redact_keys,
                exact_keys=exact_keys,
                schema_keys=schema_keys,
                depth=_depth,
            )
        nested = redact_json_value(
            decoded,
            redactor,
            redact_keys=redact_keys,
            exact_keys=exact_keys,
            schema_keys=schema_keys,
            _depth=_depth + 1,
            _budget=_budget,
        )
        return json.dumps(nested, ensure_ascii=False, separators=(",", ":"))
    if isinstance(value, list):
        if _depth >= _MAX_CONTAINER_DEPTH:
            raise ValueError("JSON evidence exceeds the structural depth limit")
        return [
            redact_json_value(
                item,
                redactor,
                redact_keys=redact_keys,
                exact_keys=exact_keys,
                schema_keys=schema_keys,
                _depth=_depth + 1,
                _budget=_budget,
            )
            for item in value
        ]
    if isinstance(value, dict):
        if _depth >= _MAX_CONTAINER_DEPTH:
            raise ValueError("JSON evidence exceeds the structural depth limit")
        result: dict[str, Any] = {}
        sensitive_values: dict[str, str] = {}
        for key, item in value.items():
            raw_name = str(key)
            if raw_name in _TEMPORAL_KEYS and isinstance(item, str):
                try:
                    datetime.fromisoformat(item.replace("Z", "+00:00"))
                except ValueError:
                    pass
                else:
                    result[raw_name] = (
                        item
                        if redactor.redact(item).text == item
                        else "1970-01-01T00:00:00+00:00"
                    )
                    continue
            if redactor.is_sensitive_key(raw_name):
                # Distinct sensitive source keys collapse onto the placeholder
                # by design; this is lossy redaction, not a data collision.
                # Only a collision with a *non-sensitive* key that already
                # produced the same output key is an error.
                name = raw_name if schema_keys else SecretRedactor.PLACEHOLDER
                if name in result and name not in sensitive_values:
                    raise ValueError("redaction produced a colliding freeform key")
                sensitive_values.setdefault(name, raw_name)
                result[name] = SecretRedactor.PLACEHOLDER
                continue
            name = raw_name
            if redact_keys:
                if schema_keys and raw_name in _SCHEMA_KEYS:
                    name = raw_name
                else:
                    name = (
                        redactor.redact_key(raw_name)
                        if exact_keys or schema_keys
                        else redactor.redact(raw_name).text
                    )
            if name in result and result[name] != item:
                raise ValueError("redaction produced a colliding freeform key")
            if schema_keys and (
                raw_name in _CONSTRAINED_VALUE_KEYS
                or raw_name in _STRUCTURAL_PROVENANCE_KEYS
            ):
                # Typed positions: harness-generated values (enums, typed
                # flags, versions, digests, IDs) pass through untouched, so a
                # short secret cannot corrupt an enum member. Freeform JSON
                # evidence has no schema contract, so its values are redacted
                # like prose (and the gate scans them fully).
                result[name] = item
                continue
            result[name] = redact_json_value(
                item,
                redactor,
                redact_keys=redact_keys,
                exact_keys=exact_keys,
                schema_keys=schema_keys and raw_name not in _FREEFORM_KEYS,
                _depth=_depth + 1,
                _budget=_budget,
            )
        return result
    if value is None or isinstance(value, bool):
        # JSON literals carry no substring: replacing them would break typed
        # fields (a datetime|null field must stay null).
        return value
    redacted_scalar = redactor.redact(json.dumps(value)).text
    if redacted_scalar != json.dumps(value):
        return SecretRedactor.PLACEHOLDER
    return value


def is_schema_key(value: str) -> bool:
    return value in _SCHEMA_KEYS


def normalize_plain_escapes(value: str) -> str:
    return _decode_plain_escapes(value)


__all__ = ["is_schema_key", "normalize_plain_escapes", "redact_json_value"]
