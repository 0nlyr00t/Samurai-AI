"""Deterministic action scoring, semantic call identity and hypothesis budgets."""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from enum import StrEnum
from typing import Any, Literal, cast
from urllib.parse import urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.permission import command_signature

SCHEDULER_FORMULA_VERSION = "ev-ordinal-v1"


class SchedulerMode(StrEnum):
    """Shadow keeps legacy dispatch order; ranked only reorders existing ready intents."""

    SHADOW = "shadow"
    RANKED = "ranked"
#: Cosmetic controls do not make a semantically new security attempt.
_COSMETIC_KEYS = frozenset(
    {
        "timeout",
        "timeout_seconds",
        "max_time",
        "retries",
        "retry",
        "output",
        "output_path",
        "format",
        "verbose",
        "no_color",
        "threads",
        "rate",
    }
)
_TARGET_KEYS = ("targets", "target", "host", "url", "path", "port", "asset")
_AUTH_KEYS = ("session_id", "auth_context", "identity_id", "role", "account")
_TECHNIQUE_KEYS = ("technique", "template_id", "template", "matcher", "action")
_PAYLOAD_KEYS = ("payload", "payloads", "wordlist", "data", "body", "command", "text")
_REFERENCE_KEYS = (
    "request_id",
    "finding_id",
    "source_artifact_id",
    "build_artifact_id",
    "analysis_artifact_id",
)
_WORD = re.compile(r"[a-zа-я0-9]{5,}")


def _digest(value: object) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()[:20]


def _canonical_target(value: object) -> str:
    if isinstance(value, list | tuple):
        return ",".join(sorted(_canonical_target(item) for item in value))
    text = str(value or "").strip()
    if not text:
        return ""
    if "://" in text:
        try:
            parsed = urlsplit(text)
            host = (parsed.hostname or "").lower().rstrip(".")
            if not host or parsed.username or parsed.password:
                return text.lower()
            port = parsed.port
            default = (parsed.scheme.lower() == "http" and port == 80) or (
                parsed.scheme.lower() == "https" and port == 443
            )
            netloc = host if port is None or default else f"{host}:{port}"
            return urlunsplit((parsed.scheme.lower(), netloc, parsed.path or "/", parsed.query, ""))
        except ValueError:
            return text.lower()
    return text.lower().rstrip(".")


class SemanticAction(BaseModel):
    """Security-relevant identity; raw parameters and targets stay out of events."""

    model_config = ConfigDict(frozen=True)

    tool_id: str
    target_hash: str
    technique: str
    auth_context_hash: str
    payload_class: str
    payload_hash: str = ""
    parameter_hash: str = ""
    parameter_keys: tuple[str, ...] = ()
    fingerprint: str

    @property
    def journal_view(self) -> dict[str, str | tuple[str, ...]]:
        return {
            "fingerprint": self.fingerprint,
            "tool_id": self.tool_id,
            "target_hash": self.target_hash,
            "technique": self.technique[:120],
            "auth_context_hash": self.auth_context_hash,
            "payload_class": self.payload_class,
            "payload_hash": self.payload_hash,
            "parameter_hash": self.parameter_hash,
            "parameter_keys": self.parameter_keys,
        }


def semantic_action(tool_id: str, params: dict[str, Any]) -> SemanticAction:
    relevant = {
        key: value
        for key, value in params.items()
        if key not in _COSMETIC_KEYS and not key.startswith("_")
    }
    targets = {key: _canonical_target(relevant[key]) for key in _TARGET_KEYS if key in relevant}
    if tool_id == "shell.exec" and isinstance(relevant.get("command"), str):
        targets["command_site"] = command_signature(relevant["command"])
    auth = {
        key: (
            "secret-ref"
            if isinstance(relevant[key], str) and "{{secret:" in relevant[key]
            else relevant[key]
        )
        for key in _AUTH_KEYS
        if key in relevant
    }
    technique = next(
        (
            str(relevant[key]).strip().lower()[:120]
            for key in _TECHNIQUE_KEYS
            if key in relevant and str(relevant[key]).strip()
        ),
        tool_id,
    )
    payload_keys = tuple(key for key in _PAYLOAD_KEYS if key in relevant)
    payload_class = "+".join(payload_keys) or "none"
    payload_values = {
        key: (
            command_signature(relevant[key])
            if key == "command"
            and tool_id == "shell.exec"
            and isinstance(relevant[key], str)
            else relevant[key]
        )
        for key in payload_keys
    }
    payload_hash = _digest(payload_values) if payload_values else "none"
    parameter_keys = tuple(sorted(relevant))
    parameter_hash = _digest(relevant)
    references = {key: relevant[key] for key in _REFERENCE_KEYS if key in relevant}
    material = {
        "tool_id": tool_id,
        "targets": targets,
        "references": references,
        "technique": technique,
        "auth": auth,
        "payload_class": payload_class,
        "payload_hash": payload_hash,
        "parameter_keys": parameter_keys,
    }
    return SemanticAction(
        tool_id=tool_id,
        target_hash=_digest(targets),
        technique=technique,
        auth_context_hash=_digest(auth),
        payload_class=payload_class,
        payload_hash=payload_hash,
        parameter_hash=parameter_hash,
        parameter_keys=parameter_keys,
        fingerprint=_digest(material),
    )


def semantic_repeat_kind(previous: SemanticAction, current: SemanticAction) -> str:
    """Classify a repeated call without ever exposing raw payload values."""
    if previous.fingerprint == current.fingerprint:
        if previous.parameter_hash == current.parameter_hash:
            return "exact_repeat"
        return "cosmetic_retry"
    if (
        previous.tool_id == current.tool_id
        and previous.target_hash == current.target_hash
        and previous.technique == current.technique
        and previous.auth_context_hash == current.auth_context_hash
        and previous.payload_hash != current.payload_hash
    ):
        return "same_site_different_payload"
    return "new"


class ScheduledJob(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    operation_id: str
    read_only: bool = False
    execution_mode: Literal["parallel", "sequential"] = "sequential"
    risk: RiskClass = RiskClass.R1
    resource_keys: tuple[str, ...] = ()
    dependencies: tuple[str, ...] = ()

    @property
    def parallel_safe(self) -> bool:
        return (
            self.read_only
            and self.execution_mode == "parallel"
            and self.risk in {RiskClass.R0, RiskClass.R1}
        )


class ScheduleBatch(BaseModel):
    model_config = ConfigDict(frozen=True)

    job_ids: tuple[str, ...]
    barrier: bool = False


class SchedulePlan(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    batches: tuple[ScheduleBatch, ...]


class HypothesisBudget(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_attempts: int = Field(default=8, ge=1, le=1000)
    max_seconds: float = Field(default=900.0, gt=0.0, le=86400.0)
    review_seconds: float = Field(default=300.0, gt=0.0, le=86400.0)
    idle_seconds: float | None = Field(default=None, gt=0.0, le=86400.0)
    max_extensions: int = Field(default=1, ge=0, le=100)
    max_cost_units: float = Field(default=20.0, gt=0.0, le=10000.0)
    max_requests: int = Field(default=8, ge=1, le=1000)
    stop_condition: str = Field(default="Replan after budget exhaustion.", max_length=500)

    @classmethod
    def from_payload(cls, payload: dict[str, object]) -> HypothesisBudget:
        default_attempts = payload.get("default_budget", 8)
        try:
            attempts = max(1, min(1000, int(cast(Any, default_attempts))))
        except (TypeError, ValueError):
            attempts = 8
        nested = payload.get("budget")
        if isinstance(nested, dict):
            return cls.model_validate(nested)
        values: dict[str, object] = {
            "max_attempts": payload.get("max_attempts", attempts),
            "max_seconds": payload.get("max_seconds", 900.0),
            "review_seconds": payload.get("review_seconds", 300.0),
            "idle_seconds": payload.get("idle_seconds"),
            "max_extensions": payload.get("max_extensions", 1),
            "max_cost_units": payload.get("max_cost_units", 20.0),
            "max_requests": payload.get("max_requests", attempts),
            "stop_condition": payload.get("stop_condition", "Replan after budget exhaustion."),
        }
        return cls.model_validate(values)


class BudgetUsage(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempts: int = Field(ge=0)
    elapsed_seconds: float = Field(ge=0.0)
    cost_units: float = Field(ge=0.0)
    requests: int = Field(ge=0)
    exhausted_reasons: tuple[str, ...] = ()

    @property
    def exhausted(self) -> bool:
        return bool(self.exhausted_reasons)


class ScoreComponents(BaseModel):
    """Transparent ordinal units; these are not calibrated probabilities."""

    model_config = ConfigDict(frozen=True)

    impact: float
    information_gain: float
    model_cost: float = Field(ge=0.0)
    tool_cost: float = Field(ge=0.0)
    time_cost: float = Field(ge=0.0)
    risk: float = Field(ge=0.0)
    repetition_penalty: float = Field(ge=0.0)
    staleness_penalty: float = Field(ge=0.0)
    total: float

    @classmethod
    def calculate(
        cls,
        *,
        impact: float,
        information_gain: float,
        model_cost: float,
        tool_cost: float,
        time_cost: float,
        risk: float,
        repetition_penalty: float,
        staleness_penalty: float,
    ) -> ScoreComponents:
        values = (
            impact,
            information_gain,
            model_cost,
            tool_cost,
            time_cost,
            risk,
            repetition_penalty,
            staleness_penalty,
        )
        if not all(math.isfinite(value) for value in values):
            raise ValueError("scheduler scores must be finite")
        total = (
            impact
            + information_gain
            - model_cost
            - tool_cost
            - time_cost
            - risk
            - repetition_penalty
            - staleness_penalty
        )
        return cls(
            impact=round(impact, 4),
            information_gain=round(information_gain, 4),
            model_cost=round(model_cost, 4),
            tool_cost=round(tool_cost, 4),
            time_cost=round(time_cost, 4),
            risk=round(risk, 4),
            repetition_penalty=round(repetition_penalty, 4),
            staleness_penalty=round(staleness_penalty, 4),
            total=round(total, 4),
        )


class SchedulerMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    decisions: int = Field(ge=0)
    recommendation_divergences: int = Field(ge=0)
    measured_regret: int = Field(ge=0)
    mean_regret: float | None = Field(default=None, ge=0.0)
    max_regret: float | None = Field(default=None, ge=0.0)
    semantic_repeat_events: int = Field(ge=0)
    budget_exhausted_events: int = Field(ge=0)
    shadow_errors: int = Field(ge=0)


class RankedAction(BaseModel):
    model_config = ConfigDict(frozen=True)

    candidate_id: str
    intent_id: str
    coverage_id: str = ""
    score: ScoreComponents
    eligible: bool
    reasons: tuple[str, ...]
    provenance_ids: tuple[str, ...] = ()
    formula_version: str = SCHEDULER_FORMULA_VERSION


class ScheduleSnapshot(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    formula_version: str = SCHEDULER_FORMULA_VERSION
    actions: tuple[RankedAction, ...] = ()

    @property
    def recommended(self) -> RankedAction | None:
        return next((action for action in self.actions if action.eligible), None)

    def get(self, intent_id: str) -> RankedAction | None:
        return next((action for action in self.actions if action.intent_id == intent_id), None)


def legacy_hypothesis_score(title: str, facts: list[str]) -> float:
    """Compatibility score for old fixtures; not an efficacy probability."""
    lowered = title.lower()
    priors = (
        (0.85, ("ssti", "rce", "sql", "injec", "инъекц", "forg", "поддел", "auth bypass", "обход")),
        (0.65, ("upload", "загрузк", "traversal", "idor", "template", "ssrf", "xxe", "deserial")),
        (0.45, ("default", "дефолт", "weak", "brute", "брут", "spray", "перебор")),
        (0.25, ("misconfig", "конфиг", "exposure", "утечк", "leak", "debug")),
    )
    prior = next((score for score, markers in priors if any(m in lowered for m in markers)), 0.15)
    words = set(_WORD.findall(lowered))
    boost = sum(0.1 for fact in facts if words & set(_WORD.findall(fact.lower())))
    return min(0.99, prior + min(boost, 0.5))


def ordinal_impact(title: str) -> float:
    return round(legacy_hypothesis_score(title, []) * 4.0, 4)


def risk_units(risk: RiskClass) -> float:
    units = {
        RiskClass.R0: 0.0,
        RiskClass.R1: 0.2,
        RiskClass.R2: 0.5,
        RiskClass.R3: 1.0,
        RiskClass.R4: 2.0,
    }
    return units[risk]


def resource_key(kind: str, value: str) -> str:
    if kind not in {"target", "tool", "session", "asset", "provider", "task", "operation"}:
        raise ValueError(f"unknown scheduler resource kind: {kind}")
    return f"{kind}:{_digest(value)}"


def plan_jobs(
    jobs: tuple[ScheduledJob, ...],
    *,
    max_concurrent: int = 2,
    resource_limits: dict[str, int] | None = None,
) -> SchedulePlan:
    if len(jobs) > 64:
        raise ValueError("a scheduler round is limited to 64 jobs")
    if max_concurrent < 1:
        raise ValueError("max_concurrent must be positive")
    if len({job.operation_id for job in jobs}) > 1:
        raise ValueError("a scheduler round must belong to one operation")
    known = {job.id for job in jobs}
    if len(known) != len(jobs):
        raise ValueError("scheduler job IDs must be unique")
    for job in jobs:
        if not job.id or any(dependency not in known for dependency in job.dependencies):
            raise ValueError(f"job {job.id} has an unknown dependency")
        if any(not re.fullmatch(r"[a-z]+:[0-9a-f]{20}", key) for key in job.resource_keys):
            raise ValueError("scheduler resources must be typed hashes")
    limits = {"target": 1, "session": 1, "provider": 1, "tool": 2}
    limits.update(resource_limits or {})
    remaining = list(jobs)
    completed: set[str] = set()
    batches: list[ScheduleBatch] = []
    while remaining:
        deferred: list[ScheduledJob] = []
        current: list[ScheduledJob] = []
        counts: Counter[str] = Counter()
        progress = False

        def flush() -> None:
            nonlocal current, counts, progress
            if current:
                batches.append(ScheduleBatch(job_ids=tuple(job.id for job in current)))
                completed.update(job.id for job in current)
                progress = True
                current = []
                counts = Counter()

        for job in remaining:
            if any(dependency not in completed for dependency in job.dependencies):
                deferred.append(job)
                continue
            if not job.parallel_safe:
                flush()
                if deferred:
                    deferred.append(job)
                    continue
                batches.append(ScheduleBatch(job_ids=(job.id,), barrier=True))
                completed.add(job.id)
                progress = True
                continue
            if len(current) >= max_concurrent:
                deferred.append(job)
                continue
            if any(counts[key] >= limits.get(key.split(":", 1)[0], 1) for key in job.resource_keys):
                deferred.append(job)
                continue
            current.append(job)
            counts.update(job.resource_keys)
        flush()
        if not progress:
            raise ValueError("scheduler dependencies contain a cycle")
        remaining = deferred
    return SchedulePlan(
        operation_id=jobs[0].operation_id if jobs else "",
        batches=tuple(batches),
    )


__all__ = [
    "SCHEDULER_FORMULA_VERSION",
    "BudgetUsage",
    "HypothesisBudget",
    "RankedAction",
    "ScheduleBatch",
    "SchedulePlan",
    "ScheduledJob",
    "ScheduleSnapshot",
    "SchedulerMetrics",
    "ScoreComponents",
    "SemanticAction",
    "legacy_hypothesis_score",
    "ordinal_impact",
    "plan_jobs",
    "resource_key",
    "risk_units",
    "semantic_action",
    "semantic_repeat_kind",
]
