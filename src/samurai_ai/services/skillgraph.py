"""Hybrid learned-skill routing with bounded spreading activation."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Protocol

from samurai_ai.domain.execution import ToolRunStatus
from samurai_ai.domain.kernel import Finding, FindingStatus
from samurai_ai.domain.learned_skills import (
    DIGEST_MAX_SKILLS,
    PROMPT_MAX_CHARS,
    LearnedSkill,
    LearnedSkillMode,
    LearnedSkillStatus,
    _tokens,
)
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.skillgraph import SkillEdgeKind, SkillOutcome, SkillRecommendation
from samurai_ai.services.learned_skills import LearnedSkillService
from samurai_ai.services.proof import ProofVerifier
from samurai_ai.storage.skillgraph import SkillGraphRepository


class EmbeddingProvider(Protocol):
    def similarity(self, left: str, right: str) -> float: ...


_MULTIPLIER = {
    SkillEdgeKind.DEPENDENCY: 1.0,
    SkillEdgeKind.SEQUENCE: 0.85,
    SkillEdgeKind.EVIDENCE: 0.75,
    SkillEdgeKind.SEMANTIC: 0.5,
}


class SkillGraphService:
    def __init__(
        self,
        learned: LearnedSkillService,
        graph: SkillGraphRepository,
        *,
        embeddings: EmbeddingProvider | None = None,
    ) -> None:
        self.learned = learned
        self.graph = graph
        self.embeddings = embeddings
        self._signatures: dict[str, tuple[int, str]] = {}
        self._active: dict[str, list[LearnedSkill]] = {}
        self._skill_tokens: dict[str, frozenset[str]] = {}
        self._wanted_tokens: dict[str, frozenset[str]] = {}

    def sync_workspace(self, workspace: str) -> None:
        version = self.learned.repo.workspace_version(workspace)
        if self._signatures.get(workspace) == version:
            return
        skills = self.learned.all(workspace)
        for skill in skills:
            self.graph.upsert_node(skill)
            self._skill_tokens[skill.id] = _tokens(f"{skill.cue} {skill.title}")
        self._active[workspace] = [
            skill for skill in skills if skill.status is LearnedSkillStatus.ACTIVE
        ]
        self._signatures[workspace] = version

    def _relevance(self, task_text: str, skill: LearnedSkill) -> int:
        wanted = self._wanted_tokens.setdefault(task_text, _tokens(task_text))
        return len(wanted & self._skill_tokens.get(skill.id, frozenset()))

    def link(
        self, workspace: str, source_id: str, target_id: str, kind: SkillEdgeKind
    ) -> None:
        self.sync_workspace(workspace)
        self.graph.link(workspace, source_id, target_id, kind)

    def route(
        self, workspace: str, task_text: str, *, limit: int = 3
    ) -> list[SkillRecommendation]:
        self.sync_workspace(workspace)
        active = self._active.get(workspace, [])
        baseline = sorted(
            active,
            key=lambda skill: (
                self._relevance(task_text, skill),
                skill.fitness.finding_rate,
                skill.updated_at,
            ),
            reverse=True,
        )
        if not baseline:
            return []
        if self.embeddings is None and not self.graph.neighbors(
            workspace, [skill.id for skill in baseline]
        ):
            return [
                SkillRecommendation(
                    skill=skill, score=float(self._relevance(task_text, skill))
                )
                for skill in baseline[: max(1, min(limit, 20))]
            ]

        base = {
            skill.id: (
                float(self._relevance(task_text, skill))
                + skill.fitness.finding_rate
                + self._recency(skill)
                + self._embedding(task_text, skill)
            )
            for skill in baseline
        }
        activation: dict[str, float] = {}
        activated_by: dict[str, tuple[str, ...]] = {}
        frontier = set(base)
        for _depth in range(2):
            edges = self.graph.neighbors(workspace, sorted(frontier))
            if not edges:
                break
            next_frontier: set[str] = set()
            for edge in edges:
                candidates = []
                if edge.source_id in frontier:
                    candidates.append((edge.source_id, edge.target_id))
                if edge.target_id in frontier:
                    candidates.append((edge.target_id, edge.source_id))
                for parent, child in candidates:
                    if child not in base:
                        continue
                    contribution = (
                        activation.get(parent, base[parent])
                        * edge.weight
                        * _MULTIPLIER[edge.kind]
                    )
                    if contribution <= activation.get(child, 0.0):
                        continue
                    activation[child] = contribution
                    activated_by[child] = (*activated_by.get(parent, ()), parent)
                    next_frontier.add(child)
            frontier = next_frontier
            if not frontier:
                break

        ranked = sorted(
            baseline,
            key=lambda skill: (
                base[skill.id] + activation.get(skill.id, 0.0),
                self._relevance(task_text, skill),
                skill.fitness.finding_rate,
                skill.updated_at,
            ),
            reverse=True,
        )
        return [
            SkillRecommendation(
                skill=skill,
                score=base[skill.id] + activation.get(skill.id, 0.0),
                activated_by=activated_by.get(skill.id, ()),
            )
            for skill in ranked[: max(1, min(limit, 20))]
        ]

    def prompt_fragment(
        self, workspace: str, task_text: str = ""
    ) -> tuple[str, tuple[str, ...]]:
        """Top-k graph-routed skills in the existing evidence-gated format."""
        if self.learned.mode() is not LearnedSkillMode.INJECT:
            return "", ()
        ranked = self.route(workspace, task_text, limit=DIGEST_MAX_SKILLS)
        if not ranked:
            return "", ()
        redactor = self.learned._redactor()
        parts: list[str] = []
        ids: list[str] = []
        for recommendation in ranked:
            skill = recommendation.skill
            body = skill.body
            if len(body) > PROMPT_MAX_CHARS:
                body = body[:PROMPT_MAX_CHARS] + "…"
            activation = (
                f"\nActivated by: {', '.join(recommendation.activated_by)}"
                if recommendation.activated_by
                else ""
            )
            parts.append(
                f"### Learned skill: {skill.title}\n"
                f"When: {redactor.redact(skill.cue).text}{activation}\n"
                f"{redactor.redact(body).text}"
            )
            ids.append(skill.id)
        return "\n\n".join(parts), tuple(ids)

    def record_observed_outcome(
        self,
        workspace: str,
        run_id: str,
        skill_id: str,
        *,
        finding: Finding | None = None,
    ) -> bool:
        """Strengthen or weaken associations only from persisted run evidence."""
        run = self.learned.tool_runs.get_run(run_id)
        if run is None:
            return False
        proof = (
            ProofVerifier(self.learned.operations, self.learned.kernel).verified_finding(
                run.operation_id, finding
            )
            if finding is not None and finding.operation_id == run.operation_id
            else None
        )
        success = bool(
            run.status is ToolRunStatus.COMPLETED
            and proof is not None
            and (
                run.id in proof.finding.proposing_run_ids
                or run.id == proof.event.payload.get("verification_run_id")
            )
        )
        false_positive = bool(
            finding is not None
            and finding.operation_id == run.operation_id
            and finding.status is FindingStatus.FALSE_POSITIVE
            and run.id in finding.proposing_run_ids
            and any(
                event.event_type == "finding.marked-false-positive"
                and event.payload.get("finding_id") == finding.id
                for event in self.learned.operations.events(run.operation_id)
            )
        )
        failed = run.status in {
            ToolRunStatus.FAILED,
            ToolRunStatus.CANCELLED,
            ToolRunStatus.TIMEOUT,
            ToolRunStatus.UNKNOWN,
        }
        if not success and not failed and not false_positive:
            return False
        recorded = self.graph.record_outcome(
            SkillOutcome(
                workspace=workspace,
                run_id=run_id,
                skill_id=skill_id,
                success=success,
            )
        )
        if recorded:
            self.learned.operations.repository.append_event(
                OperationEvent(
                    operation_id=run.operation_id,
                    event_type="skillgraph.outcome",
                    payload={
                        "run_id": run_id,
                        "skill_id": skill_id,
                        "success": success,
                    },
                )
            )
        return recorded

    def sync_finding_outcomes(self, operation_id: str, workspace: str) -> int:
        """Project the same idempotent finding outcomes into graph edge weights."""
        recorded = 0
        for outcome in self.learned.finding_outcomes(operation_id, workspace):
            outcome_run_id = f"finding-verdict:{outcome.finding_id}"
            for skill_id in outcome.skill_ids:
                if not self.graph.record_outcome(
                    SkillOutcome(
                        workspace=workspace,
                        run_id=outcome_run_id,
                        skill_id=skill_id,
                        success=outcome.success,
                    )
                ):
                    continue
                recorded += 1
                self.learned.operations.repository.append_event(
                    OperationEvent(
                        operation_id=operation_id,
                        event_type="skillgraph.outcome",
                        payload={
                            "run_id": outcome_run_id,
                            "finding_id": outcome.finding_id,
                            "skill_id": skill_id,
                            "success": outcome.success,
                        },
                    )
                )
        return recorded

    def _embedding(self, task_text: str, skill: LearnedSkill) -> float:
        if self.embeddings is None:
            return 0.0
        similarity = self.embeddings.similarity(task_text, f"{skill.cue} {skill.title}")
        return 4.0 * max(0.0, min(1.0, similarity))

    @staticmethod
    def _recency(skill: LearnedSkill) -> float:
        age_days = max(
            0.0,
            (datetime.now(UTC) - skill.updated_at).total_seconds() / 86400.0,
        )
        return math.exp(-age_days / 30.0)
