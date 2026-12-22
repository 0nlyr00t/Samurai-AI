"""Governed three-request differential probe over the existing web-session service."""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

from samurai_ai.domain.differential import ProbeLocation, ProbeRequest, ProbeResponse, ProbeSpec
from samurai_ai.domain.execution import (
    NetworkAccess,
    ToolDefinition,
    ToolExecutionError,
    ToolKind,
)
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.registry import ToolOutput
from samurai_ai.services.differential_probes import assess_probe, build_probe_requests
from samurai_ai.services.web_sessions import WebSessionService


class DifferentialProbeTool:
    """One governed ToolRun containing baseline, control and one mutation."""

    web_session_native = True

    def __init__(self, service: WebSessionService | None = None) -> None:
        self.service = service
        self._definition = ToolDefinition(
            id="web.differential",
            version=1,
            kind=ToolKind.HTTP,
            description=(
                "Compare baseline, benign control and one single-parameter HTTP mutation; "
                "returns a candidate signal, never a finding"
            ),
            risk_class=RiskClass.R3,
            read_only=False,
            execution_mode="sequential",
            network=NetworkAccess.DIRECT,
            timeout_seconds=300,
            output_limit_bytes=65536,
            parameters={
                "type": "object",
                "properties": {
                    "target": {"type": "string", "minLength": 1, "maxLength": 2048},
                    "parameter": {"type": "string", "minLength": 1, "maxLength": 128},
                    "location": {"type": "string", "enum": ["query", "header", "body"]},
                    "control_value": {"type": "string", "maxLength": 4096},
                    "mutation_value": {"type": "string", "maxLength": 4096},
                    "session_id": {"type": "string", "minLength": 1, "maxLength": 64},
                    "auth_context": {"type": "string", "maxLength": 64},
                    "rationale": {"type": "string", "minLength": 1, "maxLength": 500},
                },
                "required": [
                    "target",
                    "parameter",
                    "location",
                    "control_value",
                    "mutation_value",
                    "session_id",
                    "rationale",
                ],
                "additionalProperties": False,
            },
            capabilities=("web", "session", "http", "differential"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        service = params.get("_web_service") or self.service
        if not isinstance(service, WebSessionService):
            raise ToolExecutionError("web.differential requires the governed web session service")
        spec = ProbeSpec(
            id=str(params.get("_run_id") or "probe"),
            target=str(params["target"]),
            parameter=str(params["parameter"]),
            location=ProbeLocation(str(params["location"])),
            control_value=str(params["control_value"]),
            mutation_value=str(params["mutation_value"]),
            rationale=str(params["rationale"]),
        )
        if not scope.evaluate(spec.target).allowed:
            raise ToolExecutionError("differential probe target is outside scope")
        operation_id = str(params.get("_operation_id") or "")
        requested_session = str(params["session_id"])
        auth_context = str(params.get("auth_context") or "default")
        if service.repository.get(operation_id, requested_session) is None:
            opened = asyncio.run(
                service.execute(
                    operation_id,
                    {
                        "action": "open",
                        "name": requested_session,
                        "auth_context": auth_context,
                    },
                )
            )
            session_id = opened.session_id
        else:
            session_id = requested_session
        requests = build_probe_requests(
            spec,
            session_id=session_id,
            auth_context=auth_context,
        )
        responses = [
            _execute(
                service,
                operation_id,
                request,
                timeout_seconds=params.get("_timeout_seconds"),
            )
            for request in requests
        ]
        assessment = assess_probe(*responses)
        payload = {
            "probe_id": spec.id,
            "assessment": assessment.model_dump(mode="json"),
            "responses": [
                {
                    "role": request.role.value,
                    "status": response.status,
                    "elapsed_ms": response.elapsed_ms,
                    "content_type": response.content_type,
                }
                for request, response in zip(requests, responses, strict=True)
            ],
        }
        return ToolOutput(
            stdout=json.dumps(payload, ensure_ascii=False),
            stderr="",
            exit_code=0,
            observations=(
                ObservationDraft(
                    kind=ObservationKind.ENDPOINT,
                    value=f"probe={spec.id} signal={assessment.signal.value} target={spec.target}",
                    asset_refs=(spec.target,),
                    parser_version="differential-probe-v1",
                ),
            ),
        )


def _execute(
    service: WebSessionService,
    operation_id: str,
    request: ProbeRequest,
    *,
    timeout_seconds: float | None = None,
) -> ProbeResponse:
    started = time.monotonic()
    params = dict(request.params)
    if timeout_seconds is not None:
        params["_timeout_seconds"] = timeout_seconds
    result = asyncio.run(service.execute(operation_id, params))
    if result.unknown or result.failure_class is not None or not result.traffic:
        raise ToolExecutionError(f"{request.role.value} probe was not reliably observed")
    observed = result.traffic[-1]
    return ProbeResponse(
        status=int(observed["status"]),
        body_text=str(observed.get("response_body") or ""),
        elapsed_ms=(time.monotonic() - started) * 1000,
        content_type=str(observed.get("content_type") or ""),
    )


__all__ = ["DifferentialProbeTool"]
