"""Typed, deterministic parameter-fuzzing campaigns and response clusters."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.execution import ExternalOutcome, FailureClass

FUZZER_VERSION = "api-fuzz-v1"
_NAME = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")


class ParameterLocation(StrEnum):
    QUERY = "query"
    PATH = "path"
    HEADER = "header"
    BODY = "body"
    GRAPHQL_VARIABLE = "graphql-variable"


class SeedClass(StrEnum):
    BENIGN = "benign"
    BOUNDARY = "boundary"
    TYPE = "type"
    FORMAT = "format"
    INJECTION = "injection"
    TRAVERSAL = "traversal"


class FuzzParameter(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, max_length=128, pattern=_NAME.pattern)
    location: ParameterLocation
    schema_type: str = Field(default="string", pattern=r"^(string|integer|number|boolean)$")
    original_value: str = Field(default="", max_length=4096)
    pointer: str = Field(default="", max_length=256)
    path_template: str = Field(default="", max_length=2048)
    provenance: tuple[str, ...] = Field(default=(), max_length=8)

    @property
    def key(self) -> str:
        return f"{self.location.value}:{self.pointer or self.name}"


class FuzzSeed(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=80)
    parameter_key: str = Field(min_length=1, max_length=256)
    value: str = Field(max_length=512)
    seed_class: SeedClass
    provenance: tuple[str, ...] = Field(min_length=1, max_length=8)

    def json_value(self, schema_type: str) -> Any:
        if self.seed_class is SeedClass.TYPE:
            return self.value
        if schema_type == "integer":
            try:
                return int(self.value)
            except ValueError:
                return self.value
        if schema_type == "number":
            try:
                return float(self.value)
            except ValueError:
                return self.value
        if schema_type == "boolean" and self.value.casefold() in ("true", "false"):
            return self.value.casefold() == "true"
        return self.value


class CampaignLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_requests: int = Field(default=32, ge=3, le=128)
    max_per_endpoint: int = Field(default=16, ge=3, le=64)
    max_seconds: float = Field(default=120.0, gt=0, le=900)
    max_corpus_per_parameter: int = Field(default=8, ge=3, le=16)
    initial_seeds_per_parameter: int = Field(default=3, ge=1, le=4)
    max_redirects: int = Field(default=3, ge=0, le=5)
    min_interval_seconds: float = Field(default=0.05, ge=0, le=5)


class CampaignStatus(StrEnum):
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    INCONCLUSIVE = "inconclusive"
    BLOCKED = "blocked"
    EXHAUSTED = "exhausted"


class RequestStatus(StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    SETTLED = "settled"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


class RequestRole(StrEnum):
    BASELINE = "baseline"
    SOFT_404_CONTROL = "soft-404-control"
    PROBE = "probe"


class FuzzCampaign(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"fzc_{uuid4().hex[:16]}")
    operation_id: str
    session_id: str
    auth_context: str
    identity_id: str = Field(default="", max_length=64)
    authentication_fingerprint: str = Field(default="", max_length=64)
    source_template_id: str
    source_template_version: int = Field(default=1, ge=1)
    target_asset: str = Field(min_length=1, max_length=2048)
    method: str = Field(pattern=r"^(GET|HEAD|POST)$")
    source_headers: dict[str, str] = Field(default_factory=dict, max_length=32)
    source_body: str = Field(default="", max_length=65536)
    parameters: tuple[FuzzParameter, ...] = Field(max_length=64)
    corpus: tuple[FuzzSeed, ...] = Field(default=(), max_length=1024)
    limits: CampaignLimits = CampaignLimits()
    allow_state_changing: bool = False
    status: CampaignStatus = CampaignStatus.READY
    stop_reason: str = Field(default="", max_length=300)
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    last_attempt_at: datetime | None = None


class FuzzRequest(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"fzr_{uuid4().hex[:16]}")
    campaign_id: str
    operation_id: str
    ordinal: int = Field(ge=0)
    role: RequestRole
    parameter_key: str = ""
    seed_id: str = ""
    seed_class: SeedClass | None = None
    seed_provenance: tuple[str, ...] = ()
    method: str = Field(pattern=r"^(GET|HEAD|POST)$")
    url: str = Field(min_length=1, max_length=2048)
    headers: dict[str, str] = Field(default_factory=dict, max_length=32)
    body: str = Field(default="", max_length=65536)
    fingerprint: str = Field(min_length=64, max_length=64)
    status: RequestStatus = RequestStatus.PENDING
    run_id: str | None = None
    traffic_id: str | None = None
    request_template_id: str | None = None
    request_template_version: int | None = Field(default=None, ge=1)
    response_status: int | None = None
    response_cluster: ResponseCluster | None = None
    candidate_reason: str = Field(default="", max_length=300)
    latency_ms: float = Field(default=0.0, ge=0)
    failure_class: FailureClass | None = None
    external_outcome: ExternalOutcome = ExternalOutcome.NOT_ATTEMPTED
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class ResponseCluster(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: int = Field(ge=0, le=999)
    size_bucket: int = Field(ge=0)
    latency_bucket: int = Field(ge=0)
    structure_hash: str = Field(min_length=64, max_length=64)
    content_hash: str = Field(min_length=64, max_length=64)

    @property
    def fingerprint(self) -> str:
        return stable_fingerprint(
            self.status,
            self.size_bucket,
            self.latency_bucket,
            self.structure_hash,
            self.content_hash,
        )


FuzzRequest.model_rebuild()


class BaselineProfile(BaseModel):
    model_config = ConfigDict(frozen=True)

    cluster: ResponseCluster
    stable: bool
    volatile: bool
    timing_stable: bool
    volatile_json_paths: tuple[str, ...] = ()
    normalized_body: str = Field(default="", max_length=65536)


class FuzzCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"fzx_{uuid4().hex[:16]}")
    campaign_id: str
    request_id: str
    parameter_key: str
    seed_class: SeedClass
    cluster: ResponseCluster
    reason: str = Field(min_length=1, max_length=300)
    target_asset: str = Field(min_length=1, max_length=2048)
    session_id: str
    auth_context: str
    request_template_id: str
    request_template_version: int = Field(ge=1)
    control_template_id: str
    control_template_version: int = Field(ge=1)
    source_run_id: str
    reproduction_traffic_id: str
    control_traffic_id: str


class FuzzCampaignResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    campaign_id: str
    status: CampaignStatus
    requests_executed: int = Field(ge=0)
    pending: int = Field(ge=0)
    settled: int = Field(ge=0)
    unknown: int = Field(ge=0)
    blocked: int = Field(ge=0)
    candidates: tuple[FuzzCandidate, ...] = ()
    stop_reason: str = ""


def stable_fingerprint(*parts: object) -> str:
    raw = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def request_fingerprint(
    *,
    campaign_id: str,
    role: RequestRole,
    parameter_key: str,
    seed_id: str,
    method: str,
    url: str,
    headers: dict[str, str],
    body: str,
) -> str:
    normalized_headers = sorted((name.casefold(), value) for name, value in headers.items())
    return stable_fingerprint(
        FUZZER_VERSION,
        campaign_id,
        role.value,
        parameter_key,
        seed_id,
        method,
        url,
        normalized_headers,
        body,
    )


def response_cluster(status: int, normalized_body: str, latency_ms: float) -> ResponseCluster:
    structure = _structure(normalized_body)
    return ResponseCluster(
        status=status,
        size_bucket=_bucket(len(normalized_body), (0, 32, 128, 512, 2048, 8192, 32768)),
        latency_bucket=_bucket(latency_ms, (0, 100, 250, 500, 1000, 2500, 5000, 10000)),
        structure_hash=hashlib.sha256(structure.encode()).hexdigest(),
        content_hash=hashlib.sha256(normalized_body.encode()).hexdigest(),
    )


def builtin_corpus(
    parameters: tuple[FuzzParameter, ...],
    *,
    custom_values: tuple[str, ...] = (),
    custom_provenance: str = "operator-inline-v1",
    max_per_parameter: int = 8,
) -> tuple[FuzzSeed, ...]:
    seeds: list[FuzzSeed] = []
    for parameter in parameters:
        values: list[tuple[str, SeedClass, str]] = [
            ("samurai-canary", SeedClass.BENIGN, "builtin:benign-v1"),
            (
                "0" if parameter.schema_type in ("integer", "number") else "",
                SeedClass.BOUNDARY,
                "builtin:boundary-v1",
            ),
            ("' OR '1'='1", SeedClass.INJECTION, "builtin:non-destructive-canary-v1"),
            ("../samurai-canary", SeedClass.TRAVERSAL, "builtin:traversal-canary-v1"),
            ("{{7*7}}", SeedClass.FORMAT, "builtin:format-canary-v1"),
            ("A" * 128, SeedClass.BOUNDARY, "builtin:length-v1"),
        ]
        if parameter.schema_type in ("integer", "number", "boolean"):
            values.append(("not-a-typed-value", SeedClass.TYPE, "builtin:type-v1"))
        values.extend((value, SeedClass.FORMAT, custom_provenance) for value in custom_values)
        for index, (value, seed_class, provenance) in enumerate(values[:max_per_parameter]):
            seed_id = f"seed_{stable_fingerprint(parameter.key, index, value, seed_class)[:16]}"
            seeds.append(
                FuzzSeed(
                    id=seed_id,
                    parameter_key=parameter.key,
                    value=value,
                    seed_class=seed_class,
                    provenance=(provenance, *parameter.provenance),
                )
            )
    return tuple(seeds)


def _bucket(value: float, boundaries: tuple[int, ...]) -> int:
    for index, boundary in enumerate(boundaries):
        if value <= boundary:
            return index
    return len(boundaries)


def _structure(body: str) -> str:
    try:
        value = json.loads(body)
    except json.JSONDecodeError:
        return "html" if body.lstrip().startswith("<") else "text"
    return json.dumps(_json_structure(value), sort_keys=True, separators=(",", ":"))


def _json_structure(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _json_structure(item) for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [_json_structure(item) for item in value[:3]]
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, (int, float)):
        return "number"
    return "string"


__all__ = [
    "FUZZER_VERSION",
    "BaselineProfile",
    "CampaignLimits",
    "CampaignStatus",
    "FuzzCampaign",
    "FuzzCampaignResult",
    "FuzzCandidate",
    "FuzzParameter",
    "FuzzRequest",
    "FuzzSeed",
    "ParameterLocation",
    "RequestRole",
    "RequestStatus",
    "ResponseCluster",
    "SeedClass",
    "builtin_corpus",
    "request_fingerprint",
    "response_cluster",
    "stable_fingerprint",
]
