"""Closed-schema governed adapter for stateful raw-HTTP/DOM WebSessions."""

from __future__ import annotations

import asyncio
import json
from typing import Any

from samurai_ai.domain.execution import (
    NetworkAccess,
    ToolDefinition,
    ToolKind,
    ToolValidationError,
)
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.observations import ObservationDraft, ObservationKind
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.domain.vault import SECRET_PLACEHOLDER
from samurai_ai.execution.registry import ToolOutput
from samurai_ai.services.web_sessions import WebSessionService

_ACTIONS = (
    "open",
    "navigate",
    "click",
    "fill",
    "submit",
    "wait",
    "request",
    "replay",
    "snapshot",
    "close",
)


class WebSessionTool:
    web_session_native = True

    def __init__(self, service: WebSessionService | None = None) -> None:
        self.service = service
        self._definition = ToolDefinition(
            id="web.session",
            version=1,
            kind=ToolKind.HTTP,
            description=(
                "Governed stateful raw-HTTP/DOM workflow with named auth contexts, "
                "scoped redirects/forms and evidence; no JavaScript rendering"
            ),
            risk_class=RiskClass.R3,
            execution_mode="sequential",
            network=NetworkAccess.DIRECT,
            timeout_seconds=300,
            output_limit_bytes=262144,
            parameters={
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": list(_ACTIONS)},
                    "session_id": {"type": "string", "maxLength": 64},
                    "name": {"type": "string", "maxLength": 64},
                    "auth_context": {"type": "string", "maxLength": 64},
                    "identity_id": {"type": "string", "maxLength": 64},
                    "url": {"type": "string", "maxLength": 2048},
                    "method": {"type": "string", "enum": ["GET", "HEAD", "POST"]},
                    "body": {"type": "string", "maxLength": 65536},
                    "headers": {
                        "type": "object",
                        "maxProperties": 32,
                        "additionalProperties": {"type": "string", "maxLength": 4096},
                    },
                    "max_redirects": {"type": "integer", "minimum": 0, "maximum": 5},
                    "selector": {"type": "string", "maxLength": 512},
                    "form": {"type": "string", "maxLength": 512},
                    "field": {"type": "string", "maxLength": 200},
                    "value": {"type": "string", "maxLength": 4096},
                    "username": {"type": "string", "maxLength": 1024},
                    "password": {"type": "string", "maxLength": 1024},
                    "template_id": {"type": "string", "maxLength": 64},
                    "template_version": {"type": "integer", "minimum": 1},
                    "save_as": {"type": "string", "maxLength": 64},
                    "wait_seconds": {"type": "number", "minimum": 0, "maximum": 30},
                },
                "required": ["action"],
                "additionalProperties": False,
            },
            capabilities=("web", "session", "http", "forms", "stateful"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def validate_secrets(self, params: dict[str, Any]) -> None:
        if params["action"] == "fill" and not self._vault_reference(params.get("value")):
            raise ToolValidationError("web fill value must be one vault {{secret:name}} reference")
        if params["action"] == "open":
            for name in ("username", "password"):
                value = params.get(name)
                if value is not None and not self._vault_reference(value):
                    raise ToolValidationError(
                        f"web open {name} must be one vault {{secret:name}} reference"
                    )
        if params["action"] == "request":
            headers = params.get("headers") or {}
            if isinstance(headers, dict):
                for name, value in headers.items():
                    if str(name).casefold() in {
                        "authorization", "proxy-authorization", "x-api-key", "api-key",
                        "x-auth-token",
                    } and not self._vault_reference(value):
                        raise ToolValidationError(
                            f"web header {name} must be one vault {{secret:name}} reference"
                        )

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        service = params.get("_web_service") or self.service
        if not isinstance(service, WebSessionService):
            raise ToolValidationError("web.session requires the governed execution session service")
        result = asyncio.run(service.execute(str(params.get("_operation_id", "")), params))
        failed = (
            result.unknown or result.failure_class is not None or result.status.startswith("failed")
        )
        observations: tuple[ObservationDraft, ...] = ()
        if result.url and scope.evaluate(result.url).allowed:
            observations = (
                ObservationDraft(
                    kind=ObservationKind.ENDPOINT,
                    value=f"url={result.url} action={result.action.value} state={result.status}",
                    asset_refs=(result.url,),
                    parser_version="web-session-v1",
                ),
            )
        return ToolOutput(
            stdout=json.dumps(result.public(), ensure_ascii=False),
            stderr="",
            exit_code=1 if failed else 0,
            unknown=result.unknown,
            failure_class=result.failure_class,
            external_outcome=result.external_outcome,
            secrets=result.secrets,
            traffic=result.traffic,
            observations=observations,
            request_template=result.template,
        )

    @staticmethod
    def _vault_reference(value: object) -> bool:
        return isinstance(value, str) and SECRET_PLACEHOLDER.fullmatch(value) is not None


__all__ = ["WebSessionTool"]
