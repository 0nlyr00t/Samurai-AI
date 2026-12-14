"""Shared stable context, typed retrieval events and provider-measured metrics."""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Callable

from samurai_ai.domain.context import CONTEXT_CORE_VERSION, ContextCore, PromptMetrics
from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.domain.observations import ObservationPrompt, ObservationQuery
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.goals import GoalService
from samurai_ai.services.observations import ObservationService
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.constraints import ConstraintRepository
from samurai_ai.storage.goals import GoalRepository


class ContextService:
    def __init__(
        self,
        operations: OperationService,
        observations: ObservationService,
        constraints: ConstraintRepository,
        *,
        redactor: SecretRedactor | None = None,
        permission_mode: Callable[[], str | None] | None = None,
    ) -> None:
        self.operations = operations
        self.observations = observations
        self.constraints = constraints
        self.redactor = redactor or SecretRedactor()
        self.permission_mode = permission_mode
        self.goals = GoalService(operations, GoalRepository(operations.repository.database))

    def core(self, operation_id: str, task_id: str | None = None) -> ContextCore:
        operation = self.operations.get(operation_id)
        constraints = self.constraints.for_operation(operation_id)
        goal = self.goals.current(operation_id)

        def redact(text: str) -> str:
            return self.redactor.redact(text).text

        policy = self.permission_mode() if self.permission_mode is not None else None
        lines = [
            f"[{CONTEXT_CORE_VERSION}]",
            f"Operation mode: {operation.mode.value}; offline={operation.offline}",
            "Permission policy: " + (policy or "unspecified"),
            "Scope includes: " + (", ".join(operation.scope.includes) or "(none)"),
            "Scope hosts: " + (", ".join(operation.scope.hosts) or "(none)"),
            "Scope excludes: " + (", ".join(operation.scope.excludes) or "(none)"),
        ]
        if goal is not None:
            lines.append(f"Current goal: {redact(goal.objective)}")
        if constraints:
            lines.append("Operator constraints (authoritative):")
            lines.extend(
                f"- {constraint.id} {constraint.kind.value}: {redact(constraint.text)}"
                for constraint in constraints
            )
        content = "\n".join(lines)
        core = ContextCore(
            operation_id=operation_id,
            task_id=task_id,
            content=content,
            fingerprint=hashlib.sha256(content.encode()).hexdigest()[:20],
            scope_version=operation.version,
            constraint_ids=tuple(constraint.id for constraint in constraints),
            goal_id=goal.id if goal is not None else "",
        )
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="context.core",
                payload=core.journal_view,
            )
        )
        return core

    def retrieve(
        self, query: ObservationQuery, *, intent_id: str | None = None
    ) -> ObservationPrompt:
        prompt = self.observations.retrieve(query)
        hits = (1 if prompt.latest is not None else 0) + len(prompt.matches)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=query.operation_id,
                event_type="context.retrieval",
                payload={
                    "task_id": query.task_id,
                    "intent_id": intent_id,
                    "latest_observation_id": (
                        prompt.latest.id if prompt.latest is not None else None
                    ),
                    "matches": [
                        {
                            "observation_id": match.observation.id,
                            "score": match.score,
                            "related_count": len(match.related_ids),
                        }
                        for match in prompt.matches
                    ],
                    "hits": hits,
                },
            )
        )
        return prompt

    def record_artifact_read(self, operation_id: str, artifact_id: str) -> None:
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="context.artifact.read",
                payload={"artifact_id": artifact_id},
            )
        )


class PromptTelemetryService:
    def __init__(self, operations: OperationService) -> None:
        self.operations = operations

    def metrics(self, operation_id: str) -> PromptMetrics:
        self.operations.get(operation_id)
        events = self.operations.events(operation_id)
        calls = [event for event in events if event.event_type == "model.call"]
        prompt_tokens = sum(int(event.payload.get("prompt_tokens") or 0) for event in calls)
        cached = sum(int(event.payload.get("cached_tokens") or 0) for event in calls)
        request_bytes = sum(int(event.payload.get("request_bytes") or 0) for event in calls)
        tool_chars = sum(int(event.payload.get("tool_schema_chars") or 0) for event in calls)
        estimated = sum(int(event.payload.get("estimated_prompt_tokens") or 0) for event in calls)
        measured = [event for event in calls if int(event.payload.get("request_bytes") or 0) > 0]
        compactions = [event for event in events if event.event_type == "chat.compact"]
        reasons = Counter(str(event.payload.get("reason") or "unknown") for event in compactions)
        retrievals = [event for event in events if event.event_type == "context.retrieval"]
        artifact_reads = [event for event in events if event.event_type == "context.artifact.read"]
        artifact_counts = Counter(
            str(event.payload.get("artifact_id") or "") for event in artifact_reads
        )
        confirmed = sum(
            event.event_type == "graph.fact.recorded" and event.payload.get("state") == "confirmed"
            for event in events
        )
        return PromptMetrics(
            model_calls=len(calls),
            prompt_tokens=prompt_tokens,
            cached_tokens=cached,
            cache_hit_ratio=(cached / prompt_tokens if prompt_tokens else None),
            request_bytes=request_bytes,
            tool_schema_chars=tool_chars,
            estimated_prompt_tokens=estimated,
            measured_samples=len(measured),
            tokens_per_byte=(round(prompt_tokens / request_bytes, 6) if request_bytes else None),
            estimate_error_ratio=(
                round(abs(estimated - prompt_tokens) / prompt_tokens, 6)
                if prompt_tokens and estimated
                else None
            ),
            compaction_count=len(compactions),
            compaction_reasons=dict(sorted(reasons.items())),
            retrieval_calls=len(retrievals),
            retrieval_hits=sum(int(event.payload.get("hits") or 0) for event in retrievals),
            artifact_reads=len(artifact_reads),
            repeated_artifact_reads=sum(max(0, count - 1) for count in artifact_counts.values()),
            confirmed_facts=confirmed,
            prompt_tokens_per_confirmed_fact=(
                round(prompt_tokens / confirmed, 6) if confirmed else None
            ),
        )


__all__ = ["ContextService", "PromptTelemetryService"]
