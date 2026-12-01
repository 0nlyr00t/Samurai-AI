"""Routing state for evidence-gated learned-skill associations."""

from __future__ import annotations

from datetime import UTC, datetime
from enum import StrEnum
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field

from samurai_ai.domain.learned_skills import LearnedSkill, LearnedSkillStatus


class SkillEdgeKind(StrEnum):
    DEPENDENCY = "dependency"
    SEQUENCE = "sequence"
    SEMANTIC = "semantic"
    EVIDENCE = "evidence"


class SkillNode(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    workspace: str
    status: LearnedSkillStatus
    evidence: tuple[str, ...] = ()
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class SkillEdge(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"sedge_{uuid4().hex[:12]}")
    workspace: str
    source_id: str
    target_id: str
    kind: SkillEdgeKind
    weight: float = Field(default=0.25, ge=0.0, le=1.0)
    success_count: int = Field(default=0, ge=0)
    failure_count: int = Field(default=0, ge=0)
    last_used_at: datetime | None = None
    updated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class SkillRecommendation(BaseModel):
    model_config = ConfigDict(frozen=True)

    skill: LearnedSkill
    score: float
    activated_by: tuple[str, ...] = ()


class SkillOutcome(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(default_factory=lambda: f"sout_{uuid4().hex[:12]}")
    workspace: str
    run_id: str
    skill_id: str
    success: bool
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))
