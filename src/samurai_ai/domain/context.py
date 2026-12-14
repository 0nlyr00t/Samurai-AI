"""Stable operation context and journaled prompt-efficiency metrics."""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict, Field

CONTEXT_CORE_VERSION = "operation-core-v1"


class ContextCore(BaseModel):
    model_config = ConfigDict(frozen=True)

    operation_id: str
    task_id: str | None = None
    content: str
    fingerprint: str
    scope_version: int = Field(ge=0)
    constraint_ids: tuple[str, ...] = ()
    goal_id: str = ""
    version: str = CONTEXT_CORE_VERSION

    @property
    def journal_view(self) -> dict[str, object]:
        return {
            "operation_id": self.operation_id,
            "task_id": self.task_id,
            "fingerprint": self.fingerprint,
            "scope_version": self.scope_version,
            "constraint_ids": list(self.constraint_ids),
            "goal_id": self.goal_id,
            "version": self.version,
        }


class PromptMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    model_calls: int = Field(ge=0)
    prompt_tokens: int = Field(ge=0)
    cached_tokens: int = Field(ge=0)
    cache_hit_ratio: float | None = Field(default=None, ge=0.0, le=1.0)
    request_bytes: int = Field(ge=0)
    tool_schema_chars: int = Field(ge=0)
    estimated_prompt_tokens: int = Field(ge=0)
    measured_samples: int = Field(ge=0)
    tokens_per_byte: float | None = Field(default=None, ge=0.0)
    estimate_error_ratio: float | None = Field(default=None, ge=0.0)
    compaction_count: int = Field(ge=0)
    compaction_reasons: dict[str, int] = Field(default_factory=dict)
    retrieval_calls: int = Field(ge=0)
    retrieval_hits: int = Field(ge=0)
    artifact_reads: int = Field(ge=0)
    repeated_artifact_reads: int = Field(ge=0)
    confirmed_facts: int = Field(ge=0)
    prompt_tokens_per_confirmed_fact: float | None = Field(default=None, ge=0.0)


__all__ = ["CONTEXT_CORE_VERSION", "ContextCore", "PromptMetrics"]
