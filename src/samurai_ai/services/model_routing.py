"""Persistent handoff and deterministic task-aware model routing."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from samurai_ai.agents.registry import ModelRegistry
from samurai_ai.domain.models import (
    ApiFamily,
    ModelCapability,
    ModelError,
    ModelNotFoundError,
    ModelRoutingError,
    ModelTaskKind,
    RouteDecision,
    RouteFeatures,
    RoutingMode,
    parse_model_id,
)
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.services.operations import OperationService
from samurai_ai.services.settings import SettingsService

if TYPE_CHECKING:
    from samurai_ai.services.models import ModelService


class ModelTaskRouter:
    """Versioned rules; static remains the default and shadow never changes a call."""

    MODE_SETTING = "model.routing_policy"
    CHEAP_SETTING = "model.routing.cheap"
    STRONG_SETTING = "model.routing.strong"
    INDEPENDENT_SETTING = "model.routing.independent"
    INDEPENDENT_FALLBACKS_SETTING = "model.routing.independent_fallbacks"

    def __init__(
        self, settings: Any, operations: OperationService, registry: ModelRegistry
    ) -> None:
        self.settings = settings
        self.operations = operations
        self.registry = registry

    def route(
        self,
        operation_id: str,
        model_id: str,
        fallbacks: tuple[str, ...],
        task_kind: ModelTaskKind | None,
        features: RouteFeatures | None,
        required_capabilities: frozenset[ModelCapability] = frozenset(),
    ) -> RouteDecision:
        original = (model_id, *fallbacks)
        actual_features = features or self.infer_features(operation_id)
        mode = self._mode()
        if mode is RoutingMode.STATIC:
            return RouteDecision(
                policy_version="static-v1",
                mode=mode,
                task_kind=task_kind,
                requested_candidates=original,
                candidates=original,
                recommended_candidates=original,
                reason="static-default",
                features=actual_features,
                required_capabilities=tuple(sorted(required_capabilities)),
            )
        try:
            recommended, reason, independent = self._rules(
                original, task_kind, actual_features, required_capabilities
            )
        except ModelRoutingError as exc:
            if mode is not RoutingMode.SHADOW:
                raise
            recommended, reason, independent = original, f"unavailable:{exc.reason}", True
        return RouteDecision(
            policy_version="rules-v1",
            mode=mode,
            task_kind=task_kind,
            requested_candidates=original,
            candidates=original if mode is RoutingMode.SHADOW else recommended,
            recommended_candidates=recommended,
            reason=("shadow:" + reason) if mode is RoutingMode.SHADOW else reason,
            features=actual_features,
            required_capabilities=tuple(sorted(required_capabilities)),
            independent_required=independent,
        )

    def infer_features(self, operation_id: str) -> RouteFeatures:
        failures = 0
        successes = 0
        for event in reversed(self.operations.events(operation_id)[-40:]):
            if event.event_type == "model.call.failed":
                if successes:
                    break
                failures += 1
            elif event.event_type == "model.call":
                if failures:
                    break
                successes += 1
        return RouteFeatures(
            failure_count=failures,
            stable_successes=successes,
        )

    def _mode(self) -> RoutingMode:
        raw = self.settings.get_setting(self.MODE_SETTING) if self.settings is not None else None
        try:
            return RoutingMode(str(raw or "static").strip())
        except ValueError as exc:
            raise ModelRoutingError("unknown-policy", "unknown model routing policy") from exc

    def _setting(self, key: str) -> str:
        value = self.settings.get_setting(key) if self.settings is not None else None
        return str(value or "").strip()

    def _rules(
        self,
        original: tuple[str, ...],
        kind: ModelTaskKind | None,
        features: RouteFeatures,
        required: frozenset[ModelCapability],
    ) -> tuple[tuple[str, ...], str, bool]:
        if kind is ModelTaskKind.VERIFICATION:
            return (
                self._independent_route(original, required),
                "independent-verification",
                True,
            )
        strong = self._setting(self.STRONG_SETTING) or original[0]
        cheap = self._setting(self.CHEAP_SETTING) or original[0]
        if (
            features.conflicting_evidence
            or features.high_uncertainty
            or features.new_chain
            or kind in {ModelTaskKind.EXPLOIT_DEBUG, ModelTaskKind.CONFLICT_RESOLUTION}
        ):
            return self._preferred(strong, original, required, "strong-complexity")
        if features.failure_count >= 2:
            return self._preferred(strong, original, required, "escalate-bounded-failures")
        if features.stable_successes >= 3 and kind is not ModelTaskKind.EXPLOIT_DEBUG:
            return self._preferred(cheap, original, required, "deescalate-stable-success")
        if kind is ModelTaskKind.PLANNING:
            return self._preferred(strong, original, required, "strong-planning")
        if kind in {
            ModelTaskKind.EXTRACTION,
            ModelTaskKind.PARSING,
            ModelTaskKind.SUMMARY,
            ModelTaskKind.MECHANICAL_PROBE,
        }:
            return self._preferred(cheap, original, required, "cheap-mechanical")
        return original, "unspecified-static", False

    def _preferred(
        self,
        selected: str,
        original: tuple[str, ...],
        required: frozenset[ModelCapability],
        reason: str,
    ) -> tuple[tuple[str, ...], str, bool]:
        if required and not self._supports(selected, required):
            return original, "capability-preserve-original", False
        return tuple(dict.fromkeys((selected, *original))), reason, False

    def _independent_route(
        self, original: tuple[str, ...], required: frozenset[ModelCapability]
    ) -> tuple[str, ...]:
        primary = self._setting(self.INDEPENDENT_SETTING)
        if not primary:
            raise ModelRoutingError(
                "independent-route-missing",
                "verification requires an explicitly independent model route",
            )
        fallbacks = tuple(
            item.strip()
            for item in self._setting(self.INDEPENDENT_FALLBACKS_SETTING).split(",")
            if item.strip()
        )
        candidates = tuple(dict.fromkeys((primary, *fallbacks)))
        forbidden = set(original)
        if any(candidate in forbidden for candidate in candidates):
            raise ModelRoutingError(
                "independent-route-overlap",
                "verification route and fallbacks must not overlap the primary route",
            )
        for candidate in candidates:
            self._validate(candidate)
            if required and not self._supports(candidate, required):
                raise ModelRoutingError(
                    "independent-route-capability",
                    f"independent route lacks required capabilities: {candidate}",
                )
        return candidates

    def _supports(self, model_id: str, required: frozenset[ModelCapability]) -> bool:
        provider_id, _ = parse_model_id(model_id)
        provider = self.registry.get_provider(provider_id)
        if provider.api_family is ApiFamily.OLLAMA:
            return True
        model, _provider = self.registry.get_model(model_id)
        return bool(required <= model.capabilities)

    def _validate(self, model_id: str) -> None:
        try:
            provider_id, _ = parse_model_id(model_id)
            provider = self.registry.get_provider(provider_id)
            if provider.api_family is not ApiFamily.OLLAMA:
                self.registry.get_model(model_id)
        except Exception as exc:
            raise ModelRoutingError(
                "independent-route-invalid",
                f"independent model route is not registered: {model_id}",
            ) from exc


class ModelRoutingService:
    """Keep the one-way model handoff in the operation journal.

    The default model starts a cycle. A recorded handoff selects the execution
    model until an operator reset starts another planning cycle.
    """

    EXECUTION_SETTING = "model.execution"
    HANDOFF_EVENT = "model.handoff"
    RESET_EVENT = "model.route.reset"

    def __init__(
        self,
        settings: SettingsService,
        operations: OperationService,
        models: ModelService,
    ) -> None:
        self.settings = settings
        self.operations = operations
        self.models = models

    def execution_model(self) -> str | None:
        value = self.settings.get_value(self.EXECUTION_SETTING)
        return value.strip() if value and value.strip() else None

    def set_execution_model(self, model_id: str) -> str:
        candidate = model_id.strip()
        if not candidate:
            raise ModelError("execution model is empty")
        self._validate_model(candidate)
        self.settings.set_value(self.EXECUTION_SETTING, candidate)
        return candidate

    def clear_execution_model(self) -> None:
        self.settings.set_value(self.EXECUTION_SETTING, "")

    def active_model(self, operation_id: str) -> str | None:
        """Replay only the routing events; other operation history is irrelevant."""
        configured = self.execution_model()
        if configured is None:
            return self.models.default_model()
        for event in reversed(self.operations.events(operation_id)):
            if event.event_type == self.HANDOFF_EVENT:
                target = str(event.payload.get("to", "")).strip()
                if target == configured:
                    try:
                        self._validate_model(target)
                    except (ModelError, ModelNotFoundError):
                        break
                    return target
            elif event.event_type == self.RESET_EVENT:
                break
        return self.models.default_model()

    def handoff(self, operation_id: str, current_model: str) -> str | None:
        """Record and return the execution route, or decline the transition."""
        target = self.execution_model()
        if not operation_id or not target or target == current_model:
            return None
        if self.active_model(operation_id) != current_model:
            return None
        self._validate_model(target)
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type=self.HANDOFF_EVENT,
                payload={"from": current_model, "to": target, "reason": "shell_observed"},
            )
        )
        return target

    def _validate_model(self, model_id: str) -> None:
        self.models.validate_model_reference(model_id)

    def reset(self, operation_id: str, *, reason: str) -> None:
        """Start a fresh planning cycle without changing the execution setting."""
        if not operation_id:
            return
        self.operations.repository.append_event(
            OperationEvent(
                operation_id=operation_id,
                event_type=self.RESET_EVENT,
                payload={"reason": reason},
            )
        )
