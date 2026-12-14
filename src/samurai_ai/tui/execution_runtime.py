"""Operation-scoped execution facades for concurrent TUI runtimes.

Domain services and repositories stay shared. The mutable execution edge —
adapters, process managers and redactors — is copied so one operation cannot
change another operation's cwd, sandbox, transport breaker or collected output.
"""

from __future__ import annotations

from collections.abc import Callable
from copy import copy
from typing import TYPE_CHECKING, Any

from samurai_ai.domain.execution import SecretRedactor
from samurai_ai.execution.process import ProcessManager
from samurai_ai.execution.registry import ToolRegistry
from samurai_ai.execution.sandbox import DockerSandboxRunner
from samurai_ai.services.binary_fuzzing import BinaryFuzzService
from samurai_ai.services.fuzzing import FuzzingService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.sessions import SessionService
from samurai_ai.services.source_analysis import SourceAnalysisService
from samurai_ai.services.web_sessions import WebSessionService
from samurai_ai.storage.web_sessions import WebSessionRepository

if TYPE_CHECKING:
    from samurai_ai.agents.orchestrator import AgentOrchestrator
    from samurai_ai.services.execution import ToolExecutionService


def clone_execution(
    execution: ToolExecutionService,
    *,
    sandbox_policy: Callable[[], tuple[str, tuple[str, ...]]] | None,
    working_directory: Callable[[], str | None] | None,
    autonomy_policy: Callable[[], bool] | None,
) -> ToolExecutionService:
    """Copy the execution boundary while retaining its shared domain services."""
    cloned = copy(execution)
    cloned.registry = _clone_registry(execution.registry)
    cloned.redactor = SecretRedactor()
    if hasattr(execution, "web_sessions") and hasattr(execution, "fuzzing"):
        cloned.web_sessions = WebSessionService(
            cloned.operations,
            WebSessionRepository(cloned.operations.repository.database),
            broker_factory=execution.web_sessions.broker_factory,
            request_timeout_seconds=execution.web_sessions.request_timeout_seconds,
        )
        cloned.fuzzing = FuzzingService(
            cloned.operations,
            cloned,
            cloned.kernel,
            wall_clock=execution.fuzzing.wall_clock,
        )
    if hasattr(execution, "binary_fuzzing"):
        cloned.binary_fuzzing = BinaryFuzzService(cloned.kernel, cloned.runs)
    if hasattr(execution, "source_analysis"):
        cloned.source_analysis = SourceAnalysisService(cloned.kernel)
    if hasattr(execution, "capabilities"):
        cloned.capabilities = KillchainService(cloned.operations, cloned.kernel)
    cloned.sandbox_policy = sandbox_policy
    cloned.working_directory = working_directory
    cloned.autonomy_policy = autonomy_policy
    # Tests and embedders may patch the public service seam after runtime
    # creation. Production calls always use the cloned execution boundary.
    cloned._run_tool_override = lambda: execution.__dict__.get("run_tool")
    return cloned


def clone_orchestrator(
    orchestrator: AgentOrchestrator,
    execution: ToolExecutionService,
    question_notice: Callable[[str], None] | None,
) -> AgentOrchestrator:
    """Bind an orchestrator facade to one runtime's execution and UI callback."""
    cloned = copy(orchestrator)
    cloned.execution = execution
    cloned.redactor = SecretRedactor()
    _copy_mutable_containers(orchestrator, cloned)
    cloned.question_notice = question_notice
    return cloned


def _clone_registry(registry: ToolRegistry) -> ToolRegistry:
    """Clone registered adapters, but not the process-wide dynamic resolver."""
    cloned = copy(registry)
    adapters: dict[int, Any] = {}
    managers: dict[int, ProcessManager] = {}
    runners: dict[int, DockerSandboxRunner] = {}

    def clone_manager(manager: Any) -> Any:
        # Test doubles and transports with compatible interfaces remain shared:
        # only a real ProcessManager has the concrete state reset below.
        if type(manager) is not ProcessManager:
            return manager
        key = id(manager)
        existing = managers.get(key)
        if existing is not None:
            return existing
        manager_clone = copy(manager)
        managers[key] = manager_clone
        # Configuration is retained by the shallow copy. Live processes and
        # their results belong to the source runtime; breaker/deadline state does
        # too, and none of it may leak into this new operation.
        manager_clone._deadline_at = None
        manager_clone._running = {}
        manager_clone._collected = {}
        manager_clone._collected_order = []
        manager_clone._consecutive_failures = 0
        manager_clone._breaker_opened_at = None
        return manager_clone

    def clone_runner(runner: Any) -> Any:
        if type(runner) is ProcessManager:
            return clone_manager(runner)
        if type(runner) is not DockerSandboxRunner:
            return runner
        key = id(runner)
        existing = runners.get(key)
        if existing is not None:
            return existing
        runner_clone = copy(runner)
        runners[key] = runner_clone
        _copy_mutable_containers(runner, runner_clone)
        if "manager" in vars(runner):
            runner_clone.manager = clone_manager(runner.manager)
        return runner_clone

    def clone_adapter(adapter: Any) -> Any:
        key = id(adapter)
        existing = adapters.get(key)
        if existing is not None:
            return existing
        adapter_clone = copy(adapter)
        adapters[key] = adapter_clone
        _copy_mutable_containers(adapter, adapter_clone)
        # Inspect instance storage rather than properties: several adapters
        # expose a lazy `runner` property which must not be constructed here.
        attributes = getattr(adapter, "__dict__", {})
        for name in ("manager", "_manager", "session_manager"):
            if name in attributes:
                setattr(adapter_clone, name, clone_manager(attributes[name]))
        for name in ("runner", "_runner"):
            if name in attributes:
                setattr(adapter_clone, name, clone_runner(attributes[name]))
        sessions = attributes.get("sessions")
        if type(sessions) is SessionService:
            sessions_clone = copy(sessions)
            sessions_clone.manager = clone_manager(sessions.manager)
            sessions_clone._sessions = {}
            adapter_clone.sessions = sessions_clone
        return adapter_clone

    for name in ("_adapters", "_native"):
        registered = getattr(registry, name, None)
        if isinstance(registered, dict):
            setattr(
                cloned,
                name,
                {key: clone_adapter(adapter) for key, adapter in registered.items()},
            )
    return cloned


def _copy_mutable_containers(source: Any, target: Any) -> None:
    """Detach direct set/dict state without deep-copying domain repositories."""
    for name, value in getattr(source, "__dict__", {}).items():
        if isinstance(value, (dict, set)):
            setattr(target, name, value.copy())


__all__ = ["clone_execution", "clone_orchestrator"]
