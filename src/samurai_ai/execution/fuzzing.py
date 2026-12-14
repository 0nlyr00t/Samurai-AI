"""Closed-schema orchestration adapter for governed parameter/API campaigns."""

from __future__ import annotations

from typing import Any

from samurai_ai.domain.execution import (
    ExternalOutcome,
    FailureClass,
    NetworkAccess,
    ToolDefinition,
    ToolKind,
    ToolValidationError,
)
from samurai_ai.domain.fuzzing import (
    FUZZER_VERSION,
    CampaignStatus,
    FuzzCampaignResult,
)
from samurai_ai.domain.kernel import ArtifactKind, RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.registry import ProducedArtifact, ToolOutput
from samurai_ai.services.fuzzing import FuzzingService

_LIMIT_PROPERTIES: dict[str, Any] = {
    "max_requests": {"type": "integer", "minimum": 3, "maximum": 128},
    "max_per_endpoint": {"type": "integer", "minimum": 3, "maximum": 64},
    "max_seconds": {"type": "number", "exclusiveMinimum": 0, "maximum": 900},
    "max_corpus_per_parameter": {"type": "integer", "minimum": 3, "maximum": 16},
    "initial_seeds_per_parameter": {"type": "integer", "minimum": 1, "maximum": 4},
    "max_redirects": {"type": "integer", "minimum": 0, "maximum": 5},
    "min_interval_seconds": {"type": "number", "minimum": 0, "maximum": 5},
}


class ApiFuzzTool:
    fuzz_native = True

    def __init__(self, service: FuzzingService | None = None) -> None:
        self.service = service
        self._definition = ToolDefinition(
            id="api.fuzz",
            version=1,
            kind=ToolKind.HTTP,
            description=(
                "Plan, run or inspect a bounded typed parameter/API campaign. "
                "Every probe is a separate governed WebSession run; clusters are candidates only"
            ),
            risk_class=RiskClass.R3,
            execution_mode="sequential",
            network=NetworkAccess.DIRECT,
            timeout_seconds=900,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["plan", "run", "status"]},
                    "campaign_id": {"type": "string", "maxLength": 64},
                    "session_id": {"type": "string", "maxLength": 64},
                    "template_id": {"type": "string", "maxLength": 64},
                    "auth_context": {"type": "string", "maxLength": 64},
                    "schema_artifact_id": {"type": "string", "maxLength": 64},
                    "schema_kind": {"type": "string", "enum": ["openapi", "graphql"]},
                    "seed_artifact_id": {"type": "string", "maxLength": 64},
                    "allow_state_changing": {"type": "boolean", "default": False},
                    "limits": {
                        "type": "object",
                        "properties": _LIMIT_PROPERTIES,
                        "additionalProperties": False,
                    },
                    "web_approval_id": {"type": "string", "maxLength": 64},
                    "max_new_requests": {"type": "integer", "minimum": 1, "maximum": 128},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            capabilities=("web", "api", "fuzzing", "parameters", "openapi", "graphql"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        del scope
        service = params.get("_fuzz_service") or self.service
        if not isinstance(service, FuzzingService):
            raise ToolValidationError("api.fuzz requires the runtime FuzzingService")
        operation_id = str(params.get("_operation_id", ""))
        action = str(params["action"])
        if action == "plan":
            if not params.get("session_id") or not params.get("template_id"):
                raise ToolValidationError("api.fuzz plan requires session_id and template_id")
            result = service.plan(operation_id, params)
        elif action == "status":
            result = service.status(operation_id, _campaign_id(params))
        else:
            if not params.get("web_approval_id"):
                raise ToolValidationError("api.fuzz run requires a separate web_approval_id")
            result = service.run(
                operation_id,
                _campaign_id(params),
                web_approval_id=str(params["web_approval_id"]),
                task_id=params.get("_task_id"),
                intent_id=params.get("_intent_id"),
                session_id=params.get("session_id"),
                max_new_requests=params.get("max_new_requests"),
            )
        failed = result.status in (
            CampaignStatus.BLOCKED,
            CampaignStatus.INCONCLUSIVE,
            CampaignStatus.EXHAUSTED,
        )
        failure_class = _failure_class(result) if failed else None
        payload = result.model_dump_json()
        artifact = ProducedArtifact(
            id=f"art_fuzz_{str(params.get('_run_id', ''))}",
            kind=ArtifactKind.COMMAND_OUTPUT,
            data=payload.encode(),
            summary=f"Parameter fuzz campaign {result.campaign_id} ({FUZZER_VERSION})",
            extension="json",
            metadata={
                "fuzzer": FUZZER_VERSION,
                "campaign_id": result.campaign_id,
                "status": result.status.value,
                "requests_executed": result.requests_executed,
                "candidate_count": len(result.candidates),
            },
        )
        return ToolOutput(
            stdout=payload,
            stderr="",
            exit_code=1 if failed else 0,
            failure_class=failure_class,
            external_outcome=(
                ExternalOutcome.OBSERVED if action == "run" else ExternalOutcome.NOT_ATTEMPTED
            ),
            artifacts=(artifact,),
            observations=_candidate_observations(result),
        )


def _campaign_id(params: dict[str, Any]) -> str:
    campaign_id = str(params.get("campaign_id") or "")
    if not campaign_id:
        raise ToolValidationError("api.fuzz run/status requires campaign_id")
    return campaign_id


def _failure_class(result: FuzzCampaignResult) -> FailureClass:
    if result.status is CampaignStatus.EXHAUSTED:
        return FailureClass.BUDGET
    if result.unknown:
        return FailureClass.TRANSPORT_UNKNOWN
    if result.stop_reason == "rate-limit-or-waf":
        return FailureClass.RATE_LIMIT
    if result.stop_reason in (
        "response-evidence-missing-or-failed",
        "response-template-missing",
        "baseline-unavailable",
        "truncated-or-redacted-evidence",
        "interrupted-request-unknown",
    ):
        return FailureClass.PARSER
    return FailureClass.POLICY


def _candidate_observations(result: FuzzCampaignResult) -> tuple[ObservationDraft, ...]:
    drafts: list[ObservationDraft] = []
    for candidate in result.candidates:
        value = (
            f"candidate={candidate.id} campaign={candidate.campaign_id} "
            f"request={candidate.request_id} parameter={candidate.parameter_key} "
            f"seed_class={candidate.seed_class.value} cluster={candidate.cluster.fingerprint} "
            f"reason={candidate.reason} run={candidate.source_run_id} "
            f"traffic={candidate.reproduction_traffic_id} control={candidate.control_traffic_id} "
            f"template={candidate.request_template_id}@{candidate.request_template_version} "
            f"control_template={candidate.control_template_id}@{candidate.control_template_version}"
        )
        drafts.append(
            ObservationDraft(
                kind=ObservationKind.CANDIDATE,
                value=value,
                asset_refs=(candidate.target_asset,),
                confidence=0.5,
                parser_version=FUZZER_VERSION,
            )
        )
    return tuple(drafts)


__all__ = ["ApiFuzzTool"]
