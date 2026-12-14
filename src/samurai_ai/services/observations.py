"""Record and retrieve immutable observations without replacing their history."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Sequence

from samurai_ai.domain.execution import SecretRedactor, ToolResult, recovery_for
from samurai_ai.domain.observations import (
    Observation,
    ObservationDraft,
    ObservationKind,
    ObservationMatch,
    ObservationPrompt,
    ObservationQuery,
    relevance_score,
    semantic_fingerprint,
)
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.kernel import KernelService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.surface import SurfaceService
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.surface import SurfaceRepository


class ObservationError(ValueError):
    pass


class ObservationService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        repository: ObservationRepository,
        *,
        runs: ToolRunRepository | None = None,
        graph: GraphRepository | None = None,
        redactor: SecretRedactor | None = None,
        surface: SurfaceService | None = None,
        listeners: Sequence[Callable[[Observation], object]] = (),
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.repository = repository
        self.runs = runs or ToolRunRepository(operations.repository.database)
        self.graph = graph or GraphRepository(operations.repository.database)
        self.redactor = redactor or SecretRedactor()
        self.surface = surface or SurfaceService(
            operations,
            kernel,
            SurfaceRepository(operations.repository.database),
            repository,
        )
        self._listeners = tuple(listeners)

    def subscribe(self, listener: Callable[[Observation], object]) -> None:
        self._listeners = (*self._listeners, listener)

    def record(
        self,
        result: ToolResult,
        drafts: Sequence[ObservationDraft] = (),
        *,
        intent_id: str | None = None,
    ) -> tuple[Observation, ...]:
        run = result.run
        self.operations.get(run.operation_id)
        persisted = self.runs.get_run(run.id)
        if persisted is None or persisted.operation_id != run.operation_id:
            raise ObservationError("observation run is missing or belongs to another operation")
        if persisted.status is not run.status or persisted.version != run.version:
            raise ObservationError("observation must name the persisted terminal run")
        if intent_id is not None:
            intent = self.graph.get(intent_id)
            if (
                intent is None
                or intent.operation_id != run.operation_id
                or intent.kind.value != "intent"
            ):
                raise ObservationError("observation intent is missing or foreign")
            if run.task_id is not None and intent.task_id != run.task_id:
                raise ObservationError("observation intent belongs to another task")
        raw_artifact_id = result.artifact_ids[0] if result.artifact_ids else None
        if raw_artifact_id is not None:
            artifact = self.kernel.kernel.get_artifact(raw_artifact_id)
            if (
                artifact is None
                or artifact.operation_id != run.operation_id
                or artifact.source_run_id != run.id
            ):
                raise ObservationError("raw artifact must be bound to the observed source run")
        selected = tuple(drafts) or (self._generic(result),)
        recorded: list[Observation] = []
        database = self.operations.repository.database
        with database.transaction():
            for draft in selected:
                value = self.redactor.redact(draft.value).text[:4000].strip()
                if not value:
                    continue
                assets = tuple(self.redactor.redact(asset).text[:300] for asset in draft.asset_refs)
                fingerprint = semantic_fingerprint(
                    tool_id=run.tool_id,
                    kind=draft.kind,
                    value=value,
                    asset_refs=assets,
                )
                existing = self.repository.fingerprint_matches(run.operation_id, fingerprint)
                observation = Observation(
                    operation_id=run.operation_id,
                    task_id=run.task_id,
                    intent_id=intent_id,
                    run_id=run.id,
                    tool_id=run.tool_id,
                    tool_version=run.tool_version,
                    asset_refs=assets,
                    kind=draft.kind,
                    value=value,
                    confidence=draft.confidence,
                    raw_artifact_id=raw_artifact_id,
                    artifact_ids=result.artifact_ids,
                    fingerprint=fingerprint,
                    duplicate_of=existing[0].id if existing else None,
                    parser_version=draft.parser_version,
                )
                self.repository.add(observation)
                self.operations.repository.append_event(
                    OperationEvent(
                        operation_id=run.operation_id,
                        event_type="observation.recorded",
                        payload={
                            "observation_id": observation.id,
                            "run_id": run.id,
                            "task_id": run.task_id,
                            "intent_id": intent_id,
                            "kind": observation.kind.value,
                            "fingerprint": fingerprint,
                            "duplicate_of": observation.duplicate_of,
                            "raw_artifact_id": raw_artifact_id,
                        },
                    )
                )
                recorded.append(observation)
        if not recorded:
            raise ObservationError("tool result produced no non-empty observation")
        for observation in recorded:
            try:
                self.surface.apply_observation(observation)
            except Exception as exc:
                self.operations.repository.append_event(
                    OperationEvent(
                        operation_id=observation.operation_id,
                        event_type="surface.observation-rejected",
                        payload={
                            "observation_id": observation.id,
                            "error_type": type(exc).__name__,
                        },
                    )
                )
            for listener in self._listeners:
                try:
                    listener(observation)
                except Exception as exc:
                    self.operations.repository.append_event(
                        OperationEvent(
                            operation_id=observation.operation_id,
                            event_type="observation.listener-rejected",
                            payload={
                                "observation_id": observation.id,
                                "listener": getattr(
                                    listener, "__qualname__", type(listener).__name__
                                )[:200],
                                "error_type": type(exc).__name__,
                            },
                        )
                    )
        return tuple(recorded)

    def get(self, operation_id: str, observation_id: str) -> Observation:
        observation = self.repository.get(observation_id, operation_id=operation_id)
        if observation is None:
            raise ObservationError("observation is missing or belongs to another operation")
        return observation

    def retrieve(self, query: ObservationQuery) -> ObservationPrompt:
        self.operations.get(query.operation_id)
        observations = self.repository.for_operation(query.operation_id)
        latest = None
        if query.latest_run_id is not None:
            candidates = [item for item in observations if item.run_id == query.latest_run_id]
            latest = candidates[-1] if candidates else None
        else:
            candidates = [
                item
                for item in observations
                if query.task_id is None or item.task_id == query.task_id
            ]
            latest = candidates[-1] if candidates else None
        grouped: dict[str, list[Observation]] = defaultdict(list)
        for observation in observations:
            if latest is not None and observation.fingerprint == latest.fingerprint:
                continue
            grouped[observation.fingerprint].append(observation)
        matches: list[ObservationMatch] = []
        for group in grouped.values():
            representative = max(
                group,
                key=lambda item: (
                    relevance_score(item, query),
                    item.created_at,
                    item.id,
                ),
            )
            matches.append(
                ObservationMatch(
                    observation=representative,
                    related_ids=tuple(item.id for item in group if item.id != representative.id),
                    score=relevance_score(representative, query),
                )
            )
        matches.sort(
            key=lambda match: (
                match.score,
                match.observation.created_at,
                match.observation.id,
            ),
            reverse=True,
        )
        return ObservationPrompt(latest=latest, matches=tuple(matches[: query.limit]))

    @staticmethod
    def _generic(result: ToolResult) -> ObservationDraft:
        run = result.run
        parts = [f"status={run.status.value} exit={run.exit_code}"]
        if run.failure_class is not None:
            recovery = recovery_for(run.failure_class)
            parts.append(
                f"failure_class={run.failure_class.value} "
                f"recovery={recovery.value if recovery else 'none'} "
                f"external_outcome={run.external_outcome.value}"
            )
        if run.failure_detail_redacted:
            parts.append(f"failure_detail: {run.failure_detail_redacted[:700]}")
        if result.stdout.strip():
            parts.append(result.stdout.strip()[:2400])
        if result.stderr.strip():
            parts.append(f"stderr:\n{result.stderr.strip()[:700]}")
        return ObservationDraft(
            kind=ObservationKind.GENERIC,
            value="\n".join(parts),
            parser_version=f"{run.tool_id}@{run.tool_version}",
        )


__all__ = ["ObservationError", "ObservationService"]
