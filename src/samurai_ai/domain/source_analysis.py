"""Versioned, candidate-only contracts for local source and patch analysis."""

from __future__ import annotations

import hashlib
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole


class SourceLanguage(StrEnum):
    C = "c"
    CPP = "cpp"


class SourceCandidateStatus(StrEnum):
    STATIC_CANDIDATE = "static_candidate"
    REACHABLE_CANDIDATE = "reachable_candidate"
    RUNTIME_OBSERVED = "runtime_observed"
    VERIFIED = "verified"


class DynamicHypothesisKind(StrEnum):
    WEB_VERIFICATION = "web_verification"
    LOCAL_REPRODUCTION = "local_reproduction"


class SourceInput(BaseModel):
    model_config = ConfigDict(frozen=True)

    artifact_id: str
    sha256: str = Field(min_length=64, max_length=64)
    path: str = Field(min_length=1, max_length=200)
    size_bytes: int = Field(ge=1)


class SourceRange(BaseModel):
    model_config = ConfigDict(frozen=True)

    artifact_id: str
    path: str
    start_line: int = Field(ge=1)
    start_column: int = Field(ge=1)
    end_line: int = Field(ge=1)
    end_column: int = Field(ge=1)
    start_offset: int = Field(ge=0)
    end_offset: int = Field(ge=0)

    @model_validator(mode="after")
    def ordered(self) -> SourceRange:
        if self.end_offset < self.start_offset:
            raise ValueError("source range offsets are not ordered")
        return self


class PatchHunk(BaseModel):
    model_config = ConfigDict(frozen=True)

    path: str
    new_start: int = Field(ge=0)
    new_end: int = Field(ge=0)
    new_count: int = Field(default=1, ge=0)
    added_guards: tuple[str, ...] = ()

    @model_validator(mode="after")
    def ordered(self) -> PatchHunk:
        if self.new_end < self.new_start and self.new_end != 0:
            raise ValueError("patch hunk range is invalid")
        if self.new_count == 0 and self.new_end != self.new_start:
            raise ValueError("empty new-side hunk must use a zero-width position")
        return self


class SourceFunction(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    range: SourceRange
    entrypoint: bool = False
    changed: bool = False
    calls: tuple[str, ...] = ()


class SourceCandidate(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    rule_id: str
    rule_version: int = Field(ge=1)
    status: SourceCandidateStatus
    confidence: float = Field(ge=0.0, le=1.0)
    sink: str
    source_kind: str
    range: SourceRange
    function_id: str
    taint_path: tuple[str, ...] = ()
    call_path: tuple[str, ...] = ()
    patch_hunks: tuple[PatchHunk, ...] = ()


class DynamicHypothesis(BaseModel):
    model_config = ConfigDict(frozen=True)

    candidate_id: str
    kind: DynamicHypothesisKind
    title: str = Field(min_length=1, max_length=200)
    next_test: str = Field(min_length=1, max_length=500)
    stop_condition: str = Field(min_length=1, max_length=500)
    expected_evidence: tuple[EvidenceKind, ...] = (EvidenceKind.RUN, EvidenceKind.ARTIFACT)
    required_tools: tuple[Literal["web.session", "verification", "exploit.run", "binary.fuzz"], ...]


class SourceAnalysisResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    schema_version: Literal[1] = 1
    language: SourceLanguage
    parser: Literal["clang-ast-json-v1"] = "clang-ast-json-v1"
    semantic_rules: Literal["c-taint-v1"] = "c-taint-v1"
    fingerprint: str = Field(min_length=64, max_length=64)
    sources: tuple[SourceInput, ...] = Field(min_length=1, max_length=8)
    patch_artifact_id: str | None = None
    patch_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    entrypoints: tuple[str, ...] = ()
    functions: tuple[SourceFunction, ...] = Field(default=(), max_length=512)
    patch_hunks: tuple[PatchHunk, ...] = Field(default=(), max_length=256)
    candidates: tuple[SourceCandidate, ...] = Field(default=(), max_length=64)
    hypotheses: tuple[DynamicHypothesis, ...] = Field(default=(), max_length=64)
    diagnostics: tuple[str, ...] = Field(default=(), max_length=32)
    truncated: bool = False

    @model_validator(mode="after")
    def static_only(self) -> SourceAnalysisResult:
        if any(
            candidate.status
            not in {
                SourceCandidateStatus.STATIC_CANDIDATE,
                SourceCandidateStatus.REACHABLE_CANDIDATE,
            }
            for candidate in self.candidates
        ):
            raise ValueError("static source analysis cannot create runtime or verified results")
        if self.truncated and self.candidates:
            raise ValueError("truncated analysis cannot contain candidates")
        return self


def source_analysis_fingerprint(
    language: SourceLanguage,
    sources: tuple[SourceInput, ...],
    patch_sha256: str | None,
    entrypoints: tuple[str, ...],
) -> str:
    payload = "|".join(
        (
            "source-analysis-v1",
            language.value,
            "clang-ast-json-v1",
            "c-taint-v1",
            *(f"{item.path}:{item.sha256}" for item in sorted(sources, key=lambda item: item.path)),
            patch_sha256 or "-",
            *sorted(set(entrypoints)),
        )
    )
    return hashlib.sha256(payload.encode()).hexdigest()


def source_candidate_id(
    fingerprint: str, rule_id: str, function_id: str, start_offset: int, sink: str
) -> str:
    value = f"{fingerprint}:{rule_id}:{function_id}:{start_offset}:{sink}"
    return "sc_" + hashlib.sha256(value.encode()).hexdigest()[:24]


def candidate_evidence(result_artifact_id: str) -> tuple[EvidenceRef, ...]:
    return (
        EvidenceRef(
            kind=EvidenceKind.ARTIFACT,
            id=result_artifact_id,
            role=EvidenceRole.SUPPORTING,
        ),
    )


__all__ = [
    "DynamicHypothesis",
    "DynamicHypothesisKind",
    "PatchHunk",
    "SourceAnalysisResult",
    "SourceCandidate",
    "SourceCandidateStatus",
    "SourceFunction",
    "SourceInput",
    "SourceLanguage",
    "SourceRange",
    "candidate_evidence",
    "source_analysis_fingerprint",
    "source_candidate_id",
]
