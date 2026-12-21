"""Parser role: strict structured-output parsing with bounded retries.

Model text must be a single JSON object matching the MasterOutput or
ExecutorOutput schema (no prose, no markdown fences). Schema mismatches and
invalid JSON raise AgentOutputError; the orchestrator retries with a
corrective prompt at most twice and then fails the step — never silently.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import ValidationError

from samurai_ai.domain.agents import (
    AgentCommand,
    AgentOutputError,
    ExecutorOutput,
    MasterOutput,
)

MAX_PARSE_RETRIES = 2
_COMMAND_TYPES = frozenset(
    {
        "request_tool_run",
        "note",
        "open_intent",
        "test_intent",
        "record_fact",
        "close_intent",
        "validate_finding",
        "propose_finding",
        "propose_hypothesis",
        "record_impact",
        "ask_operator",
        "complete_task",
        "fail",
    }
)


def _extract_json_object(text: str) -> dict[str, Any]:
    candidate = text.strip()
    if candidate.startswith("```"):
        candidate = candidate.strip("`").strip()
        if candidate.startswith("json"):
            candidate = candidate[4:].strip()
    try:
        # models leave raw newlines and tabs inside strings; strict=False is the
        # only difference, structure is still validated afterwards
        decoded = json.loads(candidate, strict=False)
    except json.JSONDecodeError as exc:
        raise AgentOutputError(f"model output is not valid JSON: {exc}") from exc
    if not isinstance(decoded, dict):
        raise AgentOutputError("model output must be a single JSON object")
    return decoded


def parse_master_output(text: str) -> MasterOutput:
    payload = _stringify_steps(_extract_json_object(text))
    try:
        return MasterOutput.model_validate(payload)
    except ValidationError as exc:
        raise AgentOutputError(f"master output failed schema validation: {exc}") from exc


def _lift_bare_commands(
    payload: dict[str, Any], *, intent_id: str | None = None
) -> dict[str, Any]:
    """A command written as a bare type string becomes ``{"type": ...}``.

    Small models do this constantly, and the command schema itself stays strict
    — only the wrapping shape is repaired, never the fields.
    """
    commands = payload.get("commands")
    if isinstance(commands, list):
        payload = dict(payload)
        payload["commands"] = [
            _repair_command(item, intent_id=intent_id) for item in commands
        ]
    return payload


def _stringify_steps(payload: dict[str, Any]) -> dict[str, Any]:
    """A step written as an object becomes the sentence it was meant to be."""
    steps = payload.get("steps")
    if not isinstance(steps, list):
        return payload
    repaired = []
    for step in steps:
        if isinstance(step, dict):
            repaired.append(", ".join(f"{key}={value}" for key, value in step.items()))
        else:
            repaired.append(step)
    return {**payload, "steps": repaired}


def _unwrap_json_tool_id(item: dict[str, Any]) -> dict[str, Any]:
    """A whole command object pasted into ``tool_id`` replaces the command."""
    tool_id = item.get("tool_id")
    if not (isinstance(tool_id, str) and tool_id.lstrip().startswith("{")):
        return item
    try:
        inner = json.loads(tool_id, strict=False)
    except json.JSONDecodeError:
        return item
    if isinstance(inner, dict) and isinstance(inner.get("type"), str):
        return inner
    return item


def _repair_command(item: Any, *, intent_id: str | None = None) -> Any:
    """Repair the shapes small models reach for instead of a command."""
    if isinstance(item, str):
        if item in _COMMAND_TYPES:
            return {"type": item}
        return {"type": "request_tool_run", "tool_id": item}
    if not isinstance(item, dict):
        return item
    item = _unwrap_json_tool_id(item)
    known = item.get("type")
    if (
        isinstance(known, str)
        and known not in _COMMAND_TYPES
        and "." in known
        and not item.get("tool_id")
    ):
        # `{"type": "local.echo", "params": {...}}` — a tool id where the
        # command name belongs; the fields are already in the right place.
        # Unknown snake_case command names (e.g. write_memory) stay invalid.
        item = {**item, "type": "request_tool_run", "tool_id": known}
        known = "request_tool_run"
    if known == "request_tool_run":
        # Models often use the common "parameters"/"arguments" spelling or
        # flatten parameters next to tool_id. Keep the command schema strict,
        # but normalize those transport shapes before validation.
        params = item.get("params")
        merged = dict(params) if isinstance(params, dict) else {}
        aliases: set[str] = set()
        for alias in ("parameters", "arguments", "args"):
            value = item.get(alias)
            if isinstance(value, dict):
                merged = {**value, **merged}
                aliases.add(alias)
        if set(merged) == {"parameters"} and isinstance(merged["parameters"], dict):
            merged = dict(merged["parameters"])
        extras = {
            key: value
            for key, value in item.items()
            if key not in {"type", "tool_id", "params", *aliases}
        }
        if aliases or extras or merged:
            merged.update(extras)
            item = {
                **{k: v for k, v in item.items() if k not in aliases and k not in extras},
                "params": merged,
            }
        if item.get("tool_id") == "shell.exec" and isinstance(item.get("params"), dict):
            item = {
                **item,
                "params": {
                    key: value
                    for key, value in item["params"].items()
                    if key == "command"
                },
            }
    if known == "record_fact":
        item = dict(item)
        polarity = item.pop("polarity", None)
        if isinstance(polarity, str) and "negative" not in item:
            value = polarity.strip().casefold()
            if value in {"negative", "neg", "refuted", "false"}:
                item["negative"] = True
            elif value in {"positive", "pos", "confirmed", "true"}:
                item["negative"] = False
        for alias in ("fact", "text", "description"):
            if not item.get("summary") and isinstance(item.get(alias), str):
                item["summary"] = item[alias]
        item = {
            key: value
            for key, value in item.items()
            if key
            in {
                "type",
                "intent_id",
                "summary",
                "artifact_ids",
                "run_ids",
                "negative",
                "oracle",
                "observation_scope",
            }
        }
    if known == "close_intent":
        if not item.get("intent_id") and intent_id:
            item = {**item, "intent_id": intent_id}
        aliases_close = ("status", "result", "verdict")
        raw_outcome = item.get("outcome")
        if not isinstance(raw_outcome, str):
            for alias in aliases_close:
                if isinstance(item.get(alias), str):
                    raw_outcome = item[alias]
                    item = {k: v for k, v in item.items() if k != alias}
                    break
        if not isinstance(raw_outcome, str):
            raw_outcome = "done"
        if isinstance(raw_outcome, str):
            normalized = {
                "complete": "done",
                "completed": "done",
                "success": "done",
                "succeeded": "done",
                "failed": "exhausted",
                "error": "exhausted",
            }.get(raw_outcome.strip().casefold(), raw_outcome.strip())
            item = {**item, "outcome": normalized}
        if not isinstance(item.get("reason"), str):
            for alias in ("summary", "detail", "message"):
                if isinstance(item.get(alias), str):
                    item = {**item, "reason": item[alias][:500]}
                    break
        item = {
            key: value
            for key, value in item.items()
            if key in {"type", "intent_id", "outcome", "reason"}
        }
    return item


def parse_executor_output(
    text: str, *, intent_id: str | None = None
) -> tuple[AgentCommand, ...]:
    payload = _lift_bare_commands(_extract_json_object(text), intent_id=intent_id)
    # an envelope key the model added (a blackboard echo, a note) is dropped;
    # the command objects themselves stay strict
    payload = {key: value for key, value in payload.items() if key == "commands"}
    try:
        output = ExecutorOutput.model_validate(payload)
    except ValidationError as exc:
        raise AgentOutputError(f"executor output failed schema validation: {exc}") from exc
    return output.commands


def corrective_prompt(original: str, error: AgentOutputError) -> str:
    return (
        "Your previous output was rejected by the output parser.\n"
        f"Parser error: {error}\n"
        "Respond with exactly one JSON object matching the required schema, "
        "no prose and no markdown fences.\n"
        f"Original request:\n{original}"
    )
