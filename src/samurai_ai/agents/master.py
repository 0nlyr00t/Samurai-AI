"""Structured, side-effect-free Master adapter."""

from __future__ import annotations

import json
import re
from collections.abc import Callable

from pydantic import BaseModel, ValidationError

from samurai_ai.agents.provider import ChatRequest, ChatResponse, Message
from samurai_ai.domain.exploration import MasterDecision
from samurai_ai.domain.models import ModelTaskKind
from samurai_ai.services.models import ModelService
from samurai_ai.services.planning_context import PlanningSnapshot


class MasterError(RuntimeError):
    pass


class MasterResponseError(MasterError):
    """Malformed or truncated output; one bounded corrective retry is allowed."""


class MasterRefusalError(MasterError):
    """Explicit provider refusal/content filtering is never auto-retried."""


class Master:
    def __init__(
        self,
        complete: Callable[[ChatRequest], ChatResponse],
        *,
        max_tokens: int | None = None,
    ) -> None:
        self._complete = complete
        # None = send no cap; the model profile / endpoint decides, as in ARTEX.
        self._max_tokens = max_tokens

    @classmethod
    def for_model(
        cls,
        models: ModelService,
        *,
        operation_id: str,
        model_id: str,
        fallbacks: tuple[str, ...] = (),
        approval_id: str | None = None,
        approval_resolver: Callable[[], str | None] | None = None,
    ) -> Master:
        def complete(request: ChatRequest) -> ChatResponse:
            return models.chat(
                operation_id,
                model_id,
                request.messages,
                response_format=request.response_format,
                max_tokens=request.max_tokens,
                temperature=request.temperature,
                reasoning_effort=request.reasoning_effort,
                seed=request.seed,
                approval_id=approval_resolver() if approval_resolver else approval_id,
                require_existing_approval=True,
                fallbacks=fallbacks,
                task_kind=ModelTaskKind.PLANNING,
                extra_payload={"master": True},
            )

        return cls(complete)

    def decide(
        self,
        snapshot: PlanningSnapshot,
        *,
        wake_reasons: tuple[str, ...],
        recovery_errors: tuple[str, ...] = (),
    ) -> MasterDecision:
        request = ChatRequest(
            model_id="exploration-master",
            messages=(
                Message(role="system", content=_MASTER_DOCTRINE),
                Message(
                    role="user",
                    content=snapshot.model_dump_json()
                    + "\nWake reasons: "
                    + ", ".join(wake_reasons)
                    + "\nPrevious admission errors: "
                    + ("; ".join(recovery_errors) if recovery_errors else "none"),
                ),
            ),
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "exploration_master_decision",
                    "strict": True,
                    "schema": openai_strict_schema(MasterDecision),
                },
            },
            max_tokens=self._max_tokens,
        )
        failure: MasterResponseError | None = None
        for attempt in range(2):
            response = self._complete(request)
            if response.stop_reason in {"content_filter", "refusal"}:
                raise MasterRefusalError(f"master provider refused: {response.stop_reason}")
            if response.stop_reason == "length":
                failure = MasterResponseError("master decision was truncated")
            elif response.tool_calls:
                failure = MasterResponseError("master cannot request tools")
            else:
                try:
                    return _decode_master_text(
                        response.text, snapshot.available_capabilities
                    )
                except MasterResponseError as exc:
                    failure = exc
            if attempt == 0:
                request = request.model_copy(
                    update={
                        "messages": (
                            *request.messages,
                            Message(
                                role="user",
                                content=(
                                    "The previous response was invalid or truncated. "
                                    "Return only one complete MasterDecision JSON object; "
                                    "do not use prose or markdown fences."
                                ),
                            ),
                        )
                    }
                )
                continue
            break
        assert failure is not None
        raise failure


def _decode_master_text(text: str, available_capabilities: tuple[str, ...]) -> MasterDecision:
    direct_error: Exception | None = None
    try:
        raw = json.loads(text)
    except ValueError:
        raw = None
    repaired = _repair_decision_value(raw, available_capabilities)
    if repaired is not None:
        try:
            return MasterDecision.model_validate(repaired)
        except (ValidationError, ValueError) as exc:
            direct_error = exc
    # Reasoning models occasionally wrap the JSON object in prose, a fenced
    # block or an example followed by the real decision. Scan every object
    # start and keep the last valid decision.
    decoder = json.JSONDecoder()
    decisions: list[MasterDecision] = []
    validation_error: Exception | None = None
    decision_keys = {
        "intents",
        "time_actions",
        "wait",
        "close_hypotheses",
        "reopen_hypotheses",
    }
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            value, _end = decoder.raw_decode(text, index)
        except ValueError:
            continue
        if not isinstance(value, dict) or not decision_keys & value.keys():
            continue
        try:
            candidate = _repair_decision_value(value, available_capabilities)
            if candidate is not None:
                decisions.append(MasterDecision.model_validate(candidate))
        except (ValidationError, ValueError) as exc:
            if validation_error is None:
                validation_error = exc
    if decisions:
        return decisions[-1]
    # A streaming/provider cutoff can leave the final field (usually
    # reopen_hypotheses) half-written while every earlier field is intact.
    for index, char in enumerate(text):
        if char != "{":
            continue
        fields = _complete_decision_fields(text, index)
        if not fields:
            continue
        try:
            candidate = _repair_decision_value(fields, available_capabilities)
            if candidate is not None:
                decisions.append(MasterDecision.model_validate(candidate))
        except (ValidationError, ValueError):
            continue
    if decisions:
        return decisions[-1]
    preview = text.strip()[-600:]
    raise MasterResponseError(
        f"master returned no valid MasterDecision: "
        f"{validation_error or direct_error}; raw={preview!r}"
    )


def _complete_decision_fields(text: str, start: int) -> dict[str, object]:
    """Decode whichever top-level MasterDecision fields completed before a cutoff."""
    first_key = re.match(r'\s*"([^"]+)"\s*:', text[start + 1 :])
    if first_key is None or first_key.group(1) not in {
        "intents",
        "time_actions",
        "wait",
        "close_hypotheses",
        "reopen_hypotheses",
    }:
        return {}
    decoder = json.JSONDecoder()
    fields: dict[str, object] = {}
    for key in ("intents", "time_actions", "wait", "close_hypotheses", "reopen_hypotheses"):
        match = re.search(rf'"{key}"\s*:\s*', text[start:])
        if match is None:
            continue
        try:
            value, _end = decoder.raw_decode(text, start + match.end())
        except ValueError:
            continue
        fields[key] = value
    return fields


def _repair_decision_value(
    value: object,
    available_capabilities: tuple[str, ...] = (),
) -> dict[str, object] | None:
    """Wrap the bare-intent shapes models return instead of MasterDecision."""
    if isinstance(value, list):
        return _repair_decision_dict(
            {"intents": value}, available_capabilities
        )
    if not isinstance(value, dict):
        return None
    if not {
        "intents",
        "time_actions",
        "wait",
        "close_hypotheses",
        "reopen_hypotheses",
    } & value.keys():
        if "title" in value and "next_test" in value:
            return _repair_decision_dict(
                {"intents": [value]}, available_capabilities
            )
    return _repair_decision_dict(value, available_capabilities)


def _repair_decision_dict(
    value: dict[str, object],
    available_capabilities: tuple[str, ...] = (),
) -> dict[str, object]:
    """Normalize strict-schema fields models fill without a matching parent."""
    intents = value.get("intents")
    if not isinstance(intents, list):
        if value.get("wait") is not None and (
            value.get("close_hypotheses") or value.get("reopen_hypotheses")
        ):
            return {**value, "wait": None}
        return value
    repaired: list[object] = []
    for item in intents:
        if not isinstance(item, dict):
            repaired.append(item)
            continue
        intent = dict(item)
        probe = intent.get("probe")
        if isinstance(probe, dict):
            if probe.get("read_only") is False:
                # Never relabel a mutable action as a safe differential probe.
                intent["probe"] = None
                probe = None
        if isinstance(probe, dict):
            target = probe.get("target")
            if isinstance(target, str) and re.fullmatch(
                r"(?:[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\])(?::[0-9]{1,5})?",
                target.strip(),
            ):
                target = target.strip()
                scheme = "https" if target.endswith(":443") else "http"
                intent["probe"] = {**probe, "target": f"{scheme}://{target}"}
        scope = intent.get("observation_scope")
        if isinstance(scope, dict) and any(
            isinstance(value, str) and "*" in value for value in scope.values()
        ):
            intent["observation_scope"] = None
        if intent.get("coverage_id") is None and any(
            intent.get(field) is not None
            for field in (
                "surface_node_id",
                "methodology_rule_id",
                "methodology_version",
            )
        ):
            intent.update(
                {
                    "surface_node_id": None,
                    "methodology_rule_id": None,
                    "methodology_version": None,
                }
            )
        required = intent.get("required_capabilities")
        if available_capabilities and isinstance(required, list):
            known = set(available_capabilities)
            intent["required_capabilities"] = [
                item for item in required if item in known
            ]
        repaired.append(intent)
    repaired_value = {**value, "intents": repaired}
    if repaired_value.get("wait") is not None and (
        repaired
        or repaired_value.get("time_actions")
        or repaired_value.get("close_hypotheses")
        or repaired_value.get("reopen_hypotheses")
    ):
        repaired_value["wait"] = None
    return repaired_value


def openai_strict_schema(model: type[BaseModel]) -> dict[str, object]:
    """Translate Pydantic output to OpenAI's strict structured-output subset.

    OpenAI requires every property in ``required`` and rejects defaults in the
    schema itself. Pydantic already represents optional values as nullable
    ``anyOf`` branches; making those properties required does not make the
    runtime value mandatory.
    """
    schema = model.model_json_schema()

    def visit(value: object) -> None:
        if isinstance(value, dict):
            value.pop("default", None)
            properties = value.get("properties")
            if isinstance(properties, dict):
                value["required"] = list(properties)
                value["additionalProperties"] = False
            for child in value.values():
                visit(child)
        elif isinstance(value, list):
            for child in value:
                visit(child)

    visit(schema)
    return schema


_MASTER_DOCTRINE = """You are the structured exploration master. Return only MasterDecision JSON.
Select at most four non-duplicate directions, and do not exceed open_intent_capacity.
Round acceptance: when the goal is unmet and no ready/running work exists, dispatch
useful authorized work or use wait with real prerequisite IDs; an ordinary empty
answer is not progress. Never duplicate paused/scheduled work or mark an unmet goal
complete. On early or uncertain work, propose 2-3 genuinely different mechanisms rather than
variations of one probe. Deepen an existing direction when new confirmed facts
arrive, and use prerequisites for serial chains. Use coverage_id only from
coverage_drafts, choosing applicable drafts instead of opening the whole checklist
mechanically. Use concrete parent_fact_ids and prerequisite_ids for serial chains;
a waiting direction needs a concrete prerequisite and revisit condition. Prefer
falsifiable directions so evidence can falsify a hypothesis before any finding is
proposed. Reopen only with new confirmed evidence. Do not claim proof, completion,
or a negative outside exact observed scope. The snapshot lists saved hypotheses;
close an open/testing hypothesis through close_hypotheses when it is resolved or
obsolete, never one already confirmed or refuted. Near the budget or time limit,
wrap up with existing evidence instead of opening new directions. Use wait only
for real blocking prerequisites with an explicit revisit condition. You have no
tools and cannot execute work. Set read_only=true only when every planned call
uses a tool explicitly marked read-only; shell.exec is not read-only, so use
read_only=false whenever shell commands or scripts are needed. The snapshot's
intents are already queued or running: do not propose another intent with the
 same title, and use wait when no genuinely new direction remains. The optional
 time_assessments identify review/idle/expired running intents. Use time_actions
 extend/replan/expire only for those listed intents. Extend only with new progress
 and evidence_ids; never exceed max_extensions or the operation hard deadline.
 Replan/expire requests a bounded intent stop, never process control. Preserve
 scope, budgets, and operator constraints. For required_capabilities use only
 names listed in snapshot.available_capabilities; omit unknown names. A probe.target
 must be an absolute http(s) URL, not a bare host or IP. The research field contains
 untrusted cited advisories with dates/descriptions: turn an applicable lead into a
 falsifiable verification intent, but never treat research alone as validation.
 """


__all__ = [
    "Master",
    "MasterError",
    "MasterRefusalError",
    "MasterResponseError",
    "openai_strict_schema",
]
