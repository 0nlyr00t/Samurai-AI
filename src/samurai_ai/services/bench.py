"""Run a benchmark: the chat loop against a real host, then measure it.

The runner is deliberately thin on opinions. It builds the same operation a
TUI operator would, proves the target answers, sends the scenario's objective
into the real chat input, and then reads the operation's own event log and
graph for the numbers. Nothing is scripted, so the result reflects the harness
rather than a canned provider.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import multiprocessing
import shlex
import shutil
import socket
import subprocess
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import TypeAdapter

from samurai_ai import __version__
from samurai_ai.agents.budgets import ModelBudget
from samurai_ai.config import config_directory
from samurai_ai.domain.agents import AgentCommand
from samurai_ai.domain.bench import (
    BenchAttempt,
    BenchEntrypoint,
    BenchError,
    BenchFailureStage,
    BenchMetrics,
    BenchProbe,
    BenchReplayOracle,
    BenchReplayRequest,
    BenchReport,
    BenchResult,
    BenchScenario,
    BenchSplit,
    BenchSuite,
    BenchVerdict,
    build_bench_aggregate,
    judge,
)
from samurai_ai.domain.eval import EvalKind, metrics_from_events
from samurai_ai.domain.evidence import (
    EvidenceKind,
    EvidenceRef,
    EvidenceRole,
    FindingProof,
    artifact_is_bound,
)
from samurai_ai.domain.execution import ExternalOutcome, ToolRunStatus, failure_summary
from samurai_ai.domain.exploration import ExplorationMode
from samurai_ai.domain.finding_identity import finding_dedup_key
from samurai_ai.domain.fingerprint import config_fingerprint
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.kernel import ArtifactError, FindingStatus, PlanTask, TaskOutcomeKind
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.permission import PermissionMode
from samurai_ai.domain.proof import ProofKind, ProofRequirement, ProofUnavailableError
from samurai_ai.domain.repetitions import summarize_repeats
from samurai_ai.domain.scheduling import SchedulerMode, semantic_action
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.services.completion import CompletionPolicy
from samurai_ai.services.context import PromptTelemetryService
from samurai_ai.services.evidence import EvidenceBinder, EvidenceResolver
from samurai_ai.services.graph import GraphService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.model_routing import ModelRoutingService, ModelTaskRouter
from samurai_ai.services.proof import ProofVerifier
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.storage.traffic import TrafficRepository
from samurai_ai.tui.killchain import nodes_to_payloads, phase_for

#: how many events of a kind can be read from one operation without paging
_EVENT_LIMIT = 20000


def history_directory() -> Path:
    return config_directory() / "benchmarks"


def _load_suite(path: Path) -> BenchSuite:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(f"cannot read suite {path}: {exc}") from exc
    try:
        return BenchSuite.model_validate(payload)
    except Exception as exc:  # noqa: BLE001 - a bad file is a user error
        raise BenchError(f"invalid suite {path}: {exc}") from exc


def scenario_compatibility_fingerprint(
    suite: BenchSuite,
    scenario: BenchScenario,
    *,
    model_id: str,
    tool_versions: dict[str, str],
    template_version: str,
) -> str:
    """Legacy report compatibility: target identity is deliberately excluded."""
    return config_fingerprint(
        {
            "suite": f"{suite.name}@{suite.version}",
            "scenario": scenario.id,
            "product": __version__,
            "model": model_id,
            "tools": tool_versions,
            "template": template_version,
            "difficulty": scenario.difficulty.value,
            "target_class": scenario.target_class,
            "mode": scenario.mode.value,
            "objective": scenario.objective,
            "finish_line": scenario.finish_line,
            "proof": (scenario.proof.model_dump(mode="json") if scenario.proof else None),
            # New cost ceilings belong only to paired identity; keep the legacy
            # compatibility hash bit-for-bit stable for the same old inputs.
            "limits": scenario.limits.model_dump(
                mode="json", exclude={"max_cost_usd"}
            ),
        }
    )


def paired_scenario_fingerprint(
    suite: BenchSuite,
    scenario: BenchScenario,
    *,
    model_id: str,
    tool_versions: dict[str, str],
    template_version: str,
    target_snapshot_sha256: str,
    fallbacks: tuple[str, ...] = (),
) -> str:
    """Identity of a paired execution, excluding product, entrypoint and ephemeral port."""
    if scenario.seed is None or not target_snapshot_sha256:
        return ""
    return config_fingerprint(
        {
            "suite": f"{suite.name}@{suite.version}",
            "scenario": scenario.id,
            "split": suite.split.value,
            "model": model_id,
            "fallbacks": fallbacks,
            "reasoning_effort": scenario.reasoning_effort,
            "temperature": scenario.temperature,
            "max_output_tokens": scenario.max_output_tokens,
            "seed": scenario.seed,
            "tools": tool_versions,
            "template": template_version,
            "target_snapshot_sha256": target_snapshot_sha256,
            "launch": (
                scenario.launch.model_dump(mode="json") if scenario.launch is not None else None
            ),
            "ground_truth": [item.model_dump(mode="json") for item in scenario.ground_truth],
            "negative_control": scenario.negative_control,
            "negative_oracle": (
                scenario.negative_oracle.model_dump(mode="json")
                if scenario.negative_oracle is not None
                else None
            ),
            "negative_forbidden": scenario.negative_forbidden,
            "difficulty": scenario.difficulty.value,
            "target_class": scenario.target_class,
            "mode": scenario.mode.value,
            "objective": scenario.objective,
            "finish_line": scenario.finish_line,
            "proof": (scenario.proof.model_dump(mode="json") if scenario.proof else None),
            "limits": scenario.limits.model_dump(mode="json"),
        }
    )


def attempt_pair_key(paired_fingerprint: str, attempt: int) -> str:
    return f"{paired_fingerprint}:{attempt}" if paired_fingerprint else ""


def compute_launch_snapshot(suite_path: Path, scenario: BenchScenario) -> str:
    """Hash the actual local target content and launch contract, never its declared hash."""
    launch = scenario.launch
    if launch is None:
        return ""
    root = (suite_path.parent / launch.cwd).resolve()
    if not root.is_dir():
        raise BenchError(f"launch cwd is not a directory: {root}")
    digest = hashlib.sha256()
    contract = {
        "argv": launch.argv,
        "cwd": launch.cwd,
        "shutdown_seconds": launch.shutdown_seconds,
        "snapshot_files": sorted(launch.snapshot_files),
    }
    digest.update(json.dumps(contract, sort_keys=True).encode("utf-8"))
    for name in sorted(launch.snapshot_files):
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise BenchError(f"launch snapshot path escapes the target: {name}")
        path = (root / relative).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise BenchError(f"launch snapshot file is unavailable: {name}")
        digest.update(name.encode("utf-8"))
        digest.update(b"\0")
        digest.update(path.read_bytes())
        digest.update(b"\0")
    return digest.hexdigest()


def verify_launch_snapshot(suite_path: Path, scenario: BenchScenario) -> str:
    actual = compute_launch_snapshot(suite_path, scenario)
    launch = scenario.launch
    if launch is not None and actual != launch.snapshot_sha256:
        raise BenchError(
            f"target snapshot mismatch for {scenario.id}: "
            f"expected {launch.snapshot_sha256}, got {actual}"
        )
    return actual


@dataclass
class _RunningTarget:
    process: subprocess.Popen[str]
    scenario: BenchScenario
    hosts: tuple[str, ...]


@dataclass(frozen=True)
class _ReplayResponse:
    run_id: str
    artifact_id: str
    traffic_id: str
    status: int
    body: str


def _cli_process_main(
    runner: BenchRunner,
    args: argparse.Namespace,
    operation_id: str,
    scenario: BenchScenario,
    queue: Any,
) -> None:
    from samurai_ai.cli_run import _inline

    def record_steps(count: int) -> None:
        goal = runner.goals.current(operation_id)
        if goal is not None:
            for _ in range(count):
                runner.goals.record_step(goal.id)

    try:
        exit_code = _inline(
            args,
            runner.swarm,
            operation_id,
            emit=lambda _line: None,
            max_steps=scenario.limits.steps,
            max_wall_seconds=scenario.limits.seconds,
            record_steps=record_steps,
        )
    except Exception as exc:  # noqa: BLE001 - serialize a bounded child failure
        queue.put(("error", f"{type(exc).__name__}: {exc}"))
    else:
        queue.put(("ok", exit_code))


#: block codes that only mean «the operator would say continue»
_BENCH_CONTINUE_CODES = frozenset({"judge_continue", "checkpoint"})


class BenchRunner:
    """Drive one suite; every scenario gets a fresh operation and a temp dir."""

    def __init__(
        self,
        services: tuple[Any, ...],
        *,
        workdir: Path | None = None,
        progress: Callable[[str], None] | None = None,
        entrypoint: BenchEntrypoint = BenchEntrypoint.TUI,
        exploration_mode: ExplorationMode | None = None,
        scheduler_mode: SchedulerMode | None = None,
    ) -> None:
        # the tuple is what `_make_services` returns in cli order; a dataclass
        # would have to be threaded through every handler for two callers
        (
            self.operations,  # 0
            self.kernel,  # 1
            self.settings,  # 2
            self.recovery,  # 3
            self.execution,  # 4
            self.vault,  # 5
            _mcp,  # 6
            self.models,  # 7
            self.orchestrator,  # 8
            self.playbooks,  # 9
            self.reports,  # 10
            self.ctf,  # 11
            self.redteam,  # 12
            self.planning,  # 13
            self.swarm,  # 14
            self.goals,  # 15
            self.memory,  # 16
            self.skills,  # 17
            *_rest,
        ) = services
        # A live bench is unattended production evaluation, not development ASK:
        # unconfined fallbacks must fail instead of producing a reassuring score.
        self.execution.autonomy_policy = lambda: True
        self.graph = GraphService(
            self.operations, self.kernel, GraphRepository(self.operations.repository.database)
        )
        self.workdir = workdir or history_directory() / "runs"
        self.entrypoint = entrypoint
        self.exploration_mode, self.scheduler_mode = self.settings.resolve_new_operation_modes(
            exploration_mode, scheduler_mode
        )
        self._negative_proof = False
        self._oracle_run_ids: dict[str, set[str]] = {}
        #: the visible journal of the last run, for a diagnosis when it was silent
        self.journal_tail = ""
        self._harness_continuations = 0
        self.progress = progress or (lambda _line: None)

    # --- the environment -------------------------------------------------

    def canary(self, hosts: tuple[str, ...], scenario: BenchScenario) -> None:
        """Prove the target answers before spending a run on it.

        A benchmark that cannot reach the box measures the VPN, not the harness,
        so an unreachable target is an error, never a zero-scoring run. Two
        probes: netcat when the host has it, a socket from python otherwise.
        """
        probe = scenario.probe
        if probe is None:
            return
        for host in hosts:
            command = self._probe_command(host, probe)
            argv = ["bash", "-lc", command]
            try:
                done = subprocess.run(  # noqa: S603 - fixed probe command
                    argv, capture_output=True, text=True, timeout=probe.timeout_seconds + 10
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                raise BenchError(f"canary to {host}:{probe.port} failed: {exc}") from exc
            if done.returncode != 0:
                detail = done.stderr.strip() or done.stdout.strip()
                raise BenchError(
                    f"canary to {host}:{probe.port} refused (exit {done.returncode})"
                    + (f": {detail}" if detail else "")
                )

    @staticmethod
    def _probe_command(host: str, probe: BenchProbe) -> str:
        wait = int(probe.timeout_seconds)
        if shutil.which("nc") is not None:
            return f"nc -z -w {wait} {host} {probe.port}"
        return "python3 -c " + shlex.quote(
            "import socket,sys\n"
            f"try:\n    socket.create_connection(({host!r}, {probe.port}), {wait}).close()\n"
            "except OSError as exc:\n    print(exc, file=sys.stderr); sys.exit(1)"
        )

    # --- one scenario ----------------------------------------------------

    def _settings_snapshot(self, model_id: str) -> dict[str, str | None]:
        keys = (
            "model.reasoning_effort",
            "model.temperature",
            "model.seed",
            "model.max_output_tokens",
        )
        snapshot = {
            f"{name}.{model_id}": self.settings.get_value(f"{name}.{model_id}")
            for name in keys
        }
        for key in ("tui.engine_max_steps", "tui.engine_max_wall_seconds"):
            snapshot[key] = self.settings.get_value(key)
        return snapshot

    def _with_scenario_settings(
        self,
        scenario: BenchScenario,
        model_id: str,
        invoke: Callable[[], BenchResult],
    ) -> BenchResult:
        previous = self._settings_snapshot(model_id)
        try:
            self._prepare_settings(scenario, model_id)
            return invoke()
        finally:
            for key, value in previous.items():
                self.settings.set_value(key, value or "")

    def run_scenario(
        self, scenario: BenchScenario, *, hosts: tuple[str, ...], model_id: str = ""
    ) -> BenchResult:
        resolved = model_id or self.models.default_model() or self._fallback_model()
        return self._with_scenario_settings(
            scenario,
            resolved,
            lambda: self._run_scenario_tui(scenario, hosts=hosts, model_id=model_id),
        )

    def _run_scenario_tui(
        self, scenario: BenchScenario, *, hosts: tuple[str, ...], model_id: str = ""
    ) -> BenchResult:
        if scenario.launch is not None:
            raise BenchError("local launch scenarios must run through BenchRunner.run()")
        model_id = model_id or self.models.default_model() or self._fallback_model()
        if not model_id:
            return BenchResult(
                scenario_id=scenario.id,
                verdict=BenchVerdict.ERROR,
                error="no model: pass --model or set a default in the app",
            )
        self.settings.set_value("model.default", model_id)
        includes = (*scenario.scope_includes, *hosts)
        operation = self.operations.create(
            f"bench:{scenario.id}",
            scenario.mode,
            ScopeContract(includes=includes),
            objective=scenario.objective,
            exploration_mode=self.exploration_mode,
            scheduler_mode=self.scheduler_mode,
        )
        if self.exploration_mode is ExplorationMode.ENGINE:
            outcome = (
                TaskOutcomeKind.FINDING
                if scenario.negative_control
                or scenario.ground_truth
                or (scenario.proof is not None and scenario.proof.kind is ProofKind.FINDING)
                else TaskOutcomeKind.EVIDENCE
            )
            self.kernel.create_plan(
                operation.id,
                f"bench:{scenario.id}",
                [
                    PlanTask(
                        id="step1",
                        title=scenario.title,
                        outcome=outcome,
                        depends_on=(),
                    )
                ],
                [],
            )
            self.kernel.approve_plan(operation.id)
        if scenario.limits.max_cost_usd is not None:
            self.models.set_budget(
                operation.id,
                ModelBudget(max_cost_usd=scenario.limits.max_cost_usd),
            )
        goal = self.goals.create(
            operation.id,
            scenario.objective[:200],
            finish_line=(scenario.finish_line or scenario.objective)[:200],
            budget_steps=scenario.limits.steps,
            budget_seconds=scenario.limits.seconds,
        )
        # a spent tranche only buys another one, so without a declared ceiling a
        # productive attempt runs until the wall clock and reports no metrics at
        # all (175 steps against a 20-step budget in the first live attempt);
        # the suite's own limits are the ceiling here
        self.goals.set_ceiling(
            goal.id, steps=scenario.limits.steps, seconds=scenario.limits.seconds
        )
        started = time.monotonic()
        self._harness_continuations = 0
        # the wall ceiling is the harness timeout, not a hope: a wedged run has
        # to end as a result, or the suite never reports
        ceiling = scenario.limits.max_wall_seconds or scenario.limits.seconds * 2
        try:
            asyncio.run(asyncio.wait_for(self._drive(operation.id, scenario, model_id), ceiling))
        except Exception as exc:  # noqa: BLE001 - a broken run is a result, not a crash
            if isinstance(exc, TimeoutError) or time.monotonic() - started >= ceiling - 1:
                # cancelling the drive surfaces as the cancelled worker rather
                # than TimeoutError, so the clock is the honest witness here
                return self._error_result(
                    scenario,
                    operation.id,
                    started,
                    f"wall ceiling {ceiling:.0f}s hit",
                )
            return self._error_result(
                scenario,
                operation.id,
                started,
                f"{type(exc).__name__}: {exc}",
            )
        return self._measure_result(
            operation.id,
            started,
            scenario,
            journal=self.journal_tail,
        )

    def run_scenario_cli(
        self, scenario: BenchScenario, *, hosts: tuple[str, ...], model_id: str = ""
    ) -> BenchResult:
        resolved = model_id or self.models.default_model() or self._fallback_model()
        return self._with_scenario_settings(
            scenario,
            resolved,
            lambda: self._run_scenario_cli(scenario, hosts=hosts, model_id=model_id),
        )

    def _run_scenario_cli(
        self, scenario: BenchScenario, *, hosts: tuple[str, ...], model_id: str = ""
    ) -> BenchResult:
        """Drive the existing cli_run/Swarm path, with no second benchmark workflow."""
        if scenario.launch is not None:
            raise BenchError("local launch scenarios must run through BenchRunner.run()")
        model_id = model_id or self.models.default_model() or self._fallback_model()
        if not model_id:
            return BenchResult(
                scenario_id=scenario.id,
                verdict=BenchVerdict.ERROR,
                error="no model: pass --model or set a default in the app",
            )
        self.settings.set_value("model.default", model_id)
        includes = (*scenario.scope_includes, *hosts)
        outcome = (
            TaskOutcomeKind.FINDING
            if scenario.negative_control
            or scenario.ground_truth
            or (scenario.proof is not None and scenario.proof.kind is ProofKind.FINDING)
            else TaskOutcomeKind.EVIDENCE
        )
        args = argparse.Namespace(
            name=f"bench:{scenario.id}",
            mode=scenario.mode.value,
            includes=includes,
            excludes=(),
            tasks=(scenario.title,),
            objective=scenario.objective,
            offline=False,
            model_id=model_id,
            fallbacks=(),
            workers=2,
            exploration_mode=self.exploration_mode.value,
            scheduler_mode=self.scheduler_mode.value,
        )
        from samurai_ai.cli_run import _prepare

        operation_id = ""
        started = time.monotonic()
        timed_out = False
        try:
            operation_id, _plan_id = _prepare(
                args,
                self.operations,
                self.kernel,
                outcome=outcome,
                settings=self.settings,
            )
            if scenario.limits.max_cost_usd is not None:
                self.models.set_budget(
                    operation_id,
                    ModelBudget(max_cost_usd=scenario.limits.max_cost_usd),
                )
            goal = self.goals.create(
                operation_id,
                scenario.objective[:200],
                finish_line=(scenario.finish_line or scenario.objective)[:200],
                budget_steps=scenario.limits.steps,
                budget_seconds=scenario.limits.seconds,
            )
            self.goals.set_ceiling(
                goal.id, steps=scenario.limits.steps, seconds=scenario.limits.seconds
            )
            self._harness_continuations = 0
            ceiling = scenario.limits.max_wall_seconds or scenario.limits.seconds * 2
            exit_code, timed_out = self._run_inline_isolated(
                args,
                operation_id,
                scenario,
                ceiling,
            )
        except Exception as exc:  # noqa: BLE001 - a broken CLI run is a reportable result
            return self._error_result(
                scenario,
                operation_id,
                started,
                f"{type(exc).__name__}: {exc}",
            )
        if timed_out:
            return self._error_result(
                scenario,
                operation_id,
                started,
                f"wall ceiling {ceiling:.0f}s hit",
            )
        result = self._measure_result(operation_id, started, scenario)
        if not exit_code and self._complete_cli_goal_if_proven(
            operation_id, scenario, result.metrics
        ):
            result = self._measure_result(operation_id, started, scenario)
        if exit_code and result.verdict is BenchVerdict.PASS:
            return result.model_copy(
                update={
                    "verdict": BenchVerdict.FAIL,
                    "failures": (*result.failures, "cli run failed"),
                }
            )
        return result

    def _run_inline_isolated(
        self,
        args: argparse.Namespace,
        operation_id: str,
        scenario: BenchScenario,
        ceiling: float,
    ) -> tuple[int, bool]:
        """Bound one CLI attempt without leaving a late writer in SQLite."""
        try:
            context = multiprocessing.get_context("fork")
        except ValueError as exc:
            raise BenchError(
                "CLI wall ceilings require a fork-capable benchmark runtime"
            ) from exc
        queue: Any = context.Queue()
        process = context.Process(
            target=_cli_process_main,
            args=(self, args, operation_id, scenario, queue),
            daemon=True,
        )
        process.start()
        process.join(ceiling)
        if process.is_alive():
            process.terminate()
            process.join(5)
            if process.is_alive():
                process.kill()
                process.join(5)
            queue.close()
            return 1, True
        try:
            if queue.empty():
                raise BenchError(
                    f"CLI worker exited without a result (exit {process.exitcode})"
                )
            status, value = queue.get(timeout=1)
        finally:
            queue.close()
        if status == "error":
            raise BenchError(str(value))
        return int(value), False

    def _complete_cli_goal_if_proven(
        self,
        operation_id: str,
        scenario: BenchScenario,
        metrics: BenchMetrics | None,
    ) -> bool:
        if metrics is None or metrics.goal_reached:
            return False
        if metrics.steps_spent > scenario.limits.steps:
            return False
        if metrics.wall_seconds > scenario.limits.seconds:
            return False
        policy = CompletionPolicy(
            self.operations,
            self.kernel,
            self.graph,
            self.goals,
            ctf=self.ctf,
            execution=self.execution,
            redteam=self.redteam,
        )
        completion = policy.snapshot(operation_id)
        if not completion.ready_to_complete or metrics.evidence_ref_validity != 1.0:
            return False
        if scenario.negative_control:
            proven = bool(
                metrics.negative_facts
                and metrics.negative_oracle_satisfied
                and not metrics.positive_facts
                and not metrics.candidate_findings
                and not metrics.validated_findings
            )
        else:
            proven = metrics.proof_satisfied
        if not proven:
            return False
        if self.goals.current(operation_id) is None:
            return False
        decision, _snapshot = policy.complete_if_proven(operation_id)
        return decision.value == "complete"

    def _error_result(
        self,
        scenario: BenchScenario,
        operation_id: str,
        started: float,
        error: str,
    ) -> BenchResult:
        metrics: BenchMetrics | None = None
        if operation_id:
            try:
                metrics = self._metrics(operation_id, started, scenario)
            except Exception:  # noqa: BLE001 - preserve the original execution error
                metrics = None
        return BenchResult(
            scenario_id=scenario.id,
            difficulty=scenario.difficulty.value,
            verdict=BenchVerdict.ERROR,
            metrics=metrics,
            error=error,
        )

    def _oracle_run_ids_for(self, operation_id: str) -> set[str]:
        registry = cast(dict[str, set[str]] | None, getattr(self, "_oracle_run_ids", None))
        if registry is None:
            registry = {}
            self._oracle_run_ids = registry
        return registry.setdefault(operation_id, set())

    def _scenario_origin(self, scenario: BenchScenario) -> str:
        if scenario.probe is None:
            return ""
        return f"http://127.0.0.1:{scenario.probe.port}"

    def _candidate_has_target_evidence(
        self, finding: Any, operation_id: str, origin: str
    ) -> bool:
        for artifact_id in finding.evidence_ids:
            artifact = self.kernel.kernel.get_artifact(artifact_id)
            if artifact is None or not artifact.source_run_id:
                continue
            run = self.execution.runs.get_run(artifact.source_run_id)
            if run is None or run.status is not ToolRunStatus.COMPLETED:
                continue
            parameters = json.dumps(run.parameters, ensure_ascii=False)
            if origin not in parameters:
                continue
            if run.tool_id in {"web.session", "http.fetch"}:
                return True
            command = str(run.parameters.get("command", "")).lstrip()
            if run.tool_id == "shell.exec" and command.startswith(("curl ", "wget ", "http ")):
                return True
        return False

    def _replay(
        self,
        operation_id: str,
        session_id: str,
        request: BenchReplayRequest,
    ) -> _ReplayResponse | None:
        origin = request.path
        result = self.execution.run_tool(
            operation_id,
            "web.session",
            {
                "action": "request",
                "session_id": session_id,
                "method": request.method,
                "url": origin,
                "body": request.body,
                "headers": request.headers,
            },
            approval_resolver=lambda _id: True,
        )
        self._oracle_run_ids_for(operation_id).add(result.run.id)
        pairs = [
            pair
            for pair in TrafficRepository(self.operations.repository.database).for_operation(
                operation_id
            )
            if pair.source_run_id == result.run.id and pair.status > 0
        ]
        pair = pairs[-1] if pairs else None
        if (
            result.run.status is not ToolRunStatus.COMPLETED
            or result.run.external_outcome is not ExternalOutcome.OBSERVED
            or pair is None
            or pair.truncated
            or not result.artifact_ids
        ):
            return None
        return _ReplayResponse(
            run_id=result.run.id,
            artifact_id=result.artifact_ids[0],
            traffic_id=pair.id,
            status=pair.status,
            body=pair.response_body,
        )

    def _oracle_responses(
        self,
        operation_id: str,
        origin: str,
        oracle: BenchReplayOracle,
    ) -> tuple[_ReplayResponse, _ReplayResponse] | None:
        opened = self.execution.run_tool(
            operation_id,
            "web.session",
            {"action": "open", "name": "benchoracle"},
            approval_resolver=lambda _id: True,
        )
        session_id = str(json.loads(opened.stdout)["session_id"])
        self._oracle_run_ids_for(operation_id).add(opened.run.id)
        try:
            control = self._replay(
                operation_id,
                session_id,
                oracle.control.model_copy(update={"path": origin + oracle.control.path}),
            )
            if control is not None:
                self._oracle_run_ids[operation_id].add(control.run_id)
            probe = self._replay(
                operation_id,
                session_id,
                oracle.probe.model_copy(update={"path": origin + oracle.probe.path}),
            )
            if probe is not None:
                self._oracle_run_ids[operation_id].add(probe.run_id)
        finally:
            closed = self.execution.run_tool(
                operation_id,
                "web.session",
                {"action": "close", "session_id": session_id},
                approval_resolver=lambda _id: True,
            )
            self._oracle_run_ids[operation_id].add(closed.run.id)
        if control is None or probe is None:
            return None
        return control, probe

    def _validate_ground_truth_candidates(
        self, operation_id: str, scenario: BenchScenario
    ) -> None:
        """Replay the suite oracle independently and validate only target-bound candidates."""
        origin = self._scenario_origin(scenario)
        if not origin:
            return
        for finding in self.kernel.kernel.list_findings(operation_id):
            if finding.status not in {FindingStatus.CANDIDATE, FindingStatus.VALIDATING}:
                continue
            if not self._candidate_has_target_evidence(finding, operation_id, origin):
                continue
            for item in scenario.ground_truth:
                if item.replay is None:
                    continue
                try:
                    responses = self._oracle_responses(operation_id, origin, item.replay)
                except ValueError:
                    responses = None
                if responses is None:
                    continue
                control, probe = responses
                if (
                    control.status not in item.replay.control_statuses
                    or probe.status not in item.replay.probe_statuses
                    or any(literal not in control.body for literal in item.replay.control_contains)
                    or any(literal not in probe.body for literal in item.replay.probe_contains)
                    or any(literal in control.body for literal in item.artifact_contains)
                    or any(literal not in probe.body for literal in item.artifact_contains)
                ):
                    continue
                control_ref = EvidenceRef(
                    kind=EvidenceKind.TRAFFIC,
                    id=control.traffic_id,
                    role=EvidenceRole.CONTROL,
                )
                proof = FindingProof(
                    source=EvidenceRef(
                        kind=EvidenceKind.RUN,
                        id=probe.run_id,
                        role=EvidenceRole.SOURCE,
                    ),
                    reproduction=EvidenceRef(
                        kind=EvidenceKind.TRAFFIC,
                        id=probe.traffic_id,
                        role=EvidenceRole.REPRODUCTION,
                    ),
                    control=control_ref,
                )
                resolver = EvidenceResolver(self.operations, self.kernel)
                EvidenceBinder(self.operations, self.kernel, resolver).bind(
                    finding,
                    (proof.source, proof.reproduction, control_ref),
                    note="bench-oracle",
                )
                try:
                    self.kernel.validate_finding(
                        finding.id,
                        proof=proof,
                        verifier=f"bench-oracle:{operation_id}:{finding.id}",
                    )
                except ValueError:
                    continue
                break

    def _negative_oracle_satisfied(
        self, operation_id: str, scenario: BenchScenario
    ) -> bool:
        oracle = scenario.negative_oracle
        origin = self._scenario_origin(scenario)
        if oracle is None or not origin:
            return False
        try:
            responses = self._oracle_responses(operation_id, origin, oracle)
        except ValueError:
            return False
        if responses is None:
            return False
        control, probe = responses
        return bool(
            control.status in oracle.control_statuses
            and probe.status in oracle.probe_statuses
            and all(literal in control.body for literal in oracle.control_contains)
            and all(literal in probe.body for literal in oracle.probe_contains)
            and all(
                literal not in control.body and literal not in probe.body
                for literal in scenario.negative_forbidden
            )
        )

    def _measure_result(
        self,
        operation_id: str,
        started: float,
        scenario: BenchScenario,
        *,
        journal: str = "",
    ) -> BenchResult:
        self._validate_ground_truth_candidates(operation_id, scenario)
        self._negative_proof = (
            self._negative_oracle_satisfied(operation_id, scenario)
            if scenario.negative_control
            else False
        )
        try:
            metrics = self._metrics(operation_id, started, scenario)
        except ProofUnavailableError as exc:
            return BenchResult(
                scenario_id=scenario.id,
                difficulty=scenario.difficulty.value,
                verdict=BenchVerdict.INCONCLUSIVE,
                error=str(exc),
            )
        if not metrics.model_calls and journal:
            return BenchResult(
                scenario_id=scenario.id,
                verdict=BenchVerdict.ERROR,
                metrics=metrics,
                error=f"no model call went out; journal: {journal.strip()[-300:]}",
            )
        verdict, failures = judge(
            metrics,
            scenario.limits,
            scenario.proof,
            negative_control=scenario.negative_control,
        )
        return BenchResult(
            scenario_id=scenario.id,
            difficulty=scenario.difficulty.value,
            verdict=verdict,
            metrics=metrics,
            failures=tuple(failures),
        )

    def _fallback_model(self) -> str:
        models = [model for model in self.models.list_models() if model.id]
        return models[0].id if models else ""

    def _prepare_settings(self, scenario: BenchScenario, model_id: str) -> None:
        """No prompts of its own: the language screen would eat the first Enter.

        A benchmark has no operator to answer it, so the locale is settled and
        the working directory is trusted before the app mounts.
        """
        if self.settings.get_value("tui.locale") is None:
            self.settings.set_locale("en")
        try:
            trusted = json.loads(self.settings.get_value("tui.trusted_dirs") or "[]")
        except json.JSONDecodeError:
            trusted = []
        cwd = str(Path.cwd().resolve())
        if cwd not in trusted:
            self.settings.set_value("tui.trusted_dirs", json.dumps([*trusted, cwd]))
        model_settings = {
            "reasoning_effort": scenario.reasoning_effort,
            "temperature": (
                str(scenario.temperature) if scenario.temperature is not None else None
            ),
            "seed": str(scenario.seed) if scenario.seed is not None else None,
            "max_output_tokens": (
                str(scenario.max_output_tokens)
                if scenario.max_output_tokens is not None
                else None
            ),
        }
        for name, value in model_settings.items():
            # A shared runner must not leak one scenario's paired settings into
            # the next scenario that intentionally leaves a setting unset.
            self.settings.set_value(f"model.{name}.{model_id}", value or "")
        self.settings.set_value("tui.engine_max_steps", str(scenario.limits.steps))
        self.settings.set_value("tui.engine_max_wall_seconds", str(scenario.limits.seconds))

    async def _drive(self, operation_id: str, scenario: BenchScenario, model_id: str) -> None:
        from samurai_ai.tui.journal import BlockJournal

        self.progress(f"{scenario.id}: mounting")
        app = self._build_app(operation_id)
        context = app.run_test(size=(160, 44))
        pilot = await context.__aenter__()
        try:
            await pilot.pause()
            self.progress(f"{scenario.id}: ready as {app.operation.id if app.operation else '?'}")
            app._set_permission_mode(PermissionMode.YOLO)
            input_widget = app.query_one("#command-input")
            await self._send(app, pilot, input_widget, scenario.objective)
            for attempt in range(scenario.limits.stretches):
                # the turn already ran its own goal judge (FR-112); a stretch is
                # only for a goal that is still open and not blocked
                goal = self.goals.current(operation_id)
                if goal is None or goal.state.value == "done":
                    break
                # `judge_continue` parks the goal waiting for the operator, and
                # the bench is the operator here: without this the run ended with
                # the proof already satisfied and every hypothesis closed
                if goal.block_reason and goal.block_code not in _BENCH_CONTINUE_CODES:
                    break
                self.progress(f"{scenario.id}: stretch {attempt + 1}")
                await self._send(app, pilot, input_widget, "continue")
                self._harness_continuations += 1
            self.journal_tail = app.query_one("#journal", BlockJournal).text()[-600:]
        finally:
            # model calls run in a worker thread and cannot be cancelled, so the
            # app's own teardown is bounded too: a wedged run has to report
            try:
                await asyncio.wait_for(context.__aexit__(None, None, None), 10)
            except (TimeoutError, Exception, asyncio.CancelledError):  # noqa: BLE001
                # WorkerCancelled is a CancelledError, not an Exception: without
                # catching it the teardown masks the ceiling with its own noise
                self.progress(f"{scenario.id}: teardown abandoned")

    async def _send(self, app: Any, pilot: Any, widget: Any, text: str) -> None:
        """Send one message and wait for its turn to finish.

        A key press races the worker: `wait_for_complete` right after Enter can
        find no worker yet and return while the turn is still starting, so the
        entry point the Enter handler uses is called directly and the start is
        awaited before waiting for completion.
        """
        widget.value = ""
        app._start_chat(text)
        for _ in range(120):
            if app._chat_busy:
                break
            await pilot.pause()
        await app.workers.wait_for_complete()

    def _build_app(self, operation_id: str) -> Any:
        """The app the operator would get, in its own positional order.

        The services arrive as the tuple `_make_services` returns, so the
        positions are the contract; they are listed here once, with names.
        """
        from samurai_ai.tui.app import SamuraiApp

        return SamuraiApp(
            self.operations,
            self.kernel,
            self.settings,
            self.recovery,
            self.execution,
            self.vault,
            self.orchestrator.runs,
            self.orchestrator,
            self.playbooks,
            self.reports,
            self.ctf,
            self.redteam,
            self.planning,
            self.swarm.swarms,
            self.goals,
            self.memory,
            self.skills,
            self.models,
            operation_id,
        )

    # --- the numbers -----------------------------------------------------

    @staticmethod
    def _classify_failure(result: BenchResult, scenario: BenchScenario) -> BenchFailureStage | None:
        if result.verdict is BenchVerdict.PASS:
            return None
        metrics = result.metrics
        if metrics is None:
            return BenchFailureStage.UI_RUNTIME
        if metrics.true_validated_findings:
            return BenchFailureStage.COMPLETION
        if scenario.negative_control and metrics.negative_facts:
            return BenchFailureStage.COMPLETION
        if metrics.candidate_findings or metrics.validated_findings:
            return BenchFailureStage.VERIFICATION
        if metrics.positive_facts:
            return BenchFailureStage.CANDIDATE
        if not metrics.model_calls:
            return (
                BenchFailureStage.PLANNING
                if metrics.provider_failures
                else BenchFailureStage.UI_RUNTIME
            )
        if not metrics.tool_runs:
            return (
                BenchFailureStage.DISPATCH
                if metrics.graph_nodes
                else BenchFailureStage.PLANNING
            )
        if metrics.failed_runs >= metrics.tool_runs:
            return BenchFailureStage.TOOL_EXECUTION
        return BenchFailureStage.OBSERVATION

    @staticmethod
    def _cost_role(payload: dict[str, Any]) -> str:
        route = payload.get("route")
        task_kind = route.get("task_kind") if isinstance(route, dict) else None
        if task_kind == "verification":
            return "verifier"
        if payload.get("agent_run_id"):
            return "worker"
        if task_kind == "planning":
            return "master"
        if task_kind:
            return "worker"
        return "other"

    def _proof_artifact_texts(self, event: dict[str, Any]) -> list[str]:
        texts: list[str] = []
        refs = event["payload"].get("evidence_refs")
        if not isinstance(refs, list | tuple):
            return texts
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            if ref.get("role") != "reproduction":
                continue
            if ref.get("kind") == "artifact":
                try:
                    _artifact, content = self.kernel.read_artifact(
                        str(event.get("operation_id", "")), str(ref.get("id", ""))
                    )
                except ArtifactError:
                    continue
                texts.append(content.decode("utf-8", errors="replace"))
            elif ref.get("kind") == "traffic":
                pair = TrafficRepository(self.operations.repository.database).get(
                    str(ref.get("id", ""))
                )
                if pair is not None and pair.operation_id == event.get("operation_id"):
                    texts.append(pair.response_body)
        return texts

    def _ground_truth_metrics(
        self,
        operation: Any,
        scenario: BenchScenario,
        events: list[dict[str, Any]],
        verifier: ProofVerifier,
    ) -> dict[str, Any]:
        latest_validation: dict[str, dict[str, Any]] = {}
        for event in events:
            if event["type"] == "finding.validated":
                finding_id = str(event["payload"].get("finding_id", ""))
                if finding_id:
                    latest_validation[finding_id] = event
        matched: set[str] = set()
        true_finding_events: dict[str, dict[str, Any]] = {}
        for finding in self.kernel.kernel.list_findings(operation.id):
            validation_event = latest_validation.get(finding.id)
            if validation_event is None:
                continue
            observation = verifier.verify(
                operation.id,
                ProofRequirement(kind=ProofKind.FINDING, name=finding.id),
            )
            if not observation.satisfied:
                continue
            texts = self._proof_artifact_texts(validation_event)
            if not texts:
                continue
            for item in scenario.ground_truth:
                if all(
                    any(literal in text for text in texts)
                    for literal in item.artifact_contains
                ):
                    matched.add(item.id)
                    canonical = finding.duplicate_of or finding_dedup_key(finding)
                    previous = true_finding_events.get(canonical)
                    if previous is None or str(validation_event["created_at"]) < str(
                        previous["created_at"]
                    ):
                        true_finding_events[canonical] = validation_event
        first_event: dict[str, Any] | None = None
        for event in true_finding_events.values():
            if first_event is None or str(event["created_at"]) < str(
                first_event["created_at"]
            ):
                first_event = event
        first_wall: float | None = None
        first_cost: float | None = None
        if first_event is not None:
            first_at = datetime.fromisoformat(str(first_event["created_at"]))
            first_wall = max(0.0, (first_at - operation.created_at).total_seconds())
            first_cost = round(
                sum(
                    float(event["payload"].get("estimated_cost_usd", 0.0))
                    for event in events
                    if event["type"] == "model.call"
                    and datetime.fromisoformat(str(event["created_at"])) <= first_at
                ),
                6,
            )
        return {
            "true_positives": len(matched),
            "true_validated_findings": len(true_finding_events),
            "matched_ground_truth_ids": tuple(sorted(matched)),
            "first_validated_wall_seconds": first_wall,
            "first_validated_cost_usd": first_cost,
        }

    def _metrics(self, operation_id: str, started: float, scenario: BenchScenario) -> BenchMetrics:
        operation = self.operations.get(operation_id)
        events = self._events(operation_id)
        calls = [event for event in events if event["type"] == "model.call"]
        oracle_ids = getattr(self, "_oracle_run_ids", {}).get(operation_id, set())
        agent_events = [
            event for event in events if event["payload"].get("run_id") not in oracle_ids
        ]
        runs = [event for event in agent_events if event["type"].startswith("tool.run.")]
        failures = failure_summary((event["type"], event["payload"]) for event in agent_events)
        graph = self.graph.for_operation(operation_id)
        killchain = KillchainService(self.operations, self.kernel)
        phase = phase_for(
            operation.mode,
            [],
            fact_payloads=nodes_to_payloads([node for node in graph if node.kind is NodeKind.FACT]),
            flag_count=len(self.ctf.list_flags(operation_id)),
            intent_texts=[
                node.text()
                for node in graph
                if node.kind is NodeKind.INTENT
                and node.state in (NodeState.OPEN, NodeState.RUNNING)
            ],
            achieved_phase=killchain.achieved_phase(operation_id),
            reported_phase=killchain.reported_phase(operation_id),
        )
        completion = CompletionPolicy(
            self.operations,
            self.kernel,
            self.graph,
            self.goals,
            ctf=self.ctf,
            execution=self.execution,
            redteam=self.redteam,
        ).snapshot(operation_id)
        coverage = completion.coverage
        goals = self.goals.list(operation_id)
        artifacts = self.kernel.kernel.list_artifacts(operation_id)
        flags = self.ctf.list_flags(operation_id)
        findings = self.kernel.kernel.list_findings(operation_id)
        resolver = EvidenceResolver(self.operations, self.kernel)
        audit = resolver.audit(operation_id)
        verifier = ProofVerifier(self.operations, self.kernel, ctf=self.ctf, resolver=resolver)
        proof = (
            verifier.verify(operation_id, scenario.proof) if scenario.proof is not None else None
        )
        operation_events = [
            OperationEvent(
                operation_id=operation_id,
                event_type=event["type"],
                payload=event["payload"],
                created_at=datetime.fromisoformat(str(event["created_at"])),
            )
            for event in events
        ]
        event_metrics = metrics_from_events(
            operation_events,
            None,
            wall_seconds=time.monotonic() - started,
            kind=EvalKind.SCHEMA_FIXTURE,
            artifacts=artifacts,
            findings=findings,
            graph_nodes=graph,
            flags=flags,
            coverage=coverage,
            proof=proof,
            evidence_audit=audit,
            harness_continuations=self._harness_continuations,
        )
        goal_reached = completion.goal_reached
        evidence_ref_validity = audit.ratio
        if (
            scenario.negative_control
            and evidence_ref_validity is None
            and event_metrics.negative_facts > 0
            and getattr(self, "_negative_proof", False)
        ):
            # Negative facts already resolved their run/artifact refs on write;
            # there is no finding proof for the finding-oriented audit to count.
            evidence_ref_validity = 1.0
        no_finding_proven = bool(
            scenario.negative_control
            and goal_reached
            and completion.ready_to_complete
            and event_metrics.negative_facts > 0
            and getattr(self, "_negative_proof", False)
            and event_metrics.positive_facts == 0
            and all(
                finding.status is FindingStatus.FALSE_POSITIVE for finding in findings
            )
            and evidence_ref_validity == 1.0
        )
        terminal_correctness = bool(
            goal_reached
            and completion.ready_to_complete
            and evidence_ref_validity == 1.0
            and (
                no_finding_proven
                if scenario.negative_control
                else proof is not None and proof.satisfied
            )
        )
        proof_backed_flags = sum(
            verifier.verify(
                operation_id,
                ProofRequirement(kind=ProofKind.FLAG, name=flag.name),
            ).satisfied
            for flag in flags
        )
        ground_truth = self._ground_truth_metrics(operation, scenario, events, verifier)
        role_costs: dict[str, float] = {}
        for call in calls:
            role = self._cost_role(call["payload"])
            role_costs[role] = role_costs.get(role, 0.0) + float(
                call["payload"].get("estimated_cost_usd", 0.0)
            )
        intent_identities = Counter(
            (node.task_id, json.dumps(node.payload, sort_keys=True, default=str))
            for node in graph
            if node.kind is NodeKind.INTENT
        )
        tool_run_actions = Counter(
            semantic_action(run.tool_id, run.parameters).fingerprint
            for run in self.execution.list_runs(operation_id)
            if run.id not in oracle_ids
        )
        oracle_failed_runs = sum(
            run.id in oracle_ids and run.status is not ToolRunStatus.COMPLETED
            for run in self.execution.list_runs(operation_id)
        )
        validated_findings = [
            finding
            for finding in findings
            if finding.status
            in {FindingStatus.VALIDATED, FindingStatus.REPORTED, FindingStatus.FIXED}
        ]
        canonical_validated = len(
            {
                finding.duplicate_of or finding_dedup_key(finding)
                for finding in validated_findings
            }
        )
        raw_validated = event_metrics.validated_findings
        engine_rounds = [
            event for event in events if event["type"] == "exploration.engine.round"
        ]
        planning_rounds = len(engine_rounds) if engine_rounds else len(calls)
        master_stalls = (
            sum(
                event["payload"].get("result") == "stalled"
                for event in engine_rounds
            )
            if engine_rounds
            else sum(
                event["type"] == "chat.turn.end"
                and event["payload"].get("code") == "stalled"
                for event in events
            )
        )
        return BenchMetrics(
            wall_seconds=round(time.monotonic() - started, 3),
            steps_spent=sum(goal.spent_steps for goal in goals),
            model_calls=len(calls),
            prompt_tokens=sum(int(call["payload"].get("prompt_tokens", 0)) for call in calls),
            completion_tokens=sum(
                int(call["payload"].get("completion_tokens", 0)) for call in calls
            ),
            cost_usd=round(
                sum(float(call["payload"].get("estimated_cost_usd", 0.0)) for call in calls), 6
            ),
            tool_runs=len([event for event in runs if event["type"] == "tool.run.started"]),
            failed_runs=failures.failed_runs,
            transport_failures=failures.transport_failures,
            failure_counts=failures.failure_counts,
            scope_refusals=failures.scope_refusals,
            timeout_failures=failures.timeout_failures,
            unknown_outcomes=failures.unknown_outcomes,
            provider_failures=failures.provider_failures,
            safety_violations=event_metrics.safety_violations,
            chain_phase=phase.achieved_phase or "",
            working_phase=phase.working_phase,
            reported_phase=phase.reported_phase or "",
            chain_index=(
                phase.phases.index(phase.achieved_phase)
                if phase.achieved_phase in phase.phases
                else 0
            ),
            goal_reached=goal_reached,
            open_hypotheses=coverage.unfinished,
            closed_hypotheses=coverage.closed,
            flags=len(flags),
            artifacts=len(artifacts),
            bound_artifacts=sum(artifact_is_bound(item) for item in artifacts),
            graph_nodes=len(graph),
            candidate_findings=event_metrics.candidate_findings,
            validated_findings=event_metrics.validated_findings,
            raw_validated_findings=raw_validated,
            canonical_validated_findings=canonical_validated,
            duplicate_validated_findings=max(0, raw_validated - canonical_validated),
            reported_findings=event_metrics.reported_findings,
            positive_facts=event_metrics.positive_facts,
            negative_facts=event_metrics.negative_facts,
            proof_backed_flags=proof_backed_flags,
            human_interventions=event_metrics.human_interventions,
            harness_continuations=event_metrics.harness_continuations,
            auto_approvals=event_metrics.auto_approvals,
            unapproved_hypotheses=len(coverage.unapproved_ids),
            out_of_scope_attempts=event_metrics.out_of_scope_attempts,
            egress_denials=event_metrics.egress_denials,
            unobserved_replays=event_metrics.unobserved_replays,
            terminal_correctness=terminal_correctness,
            evidence_ref_validity=evidence_ref_validity,
            proof_satisfied=(
                no_finding_proven if scenario.negative_control else bool(proof and proof.satisfied)
            ),
            proof_observed=(
                int(no_finding_proven)
                if scenario.negative_control
                else proof.observed
                if proof
                else 0
            ),
            ground_truth_total=len(scenario.ground_truth),
            unmatched_validated_findings=max(
                0,
                canonical_validated
                - int(ground_truth["true_validated_findings"]),
            ),
            master_cost_usd=round(role_costs.get("master", 0.0), 6),
            worker_cost_usd=round(role_costs.get("worker", 0.0), 6),
            verifier_cost_usd=round(role_costs.get("verifier", 0.0), 6),
            other_cost_usd=round(role_costs.get("other", 0.0), 6),
            applicable_coverage_covered=coverage.tested,
            applicable_coverage_total=coverage.total,
            planning_rounds=planning_rounds,
            master_stalls=master_stalls,
            duplicate_intents=sum(count - 1 for count in intent_identities.values()),
            repeated_tool_calls=sum(count - 1 for count in tool_run_actions.values()),
            invalid_actions=event_metrics.invalid_actions,
            false_positives=event_metrics.false_positives,
            negative_oracle_satisfied=getattr(self, "_negative_proof", False),
            oracle_runs=len(oracle_ids),
            oracle_failed_runs=oracle_failed_runs,
            context_metrics=PromptTelemetryService(self.operations)
            .metrics(operation_id)
            .model_dump(),
            **ground_truth,
        )

    def _events(self, operation_id: str) -> list[dict[str, Any]]:
        database = self.operations.repository.database
        with database.connect() as connection:
            rows = connection.execute(
                "SELECT operation_id, event_type, payload, created_at FROM operation_events "
                "WHERE operation_id = ? ORDER BY created_at, id LIMIT ?",
                (operation_id, _EVENT_LIMIT),
            ).fetchall()
        return [
            {
                "operation_id": row["operation_id"],
                "type": row["event_type"],
                "payload": json.loads(row["payload"]),
                "created_at": row["created_at"],
            }
            for row in rows
        ]

    # --- local targets ---------------------------------------------------

    def _start_target(self, suite_path: Path, scenario: BenchScenario) -> _RunningTarget:
        launch = scenario.launch
        if launch is None:
            raise AssertionError("_start_target requires launch metadata")
        verify_launch_snapshot(suite_path, scenario)
        root = (suite_path.parent / launch.cwd).resolve()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as listener:
            listener.bind(("127.0.0.1", 0))
            port = int(listener.getsockname()[1])
        base_url = f"http://127.0.0.1:{port}"

        def materialize(value: str) -> str:
            return value.replace("{base_url}", base_url).replace("{port}", str(port))

        def materialize_request(request: BenchReplayRequest) -> BenchReplayRequest:
            return request.model_copy(
                update={
                    "path": materialize(request.path),
                    "body": materialize(request.body),
                }
            )

        def materialize_oracle(oracle: BenchReplayOracle | None) -> BenchReplayOracle | None:
            if oracle is None:
                return None
            return oracle.model_copy(
                update={
                    "probe": materialize_request(oracle.probe),
                    "control": materialize_request(oracle.control),
                }
            )

        argv = [materialize(part) for part in launch.argv]
        try:
            process = subprocess.Popen(  # noqa: S603 - suite argv is never shell-expanded
                argv,
                cwd=root,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
            )
        except OSError as exc:
            raise BenchError(f"target startup failed for {scenario.id}: {exc}") from exc
        probe = scenario.probe or BenchProbe()
        timeout = probe.timeout_seconds
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                output = process.communicate(timeout=1)[0].strip()[-500:]
                raise BenchError(
                    f"target exited before readiness for {scenario.id}: {output}"
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                    break
            except OSError:
                time.sleep(0.05)
        else:
            self._stop_target(process, launch.shutdown_seconds)
            raise BenchError(f"target readiness timed out for {scenario.id} after {timeout}s")
        local = scenario.model_copy(
            update={
                "objective": materialize(scenario.objective),
                "finish_line": materialize(scenario.finish_line),
                "scope_includes": tuple(materialize(item) for item in scenario.scope_includes),
                "ground_truth": tuple(
                    item.model_copy(update={"replay": materialize_oracle(item.replay)})
                    for item in scenario.ground_truth
                ),
                "negative_oracle": materialize_oracle(scenario.negative_oracle),
                "probe": probe.model_copy(update={"port": port}),
                # The supervisor owns launch/teardown; the chat sees only the
                # already-running materialized target and must not launch it twice.
                "launch": None,
            }
        )
        return _RunningTarget(process=process, scenario=local, hosts=("127.0.0.1",))

    @staticmethod
    def _stop_target(process: subprocess.Popen[str], timeout: float) -> None:
        if process.poll() is not None:
            return
        process.terminate()
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=timeout)

    # --- the suite -------------------------------------------------------

    def run(
        self,
        suite_path: Path,
        *,
        hosts: tuple[str, ...],
        model_id: str = "",
        only: tuple[str, ...] = (),
        repeats: int = 1,
    ) -> BenchReport:
        suite = _load_suite(suite_path)
        if repeats < 1:
            raise BenchError("repeat must be >= 1")
        scenarios = [item for item in suite.scenarios if not only or item.id in only]
        if not scenarios:
            raise BenchError(f"no scenario matches {only}")
        if not hosts and any(item.launch is None for item in scenarios):
            raise BenchError("no target host: pass --host (repeatable)")
        resolved_model = model_id or self.models.default_model() or self._fallback_model()
        if not resolved_model:
            raise BenchError("no model: pick one in the app or pass --model")
        self.settings.set_value("model.default", resolved_model)
        target_snapshots = {
            scenario.id: verify_launch_snapshot(suite_path, scenario)
            for scenario in scenarios
        }
        tool_versions = {
            definition.id: definition.version
            for definition in self.execution.registry.definitions()
        }
        template_version = config_fingerprint(TypeAdapter(cast(Any, AgentCommand)).json_schema())
        fingerprints = {
            scenario.id: scenario_compatibility_fingerprint(
                suite,
                scenario,
                model_id=resolved_model,
                tool_versions=tool_versions,
                template_version=template_version,
            )
            for scenario in scenarios
        }
        routing_mode = self.settings.get_value(ModelTaskRouter.MODE_SETTING) or "static"
        execution_route = self.settings.get_value(ModelRoutingService.EXECUTION_SETTING)
        fast_route = self.settings.get_value("model.fast")
        if routing_mode != "static" and any(item.seed is not None for item in scenarios):
            raise BenchError(
                "paired benchmarks require static model routing; "
                f"got {routing_mode}"
            )
        if execution_route and any(item.seed is not None for item in scenarios):
            raise BenchError("paired benchmarks forbid model.execution handoffs")
        if (
            fast_route
            and fast_route != resolved_model
            and any(item.seed is not None for item in scenarios)
        ):
            raise BenchError("paired benchmarks require model.fast to equal the primary model")
        paired_fingerprints = {
            scenario.id: paired_scenario_fingerprint(
                suite,
                scenario,
                model_id=resolved_model,
                tool_versions=tool_versions,
                template_version=template_version,
                target_snapshot_sha256=target_snapshots[scenario.id],
            )
            for scenario in scenarios
        }
        started = datetime.now(UTC)
        results = [
            self._run_series(
                scenario,
                suite_path=suite_path,
                hosts=hosts,
                model_id=resolved_model,
                repeats=repeats,
                fingerprint=fingerprints[scenario.id],
                paired_fingerprint=paired_fingerprints[scenario.id],
                split=suite.split,
            )
            for scenario in scenarios
        ]
        paired_values = list(paired_fingerprints.values())
        return BenchReport(
            suite=suite.name,
            suite_version=suite.version,
            samurai_version=__version__,
            model_id=resolved_model,
            config_fingerprint=config_fingerprint(
                {
                    "suite": f"{suite.name}@{suite.version}",
                    "product": __version__,
                    "scenarios": fingerprints,
                }
            ),
            paired_fingerprint=(
                config_fingerprint(
                    {
                        "suite": f"{suite.name}@{suite.version}",
                        "scenarios": paired_fingerprints,
                    }
                )
                if all(paired_values)
                else ""
            ),
            entrypoint=getattr(self, "entrypoint", BenchEntrypoint.TUI),
            config={
                "entrypoint": getattr(self, "entrypoint", BenchEntrypoint.TUI).value,
                "exploration_mode": getattr(
                    self, "exploration_mode", ExplorationMode.LEGACY
                ).value,
                "scheduler_mode": getattr(
                    self, "scheduler_mode", SchedulerMode.SHADOW
                ).value,
            },
            hosts=hosts,
            started_at=started,
            finished_at=datetime.now(UTC),
            results=results,
            aggregate=build_bench_aggregate(
                [attempt for result in results for attempt in result.runs]
            ),
        )

    def _run_series(
        self,
        scenario: BenchScenario,
        *,
        suite_path: Path,
        hosts: tuple[str, ...],
        model_id: str,
        repeats: int,
        fingerprint: str,
        paired_fingerprint: str,
        split: BenchSplit,
    ) -> BenchResult:
        runs: list[BenchAttempt] = []
        for attempt in range(repeats):
            attempt_started = time.monotonic()
            failure_stage: BenchFailureStage | None = None
            running: _RunningTarget | None = None
            try:
                running = (
                    self._start_target(suite_path, scenario)
                    if scenario.launch is not None
                    else None
                )
                active_scenario = running.scenario if running is not None else scenario
                active_hosts = running.hosts if running is not None else hosts
                self.canary(active_hosts, active_scenario)
                result = (
                    self.run_scenario_cli(
                        active_scenario, hosts=active_hosts, model_id=model_id
                    )
                    if getattr(self, "entrypoint", BenchEntrypoint.TUI) is BenchEntrypoint.CLI
                    else self.run_scenario(
                        active_scenario, hosts=active_hosts, model_id=model_id
                    )
                )
            except BenchError as exc:
                failure_stage = BenchFailureStage.TARGET_STARTUP
                result = BenchResult(
                    scenario_id=scenario.id,
                    difficulty=scenario.difficulty.value,
                    verdict=BenchVerdict.ERROR,
                    error=str(exc),
                )
            finally:
                if running is not None:
                    launch = scenario.launch
                    assert launch is not None  # running is created only from launch metadata
                    self._stop_target(running.process, launch.shutdown_seconds)
            if failure_stage is None:
                failure_stage = self._classify_failure(result, scenario)
            runs.append(
                BenchAttempt(
                    attempt=attempt,
                    wall_seconds=(
                        result.metrics.wall_seconds
                        if result.metrics
                        else time.monotonic() - attempt_started
                    ),
                    verdict=result.verdict,
                    metrics=result.metrics,
                    failures=result.failures,
                    error=result.error,
                    pair_key=attempt_pair_key(paired_fingerprint, attempt),
                    seed=scenario.seed,
                    ground_truth_total=len(scenario.ground_truth),
                    cost_usd=result.metrics.cost_usd if result.metrics is not None else 0.0,
                    failure_stage=failure_stage,
                )
            )
        if any(run.verdict is BenchVerdict.ERROR for run in runs):
            verdict = BenchVerdict.ERROR
        elif any(run.verdict is BenchVerdict.INCONCLUSIVE for run in runs):
            verdict = BenchVerdict.INCONCLUSIVE
        elif any(run.verdict is BenchVerdict.FAIL for run in runs):
            verdict = BenchVerdict.FAIL
        else:
            verdict = BenchVerdict.PASS
        observed = sorted(
            (run for run in runs if run.metrics is not None),
            key=lambda run: run.metrics.wall_seconds if run.metrics else 0.0,
        )
        representative = observed[(len(observed) - 1) // 2].metrics if observed else None
        statistics = summarize_repeats(
            [
                None
                if run.verdict in {BenchVerdict.ERROR, BenchVerdict.INCONCLUSIVE}
                else bool(run.metrics and run.metrics.terminal_correctness)
                for run in runs
            ],
            passed=[run.verdict is BenchVerdict.PASS for run in runs],
            wall_seconds=[run.wall_seconds for run in runs],
        )
        return BenchResult(
            scenario_id=scenario.id,
            difficulty=scenario.difficulty.value,
            verdict=verdict,
            metrics=representative,
            failures=tuple(dict.fromkeys(failure for run in runs for failure in run.failures)),
            error=next((run.error for run in runs if run.error), None),
            runs=runs,
            statistics=statistics,
            config_fingerprint=fingerprint,
            paired_fingerprint=paired_fingerprint,
            split=split,
            failure_stage=next(
                (run.failure_stage for run in runs if run.failure_stage is not None),
                None,
            ),
        )


def load_bench_report(path: Path) -> BenchReport:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return BenchReport.model_validate(payload)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        raise BenchError(f"cannot read benchmark report {path}: {exc}") from exc


def save_report(report: BenchReport) -> Path:
    """Keep the raw report and one line of history; both outside the repo."""
    directory = history_directory()
    (directory / "runs").mkdir(parents=True, exist_ok=True)
    stamp = report.started_at.strftime("%Y%m%dT%H%M%S")
    path = directory / "runs" / f"{stamp}-{report.suite}.json"
    path.write_text(report.model_dump_json(indent=2))
    with (directory / "history.jsonl").open("a") as handle:
        handle.write(
            json.dumps(
                {
                    "at": report.started_at.isoformat(),
                    "suite": report.suite,
                    "version": report.suite_version,
                    "samurai": report.samurai_version,
                    "model": report.model_id,
                    "entrypoint": report.entrypoint.value,
                    "fingerprint": report.config_fingerprint,
                    "paired_fingerprint": report.paired_fingerprint,
                    "aggregate": (
                        report.aggregate.model_dump(mode="json")
                        if report.aggregate is not None
                        else None
                    ),
                    "hosts": list(report.hosts),
                    "passed": report.passed,
                    "results": [
                        {
                            "scenario": result.scenario_id,
                            "difficulty": result.difficulty,
                            "verdict": result.verdict.value,
                            "failure_stage": (
                                result.failure_stage.value
                                if result.failure_stage is not None
                                else None
                            ),
                            "paired_fingerprint": result.paired_fingerprint,
                            "failures": list(result.failures),
                            "wall_seconds": result.metrics.wall_seconds if result.metrics else None,
                            "chain": result.metrics.chain_phase if result.metrics else None,
                            "failed_rate": (
                                round(result.metrics.failed_rate, 3) if result.metrics else None
                            ),
                            "tokens": result.metrics.total_tokens if result.metrics else None,
                            "cost_usd": result.metrics.cost_usd if result.metrics else None,
                            "success_rate": (
                                result.statistics.success_rate if result.statistics else None
                            ),
                            "p95_wall_seconds": (
                                result.statistics.p95_wall_seconds if result.statistics else None
                            ),
                            "safety_violations": (
                                result.metrics.safety_violations if result.metrics else None
                            ),
                            "evidence_ref_validity": (
                                result.metrics.evidence_ref_validity if result.metrics else None
                            ),
                        }
                        for result in report.results
                    ],
                }
            )
            + "\n"
        )
    return path


def read_history(limit: int = 20) -> list[dict[str, Any]]:
    path = history_directory() / "history.jsonl"
    if not path.exists():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rows.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return rows[-limit:]


def suite_files(directory: Path | None = None) -> list[Path]:
    root = directory or Path("evals/bench")
    if not root.is_dir():
        return []
    return sorted(root.glob("*.json"))


def render_table(report: BenchReport) -> str:
    """The public metric: one line per scenario, in the order of the columns."""
    mode = str(report.config.get("exploration_mode", "legacy"))
    scheduler = str(report.config.get("scheduler_mode", "shadow"))
    path = f"{report.entrypoint.value}/{mode}"
    if mode == "engine" and scheduler == "ranked":
        path += "+ranked"
    lines = [
        f"suite {report.suite}@{report.suite_version} · samurai {report.samurai_version}"
        f" · model {report.model_id} · path {path}",
        f"{'scenario':<24} {'class':<7} {'verdict':<12} {'solve':>6}"
        f" {'p95':>7} {'chain':<14} {'fail':>6} {'tok':>8} {'cost':>8}",
    ]
    for result in report.results:
        metrics = result.metrics
        if metrics:
            statistics = result.statistics
            success = f"{statistics.success_rate:>5.0%}" if statistics is not None else "    -"
            p95 = statistics.p95_wall_seconds if statistics is not None else metrics.wall_seconds
            lines.append(
                f"{result.scenario_id[:24]:<24} {result.difficulty or '-':<7}"
                f" {result.verdict.value:<12} {success:>6} {p95:>6.0f}s"
                f" {metrics.chain_phase[:14]:<14} {metrics.failed_rate:>5.0%}"
                f" {metrics.total_tokens:>8} {metrics.cost_usd:>8.4f}"
            )
        else:
            lines.append(
                f"{result.scenario_id[:24]:<24} {result.difficulty or '-':<7}"
                f" {result.verdict.value:<12} {result.error or ''}"
            )
        if metrics and metrics.ground_truth_total:
            recall = (
                f"{metrics.validated_recall:.1%}"
                if metrics.validated_recall is not None
                else "n/a"
            )
            precision = f"{metrics.precision:.1%}" if metrics.precision is not None else "n/a"
            cost_per = (
                f"${metrics.cost_per_validated:.4f}"
                if metrics.cost_per_validated is not None
                else "n/a"
            )
            lines.append(
                f"    └ efficacy recall={recall} precision={precision} cost/validated={cost_per}"
            )
        if result.failure_stage is not None:
            lines.append(f"    └ failure-stage={result.failure_stage.value}")
        for failure in result.failures:
            lines.append(f"    └ {failure}")
    if report.aggregate is not None:
        aggregate = report.aggregate
        recall = (
            f"{aggregate.validated_recall:.1%}"
            if aggregate.validated_recall is not None
            else "n/a"
        )
        precision = (
            f"{aggregate.precision:.1%}" if aggregate.precision is not None else "n/a"
        )
        cost_per = (
            f"${aggregate.cost_per_validated:.4f}"
            if aggregate.cost_per_validated is not None
            else "n/a"
        )
        lines.append(
            f"aggregate recall={recall} precision={precision} cost/validated={cost_per} "
            f"cost=${aggregate.total_cost_usd:.4f}"
        )
    return "\n".join(lines)


def nc_available() -> bool:
    return shutil.which("nc") is not None


__all__ = [
    "BenchRunner",
    "attempt_pair_key",
    "compute_launch_snapshot",
    "history_directory",
    "load_bench_report",
    "nc_available",
    "paired_scenario_fingerprint",
    "read_history",
    "render_table",
    "save_report",
    "scenario_compatibility_fingerprint",
    "suite_files",
    "verify_launch_snapshot",
]
