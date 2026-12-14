"""Read-only governed tool discovery; schemas are data, not execution authority."""

from __future__ import annotations

import json
from typing import Any

from samurai_ai.domain.execution import (
    NetworkAccess,
    ToolDefinition,
    ToolExecutionError,
    ToolKind,
    ToolValidationError,
)
from samurai_ai.domain.kernel import RiskClass
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.execution.registry import ToolOutput, ToolRegistry


class CatalogListTool:
    catalog_native = True

    def __init__(self) -> None:
        self._definition = ToolDefinition(
            id="catalog.list",
            version=1,
            kind=ToolKind.LOCAL,
            description="List registered tools and capabilities without full schemas",
            risk_class=RiskClass.R0,
            read_only=True,
            network=NetworkAccess.NONE,
            timeout_seconds=5,
            output_limit_bytes=32768,
            parameters={
                "type": "object",
                "properties": {
                    "capability": {"type": "string", "maxLength": 64},
                    "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                },
                "additionalProperties": False,
            },
            capabilities=("catalog", "discovery"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        registry = _registry(params)
        capability = str(params.get("capability", "")).strip().lower()
        limit = int(params.get("limit", 50))
        entries = []
        for definition in registry.definitions():
            if capability and capability not in definition.capabilities:
                continue
            entries.append(
                {
                    "id": definition.id,
                    "version": definition.version,
                    "description": definition.description[:200],
                    "risk": definition.risk_class.value,
                    "read_only": definition.read_only,
                    "capabilities": list(definition.capabilities),
                }
            )
        omitted = max(0, len(entries) - limit)
        entries = entries[:limit]
        while entries:
            encoded = json.dumps(
                {"tools": entries, "omitted": omitted}, ensure_ascii=False
            ).encode()
            if len(encoded) <= self._definition.output_limit_bytes:
                break
            entries.pop()
            omitted += 1
        else:
            encoded = b'{"tools":[],"omitted":0}'
        return ToolOutput(stdout=encoded.decode(), stderr="", exit_code=0)


class CatalogSchemaTool:
    catalog_native = True

    def __init__(self) -> None:
        self._definition = ToolDefinition(
            id="catalog.schema",
            version=1,
            kind=ToolKind.LOCAL,
            description="Return the full registered schema for one tool ID",
            risk_class=RiskClass.R0,
            read_only=True,
            network=NetworkAccess.NONE,
            timeout_seconds=5,
            output_limit_bytes=65536,
            parameters={
                "type": "object",
                "properties": {
                    "tool_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "version": {"type": "integer", "minimum": 1},
                },
                "required": ["tool_id"],
                "additionalProperties": False,
            },
            capabilities=("catalog", "discovery"),
        )

    @property
    def definition(self) -> ToolDefinition:
        return self._definition

    def invoke(self, params: dict[str, Any], scope: ScopeContract) -> ToolOutput:
        registry = _registry(params)
        adapter = registry.get(str(params["tool_id"]), params.get("version"))
        encoded = adapter.definition.model_dump_json().encode()
        if len(encoded) > self._definition.output_limit_bytes:
            raise ToolValidationError("tool schema exceeds the bounded catalog output")
        return ToolOutput(stdout=encoded.decode(), stderr="", exit_code=0)


def _registry(params: dict[str, Any]) -> ToolRegistry:
    registry = params.get("_tool_registry")
    if not isinstance(registry, ToolRegistry):
        raise ToolExecutionError("catalog registry is unavailable")
    return registry


__all__ = ["CatalogListTool", "CatalogSchemaTool"]
