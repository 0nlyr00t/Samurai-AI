"""Strict contracts for persistent exploration planning and fenced workers.

These models describe the engine boundary; they do not execute work. Intents
remain ``GraphNode`` rows, while this module validates the structured payload,
master output, durable checkpoints and optimistic planning progress.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Annotated
from uuid import uuid4

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StringConstraints,
    field_validator,
    model_validator,
)

from samurai_ai.domain.differential import ProbeSpec
from samurai_ai.domain.graph import GraphNode
from samurai_ai.domain.scheduling import HypothesisBudget, SchedulerMode
from samurai_ai.domain.time_governance import IntentTimeAction

MAX_DECISION_INTENTS = 4
MAX_REFERENCE_IDS = 64
MAX_PREREQUISITE_IDS = 16
MAX_CHECKPOINT_CHARS = 4000

BoundedId = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=128)
]
BoundedLabel = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
]
BoundedReason = Annotated[
    str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)
]
ReferenceIds = Annotated[tuple[BoundedId, ...], Field(max_length=MAX_REFERENCE_IDS)]
PrerequisiteIds = Annotated[
    tuple[BoundedId, ...], Field(max_length=MAX_PREREQUISITE_IDS)
]


class ExplorationMode(StrEnum):
    LEGACY = "legacy"
    SHADOW = "shadow"
    ENGINE = "engine"


class IntentKind(StrEnum):
    EXPLORATION = "exploration"
    VERIFICATION = "verification"



class PlanningState(StrEnum):
    ACTIVE = "active"
    WAITING = "waiting"
    STALLED = "stalled"
    NEEDS_ATTENTION = "needs_attention"
    COMPLETED = "completed"


class PlanningRoundResult(StrEnum):
    DISPATCHED = "dispatched"
    ACTIVE = "active"
    WAITING = "waiting"
    COMPLETED = "completed"
    STALLED = "stalled"
    NEEDS_ATTENTION = "needs_attention"


_RESULT_STATES = {
    PlanningRoundResult.DISPATCHED: PlanningState.ACTIVE,
    PlanningRoundResult.ACTIVE: PlanningState.ACTIVE,
    PlanningRoundResult.WAITING: PlanningState.WAITING,
    PlanningRoundResult.COMPLETED: PlanningState.COMPLETED,
    PlanningRoundResult.STALLED: PlanningState.STALLED,
    PlanningRoundResult.NEEDS_ATTENTION: PlanningState.NEEDS_ATTENTION,
}


class StrictModel(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class ExplorationWriter(StrictModel):
    operation_id: BoundedId
    exploration_mode: ExplorationMode = ExplorationMode.LEGACY
    scheduler_mode: SchedulerMode = SchedulerMode.SHADOW
    writer_epoch: int = Field(default=1, ge=1)
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class ObservationScope(StrictModel):
    """The exact observation envelope; absence never means a universal negative."""

    host: str = Field(default="", max_length=255)
    path: str = Field(default="", max_length=2048)
    method: str = Field(default="", max_length=16)
    actor: str = Field(default="", max_length=200)
    asset: str = Field(default="", max_length=2048)

    @field_validator("host", "path", "method", "actor", "asset", mode="before")
    @classmethod
    def strip_scope(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("host")
    @classmethod
    def normalize_host(cls, value: str) -> str:
        return value.lower().rstrip(".")

    @field_validator("method")
    @classmethod
    def normalize_method(cls, value: str) -> str:
        return value.upper()

    @model_validator(mode="after")
    def require_scope(self) -> ObservationScope:
        if not any((self.host, self.path, self.method, self.actor, self.asset)):
            raise ValueError("an observation scope needs at least one boundary")
        if any(
            "*" in value
            for value in (self.host, self.path, self.method, self.actor, self.asset)
        ):
            raise ValueError("wildcards cannot prove a scoped negative")
        return self

    def identity(self) -> dict[str, str]:
        return {
            key: value
            for key, value in self.model_dump().items()
            if isinstance(value, str) and value
        }

    def same_boundaries(self, other: ObservationScope) -> bool:
        """Negative evidence must match every boundary of its intent exactly."""
        return self.identity() == other.identity()


class IntentDraft(StrictModel):
    title: BoundedLabel
    task_id: BoundedId
    goal_id: BoundedId | None = None
    coverage_id: BoundedId | None = None
    surface_node_id: BoundedId | None = None
    methodology_rule_id: BoundedId | None = None
    methodology_version: int | None = Field(default=None, ge=1)
    parent_fact_ids: ReferenceIds = ()
    hypothesis_id: BoundedId | None = None
    prerequisite_ids: PrerequisiteIds = ()
    consumes: ReferenceIds = ()
    expected_capability_gains: Annotated[
        tuple[BoundedLabel, ...], Field(max_length=MAX_PREREQUISITE_IDS)
    ] = ()
    required_capabilities: Annotated[
        tuple[BoundedLabel, ...], Field(max_length=MAX_PREREQUISITE_IDS)
    ] = ()
    resource_keys: Annotated[
        tuple[BoundedLabel, ...], Field(max_length=MAX_PREREQUISITE_IDS)
    ] = ()
    read_only: StrictBool = False
    next_test: BoundedReason
    stop_condition: BoundedReason
    priority: int = Field(default=0, ge=-1000, le=1000)
    budget: HypothesisBudget | None = None
    observation_scope: ObservationScope | None = None
    checkpoint: str = Field(default="", max_length=MAX_CHECKPOINT_CHARS)
    revisit_condition: str = Field(default="", max_length=500)
    not_before: AwareDatetime | None = None
    kind: IntentKind = IntentKind.EXPLORATION
    finding_id: BoundedId | None = None
    probe: ProbeSpec | None = None

    @model_validator(mode="after")
    def validate_kind(self) -> IntentDraft:
        if self.kind is IntentKind.VERIFICATION and not self.finding_id:
            raise ValueError("a verification intent needs finding_id")
        if self.kind is IntentKind.EXPLORATION and self.finding_id:
            raise ValueError("finding_id belongs only to verification intents")
        if self.coverage_id is None and any(
            value is not None
            for value in (
                self.surface_node_id,
                self.methodology_rule_id,
                self.methodology_version,
            )
        ):
            raise ValueError("coverage metadata belongs only to coverage intents")
        return self

    def payload(self, dedup_key: str, *, writer_epoch: int, round_id: str) -> dict[str, object]:
        data = self.model_dump(mode="json", exclude={"title", "task_id", "priority"})
        return {
            **data,
            "title": self.title,
            "dedup_key": dedup_key,
            "writer_epoch": writer_epoch,
            "master_round_id": round_id,
            "lease_owner": "",
            "lease_token": "",
            "lease_expires_at": None,
            "attempt": 0,
        }


class PlanningWait(StrictModel):
    prerequisite_ids: PrerequisiteIds = Field(min_length=1)
    reason: BoundedReason
    revisit_condition: BoundedReason
    next_wake_at: AwareDatetime | None = None


class HypothesisReopen(StrictModel):
    intent_id: BoundedId
    new_evidence: ReferenceIds = Field(min_length=1, max_length=8)
    reopen_reason: BoundedReason


class MasterDecision(StrictModel):
    intents: Annotated[
        tuple[IntentDraft, ...], Field(max_length=MAX_DECISION_INTENTS)
    ] = ()
    time_actions: Annotated[
        tuple[IntentTimeAction, ...], Field(max_length=MAX_DECISION_INTENTS)
    ] = ()
    wait: PlanningWait | None = None
    close_hypotheses: ReferenceIds = ()
    reopen_hypotheses: Annotated[
        tuple[HypothesisReopen, ...], Field(max_length=MAX_DECISION_INTENTS)
    ] = ()

    @model_validator(mode="after")
    def wait_is_exclusive(self) -> MasterDecision:
        if self.wait is not None and (
            self.intents
            or self.time_actions
            or self.close_hypotheses
            or self.reopen_hypotheses
        ):
            raise ValueError("a planning wait cannot be combined with mutations")
        return self


class IntentCheckpoint(StrictModel):
    operation_id: BoundedId
    intent_id: BoundedId
    attempt: int = Field(ge=1)
    writer_epoch: int = Field(ge=1)
    version: int = Field(default=1, ge=1)
    checkpoint: Annotated[
        str,
        StringConstraints(strip_whitespace=True, min_length=1),
        Field(max_length=MAX_CHECKPOINT_CHARS),
    ]
    completed_work: Annotated[
        tuple[BoundedLabel, ...], Field(max_length=MAX_REFERENCE_IDS)
    ] = ()
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))


class IntentLease(StrictModel):
    operation_id: BoundedId
    intent_id: BoundedId
    worker_id: BoundedId
    token: BoundedId
    attempt: int = Field(ge=1)
    writer_epoch: int = Field(ge=1)
    expires_at: AwareDatetime


class IntentClaim(StrictModel):
    node: GraphNode
    lease: IntentLease
    checkpoint: IntentCheckpoint | None = None


class NodePage(StrictModel):
    items: tuple[GraphNode, ...] = ()
    next_before_id: BoundedId | None = None


class IntentContext(StrictModel):
    intent: GraphNode
    parent_facts: tuple[GraphNode, ...] = ()
    prerequisites: tuple[GraphNode, ...] = ()
    facts: NodePage = NodePage()
    findings: NodePage = NodePage()
    continuations: NodePage = NodePage()
    checkpoint: IntentCheckpoint | None = None
    already_run: tuple[BoundedId, ...] = Field(default=(), max_length=MAX_REFERENCE_IDS)


class PlanningProgress(StrictModel):
    operation_id: BoundedId
    state: PlanningState = PlanningState.ACTIVE
    reason: str = Field(default="", max_length=500)
    fingerprint: str = Field(default="", max_length=128)
    ready_count: int = Field(default=0, ge=0, le=100000)
    running_count: int = Field(default=0, ge=0, le=100000)
    open_goal_ids: ReferenceIds = ()
    coverage_gap_ids: ReferenceIds = ()
    prerequisite_ids: ReferenceIds = ()
    last_result: PlanningRoundResult | None = None
    failure_count: int = Field(default=0, ge=0, le=100)
    next_wake_at: AwareDatetime | None = None
    version: int = Field(default=1, ge=1)
    writer_epoch: int = Field(default=1, ge=1)
    round_number: int = Field(default=0, ge=0)
    round_id: BoundedId | None = None
    round_owner: BoundedId | None = None
    round_token: BoundedId | None = None
    round_lease_expires_at: AwareDatetime | None = None
    created_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))
    updated_at: AwareDatetime = Field(default_factory=lambda: datetime.now(UTC))

    def settled(
        self,
        result: PlanningRoundResult,
        *,
        fingerprint: str,
        reason: str = "",
        now: datetime | None = None,
        ready_count: int | None = None,
        running_count: int | None = None,
        open_goal_ids: tuple[str, ...] | None = None,
        coverage_gap_ids: tuple[str, ...] | None = None,
        prerequisite_ids: tuple[str, ...] | None = None,
        failure_count: int | None = None,
        next_wake_at: datetime | None = None,
    ) -> PlanningProgress:
        if self.state is PlanningState.COMPLETED and result is not PlanningRoundResult.COMPLETED:
            raise ValueError("completed planning progress is terminal")
        state = _RESULT_STATES[result]
        reason = reason.strip()
        if state in {
            PlanningState.WAITING,
            PlanningState.STALLED,
            PlanningState.NEEDS_ATTENTION,
        } and not reason:
            raise ValueError(f"{state.value} planning progress needs a reason")
        updates = {
            "state": state,
            "last_result": result,
            "reason": reason,
            "fingerprint": fingerprint,
            "ready_count": self.ready_count if ready_count is None else ready_count,
            "running_count": self.running_count if running_count is None else running_count,
            "open_goal_ids": self.open_goal_ids if open_goal_ids is None else open_goal_ids,
            "coverage_gap_ids": (
                self.coverage_gap_ids if coverage_gap_ids is None else coverage_gap_ids
            ),
            "prerequisite_ids": (
                self.prerequisite_ids if prerequisite_ids is None else prerequisite_ids
            ),
            "failure_count": self.failure_count if failure_count is None else failure_count,
            "next_wake_at": next_wake_at,
            "version": self.version + 1,
            "updated_at": now or datetime.now(UTC),
            "round_owner": None,
            "round_token": None,
            "round_lease_expires_at": None,
        }
        return PlanningProgress.model_validate({**self.model_dump(), **updates})


def intent_title_key(title: str) -> str:
    """Case- and whitespace-insensitive identity for an active direction."""
    return " ".join(title.casefold().split())


def intent_direction_key(
    title: str,
    *,
    kind: str = "exploration",
    goal_id: str | None = None,
    coverage_id: str | None = None,
    observation_scope: ObservationScope | None = None,
) -> str:
    """Active direction identity without the reworded next-test step."""
    identity = {
        "title": intent_title_key(title),
        "kind": kind,
        "goal_id": goal_id,
        "coverage_id": coverage_id,
        "scope": observation_scope.identity() if observation_scope else {},
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def intent_dedup_key(draft: IntentDraft) -> str:
    """Stable active-work identity, including security actor and exact asset scope."""
    identity = {
        "kind": draft.kind.value,
        "goal_id": draft.goal_id,
        "coverage_id": draft.coverage_id,
        "hypothesis_id": draft.hypothesis_id,
        "finding_id": draft.finding_id,
        "next_test": " ".join(draft.next_test.casefold().split()),
        "scope": draft.observation_scope.identity() if draft.observation_scope else {},
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


_METHOD_RE = re.compile(r"\b(?:get|post|put|patch|delete|head|options)\b", re.IGNORECASE)
_PATH_RE = re.compile(r"/[A-Za-z0-9_.~%{}:/+-]+")
_WORD_RE = re.compile(r"[a-z0-9а-я]{4,}", re.IGNORECASE)
_STOP_WORDS = frozenset(
    {
        "with",
        "from",
        "that",
        "this",
        "then",
        "into",
        "only",
        "http",
        "https",
        "request",
        "response",
        "using",
        "check",
        "verify",
        "test",
        "tests",
        "after",
        "before",
        "at",
        "for",
        "and",
        "the",
        "или",
        "после",
        "перед",
        "проверить",
        "проверка",
        "проверки",
        "запрос",
        "запроса",
        "для",
        "что",
        "как",
    }
)


def _semantic_terms(text: str) -> tuple[str, ...]:
    normalized = " ".join(text.casefold().split())
    paths = {match.rstrip("/") or "/" for match in _PATH_RE.findall(normalized)}
    methods = {match.upper() for match in _METHOD_RE.findall(normalized)}
    words = {
        word
        for word in _WORD_RE.findall(normalized)
        if word not in _STOP_WORDS and not word.startswith("http")
    }
    terms = {*paths, *methods, *words}
    return tuple(sorted(terms))


def _semantic_route(
    text: str, scope: ObservationScope | None
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    normalized = " ".join(text.casefold().split())
    paths = {match.rstrip("/") or "/" for match in _PATH_RE.findall(normalized)}
    methods = {match.upper() for match in _METHOD_RE.findall(normalized)}
    if scope is not None:
        if scope.path:
            paths.add(scope.path.rstrip("/") or "/")
        if scope.method:
            methods.add(scope.method.upper())
    return tuple(sorted(methods)), tuple(sorted(paths))


def _semantic_identity(
    *,
    task_id: str,
    kind: str,
    goal_id: str | None,
    coverage_id: str | None,
    hypothesis_id: str | None,
    finding_id: str | None,
    scope: ObservationScope | None,
    text: str,
) -> str:
    methods, paths = _semantic_route(text, scope)
    identity = {
        "task_id": task_id,
        "kind": kind,
        "goal_id": goal_id,
        "coverage_id": coverage_id,
        "hypothesis_id": hypothesis_id,
        "finding_id": finding_id,
        "scope": scope.identity() if scope else {},
        # Route identity catches reworded probes. Prose-only intents fall back
        # to their keyword set; short stopword-only titles never collapse.
        "route": (methods, paths) if paths or methods else _semantic_terms(text),
    }
    encoded = json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def intent_semantic_key(draft: IntentDraft) -> str:
    """Direction identity resilient to reworded titles/next_test for the same route."""
    return _semantic_identity(
        task_id=draft.task_id,
        kind=draft.kind.value,
        goal_id=draft.goal_id,
        coverage_id=draft.coverage_id,
        hypothesis_id=draft.hypothesis_id,
        finding_id=draft.finding_id,
        scope=draft.observation_scope,
        text=f"{draft.title} {draft.next_test}",
    )


def intent_semantic_key_from_item(item: object) -> str:
    """Semantic key for a PlanningSnapshot IntentContextItem-like object."""
    scope = getattr(item, "observation_scope", None)
    return _semantic_identity(
        task_id=str(getattr(item, "task_id", "")),
        kind=str(getattr(item, "kind", "exploration")),
        goal_id=getattr(item, "goal_id", None),
        coverage_id=getattr(item, "coverage_id", None),
        hypothesis_id=None,
        finding_id=None,
        scope=scope if isinstance(scope, ObservationScope) else None,
        text=f"{getattr(item, 'title', '')} {getattr(item, 'next_test', '')}",
    )


def new_round_id() -> str:
    return f"round_{uuid4().hex[:16]}"
