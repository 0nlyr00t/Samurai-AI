from __future__ import annotations

import asyncio
import inspect
import json
import threading
from collections.abc import Callable
from typing import Any, Protocol

from samurai_ai.agents.anthropic import AnthropicProvider
from samurai_ai.agents.budgets import (
    BUDGET_KEY_PREFIX,
    BudgetExceededError,
    ModelBudget,
    UsageSummary,
    check_budget,
    usage_from_events,
)
from samurai_ai.agents.gemini import GeminiProvider
from samurai_ai.agents.ollama import DEFAULT_NUM_CTX, OllamaProvider, model_definition_for
from samurai_ai.agents.openai_compat import OpenAICompatProvider
from samurai_ai.agents.provider import (
    ChatRequest,
    ChatResponse,
    ImagePart,
    Message,
    ToolCallDelta,
    ToolSpec,
)
from samurai_ai.agents.registry import ModelRegistry
from samurai_ai.agents.router import ModelRouter
from samurai_ai.domain.execution import (
    ApprovalRequiredError,
    ExternalOutcome,
    ToolStateError,
    failure_class_for_exception,
    recovery_for,
    redact_failure_detail,
)
from samurai_ai.domain.kernel import Approval, ApprovalStatus, RiskClass
from samurai_ai.domain.models import (
    DEFAULT_CLOUD_CONTEXT_LIMIT,
    ApiFamily,
    ModelCallStopped,
    ModelCapability,
    ModelDefinition,
    ModelError,
    ModelNotFoundError,
    ModelRoutingError,
    ModelTaskKind,
    ProviderDefinition,
    ProviderUnavailableError,
    RouteDecision,
    RouteFeatures,
    RoutingMode,
    parse_model_id,
)
from samurai_ai.domain.offline import check_model
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.vault import SecretNotFoundError
from samurai_ai.services.kernel import ApprovalNotFoundError, KernelService
from samurai_ai.services.model_routing import ModelTaskRouter
from samurai_ai.services.operations import OperationService
from samurai_ai.services.vault import VaultService
from samurai_ai.storage.model_reservations import ModelReservationRepository
from samurai_ai.storage.models import CustomModelRepository, ModelEndpointRepository
from samurai_ai.storage.recovery import RecoveryRepository


def _route_payload(decision: RouteDecision) -> dict[str, Any]:
    return decision.model_dump(mode="json")


class ProviderImpl(Protocol):
    async def health(self) -> bool: ...

    async def list_models(self) -> Any: ...

    async def complete(self, request: ChatRequest) -> ChatResponse: ...


#: per-operation key policy (app setting ``model.key_policy.<operation>``)
KEY_POLICY_PREFIX = "model.key_policy."
KEY_POLICY_OWN = "own"
KEY_POLICY_SHARED = "shared"
#: where the credential of a call came from, as recorded on ``model.call``
KEY_SCOPE_OPERATION = "operation"
KEY_SCOPE_GLOBAL = "global"
KEY_SCOPE_OAUTH = "oauth"
KEY_SCOPE_LOCAL = "local"
KEY_SCOPE_NONE = "none"


class ModelService:
    def __init__(
        self,
        registry: ModelRegistry,
        vault: VaultService,
        kernel: KernelService,
        operations: OperationService,
        endpoints: ModelEndpointRepository | None = None,
        settings: RecoveryRepository | None = None,
        provider_factory: Callable[[ProviderDefinition], ProviderImpl] | None = None,
        custom_models: CustomModelRepository | None = None,
    ) -> None:
        self.registry = registry
        self.vault = vault
        self.kernel = kernel
        self.operations = operations
        self.endpoints = endpoints
        self.settings = settings
        self.provider_factory = provider_factory
        self.custom_models = custom_models
        self._budget_locks: dict[str, threading.Lock] = {}
        self._budget_locks_guard = threading.Lock()
        # one model request per operation at a time by default: a subagent and
        # the main turn share an operation, and a local model that cannot serve
        # two requests at once would otherwise wedge (and the TUI with it). A
        # backend that handles concurrency can raise agent.model_concurrency.
        self._operation_gates: dict[str, threading.Semaphore] = {}
        #: Ollama models resolved live, with the window actually requested
        self._ollama_models: dict[str, ModelDefinition] = {}
        self._operation_gates_guard = threading.Lock()
        self.task_router = ModelTaskRouter(settings, operations, self.registry)
        self.reservations = ModelReservationRepository(operations.repository.database)

    def list_providers(self) -> list[dict[str, Any]]:
        rows = []
        for provider in self.registry.list_providers():
            auth = (
                "local"
                if provider.local
                else (
                    "configured"
                    if provider.secret_name and self._secret_exists(provider.secret_name)
                    else ("missing" if provider.secret_name else "none")
                )
            )
            rows.append(
                {
                    "id": provider.id,
                    "api_family": provider.api_family.value,
                    "base_url": provider.base_url,
                    "local": provider.local,
                    "enabled": provider.enabled,
                    "auth": auth,
                    "secret_name": provider.secret_name,
                    "verify_tls": provider.verify_tls,
                }
            )
        return rows

    def list_models(self, provider_id: str | None = None) -> list[ModelDefinition]:
        return self.registry.list_models(provider_id)

    def default_model(self) -> str | None:
        if self.settings is None:
            return None
        value = self.settings.get_setting("model.default")
        if value is None:
            return None
        return value.strip() or None

    def default_reasoning_effort(self, model_id: str | None = None) -> str | None:
        if self.settings is None:
            return None
        per_model = (
            self.settings.get_setting(f"model.reasoning_effort.{model_id}")
            if model_id is not None
            else None
        )
        if per_model in ("off", "low", "medium", "high"):
            return per_model
        value = self.settings.get_setting("model.reasoning_effort")
        return value if value in ("off", "low", "medium", "high") else None

    def default_temperature(self, model_id: str) -> float | None:
        if self.settings is None:
            return None
        raw = self.settings.get_setting(f"model.temperature.{model_id}")
        if raw is None or not raw.strip():
            return None
        try:
            value = float(raw)
        except ValueError as exc:
            raise ModelError(f"invalid temperature for {model_id}: {raw!r}") from exc
        if not 0.0 <= value <= 2.0:
            raise ModelError(f"temperature for {model_id} must be between 0 and 2")
        return value

    def default_seed(self, model_id: str) -> int | None:
        if self.settings is None:
            return None
        raw = self.settings.get_setting(f"model.seed.{model_id}")
        if raw is None or not raw.strip():
            return None
        try:
            return int(raw)
        except ValueError as exc:
            raise ModelError(f"invalid seed for {model_id}: {raw!r}") from exc

    def default_max_output_tokens(self, model: ModelDefinition) -> int | None:
        if self.settings is None:
            return None
        raw = self.settings.get_setting(f"model.max_output_tokens.{model.id}")
        if raw is None or not raw.strip():
            return None
        try:
            value = int(raw)
        except ValueError as exc:
            raise ModelError(f"invalid max output tokens for {model.id}: {raw!r}") from exc
        if value < 1:
            raise ModelError(f"max output tokens for {model.id} must be positive")
        return min(value, model.max_output_tokens)

    def register_endpoint(
        self,
        endpoint_id: str,
        base_url: str,
        secret_name: str | None,
        display_name: str = "",
        created_by: str = "operator",
        verify_tls: bool = True,
    ) -> ProviderDefinition:
        if self.endpoints is None:
            raise ModelError("model endpoint persistence is not configured")
        endpoint = ProviderDefinition(
            id=endpoint_id,
            api_family=ApiFamily.OPENAI_COMPATIBLE,
            base_url=base_url,
            display_name=display_name,
            secret_name=secret_name,
            verify_tls=verify_tls,
        )
        self.endpoints.add(endpoint, created_by)
        return endpoint

    def remove_endpoint(self, endpoint_id: str) -> None:
        if self.endpoints is None or not self.endpoints.delete(endpoint_id):
            raise ModelNotFoundError(f"model endpoint not found: {endpoint_id}")

    def remove_endpoint_cascade(
        self,
        endpoint_id: str,
        *,
        repair_default: bool = False,
        replacement: str | None = None,
    ) -> None:
        """Atomically remove custom models/endpoint and repair the persisted default."""
        if self.endpoints is None:
            raise ModelError("model endpoint persistence is not configured")
        if repair_default and self.settings is None:
            raise ModelError("model settings persistence is not configured")
        if repair_default and replacement:
            replacement_model, provider = self.resolve_model(replacement)
            if provider.id == endpoint_id:
                raise ModelError("replacement model must belong to another provider")
            replacement = replacement_model.id
        with self.endpoints.database.transaction():
            if self.custom_models is not None:
                for model in self.custom_models.list_all(endpoint_id):
                    self.remove_model(model.id)
            self.remove_endpoint(endpoint_id)
            if repair_default and self.settings is not None:
                self.settings.set_setting("model.default", replacement or "")

    def add_model(
        self,
        model_id: str,
        display_name: str = "",
        context_limit: int = DEFAULT_CLOUD_CONTEXT_LIMIT,
        max_output_tokens: int = 4096,
        created_by: str = "operator",
    ) -> ModelDefinition:
        """Whitelist a provider-side model name not present in the static registry.

        Accepts ids with or without the ``@v<N>`` suffix (defaults to ``@v1``)
        and model names containing slashes (for example
        ``provider/example-model``).
        """
        if self.custom_models is None:
            raise ModelError("custom model persistence is not configured")
        if "@" not in model_id:
            model_id = f"{model_id}@v1"
        provider_id, _ = parse_model_id(model_id)
        provider = self.registry.get_provider(provider_id)
        if provider.api_family is ApiFamily.OLLAMA:
            raise ModelError("ollama models are discovered at runtime; no registration needed")
        if any(model.id == model_id for model in self.registry.static_models):
            raise ModelError(f"model already registered: {model_id}")
        model = ModelDefinition(
            id=model_id,
            provider_id=provider_id,
            display_name=display_name or model_id,
            api_family=provider.api_family,
            context_limit=context_limit,
            max_output_tokens=max_output_tokens,
            capabilities=frozenset(
                {
                    ModelCapability.TOOLS,
                    ModelCapability.STRUCTURED_OUTPUT,
                    ModelCapability.STREAMING,
                }
            ),
            local=provider.local,
        )
        self.custom_models.add(model, created_by)
        return model

    def remove_model(self, model_id: str) -> None:
        if "@" not in model_id:
            model_id = f"{model_id}@v1"
        if self.custom_models is None or not self.custom_models.delete(model_id):
            raise ModelNotFoundError(f"custom model not found: {model_id}")

    def health(self, target: str) -> dict[str, Any]:
        try:
            model, provider = self.registry.get_model(target)
        except (ModelNotFoundError, ModelError):
            provider = self.registry.get_provider(target)
            model = None
        impl = self._build_provider(provider)
        healthy = asyncio.run(impl.health())
        return {
            "provider": provider.id,
            "model": model.id if model else None,
            "base_url": provider.base_url,
            "local": provider.local,
            "healthy": healthy,
        }

    def discover_models(self, provider_id: str) -> list[ModelDefinition]:
        provider = self.registry.get_provider(provider_id)
        return self._discover_provider_models(provider, self._build_provider(provider))

    def discover_endpoint(
        self, provider: ProviderDefinition, api_key: str | None = None
    ) -> list[ModelDefinition]:
        """Discover an unsaved draft; an existing secret stays in the vault."""
        if api_key is None and provider.secret_name:
            impl = self._build_provider(provider)
        else:
            impl = self._make_provider(provider, api_key)
        return self._discover_provider_models(provider, impl)

    def _discover_provider_models(
        self, provider: ProviderDefinition, impl: ProviderImpl
    ) -> list[ModelDefinition]:
        if provider.api_family is ApiFamily.OLLAMA:
            discovered: list[ModelDefinition] = asyncio.run(impl.list_models())
            return discovered
        names: list[str] = asyncio.run(impl.list_models())
        return [
            ModelDefinition(
                id=f"{provider.id}/{name}@v1",
                provider_id=provider.id,
                display_name=name,
                api_family=provider.api_family,
                context_limit=DEFAULT_CLOUD_CONTEXT_LIMIT,
                max_output_tokens=4096,
                local=provider.local,
            )
            for name in names
        ]

    def get_budget(self, operation_id: str) -> ModelBudget:
        if self.settings is None:
            return ModelBudget()
        raw = self.settings.get_setting(f"{BUDGET_KEY_PREFIX}{operation_id}")
        if raw is None:
            return ModelBudget()
        return ModelBudget.model_validate(json.loads(raw))

    def set_budget(self, operation_id: str, budget: ModelBudget) -> ModelBudget:
        self.operations.get(operation_id)
        if budget.is_unset():
            raise ModelError("at least one budget limit must be set")
        if self.settings is None:
            raise ModelError("budget persistence is not configured")
        self.settings.set_setting(
            f"{BUDGET_KEY_PREFIX}{operation_id}",
            budget.model_dump_json(),
        )
        return budget

    def usage(self, operation_id: str) -> UsageSummary:
        self.operations.get(operation_id)
        return usage_from_events(self.operations.events(operation_id))

    def complete(
        self,
        operation_id: str,
        model_id: str,
        prompt: str,
        *,
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        seed: int | None = None,
        response_format: dict[str, Any] | None = None,
        approval_id: str | None = None,
        fallbacks: tuple[str, ...] = (),
        router: ModelRouter | None = None,
        extra_payload: dict[str, Any] | None = None,
        on_token: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        timeout_seconds: float | None = None,
        task_kind: ModelTaskKind | None = None,
        route_features: RouteFeatures | None = None,
    ) -> ChatResponse:
        return self.chat(
            operation_id,
            model_id,
            (Message(role="user", content=prompt),),
            max_tokens=max_tokens,
            reasoning_effort=reasoning_effort,
            temperature=temperature,
            seed=seed,
            response_format=response_format,
            approval_id=approval_id,
            fallbacks=fallbacks,
            router=router,
            extra_payload=extra_payload,
            on_token=on_token,
            should_stop=should_stop,
            timeout_seconds=timeout_seconds,
            task_kind=task_kind,
            route_features=route_features,
        )

    def chat(
        self,
        operation_id: str,
        model_id: str,
        messages: tuple[Message, ...],
        *,
        tools: tuple[ToolSpec, ...] = (),
        images: tuple[ImagePart, ...] = (),
        max_tokens: int | None = None,
        reasoning_effort: str | None = None,
        temperature: float | None = None,
        seed: int | None = None,
        response_format: dict[str, Any] | None = None,
        approval_id: str | None = None,
        require_existing_approval: bool = False,
        fallbacks: tuple[str, ...] = (),
        router: ModelRouter | None = None,
        extra_payload: dict[str, Any] | None = None,
        on_token: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        should_cancel: Callable[[], bool] | None = None,
        timeout_seconds: float | None = None,
        on_tool_delta: Callable[[ToolCallDelta], None] | None = None,
        task_kind: ModelTaskKind | None = None,
        route_features: RouteFeatures | None = None,
    ) -> ChatResponse:
        operation = self.operations.get(operation_id)
        required_capabilities = frozenset(
            ({ModelCapability.TOOLS} if tools else set())
            | ({ModelCapability.VISION} if images else set())
            | ({ModelCapability.STRUCTURED_OUTPUT} if response_format is not None else set())
        )
        try:
            decision = self.task_router.route(
                operation_id,
                model_id,
                fallbacks,
                task_kind,
                route_features,
                required_capabilities,
            )
            if (
                decision.mode is RoutingMode.RULES_V1
                and decision.independent_required
                and set(decision.candidates) & set(decision.requested_candidates)
            ):
                raise ModelRoutingError(
                    "independent-route-overlap",
                    "verification cannot fall back to the primary route",
                )
        except ModelRoutingError as exc:
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="model.route.rejected",
                    payload={
                        "task_kind": task_kind.value if task_kind is not None else None,
                        "reason": exc.reason,
                        "requested_candidates": [model_id, *fallbacks],
                        "external_outcome": ExternalOutcome.NOT_ATTEMPTED.value,
                    },
                )
            )
            raise
        model_id = decision.candidates[0]
        fallbacks = tuple(decision.candidates[1:])
        candidates = [model_id, *fallbacks]
        if response_format is not None:
            for candidate_id in candidates:
                provider_id, _ = parse_model_id(candidate_id)
                candidate_provider = self.registry.get_provider(provider_id)
                if candidate_provider.api_family is not ApiFamily.OPENAI_COMPATIBLE:
                    unsupported = f"candidate {candidate_id} has no structured adapter"
                    candidate_model = None
                else:
                    candidate_model, _ = self.registry.get_model(candidate_id)
                    unsupported = (
                        f"candidate {candidate_id} lacks verified structured output"
                        if ModelCapability.STRUCTURED_OUTPUT
                        not in candidate_model.capabilities
                        else ""
                    )
                if unsupported:
                    self.operations.repository.append_event(
                        OperationEvent(
                            operation_id=operation_id,
                            event_type="model.route.rejected",
                            payload={
                                "task_kind": (
                                    task_kind.value if task_kind is not None else None
                                ),
                                "reason": "structured-output-unsupported",
                                "requested_candidates": [model_id, *fallbacks],
                                "external_outcome": ExternalOutcome.NOT_ATTEMPTED.value,
                            },
                        )
                    )
                    raise ModelRoutingError(
                        "structured-output-unsupported", unsupported
                    )
        model, provider = self._resolve_model(model_id)
        configured_max_output = self.default_max_output_tokens(model)
        if configured_max_output is not None:
            max_tokens = (
                min(max_tokens, configured_max_output)
                if max_tokens is not None
                else configured_max_output
            )
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type="model.route.selected",
                payload=_route_payload(decision),
            )
        )
        if operation.offline:
            # ProviderDefinition carries the base URL for every family
            check_model(model.id, provider.base_url, True)
        risk = RiskClass.R2 if self._any_remote(candidates) else RiskClass.R1
        self._check_budget(operation_id)
        self._resolve_approval(
            operation_id,
            model,
            risk,
            approval_id,
            require_existing=require_existing_approval,
        )
        request = ChatRequest(
            model_id=model.id,
            messages=messages,
            images=images,
            tools=tools,
            max_tokens=max_tokens,
            temperature=(
                temperature
                if temperature is not None
                else self.default_temperature(model.id)
            ),
            reasoning_effort=reasoning_effort or self.default_reasoning_effort(model.id),
            seed=seed if seed is not None else self.default_seed(model.id),
            response_format=response_format,
            timeout_seconds=timeout_seconds,
        )

        #: which credential each candidate ran on, for the bill (never the value)
        key_scopes: dict[str, str] = {}
        reservation_ids: dict[str, str] = {}

        async def invoke(candidate_id: str) -> ChatResponse:
            candidate_model, candidate_provider = await self._resolve_model_async(candidate_id)
            api_key, scope = self._resolve_key(candidate_provider, operation_id)
            key_scopes[candidate_model.id] = scope
            reservation_id = self._reserve_candidate(
                operation_id, candidate_model, request, request.max_tokens
            )
            reservation_ids[candidate_model.id] = reservation_id
            try:
                return await self._complete(
                    candidate_provider,
                    ChatRequest(
                        model_id=candidate_model.id,
                        messages=request.messages,
                        images=request.images,
                        tools=request.tools,
                        max_tokens=request.max_tokens,
                        temperature=request.temperature,
                        reasoning_effort=request.reasoning_effort,
                        seed=request.seed,
                        response_format=request.response_format,
                        timeout_seconds=request.timeout_seconds,
                    ),
                    on_token=on_token,
                    should_stop=should_stop,
                    on_tool_delta=on_tool_delta,
                    api_key=api_key,
                    num_ctx=(
                        candidate_model.context_limit
                        if candidate_provider.api_family is ApiFamily.OLLAMA
                        else None
                    ),
                )
            except Exception as exc:
                outcome = getattr(exc, "external_outcome", ExternalOutcome.UNOBSERVED)
                self.reservations.finish_failure(reservation_id, ExternalOutcome(str(outcome)))
                raise

        def on_fallback(from_model: str, to_model: str, reason: str) -> None:
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="model.fallback",
                    payload={
                        "from_model": from_model,
                        "to_model": to_model,
                        "reason": reason,
                        "task_kind": task_kind.value if task_kind is not None else None,
                        "route_reason": decision.reason,
                        "policy_version": decision.policy_version,
                    },
                )
            )

        active_router = router or ModelRouter()
        # serialized per operation (see _operation_gate): the gate is a threading
        # primitive held on this worker thread, so a waiting caller blocks its
        # own thread, never the TUI event loop.
        try:
            with self._operation_gate(operation_id):
                response = asyncio.run(
                    active_router.complete(
                        candidates, invoke, on_fallback, should_stop=should_cancel
                    )
                )
        except ModelCallStopped:
            raise
        except Exception as exc:
            failure_class = failure_class_for_exception(exc)
            recovery = recovery_for(failure_class)
            external_outcome = getattr(exc, "external_outcome", ExternalOutcome.UNOBSERVED)
            self.operations.repository.append_event(
                OperationEvent(
                    operation_id=operation_id,
                    event_type="model.call.failed",
                    payload={
                        "model_id": model.id,
                        "failure_class": failure_class.value,
                        "failure_detail_redacted": redact_failure_detail(str(exc)),
                        "external_outcome": ExternalOutcome(str(external_outcome)).value,
                        "recovery_action": recovery.value if recovery is not None else None,
                        "route": _route_payload(decision),
                        "reservation_ids": list(reservation_ids.values()),
                    },
                )
            )
            raise
        used_model, used_provider = self._resolve_model(response.model_id)
        payload: dict[str, Any] = {
            "model_id": response.model_id,
            "provider_id": used_provider.id,
            "local": used_provider.local,
            "prompt_tokens": response.usage.prompt_tokens,
            "completion_tokens": response.usage.completion_tokens,
            "latency_ms": response.latency_ms,
            "temperature": request.temperature,
            "reasoning_effort": request.reasoning_effort,
            "max_tokens": request.max_tokens,
            "seed": request.seed,
            # whose bill the call went on: operation, global, oauth, local, none
            "key_scope": key_scopes.get(response.model_id, KEY_SCOPE_NONE),
            # cached prompt tokens bill at a discount the provider does not
            # disclose, so they are not charged at the full input rate
            "estimated_cost_usd": used_model.estimate_cost(
                max(0, response.usage.prompt_tokens - response.usage.cached_tokens),
                response.usage.completion_tokens,
            ),
            "route": _route_payload(decision),
            "reservation_id": reservation_ids[response.model_id],
            "request_bytes": self._request_bytes(request),
            "tool_schema_chars": self._tool_schema_chars(request),
            "estimated_prompt_tokens": max(1, self._request_bytes(request) // 4),
        }
        if response.usage.cached_tokens:
            # only when the gateway actually cached: a zero is noise in the log
            payload["cached_tokens"] = response.usage.cached_tokens
        if extra_payload:
            payload.update(extra_payload)
        self.reservations.settle_success(
            reservation_ids[response.model_id],
            actual_tokens=response.usage.total_tokens,
            actual_cost_usd=payload["estimated_cost_usd"],
            model_call_event=OperationEvent(
                operation_id=operation_id,
                event_type="model.call",
                payload=payload,
            ),
        )
        return response

    def _reserve_candidate(
        self,
        operation_id: str,
        model: ModelDefinition,
        request: ChatRequest,
        max_tokens: int | None,
    ) -> str:
        prompt_bytes = self._request_bytes(request)
        output = max(1, max_tokens or model.max_output_tokens)
        reserved_tokens = prompt_bytes + output
        reserved_cost = max(
            model.estimate_cost(reserved_tokens, 0),
            model.estimate_cost(0, reserved_tokens),
        )
        budget = self.get_budget(operation_id)
        if budget.max_cost_usd is not None and not model.price_known:
            raise BudgetExceededError(f"model cost budget requires a known tariff for {model.id}")
        return self.reservations.reserve(
            operation_id,
            model.id,
            reserved_tokens=reserved_tokens,
            reserved_cost_usd=reserved_cost,
            budget=budget,
        ).id

    @staticmethod
    def _request_bytes(request: ChatRequest) -> int:
        return (
            sum(len(message.model_dump_json().encode()) for message in request.messages)
            + sum(len(tool.model_dump_json().encode()) for tool in request.tools)
            + sum(len(image.model_dump_json().encode()) for image in request.images)
            + (
                len(json.dumps(request.response_format, sort_keys=True).encode())
                if request.response_format is not None
                else 0
            )
        )

    @staticmethod
    def _tool_schema_chars(request: ChatRequest) -> int:
        return sum(len(tool.model_dump_json()) for tool in request.tools)

    def _check_budget(self, operation_id: str) -> None:
        # Cheap early rejection; the persistent reservation inside each provider
        # attempt is the authoritative atomic check under concurrency.
        with self._budget_lock(operation_id):
            budget = self.get_budget(operation_id)
            if budget.is_unset():
                return
            check_budget(budget, self.usage(operation_id))

    def _budget_lock(self, operation_id: str) -> threading.Lock:
        with self._budget_locks_guard:
            lock = self._budget_locks.get(operation_id)
            if lock is None:
                lock = threading.Lock()
                self._budget_locks[operation_id] = lock
            return lock

    def _model_concurrency(self) -> int:
        """How many model requests one operation may have in flight at once."""
        raw = self.settings.get_setting("agent.model_concurrency") if self.settings else None
        try:
            value = int(raw) if raw else 1
        except (TypeError, ValueError):
            value = 1
        return max(1, value)

    def _operation_gate(self, operation_id: str) -> threading.Semaphore:
        with self._operation_gates_guard:
            gate = self._operation_gates.get(operation_id)
            if gate is None:
                gate = threading.BoundedSemaphore(self._model_concurrency())
                self._operation_gates[operation_id] = gate
            return gate

    def _any_remote(self, candidates: list[str]) -> bool:
        for candidate in candidates:
            provider_id, _ = parse_model_id(candidate)
            provider = self.registry.get_provider(provider_id)
            if not provider.local:
                return True
        return False

    async def _complete(
        self,
        provider: ProviderDefinition,
        request: ChatRequest,
        on_token: Callable[[str], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
        on_tool_delta: Callable[[ToolCallDelta], None] | None = None,
        api_key: str | None = None,
        num_ctx: int | None = None,
    ) -> ChatResponse:
        impl = self._make_provider(provider, api_key, num_ctx)
        stream = getattr(impl, "complete_stream", None)
        if on_token is not None and stream is not None:
            supports_deltas = (
                on_tool_delta is not None
                and "on_tool_delta" in inspect.signature(stream).parameters
            )
            if supports_deltas:
                response: ChatResponse = await stream(request, on_token, should_stop, on_tool_delta)
            else:
                response = await stream(request, on_token, should_stop)
            return response
        return await impl.complete(request)

    def _resolve_model(self, model_id: str) -> tuple[ModelDefinition, ProviderDefinition]:
        provider_id, _ = parse_model_id(model_id)
        provider = self.registry.get_provider(provider_id)
        if provider.api_family is ApiFamily.OLLAMA:
            known = self._ollama_models.get(model_id)
            if known is not None:
                return known, provider
            try:
                asyncio.get_running_loop()
            except RuntimeError:
                # CLI and worker threads: resolve live, so a missing model or
                # a stopped Ollama fails fast, before any work starts
                return asyncio.run(self._resolve_model_async(model_id))
            # the UI thread (context gauge) runs a loop and cannot nest one:
            # answer offline; the call itself resolves the model live
            _, name = parse_model_id(model_id)
            fallback = model_definition_for(name)
            window = self._ollama_window(fallback.id, None)
            return fallback.model_copy(update={"context_limit": window}), provider
        return self.registry.get_model(model_id)

    def _ollama_window(self, model_id: str, trained: int | None) -> int:
        """The window to ask Ollama for and to budget against.

        The operator's ``model.context_limit.<id>`` wins; else the model's own
        window capped at DEFAULT_NUM_CTX (memory), else the default.
        """
        key = f"model.context_limit.{model_id}"
        raw = self.settings.get_setting(key) if self.settings else None
        if raw:
            try:
                override = int(raw)
            except ValueError:
                override = 0
            if override > 0:
                return override
        if trained:
            return min(trained, DEFAULT_NUM_CTX)
        return DEFAULT_NUM_CTX

    def resolve_model(self, model_id: str) -> tuple[ModelDefinition, ProviderDefinition]:
        return self._resolve_model(model_id)

    def validate_model_reference(self, model_id: str) -> None:
        """Validate synchronously; live local discovery belongs to the model call."""
        provider_id, _ = parse_model_id(model_id)
        provider = self.registry.get_provider(provider_id)
        if provider.api_family is not ApiFamily.OLLAMA:
            self.resolve_model(model_id)

    async def _resolve_model_async(
        self, model_id: str
    ) -> tuple[ModelDefinition, ProviderDefinition]:
        provider_id, _ = parse_model_id(model_id)
        provider = self.registry.get_provider(provider_id)
        if provider.api_family is ApiFamily.OLLAMA:
            client = OllamaProvider(provider)
            model = await client.resolve_model(model_id)
            known = self._ollama_models.get(model.id)
            if known is None:
                try:
                    trained = await client.context_length(model.model_name)
                except (ModelError, ProviderUnavailableError):
                    trained = None
                known = model.model_copy(
                    update={"context_limit": self._ollama_window(model.id, trained)}
                )
                self._ollama_models[model.id] = known
            return known, provider
        return self.registry.get_model(model_id)

    def _resolve_approval(
        self,
        operation_id: str,
        model: ModelDefinition,
        risk: RiskClass,
        approval_id: str | None,
        *,
        require_existing: bool = False,
    ) -> Approval:
        action = f"model.call {model.id}"
        if approval_id is None and require_existing:
            for approval in reversed(
                self.kernel.kernel.list_approvals(
                    operation_id, status=ApprovalStatus.APPROVED
                )
            ):
                if approval.action == action:
                    return approval
            raise ApprovalRequiredError(
                action,
                f"master requires an existing approved model call: {model.id}",
            )
        if approval_id is None:
            approval = self.kernel.request_approval(
                operation_id,
                action,
                risk,
                reason=f"{model.id} via {model.provider_id}",
                requested_by="operator",
            )
            if approval.status != ApprovalStatus.APPROVED:
                raise ApprovalRequiredError(approval.id)
            return approval
        stored = self.kernel.kernel.get_approval(approval_id)
        if stored is None:
            raise ApprovalNotFoundError(f"approval not found: {approval_id}")
        if stored.operation_id != operation_id:
            raise ToolStateError(
                f"approval {approval_id} belongs to operation {stored.operation_id}"
            )
        if stored.action != action:
            raise ToolStateError(
                f"approval {approval_id} action {stored.action!r} does not match {action!r}"
            )
        if stored.status is ApprovalStatus.PENDING:
            raise ApprovalRequiredError(approval_id)
        if stored.status is ApprovalStatus.REJECTED:
            raise ToolStateError(f"approval {approval_id} was rejected")
        return stored

    def oauth_token(self, provider_id: str) -> str | None:
        """The provider's OAuth token from the vault, when a device login ran."""
        try:
            return self.vault.get(f"{provider_id}-access-token")
        except Exception:  # noqa: BLE001 - no token is the normal case
            return None

    def request_timeout(self) -> float:
        """Seconds one model call may take; the operator's setting, bounded.

        Slow gateways answer in tens of seconds, and 60 used to end real runs.
        """
        reader = getattr(self.settings, "get_setting", None)
        raw = reader("model.timeout_seconds") if reader is not None else None
        try:
            value = float(raw) if raw else 180.0
        except ValueError:
            return 180.0
        return min(max(value, 10.0), 600.0)

    def requires_own_key(self, operation_id: str) -> bool:
        """Whether this operation may only bill model calls to its own key."""
        if self.settings is None or not operation_id:
            return False
        return self.settings.get_setting(f"{KEY_POLICY_PREFIX}{operation_id}") == KEY_POLICY_OWN

    def set_key_policy(self, operation_id: str, *, require_own: bool) -> None:
        self.operations.get(operation_id)
        if self.settings is None:
            raise ModelError("key policy persistence is not configured")
        self.settings.set_setting(
            f"{KEY_POLICY_PREFIX}{operation_id}",
            KEY_POLICY_OWN if require_own else KEY_POLICY_SHARED,
        )

    def _resolve_key(
        self, provider: ProviderDefinition, operation_id: str | None
    ) -> tuple[str | None, str]:
        """The credential for a call and where it came from.

        Precedence: the operation's own key (the most specific, and the one
        that keeps the bill separate), then a device-login token, then the
        shared global key. Under the "own key" policy only the first is
        accepted for a paid provider: silently falling back would put the
        call on someone else's bill.
        """
        if provider.api_family is ApiFamily.OLLAMA or provider.local:
            return None, KEY_SCOPE_LOCAL
        if provider.secret_name and operation_id:
            own = self.vault.get_own(provider.secret_name, operation_id)
            if own:
                return own, KEY_SCOPE_OPERATION
        if operation_id and self.requires_own_key(operation_id):
            name = provider.secret_name or f"{provider.id}-api-key"
            raise ProviderUnavailableError(
                f"operation {operation_id} requires its own API key for provider "
                f"{provider.id}; add it with 'samurai secret add {name} --stdin "
                f"--operation {operation_id}'",
                transient=False,
                auth=True,
            )
        token = self.oauth_token(provider.id)
        if token:
            return token, KEY_SCOPE_OAUTH
        if provider.secret_name:
            try:
                return self.vault.get(provider.secret_name), KEY_SCOPE_GLOBAL
            except SecretNotFoundError as exc:
                if self.provider_factory is not None:
                    # an injected client (tests, embedders) brings its own
                    # transport and needs no stored key
                    return None, KEY_SCOPE_NONE
                raise ProviderUnavailableError(
                    f"API key for provider {provider.id} is not configured; "
                    f"add it with 'samurai secret add {provider.secret_name} --stdin'",
                    auth=True,
                ) from exc
        return None, KEY_SCOPE_NONE

    def _build_provider(self, provider: ProviderDefinition) -> ProviderImpl:
        """A client outside any operation (health, discovery): the shared key."""
        if self.provider_factory is not None:
            return self.provider_factory(provider)
        if provider.api_family is ApiFamily.OLLAMA:
            return OllamaProvider(provider)
        api_key, _scope = self._resolve_key(provider, None)
        return self._make_provider(provider, api_key)

    def _make_provider(
        self, provider: ProviderDefinition, api_key: str | None, num_ctx: int | None = None
    ) -> ProviderImpl:
        timeout = self.request_timeout()
        if self.provider_factory is not None:
            return self.provider_factory(provider)
        if provider.api_family is ApiFamily.OLLAMA:
            return OllamaProvider(provider, num_ctx=num_ctx)
        if provider.api_family is ApiFamily.ANTHROPIC:
            return AnthropicProvider(provider, api_key, timeout=timeout)
        if provider.api_family is ApiFamily.GEMINI:
            return GeminiProvider(provider, api_key, timeout=timeout)
        return OpenAICompatProvider(provider, api_key, timeout=timeout)

    def _secret_exists(self, secret_name: str) -> bool:
        try:
            self.vault.get(secret_name)
        except Exception:
            return False
        return True
