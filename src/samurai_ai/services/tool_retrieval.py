"""Deterministic stage/capability retrieval for prompts, never for tool authority."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from samurai_ai.domain.execution import ToolDefinition
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.retrieval import (
    DISCOVERY_TOOL_IDS,
    RetrievalItem,
    RetrievalMode,
    RetrievalQuery,
    RetrievalResult,
    retrieval_fingerprint,
)
from samurai_ai.execution.registry import ToolRegistry
from samurai_ai.services.operations import OperationService
from samurai_ai.storage.surface import SurfaceRepository

if TYPE_CHECKING:
    from samurai_ai.agents.provider import ToolSpec

_EXECUTION_CORE = frozenset({"catalog.list", "catalog.schema"})
_CHAT_CORE = frozenset(
    {
        "open_intent",
        "import_artifact",
        "finalize_result",
        "record_fact",
        "close_intent",
        "record_traffic",
        "propose_finding",
        "record_impact",
        "provision_tool",
        "check_scope",
        "add_scope",
        "remember_secret",
        "update_todo",
        "propose_plan",
        "resolve_review",
        "experiment_gene",
        "experiment_run",
        "experiment_log",
        "catalog_list",
        "catalog_schema",
    }
)
_CHAT_CAPABILITIES: dict[str, tuple[str, ...]] = {
    "shell_exec": ("shell", "process", "recon", "exploit"),
    "agent_spawn": ("orchestration",),
    "read_image": ("vision", "analysis"),
    "memory_learn": ("memory", "reporting"),
}
_PHASES: dict[str, frozenset[str]] = {
    "recon": frozenset({"recon", "scan", "http", "dns", "research", "shell", "process"}),
    "surface": frozenset({"recon", "scan", "http", "dns", "web", "shell", "process"}),
    "exploit": frozenset({"exploit", "analysis", "web", "session", "fuzz", "scan", "shell"}),
    "exploitation": frozenset({"exploit", "analysis", "web", "session", "fuzz", "scan", "shell"}),
    "post-exploitation": frozenset({"remote", "admin", "sessions", "exploit", "shell"}),
    "reporting": frozenset({"research", "analysis", "memory"}),
}
_ASSETS: dict[str, frozenset[str]] = {
    "host": frozenset({"recon", "scan", "dns"}),
    "service": frozenset({"recon", "scan", "research"}),
    "endpoint": frozenset({"http", "web", "forms", "session", "fuzz"}),
    "technology": frozenset({"research", "intel", "analysis"}),
}


class ToolRetrievalService:
    def __init__(
        self,
        operations: OperationService,
        registry: ToolRegistry,
        surfaces: SurfaceRepository,
        *,
        settings: Any = None,
    ) -> None:
        self.operations = operations
        self.registry = registry
        self.surfaces = surfaces
        self.settings = settings

    def mode(self) -> RetrievalMode:
        reader = getattr(self.settings, "get_setting", None)
        raw = reader("agent.tool_retrieval") if reader is not None else None
        try:
            return RetrievalMode(str(raw or "full").strip())
        except ValueError:
            return RetrievalMode.FULL

    def execution(
        self,
        query: RetrievalQuery,
        *,
        record: bool = True,
        discovery_only: bool = False,
    ) -> tuple[RetrievalResult, tuple[ToolDefinition, ...]]:
        definitions = tuple(self.registry.definitions())
        items = tuple(self._from_definition(definition) for definition in definitions)
        result = self.select(items, query)
        if discovery_only:
            included = tuple(item.id for item in items if item.id in DISCOVERY_TOOL_IDS)
            by_id = {item.id: item for item in items}
            result = result.model_copy(
                update={
                    "included_ids": included,
                    "selected_schema_chars": sum(by_id[item].schema_chars for item in included),
                }
            )
        selected = set(result.included_ids)
        if record:
            self.record(result)
        return result, tuple(item for item in definitions if item.id in selected)

    def chat(
        self, specs: tuple[ToolSpec, ...], query: RetrievalQuery, *, record: bool = True
    ) -> tuple[RetrievalResult, tuple[ToolSpec, ...]]:
        items = tuple(self._from_spec(spec) for spec in specs)
        result = self.select(items, query)
        selected = set(result.included_ids)
        if record:
            self.record(result)
        return result, tuple(spec for spec in specs if spec.name in selected)

    def select(self, items: tuple[RetrievalItem, ...], query: RetrievalQuery) -> RetrievalResult:
        mode = self.mode()
        nodes = self.surfaces.nodes(query.operation_id)
        effective_query = query
        if not query.asset_kinds and nodes:
            effective_query = query.model_copy(
                update={"asset_kinds": tuple(sorted({node.kind.value for node in nodes}))}
            )
        scored = [self._score(item, effective_query) for item in items]
        core = [item for item, _score, reason in scored if reason in {"core", "discovery-core"}]
        candidates = sorted(
            (
                entry
                for entry in scored
                if entry[2]
                not in {"core", "discovery-core", "offline-network", "prerequisite-missing"}
            ),
            key=lambda entry: (-entry[1], entry[0].id),
        )
        recommended_items = [*core, *[entry[0] for entry in candidates[: query.limit]]]
        recommended = tuple(dict.fromkeys(item.id for item in recommended_items))
        all_ids = tuple(item.id for item in items)
        included = all_ids if mode is not RetrievalMode.SHORTLIST else recommended
        reasons = {item.id: reason for item, _score, reason in scored}
        by_id = {item.id: item for item in items}
        full_chars = sum(item.schema_chars for item in items)
        surface = tuple(f"{node.id}:{node.revision}:{node.status.value}" for node in nodes)
        return RetrievalResult(
            operation_id=query.operation_id,
            mode=mode,
            included_ids=included,
            recommended_ids=recommended,
            omitted_ids=tuple(item for item in all_ids if item not in recommended),
            reasons=reasons,
            full_schema_chars=full_chars,
            selected_schema_chars=sum(by_id[item].schema_chars for item in included),
            recommended_schema_chars=sum(by_id[item].schema_chars for item in recommended),
            surface_fingerprint=retrieval_fingerprint(effective_query, items, surface),
        )

    def record(self, result: RetrievalResult) -> None:
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=result.operation_id,
                event_type="agent.tools.retrieval",
                payload=result.journal_view,
            )
        )

    def _from_definition(self, definition: ToolDefinition) -> RetrievalItem:
        return RetrievalItem(
            id=definition.id,
            capabilities=tuple(definition.capabilities),
            risk=definition.risk_class.value,
            read_only=definition.read_only,
            network=definition.network.reaches_network,
            core=definition.id in _EXECUTION_CORE or definition.id in DISCOVERY_TOOL_IDS,
            schema_chars=len(definition.model_dump_json()),
        )

    @staticmethod
    def _from_spec(spec: ToolSpec) -> RetrievalItem:
        return RetrievalItem(
            id=spec.name,
            capabilities=_CHAT_CAPABILITIES.get(spec.name, ()),
            risk="r0" if spec.name in DISCOVERY_TOOL_IDS else "r1",
            read_only=spec.name in _CHAT_CORE,
            core=spec.name in _CHAT_CORE or spec.name in DISCOVERY_TOOL_IDS,
            schema_chars=len(spec.model_dump_json()),
        )

    @staticmethod
    def _score(item: RetrievalItem, query: RetrievalQuery) -> tuple[RetrievalItem, int, str]:
        if item.core:
            return item, 1000, "discovery-core" if item.id in DISCOVERY_TOOL_IDS else "core"
        if query.offline and item.network:
            return item, -100, "offline-network"
        capabilities = set(item.capabilities)
        if {"remote", "admin", "sessions"} & capabilities and not query.authenticated:
            return item, -100, "prerequisite-missing"
        score = 0
        reasons = []
        phase_caps = _PHASES.get(query.phase, frozenset())
        if capabilities & phase_caps:
            score += 4
            reasons.append("stage")
        if query.specialization in capabilities:
            score += 3
            reasons.append("specialization")
        for asset in query.asset_kinds:
            if capabilities & _ASSETS.get(asset, frozenset()):
                score += 2
                reasons.append("asset")
        if query.authenticated and capabilities & {"session", "web", "auth"}:
            score += 2
            reasons.append("auth")
        if item.read_only:
            score += 1
        if not reasons:
            reasons.append("available")
        return item, score, "+".join(reasons)


__all__ = ["ToolRetrievalService"]
