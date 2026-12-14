"""Governed R2 adapter for cached, closed-source researcher lookups."""

from __future__ import annotations

from typing import Any

from samurai_ai.domain.execution import NetworkAccess, ToolDefinition, ToolKind, ToolValidationError
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.observations import ObservationDraft
from samurai_ai.domain.parsing import ParserId
from samurai_ai.domain.research import ResearchResult, ResearchSource, ResearchStatus
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.parsers import default_parser_registry
from samurai_ai.execution.registry import ToolOutput
from samurai_ai.services.researcher import ResearcherService


class ResearchLookupTool:
    research_native = True

    def __init__(self, service: ResearcherService | None = None) -> None:
        self.service = service
        self._definition = ToolDefinition(
            id="research.lookup",
            version=1,
            kind=ToolKind.HTTP,
            description=(
                "Resolve a queued product/version research request through a closed "
                "intel source or fresh local cache; returns cited drafts only"
            ),
            risk_class=RiskClass.R2,
            read_only=True,
            execution_mode="sequential",
            network=NetworkAccess.DIRECT,
            timeout_seconds=60,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "request_id": {"type": "string", "minLength": 1, "maxLength": 64},
                    "source": {
                        "type": "string",
                        "enum": [source.value for source in ResearchSource],
                    },
                },
                "required": ["request_id"],
                "additionalProperties": False,
            },
            capabilities=("research", "intel", "citations", "cache"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        service = params.get("_research_service") or self.service
        if not isinstance(service, ResearcherService):
            raise ToolValidationError("research.lookup requires the runtime ResearcherService")
        source = ResearchSource(params["source"]) if params.get("source") else None
        result = service.lookup(
            str(params.get("_operation_id", "")), str(params["request_id"]), source=source
        )
        response = result.response
        traffic: tuple[dict[str, object], ...] = ()
        if response is not None and not result.cache_hit:
            traffic = (
                {
                    "method": response.method,
                    "url": response.url,
                    "status": response.status,
                    "request_body": response.request_body,
                    "response_body": response.text,
                },
            )
        return ToolOutput(
            stdout=result.model_dump_json(exclude={"response"}),
            stderr="",
            exit_code=0 if result.status is ResearchStatus.COMPLETED else 1,
            failure_class=result.failure_class,
            external_outcome=result.external_outcome,
            traffic=traffic,
            observations=self.observation_drafts(result),
        )

    @staticmethod
    def observation_drafts(result: ResearchResult) -> tuple[ObservationDraft, ...]:
        parsed = default_parser_registry().parse(
            ParserId.RESEARCH, result.model_dump_json(exclude={"response"})
        )
        return parsed.observations


__all__ = ["ResearchLookupTool"]
