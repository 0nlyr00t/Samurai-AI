"""Typed contracts for artifact-native, networkless local binary fuzzing."""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import PurePosixPath
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator

from samurai_ai.domain.execution import ExternalOutcome, FailureClass

BINARY_FUZZ_VERSION = "binary-fuzz-v1"
_FUZZ_ID = re.compile(r"(?:bfj|bfc)_[a-f0-9]{24}\Z")
_FRAME_PREFIX = re.compile(
    r"^\s*#\d+\s+(?=(?:0x[0-9a-fA-F]+\b|in\b))"
    r"(?:0x[0-9a-fA-F]+\s+)?(?:in\s+)?"
)
_FRAME_LOCATION = re.compile(r"^(.*?)(?:\s+at\s+|\s+)([^\s]+?):(\d+)(?::\d+)?$")
_SANITIZER = re.compile(
    r"(?:ERROR|SUMMARY):\s*(AddressSanitizer|UndefinedBehaviorSanitizer):\s*([^\n]+)"
)
_SIGNAL = re.compile(r"\b(SIG(?:SEGV|ABRT|BUS|FPE|ILL|TRAP))\b")
_IGNORED_FRAMES = (
    "__libc_start_main",
    "__sanitizer",
    "_start",
    "main",
    "LLVMFuzzerTestOneInput",
)


class BinaryFuzzEngine(StrEnum):
    LIBFUZZER = "libfuzzer"
    AFLPLUSPLUS = "aflplusplus"


class BinaryFuzzLanguage(StrEnum):
    C = "c"
    CPP = "cpp"


class BinaryFuzzJobStatus(StrEnum):
    READY = "ready"
    RUNNING = "running"
    COMPLETED = "completed"
    INCONCLUSIVE = "inconclusive"


class BinaryCrashStatus(StrEnum):
    DISCOVERED = "discovered"
    MINIMIZED = "minimized"
    REPRODUCED = "reproduced"
    NOT_REPRODUCED = "not-reproduced"
    INCONCLUSIVE = "inconclusive"


class BinaryFuzzLimits(BaseModel):
    model_config = ConfigDict(frozen=True)

    max_seconds: int = Field(default=30, ge=1, le=900)
    input_timeout_seconds: int = Field(default=2, ge=1, le=30)
    max_input_bytes: int = Field(default=4096, ge=1, le=1048576)
    max_corpus_files: int = Field(default=128, ge=1, le=256)
    max_corpus_bytes: int = Field(default=4 * 1024 * 1024, ge=1, le=20 * 1024 * 1024)
    max_crashes: int = Field(default=32, ge=1, le=64)
    max_stack_bytes: int = Field(default=65536, ge=1024, le=131072)


class BinaryFuzzBuild(BaseModel):
    """Persisted identity of the mandatory instrumented build step."""

    model_config = ConfigDict(frozen=True)

    engine: BinaryFuzzEngine
    language: BinaryFuzzLanguage
    harness_artifact_id: str = Field(min_length=1, max_length=64)
    source_artifact_ids: tuple[str, ...] = Field(default=(), max_length=4)
    source_sha256: tuple[str, ...] = Field(min_length=1, max_length=5)
    toolchain_image: str = Field(min_length=1, max_length=300)
    profile_id: str = Field(min_length=1, max_length=100)

    @field_validator("source_sha256")
    @classmethod
    def validate_hashes(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        if any(not re.fullmatch(r"[a-f0-9]{64}", item) for item in value):
            raise ValueError("binary fuzz source hashes must be SHA-256")
        return value

    @property
    def fingerprint(self) -> str:
        return binary_fuzz_fingerprint(
            BINARY_FUZZ_VERSION,
            self.engine,
            self.language,
            self.harness_artifact_id,
            self.source_artifact_ids,
            self.source_sha256,
            self.toolchain_image,
            self.profile_id,
        )


class BinaryCoverageSummary(BaseModel):
    model_config = ConfigDict(frozen=True)

    executions: int = Field(default=0, ge=0)
    paths: int = Field(default=0, ge=0)
    coverage_edges: int = Field(default=0, ge=0)
    corpus_files: int = Field(default=0, ge=0)
    corpus_bytes: int = Field(default=0, ge=0)
    crashes: int = Field(default=0, ge=0)
    hangs: int = Field(default=0, ge=0)
    duration_seconds: float = Field(default=0.0, ge=0)
    parser_version: str = BINARY_FUZZ_VERSION


class BinaryFuzzJob(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"bfj_{uuid4().hex[:24]}")
    operation_id: str
    build_artifact_id: str = Field(min_length=1, max_length=64)
    build_sha256: str = Field(min_length=64, max_length=64)
    build_fingerprint: str = Field(min_length=64, max_length=64)
    engine: BinaryFuzzEngine
    status: BinaryFuzzJobStatus = BinaryFuzzJobStatus.READY
    generation: int = Field(default=0, ge=0)
    seed_artifact_ids: tuple[str, ...] = Field(min_length=1, max_length=64)
    corpus_artifact_id: str | None = None
    coverage_artifact_id: str | None = None
    coverage: BinaryCoverageSummary = BinaryCoverageSummary()
    last_run_id: str | None = None
    stop_reason: str = Field(default="", max_length=300)
    failure_class: FailureClass | None = None
    external_outcome: ExternalOutcome = ExternalOutcome.NOT_ATTEMPTED
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _FUZZ_ID.fullmatch(value):
            raise ValueError("invalid binary fuzz job id")
        return value


class BinaryCrash(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"bfc_{uuid4().hex[:24]}")
    operation_id: str
    job_id: str
    build_sha256: str = Field(min_length=64, max_length=64)
    raw_artifact_id: str = Field(min_length=1, max_length=64)
    minimized_artifact_id: str | None = None
    raw_sha256: str = Field(min_length=64, max_length=64)
    minimized_sha256: str | None = Field(default=None, min_length=64, max_length=64)
    sanitizer: str = Field(default="", max_length=80)
    signal: str = Field(default="", max_length=16)
    normalized_frames: tuple[str, ...] = Field(default=(), max_length=8)
    stack_artifact_id: str | None = None
    group_fingerprint: str = Field(min_length=64, max_length=64)
    duplicate_of: str | None = None
    status: BinaryCrashStatus = BinaryCrashStatus.DISCOVERED
    discovery_run_id: str
    minimize_run_id: str | None = None
    reproduction_run_id: str | None = None
    reproduction_artifact_id: str | None = None
    external_outcome: ExternalOutcome = ExternalOutcome.OBSERVED
    version: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @field_validator("id")
    @classmethod
    def validate_id(cls, value: str) -> str:
        if not _FUZZ_ID.fullmatch(value):
            raise ValueError("invalid binary crash id")
        return value


class BinaryCrashAnalysis(BaseModel):
    model_config = ConfigDict(frozen=True)

    sanitizer: str = ""
    signal: str = ""
    normalized_frames: tuple[str, ...] = ()
    truncated: bool = False


class BinaryFuzzResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    action: str
    status: str
    job_id: str | None = None
    build_artifact_id: str | None = None
    crash_id: str | None = None
    primary_crash_id: str | None = None
    artifact_ids: tuple[str, ...] = ()
    evidence_refs: tuple[str, ...] = ()
    detail: str = ""


def binary_fuzz_fingerprint(*parts: object) -> str:
    raw = json.dumps(parts, ensure_ascii=True, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode()).hexdigest()


def analyze_binary_crash(output: str, *, max_bytes: int = 65536) -> BinaryCrashAnalysis:
    """Parse bounded sanitizer/signal text without guessing from generic nonzero exits."""
    encoded = output.encode("utf-8", errors="replace")
    truncated = len(encoded) > max_bytes
    bounded = encoded[:max_bytes].decode("utf-8", errors="replace")
    sanitizer = ""
    sanitizer_match = _SANITIZER.search(bounded)
    if sanitizer_match:
        detail = re.sub(r"0x[0-9a-fA-F]+", "<addr>", sanitizer_match.group(2).strip())
        sanitizer = f"{sanitizer_match.group(1)}:{detail[:120]}"
    signal_match = _SIGNAL.search(bounded)
    signal = signal_match.group(1) if sanitizer_match is None and signal_match else ""
    frames: list[str] = []
    for line in bounded.splitlines():
        frame = _FRAME_PREFIX.sub("", line)
        if frame == line:
            continue
        location = _FRAME_LOCATION.match(frame.strip())
        raw_symbol = location.group(1) if location else frame
        symbol = re.sub(r"\s+", " ", raw_symbol).strip()
        symbol = re.sub(r"0x[0-9a-fA-F]+", "<addr>", symbol)
        base_symbol = symbol.split("(", 1)[0].strip()
        ignored = base_symbol in _IGNORED_FRAMES or "__sanitizer" in base_symbol
        if not symbol or ignored:
            continue
        source = location.group(2) if location else ""
        line_number = location.group(3) if location else ""
        if source:
            source = PurePosixPath(source.replace("\\", "/")).name
        normalized = f"{symbol}@{source}:{line_number}".rstrip("@:")
        if normalized not in frames:
            frames.append(normalized)
        if len(frames) == 8:
            break
    return BinaryCrashAnalysis(
        sanitizer=sanitizer,
        signal=signal,
        normalized_frames=tuple(frames),
        truncated=truncated,
    )


def binary_crash_group(
    *,
    build_sha256: str,
    sanitizer: str,
    signal: str,
    normalized_frames: tuple[str, ...],
    minimized_sha256: str,
) -> str:
    return binary_fuzz_fingerprint(
        BINARY_FUZZ_VERSION,
        build_sha256,
        sanitizer,
        signal,
        normalized_frames,
        minimized_sha256,
    )


__all__ = [
    "BINARY_FUZZ_VERSION",
    "BinaryCrash",
    "BinaryCrashAnalysis",
    "BinaryCrashStatus",
    "BinaryCoverageSummary",
    "BinaryFuzzBuild",
    "BinaryFuzzEngine",
    "BinaryFuzzJob",
    "BinaryFuzzJobStatus",
    "BinaryFuzzLanguage",
    "BinaryFuzzLimits",
    "BinaryFuzzResult",
    "analyze_binary_crash",
    "binary_crash_group",
    "binary_fuzz_fingerprint",
]
