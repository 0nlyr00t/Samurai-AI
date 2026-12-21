"""Structured, side-effect-free Planner adapter."""

from __future__ import annotations

from collections.abc import Callable

from pydantic import BaseModel, ValidationError

from samurai_ai.agents.provider import ChatRequest, ChatResponse, Message
from samurai_ai.domain.exploration import PlannerDecision
from samurai_ai.domain.models import ModelTaskKind
from samurai_ai.services.models import ModelService
from samurai_ai.services.planning_context import PlanningSnapshot


class PlannerError(RuntimeError):
    pass


class PlannerResponseError(PlannerError):
    """Malformed or truncated output; one bounded corrective retry is allowed."""


class PlannerRefusalError(PlannerError):
    """Explicit provider refusal/content filtering is never auto-retried."""


class ExplorationPlanner:
    def __init__(self, complete: Callable[[ChatRequest], ChatResponse]) -> None:
        self._complete = complete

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
    ) -> ExplorationPlanner:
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
                extra_payload={"exploration_planner": True},
            )

        return cls(complete)

    def decide(
        self,
        snapshot: PlanningSnapshot,
        *,
        wake_reasons: tuple[str, ...],
        recovery_errors: tuple[str, ...] = (),
    ) -> PlannerDecision:
        request = ChatRequest(
            model_id="exploration-planner",
            messages=(
                Message(role="system", content=_PLANNER_DOCTRINE),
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
                    "name": "exploration_planner_decision",
                    "strict": True,
                    "schema": openai_strict_schema(PlannerDecision),
                },
            },
            max_tokens=3000,
        )
        response = self._complete(request)
        if response.stop_reason in {"content_filter", "refusal"}:
            raise PlannerRefusalError(f"planner provider refused: {response.stop_reason}")
        if response.stop_reason == "length":
            raise PlannerResponseError("planner decision was truncated")
        if response.tool_calls:
            raise PlannerResponseError("planner cannot request tools")
        try:
            return PlannerDecision.model_validate_json(response.text)
        except (ValidationError, ValueError) as exc:
            raise PlannerResponseError("planner returned no valid PlannerDecision") from exc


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


_PLANNER_DOCTRINE = """You are the structured exploration planner. Return only PlannerDecision JSON.
Select at most four non-duplicate directions, and do not exceed open_intent_capacity.
On early or uncertain work, propose 2-3 genuinely different mechanisms rather than
variations of one probe. Deepen an existing direction when new confirmed facts
arrive, and use prerequisites for serial chains. Use coverage_id only from
coverage_drafts, choosing applicable drafts instead of opening the whole checklist
mechanically. Use concrete parent_fact_ids and prerequisite_ids for serial chains;
a waiting direction needs a concrete prerequisite and revisit condition. Prefer
falsifiable directions so evidence can falsify a hypothesis before any finding is
proposed. Reopen only with new confirmed evidence. Do not claim proof, completion,
or a negative outside exact observed scope. Near the budget or time limit, wrap up
with existing evidence instead of opening new directions. Use wait only for real
blocking prerequisites with an explicit revisit condition. You have no tools and
cannot execute work. Preserve scope, budgets, and operator constraints.
"""


__all__ = [
    "ExplorationPlanner",
    "PlannerError",
    "PlannerRefusalError",
    "PlannerResponseError",
    "openai_strict_schema",
]
