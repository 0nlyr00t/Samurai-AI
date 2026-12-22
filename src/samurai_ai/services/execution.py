from __future__ import annotations

import hashlib
import json
from collections.abc import Callable, Mapping
from dataclasses import replace
from typing import Any, cast

from samurai_ai.domain.capability_graph import SessionHealthState
from samurai_ai.domain.evidence import EvidenceKind, EvidenceRef, EvidenceRole
from samurai_ai.domain.execution import (
    ApprovalRequiredError,
    ExternalOutcome,
    FailureClass,
    OutputTrust,
    PromptInjectionScanner,
    SecretRedactor,
    ToolDefinition,
    ToolDeniedError,
    ToolExecutionError,
    ToolResult,
    ToolRun,
    ToolRunStatus,
    ToolStateError,
    ToolValidationError,
    failure_class_for_exception,
    recovery_for,
    redact_failure_detail,
)
from samurai_ai.domain.kernel import Approval, ApprovalStatus, ArtifactKind, RiskClass
from samurai_ai.domain.offline import check_tool
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.permission import (
    Decision,
    PermissionRule,
    bound_network_command,
    canonical_command,
    classify_command,
    decide,
    parse_mode,
)
from samurai_ai.domain.scope_guard import ScopeGuardError, guard, infra_hosts
from samurai_ai.domain.vault import SecretNotFoundError, SecretScopeError, secret_references
from samurai_ai.domain.web import RequestTemplate, RequestTemplateRecord
from samurai_ai.execution.registry import ToolOutput, ToolRegistry, default_registry
from samurai_ai.services.action_scheduler import ActionAttributionError, ActionScheduler
from samurai_ai.services.binary_fuzzing import BinaryFuzzService
from samurai_ai.services.context import ContextService
from samurai_ai.services.execution_scheduler import ExecutionScheduler
from samurai_ai.services.exploits import ExploitArtifactStore
from samurai_ai.services.fuzzing import FuzzingService
from samurai_ai.services.kernel import (
    ApprovalNotFoundError,
    KernelPreconditionError,
    KernelService,
)
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.observations import ObservationService
from samurai_ai.services.operations import OperationService
from samurai_ai.services.recovery import RecoveryService
from samurai_ai.services.redaction import redact_json_value
from samurai_ai.services.researcher import ResearcherService
from samurai_ai.services.source_analysis import SourceAnalysisService
from samurai_ai.services.tool_keys import inject
from samurai_ai.services.tool_retrieval import ToolRetrievalService
from samurai_ai.services.traffic import TrafficService
from samurai_ai.services.vault import VaultService
from samurai_ai.services.web_sessions import WebSessionService
from samurai_ai.storage.constraints import ConstraintRepository
from samurai_ai.storage.execution import ToolRunRepository
from samurai_ai.storage.fuzzing import FuzzRepository
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.observations import ObservationRepository
from samurai_ai.storage.replay import ReplayRepository
from samurai_ai.storage.research import ResearchRepository
from samurai_ai.storage.surface import SurfaceRepository
from samurai_ai.storage.web_sessions import WebSessionRepository


class ToolRunNotFoundError(LookupError):
    pass


def _failure_metadata(run: ToolRun) -> dict[str, Any]:
    recovery = recovery_for(run.failure_class)
    return {
        "failure_class": run.failure_class.value if run.failure_class is not None else None,
        "failure_detail_redacted": run.failure_detail_redacted,
        "external_outcome": run.external_outcome.value,
        "recovery_action": recovery.value if recovery is not None else None,
    }


class ToolExecutionService:
    def __init__(
        self,
        operations: OperationService,
        kernel: KernelService,
        recovery: RecoveryService,
        runs: ToolRunRepository,
        registry: ToolRegistry | None = None,
        redactor: SecretRedactor | None = None,
        scanner: PromptInjectionScanner | None = None,
        vault: VaultService | None = None,
        traffic: TrafficService | None = None,
        permission_rules: Callable[[], tuple[PermissionRule, ...]] | None = None,
        permission_mode: Callable[[], str | None] | None = None,
        observations: ObservationService | None = None,
    ) -> None:
        self.operations = operations
        self.kernel = kernel
        self.recovery = recovery
        self.runs = runs
        self.registry = registry or default_registry()
        self.action_scheduler = ActionScheduler(
            operations,
            kernel,
            SurfaceRepository(operations.repository.database),
            GraphRepository(operations.repository.database),
            runs,
            tools=self.registry,
        )
        self.execution_scheduler = ExecutionScheduler(operations, max_concurrent=2)
        self.tool_retrieval = ToolRetrievalService(
            operations,
            self.registry,
            SurfaceRepository(operations.repository.database),
            settings=self.recovery.recovery,
        )
        self.redactor = redactor or SecretRedactor()
        self.scanner = scanner or PromptInjectionScanner()
        self.vault = vault
        self.traffic = traffic
        #: the operator's rule book at the boundary: every path (CLI, TUI,
        #: executor, daemon) obeys it, not just the ones that remembered to ask
        self.permission_rules = permission_rules
        self.permission_mode = permission_mode
        self.observations = observations or ObservationService(
            operations,
            kernel,
            ObservationRepository(operations.repository.database),
            runs=runs,
            redactor=self.redactor,
        )
        self.context = ContextService(
            operations,
            self.observations,
            ConstraintRepository(operations.repository.database),
            redactor=self.redactor,
            permission_mode=self.permission_mode,
        )
        self.researcher = ResearcherService(
            operations, ResearchRepository(operations.repository.database)
        )
        self.replay = ReplayRepository(operations.repository.database)
        self.observations.subscribe(self.researcher.on_observation)
        self.web_sessions = WebSessionService(
            operations, WebSessionRepository(operations.repository.database)
        )
        self.fuzzing = FuzzingService(
            operations, self, kernel, FuzzRepository(operations.repository.database)
        )
        self.binary_fuzzing = BinaryFuzzService(kernel, runs)
        self.source_analysis = SourceAnalysisService(kernel)
        self.capabilities = KillchainService(operations, kernel)
        #: set by the host: () -> (mode, writable_roots) for host shell confinement.
        #: "off" | "write" | "strict"; roots are the trusted filesystem boundary.
        self.sandbox_policy: Callable[[], tuple[str, tuple[str, ...]]] | None = None
        #: invocation-local cwd for adapters that execute on this machine
        self.working_directory: Callable[[], str | None] | None = None
        #: true only for an explicitly unattended/production session
        self.autonomy_policy: Callable[[], bool] | None = None
        #: Optional external seam for cloned runtimes; never set by production.
        self._run_tool_override: Callable[[], Callable[..., ToolResult] | None] | None = None

    def list_tools(self) -> list[ToolDefinition]:
        return self.registry.definitions()

    def get_run(self, run_id: str) -> ToolRun:
        run = self.runs.get_run(run_id)
        if run is None:
            raise ToolRunNotFoundError(f"tool run not found: {run_id}")
        return run

    def list_runs(self, operation_id: str, status: ToolRunStatus | None = None) -> list[ToolRun]:
        self.operations.get(operation_id)
        return self.runs.list_runs(operation_id, status)

    def reconcile_runs(self, operation_id: str, actor: str = "operator") -> list[str]:
        """Settle queued/running runs after a crash without replaying either."""
        self.operations.get(operation_id)
        return self.runs.mark_in_flight_failed(operation_id, actor)

    def timeout_repeat(self, operation_id: str, tool_id: str, command: str) -> ToolRun | None:
        """The previous run if this exact command already died on a timeout.

        Only a timeout is sticky: a normal failure may be worth retrying after
        the environment changed, but repeating a timed-out probe unchanged only
        buys the same wait again. Parameters are compared after redaction, as
        they are stored in the run history.
        """
        candidate = canonical_command(self.redactor.redact(command).text)
        for run in reversed(self.runs.list_runs(operation_id)):
            if run.tool_id != tool_id or run.status not in (
                ToolRunStatus.TIMEOUT,
                ToolRunStatus.UNKNOWN,
            ):
                continue
            previous = str(run.parameters.get("command", ""))
            if previous and canonical_command(previous) == candidate:
                return run
        return None

    def unobserved_parameter_repeat(
        self, operation_id: str, tool_id: str, params: dict[str, Any]
    ) -> ToolRun | None:
        """Fail closed before an identical exploit retries an unobserved action."""
        candidate = json.dumps(self._redact_params(params)[0], ensure_ascii=False, sort_keys=True)
        for run in reversed(self.runs.list_runs(operation_id)):
            if run.tool_id != tool_id or run.status not in (
                ToolRunStatus.TIMEOUT,
                ToolRunStatus.UNKNOWN,
            ):
                continue
            previous = json.dumps(run.parameters, ensure_ascii=False, sort_keys=True)
            if previous == candidate:
                return run
        return None

    def normalized_parameters(
        self,
        tool_id: str,
        params: dict[str, Any] | None = None,
        *,
        tool_version: int | None = None,
    ) -> dict[str, Any]:
        """Canonical parameters shared by execution and unobserved-replay fencing."""
        adapter = self.registry.get(tool_id, tool_version)
        validated = self.registry.validate_params(adapter.definition, params or {})
        if adapter.definition.id == "shell.exec" and validated.get("command"):
            return {
                **validated,
                "command": bound_network_command(str(validated["command"])),
            }
        return validated

    def run_tool(
        self,
        operation_id: str,
        tool_id: str,
        params: dict[str, Any] | None = None,
        *,
        task_id: str | None = None,
        intent_id: str | None = None,
        approval_id: str | None = None,
        tool_version: int | None = None,
        approval_resolver: Callable[[str], bool] | None = None,
        on_started: Callable[[str], None] | None = None,
        timeout_seconds: float | None = None,
        stall_seconds: float | None = None,
    ) -> ToolResult:
        if timeout_seconds is not None and timeout_seconds <= 0:
            raise ToolValidationError("timeout_seconds must be positive")
        if stall_seconds is not None and stall_seconds <= 0:
            raise ToolValidationError("stall_seconds must be positive")
        override_factory = getattr(self, "_run_tool_override", None)
        override = override_factory() if override_factory is not None else None
        limits = {
            key: value
            for key, value in {
                "timeout_seconds": timeout_seconds,
                "stall_seconds": stall_seconds,
            }.items()
            if value is not None
        }
        if override is not None:
            return cast(
                ToolResult,
                override(
                    operation_id,
                    tool_id,
                    params,
                    task_id=task_id,
                    intent_id=intent_id,
                    approval_id=approval_id,
                    tool_version=tool_version,
                    approval_resolver=approval_resolver,
                    on_started=on_started,
                    **limits,
                ),
            )
        operation = self.operations.get(operation_id)
        try:
            self.kernel.require_executable_plan(operation_id, required=False)
        except KernelPreconditionError as exc:
            raise ToolStateError(str(exc)) from exc
        if intent_id is not None:
            if task_id is None:
                raise ActionAttributionError("intent attribution requires a task")
            self.action_scheduler.check_tool_call(
                operation_id, task_id, intent_id, tool_id, params or {}
            )
        # resolvers and the platform API are plumbing, not targets: the mode's
        # infra rides on the contract so adapters and the central guard agree
        operation = operation.model_copy(
            update={"scope": operation.scope.with_infra(infra_hosts(str(operation.mode)))}
        )
        adapter = self.registry.get(tool_id, tool_version)
        definition = adapter.definition
        if definition.risk_class is RiskClass.R4:
            raise ToolExecutionError(
                f"tool {definition.id} is risk class r4 and cannot be executed"
            )
        check_tool(definition, operation.offline)
        self._apply_sandbox(adapter)
        if hasattr(adapter, "autonomy_required"):
            adapter.autonomy_required = self.autonomy_policy is not None and self.autonomy_policy()
        # approval, scope review, replay fencing and execution all see the same
        # normalized command/parameters, including schema defaults and bounds.
        validated = self.normalized_parameters(
            tool_id, params, tool_version=tool_version
        )
        if getattr(adapter, "reject_unobserved_repeat", False):
            previous = self.unobserved_parameter_repeat(operation_id, tool_id, validated)
            if previous is not None:
                raise ToolStateError(
                    f"{tool_id} previous run {previous.id} is {previous.status.value}; "
                    "reconcile the target before repeating the same exploit parameters"
                )
        # the rule book answers before anything is prepared: a denied call must
        # not fail on a missing image first
        decision = self.rule_decision(definition, validated)
        if decision is not None and decision.is_denied:
            rule = decision.rule.format() if decision.rule is not None else "deny"
            raise ToolDeniedError(f"{definition.id} denied by rule {rule}")
        secret_validator = getattr(adapter, "validate_secrets", None)
        if callable(secret_validator):
            secret_validator(validated)
        # The operator's answer comes before any vault read or adapter preflight:
        # a denied call must not resolve secrets, and a resolved secret must be
        # registered in the redactor before parameters are recorded.
        approval = self._resolve_approval(
            operation_id,
            definition,
            task_id,
            approval_id,
            approval_resolver,
            allowed_by_rule=decision is not None and decision.is_allowed,
            rule_label=(decision.rule.format() if decision is not None and decision.rule else ""),
        )
        resolved_secrets: list[str] = []
        resolved = self._resolve_params(
            validated,
            operation_id,
            optional=_optional_params(definition),
            secret_sink=resolved_secrets,
        )
        preflight = getattr(adapter, "preflight", None)
        if callable(preflight):
            preflight(resolved)
        # a key the operator stored once beats a parameter the model had to
        # remember: any env name the profile declares is filled from the vault
        # unless the call already carried it. Register the values before the
        # parameters are recorded, so evidence holds names, never plaintext.
        build_env = getattr(adapter, "build_env", None)
        provided: dict[str, str] = {}
        if callable(build_env):
            _, provided = build_env(resolved)
        injected = inject(_declared_env(adapter), provided, self.vault)
        for value in (*provided.values(), *injected.values()):
            self.redactor.register(value)
        if injected:
            # the tool builds its own env at invoke time, so the injected values
            # travel with the parameters rather than in a local copy
            resolved[SECRET_ENV_KEY] = injected
        redacted_params, _ = self._redact_params(validated)

        run = ToolRun(
            operation_id=operation_id,
            task_id=task_id,
            intent_id=intent_id,
            tool_id=definition.id,
            tool_version=definition.version,
            parameters=redacted_params,
            approval_id=approval.id,
        )
        action = self.recovery.begin_action(
            operation_id,
            action_type="tool.run",
            description=f"{definition.id} v{definition.version}",
            task_id=task_id,
            payload={
                "run_id": run.id,
                "tool_id": definition.id,
                "tool_version": definition.version,
            },
        )
        run.recovery_action_id = action.id
        self.runs.add_run(
            run,
            OperationEvent(
                operation_id=operation_id,
                event_type="tool.run.queued",
                payload={"run_id": run.id, "tool_id": definition.id},
            ),
        )

        expected_version = run.version
        # second line of defence: adapters check their own targets too, but a forgotten
        # check must not become a hole — the guard sees every host-shaped literal. It
        # runs once the run row exists, so a refusal is still visible in the history.
        try:
            guard(
                operation.scope,
                validated,
                exempt=tuple(getattr(adapter, "scope_exempt", ())),
            )
        except ScopeGuardError as exc:
            detail = redact_failure_detail(str(exc), self.redactor)
            run.start()
            run.fail(
                failure_class=FailureClass.SCOPE,
                failure_detail_redacted=detail,
                external_outcome=ExternalOutcome.NOT_ATTEMPTED,
            )
            self.runs.save_run(
                run,
                expected_version,
                OperationEvent(
                    operation_id=operation_id,
                    event_type="tool.run.failed",
                    payload={
                        "run_id": run.id,
                        "tool_id": run.tool_id,
                        "reason": detail,
                        **_failure_metadata(run),
                    },
                ),
            )
            raise
        run.start()
        self.runs.save_run(
            run,
            expected_version,
            OperationEvent(
                operation_id=operation_id,
                event_type="tool.run.started",
                payload={"run_id": run.id, "tool_id": definition.id},
            ),
        )
        if on_started is not None:
            # the caller learns the run id the moment the command exists, so a
            # long run can be handed back to the operator without waiting it out
            on_started(run.id)

        try:
            resolved["_run_id"] = run.id
            resolved["_operation_id"] = operation_id
            resolved["_task_id"] = task_id
            resolved.update(limits)
            if getattr(adapter, "artifact_native", False):
                resolved["_exploit_store"] = ExploitArtifactStore(self.kernel, self.runs)
            if getattr(adapter, "web_session_native", False):
                resolved["_web_service"] = self.web_sessions
                resolved["_web_secret_values"] = tuple(resolved_secrets)
                resolved["_intent_id"] = run.intent_id
            if getattr(adapter, "fuzz_native", False):
                resolved["_fuzz_service"] = self.fuzzing
                resolved["_intent_id"] = run.intent_id
            if getattr(adapter, "binary_fuzz_native", False):
                resolved["_binary_fuzz_service"] = self.binary_fuzzing
            if getattr(adapter, "source_analysis_native", False):
                resolved["_source_analysis_service"] = self.source_analysis
            if getattr(adapter, "research_native", False):
                resolved["_research_service"] = self.researcher
            if getattr(adapter, "catalog_native", False):
                resolved["_tool_registry"] = self.registry
            output = adapter.invoke(resolved, operation.scope)
        except ToolExecutionError as exc:
            self._fail_run(run, action.id, exc)
            raise
        except Exception as exc:  # adapter contract violation; fail closed
            self._fail_run(run, action.id, exc)
            raise ToolExecutionError(f"tool {definition.id} failed: {exc}") from exc
        try:
            return self._finish_run(run, action.id, output)
        except Exception:
            if run.tool_id == "source.analyze":
                self.source_analysis.commit_cleanup(run.id)
            raise

    def _apply_sandbox(self, adapter: Any) -> None:
        """Hand a host adapter its invocation cwd and confinement policy."""
        if self.working_directory is not None and hasattr(adapter, "working_directory"):
            adapter.working_directory = self.working_directory()
        if self.sandbox_policy is None:
            return
        try:
            mode, roots = self.sandbox_policy()
        except Exception:  # noqa: BLE001 - a policy hiccup must not block the tool
            return
        if hasattr(adapter, "sandbox_mode"):
            adapter.sandbox_mode = mode
        if hasattr(adapter, "sandbox_roots"):
            adapter.sandbox_roots = tuple(roots)

    def rule_decision(
        self, definition: ToolDefinition, params: Mapping[str, Any]
    ) -> Decision | None:
        """The operator's answer for this call, when there is one.

        Only shells and commands carry a rule-able text; a tool without one keeps
        the old approval flow untouched.
        """
        if self.permission_rules is None:
            return None
        text = rule_text(params)
        if text is None:
            return None
        mode = parse_mode(self.permission_mode() if self.permission_mode else None)
        return decide(self.permission_rules(), definition.id, text, mode, classify_command(text))

    def _resolve_approval(
        self,
        operation_id: str,
        definition: ToolDefinition,
        task_id: str | None,
        approval_id: str | None,
        resolver: Callable[[str], bool] | None = None,
        *,
        allowed_by_rule: bool = False,
        rule_label: str = "",
    ) -> Approval:
        action = f"tool.run {definition.id}"
        if approval_id is None:
            for existing in self.kernel.kernel.list_approvals(
                operation_id, ApprovalStatus.APPROVED
            ):
                if existing.action == action and existing.task_id == task_id:
                    return existing
            approval = self.kernel.request_approval(
                operation_id,
                action,
                definition.risk_class,
                task_id=task_id,
                reason=f"{definition.id} v{definition.version}",
                requested_by="operator",
            )
            if approval.status != ApprovalStatus.APPROVED and allowed_by_rule:
                return self.kernel.approve(approval.id, decided_by=f"rule:{rule_label}")
            if approval.status != ApprovalStatus.APPROVED:
                if resolver is None:
                    raise ApprovalRequiredError(approval.id)
                if not resolver(approval.id):
                    raise ToolDeniedError(
                        f"operator denied approval {approval.id} for {definition.id}"
                    )
                approval = self.kernel.approve(approval.id, decided_by="subagent")
            return approval
        stored = self.kernel.kernel.get_approval(approval_id)
        if stored is None:
            raise ApprovalNotFoundError(f"approval not found: {approval_id}")
        existing = stored
        if existing.operation_id != operation_id:
            raise ToolStateError(
                f"approval {approval_id} belongs to operation {existing.operation_id}"
            )
        if existing.action != action:
            raise ToolStateError(
                f"approval {approval_id} action {existing.action!r} does not match {action!r}"
            )
        if existing.task_id != task_id:
            raise ToolStateError(f"approval {approval_id} is bound to a different task")
        if existing.status is ApprovalStatus.PENDING:
            raise ApprovalRequiredError(approval_id)
        if existing.status is ApprovalStatus.REJECTED:
            raise ToolStateError(f"approval {approval_id} was rejected")
        return existing

    def _finish_run(self, run: ToolRun, action_id: str, output: ToolOutput) -> ToolResult:
        expected_version = run.version
        for secret in output.secrets:
            self.redactor.register(secret)
        template_record: RequestTemplateRecord | None = None
        try:
            template_record = self._replay_template_record(run, output)
        except (ValueError, ToolExecutionError) as exc:
            if not output.unknown and not output.timed_out:
                output = replace(
                    output,
                    exit_code=1,
                    failure_class=FailureClass.INTERNAL,
                    failure_detail=f"replay provenance failed: {exc}",
                    external_outcome=ExternalOutcome.OBSERVED,
                    request_template=None,
                )
        stdout_result = self.redactor.redact(output.stdout)
        stderr_result = self.redactor.redact(output.stderr)
        redaction_count = stdout_result.count + stderr_result.count
        warnings = tuple(
            sorted(
                set(self.scanner.scan(stdout_result.text))
                | set(self.scanner.scan(stderr_result.text))
            )
        )

        if output.traffic:
            self._record_traffic(run, output)
        artifact_ids: list[str] = []
        for produced in output.artifacts:
            artifact = self.kernel.register_artifact(
                run.operation_id,
                produced.kind,
                "",
                data=produced.data,
                summary=produced.summary,
                task_id=run.task_id,
                finding_id=produced.finding_id,
                created_by=f"tool:{run.tool_id}",
                extension=produced.extension,
                source_run_id=run.id,
                artifact_id=produced.id,
                metadata=produced.metadata,
            )
            artifact_ids.append(artifact.id)
        stdout_artifact_id = self._register_output_artifact(run, stdout_result.text, is_stdout=True)
        if stdout_artifact_id is not None:
            artifact_ids.append(stdout_artifact_id)
        stderr_artifact_id = self._register_output_artifact(
            run, stderr_result.text, is_stdout=False
        )
        if stderr_artifact_id is not None:
            artifact_ids.append(stderr_artifact_id)

        failure_detail = redact_failure_detail(
            output.failure_detail or stderr_result.text, self.redactor
        )
        if output.unknown:
            run.mark_unknown(
                exit_code=output.exit_code,
                failure_detail_redacted=failure_detail,
                failure_class=output.failure_class or FailureClass.TRANSPORT_UNKNOWN,
            )
            run.redaction_count = redaction_count
            run.injection_warnings = warnings
            run.stdout_artifact_id = stdout_artifact_id
            run.stderr_artifact_id = stderr_artifact_id
            event_type = "tool.run.unknown"
        elif output.timed_out:
            run.mark_timeout(
                exit_code=output.exit_code,
                failure_detail_redacted=failure_detail,
                failure_class=output.failure_class or FailureClass.TIMEOUT,
            )
            run.redaction_count = redaction_count
            run.injection_warnings = warnings
            run.stdout_artifact_id = stdout_artifact_id
            run.stderr_artifact_id = stderr_artifact_id
            event_type = "tool.run.timeout"
        elif output.exit_code == 0:
            run.complete(
                exit_code=output.exit_code,
                stdout_artifact_id=stdout_artifact_id,
                stderr_artifact_id=stderr_artifact_id,
                redaction_count=redaction_count,
                injection_warnings=warnings,
            )
            event_type = "tool.run.completed"
        else:
            run.fail(
                exit_code=output.exit_code,
                stdout_artifact_id=stdout_artifact_id,
                stderr_artifact_id=stderr_artifact_id,
                redaction_count=redaction_count,
                injection_warnings=warnings,
                failure_class=output.failure_class,
                failure_detail_redacted=failure_detail,
                external_outcome=output.external_outcome or ExternalOutcome.OBSERVED,
            )
            event_type = "tool.run.failed"
        payload: dict[str, Any] = {
            "run_id": run.id,
            "tool_id": run.tool_id,
            "exit_code": run.exit_code,
            "redaction_count": redaction_count,
            "injection_warnings": list(warnings),
            **_failure_metadata(run),
        }
        if output.egress_events:
            payload["egress"] = list(output.egress_events)
        with self.operations.repository.database.transaction():
            if template_record is not None:
                self.replay.add_template(template_record)
            self.runs.save_run(
                run,
                expected_version,
                OperationEvent(
                    operation_id=run.operation_id,
                    event_type=event_type,
                    payload=payload,
                ),
            )
        if run.status is ToolRunStatus.COMPLETED:
            self.recovery.complete_action(action_id)
        else:
            self.recovery.fail_action(action_id, reason=run.status.value)
        result = ToolResult(
            run=run,
            stdout=stdout_result.text,
            stderr=stderr_result.text,
            artifact_ids=tuple(artifact_ids),
            trust=OutputTrust.UNTRUSTED_EXTERNAL,
            redaction_count=redaction_count,
            injection_warnings=warnings,
        )
        observations = self.observations.record(
            result, output.observations, intent_id=run.intent_id
        )
        cleanup_warning = ""
        if run.tool_id == "binary.fuzz":
            cleanup_warning = self.binary_fuzzing.commit_cleanup(run.id)
        elif run.tool_id == "source.analyze":
            cleanup_warning = self.source_analysis.commit_cleanup(run.id)
        health_warning = self._record_web_close_health(run)
        return result.model_copy(
            update={
                "observation_ids": tuple(item.id for item in observations),
                "stderr": result.stderr + cleanup_warning + health_warning,
            }
        )

    def _replay_template_record(
        self, run: ToolRun, output: ToolOutput
    ) -> RequestTemplateRecord | None:
        if run.tool_id != "web.session" or output.request_template is None:
            return None
        session_id = str(run.parameters.get("session_id") or "")
        if not session_id:
            raise ToolStateError("request template provenance requires a session id")
        for secret in output.secrets:
            self.redactor.register(secret)
            self.redactor.register_json(secret)
            self.redactor.register_url(secret)
            self.redactor.register_sha256(secret)
        redacted = RequestTemplate.model_validate(
            redact_json_value(
                output.request_template.model_dump(mode="json"),
                self.redactor,
                exact_keys=True,
                schema_keys=True,
            )
        )
        canonical = json.dumps(
            redacted.model_dump(mode="json"), sort_keys=True, separators=(",", ":"),
            ensure_ascii=False,
        )
        return RequestTemplateRecord(
            operation_id=run.operation_id,
            session_id=session_id,
            source_run_id=run.id,
            template=redacted,
            sha256=hashlib.sha256(canonical.encode("utf-8")).hexdigest(),
        )

    def _record_replay_template(self, run: ToolRun, output: ToolOutput) -> None:
        record = self._replay_template_record(run, output)
        if record is not None:
            self.replay.add_template(record)

    def _record_web_close_health(self, run: ToolRun) -> str:
        if (
            run.tool_id != "web.session"
            or run.status is not ToolRunStatus.COMPLETED
            or run.parameters.get("action") != "close"
        ):
            return ""
        session_id = str(run.parameters.get("session_id") or "")
        reproduction_id = run.stdout_artifact_id
        if not session_id or not reproduction_id:
            return "\n[capability] close health evidence was unavailable"
        try:
            self.capabilities.record_session_health(
                run.operation_id,
                session_id,
                SessionHealthState.CLOSED,
                (
                    EvidenceRef(
                        kind=EvidenceKind.RUN, id=run.id, role=EvidenceRole.SOURCE
                    ),
                    EvidenceRef(
                        kind=EvidenceKind.ARTIFACT,
                        id=reproduction_id,
                        role=EvidenceRole.REPRODUCTION,
                    ),
                ),
                actor="web-session-adapter",
                reason="web_session_closed",
            )
        except Exception:  # persisted WebSession CLOSED remains authoritative
            return "\n[capability] close health journal was unavailable"
        return ""

    def _record_traffic(self, run: ToolRun, output: ToolOutput) -> None:
        """Evidence the adapter brought back; redacted, never fatal.

        A research read is only a citation if the pair exists, so a failure to
        record must not vanish quietly — it becomes a warning on the run.
        """
        if self.traffic is None:
            return
        for candidate in output.traffic:
            try:
                self.traffic.record(
                    run.operation_id,
                    str(candidate.get("method", "GET")),
                    str(candidate.get("url", "")),
                    int(candidate.get("status", 0)),
                    self.redactor.redact(str(candidate.get("request_body", ""))).text,
                    self.redactor.redact(str(candidate.get("response_body", ""))).text,
                    created_by=f"tool:{run.tool_id}",
                    source_run_id=run.id,
                )
            except Exception:
                continue

    def _fail_run(self, run: ToolRun, action_id: str, error: BaseException) -> None:
        expected_version = run.version
        failure_class = failure_class_for_exception(error)
        detail = redact_failure_detail(str(error), self.redactor)
        external_outcome = getattr(error, "external_outcome", ExternalOutcome.UNOBSERVED)
        run.fail(
            failure_class=failure_class,
            failure_detail_redacted=detail,
            external_outcome=ExternalOutcome(str(external_outcome)),
        )
        self.runs.save_run(
            run,
            expected_version,
            OperationEvent(
                operation_id=run.operation_id,
                event_type="tool.run.failed",
                payload={
                    "run_id": run.id,
                    "tool_id": run.tool_id,
                    "exit_code": None,
                    "reason": detail,
                    **_failure_metadata(run),
                },
            ),
        )
        self.recovery.fail_action(action_id, reason=failure_class.value)
        if run.tool_id == "source.analyze":
            self.source_analysis.commit_cleanup(run.id)

    def _register_output_artifact(
        self, run: ToolRun, content: str, *, is_stdout: bool
    ) -> str | None:
        if not content:
            return None
        artifact = self.kernel.register_artifact(
            run.operation_id,
            ArtifactKind.COMMAND_OUTPUT if is_stdout else ArtifactKind.LOG,
            content,
            summary=f"{run.tool_id} {'stdout' if is_stdout else 'stderr'} ({run.id})",
            task_id=run.task_id,
            created_by=f"tool:{run.tool_id}",
            source_run_id=run.id,
        )
        return artifact.id

    def _resolve_params(
        self,
        params: dict[str, Any],
        operation_id: str,
        optional: frozenset[str] = frozenset(),
        secret_sink: list[str] | None = None,
    ) -> dict[str, Any]:
        def walk(value: Any) -> Any:
            if isinstance(value, str):
                if not secret_references(value):
                    return value
                if self.vault is None:
                    raise ToolExecutionError(
                        "secret placeholders require a configured secrets vault"
                    )
                resolved, plaintexts = self.vault.resolve_placeholders(value, operation_id)
                for plaintext in plaintexts:
                    self.redactor.register(plaintext)
                    if secret_sink is not None:
                        secret_sink.append(plaintext)
                return resolved
            if isinstance(value, list):
                return [walk(item) for item in value]
            if isinstance(value, dict):
                return {key: walk(item) for key, item in value.items()}
            return value

        resolved_params: dict[str, Any] = {}
        for name, value in params.items():
            try:
                resolved_params[name] = walk(value)
            except (SecretNotFoundError, SecretScopeError):
                # an optional value (a key the operator has not set) simply goes
                # missing: the renderer then drops its argv entry altogether
                if name not in optional:
                    raise
        return resolved_params

    def _redact_params(self, params: dict[str, Any]) -> tuple[dict[str, Any], int]:
        count = 0

        def walk(value: Any) -> Any:
            nonlocal count
            if isinstance(value, str):
                result = self.redactor.redact(value)
                count += result.count
                return result.text
            if isinstance(value, list):
                return [walk(item) for item in value]
            if isinstance(value, dict):
                return {key: walk(item) for key, item in value.items()}
            return value

        return walk(params), count


def rule_text(params: Mapping[str, Any]) -> str | None:
    """The line an operator rule matches against.

    A shell tool carries its own command; everything else is described by its
    parameters, so a rule can still name the target that matters.
    """
    command = params.get("command")
    if isinstance(command, str) and command.strip():
        return command
    rendered = json.dumps(
        {key: value for key, value in params.items() if not str(key).startswith("_")},
        ensure_ascii=False,
        sort_keys=True,
    )
    return rendered or None


def _optional_params(definition: object) -> frozenset[str]:
    """Manifest parameters whose absent value is legitimate."""
    params = getattr(definition, "parameters", None) or {}
    properties = params.get("properties") if isinstance(params, dict) else None
    if not isinstance(properties, dict):
        return frozenset()
    return frozenset(
        name for name, spec in properties.items() if isinstance(spec, dict) and spec.get("optional")
    )


#: parameters key carrying env the executor injected from the vault
SECRET_ENV_KEY = "_secret_env"


def _declared_env(adapter: object) -> tuple[str, ...]:
    """Env names the adapter's profile allows; the vault may fill them."""
    profile_id = getattr(adapter, "profile_id", None)
    if not isinstance(profile_id, str):
        return ()
    try:
        from samurai_ai.execution.sandbox import get_profile

        return tuple(get_profile(profile_id).env_names)
    except Exception:  # noqa: BLE001 - an unknown profile just has no names
        return ()
