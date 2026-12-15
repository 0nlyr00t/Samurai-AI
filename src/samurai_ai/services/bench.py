"""Run a benchmark: the chat loop against a real host, then measure it.

The runner is deliberately thin on opinions. It builds the same operation a
TUI operator would, proves the target answers, sends the scenario's objective
into the real chat input, and then reads the operation's own event log and
graph for the numbers. Nothing is scripted, so the result reflects the harness
rather than a canned provider.
"""

from __future__ import annotations

import asyncio
import json
import shlex
import shutil
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from pydantic import TypeAdapter

from samurai_ai import __version__
from samurai_ai.config import config_directory
from samurai_ai.domain.agents import AgentCommand
from samurai_ai.domain.bench import (
    BenchAttempt,
    BenchError,
    BenchMetrics,
    BenchProbe,
    BenchReport,
    BenchResult,
    BenchScenario,
    BenchSuite,
    BenchVerdict,
    judge,
)
from samurai_ai.domain.eval import EvalKind, metrics_from_events
from samurai_ai.domain.evidence import artifact_is_bound
from samurai_ai.domain.execution import failure_summary
from samurai_ai.domain.fingerprint import config_fingerprint
from samurai_ai.domain.graph import NodeKind, NodeState
from samurai_ai.domain.operations import OperationEvent
from samurai_ai.domain.permission import PermissionMode
from samurai_ai.domain.proof import ProofKind, ProofRequirement, ProofUnavailableError
from samurai_ai.domain.repetitions import summarize_repeats
from samurai_ai.domain.scope import ScopeContract
from samurai_ai.services.completion import CompletionPolicy
from samurai_ai.services.context import PromptTelemetryService
from samurai_ai.services.evidence import EvidenceResolver
from samurai_ai.services.graph import GraphService
from samurai_ai.services.killchain import KillchainService
from samurai_ai.services.proof import ProofVerifier
from samurai_ai.storage.graph import GraphRepository
from samurai_ai.tui.killchain import nodes_to_payloads, phase_for

#: how many events of a kind can be read from one operation without paging
_EVENT_LIMIT = 20000


def history_directory() -> Path:
    return config_directory() / "benchmarks"


def _load_suite(path: Path) -> BenchSuite:
    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as exc:
        raise BenchError(f"cannot read suite {path}: {exc}") from exc
    try:
        return BenchSuite.model_validate(payload)
    except Exception as exc:  # noqa: BLE001 - a bad file is a user error
        raise BenchError(f"invalid suite {path}: {exc}") from exc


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

    def run_scenario(
        self, scenario: BenchScenario, *, hosts: tuple[str, ...], model_id: str = ""
    ) -> BenchResult:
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
        self._prepare_settings()
        # the wall ceiling is the harness timeout, not a hope: a wedged run has
        # to end as a result, or the suite never reports
        ceiling = scenario.limits.max_wall_seconds or scenario.limits.seconds * 2
        try:
            asyncio.run(asyncio.wait_for(self._drive(operation.id, scenario, model_id), ceiling))
        except Exception as exc:  # noqa: BLE001 - a broken run is a result, not a crash
            if isinstance(exc, TimeoutError) or time.monotonic() - started >= ceiling - 1:
                # cancelling the drive surfaces as the cancelled worker rather
                # than TimeoutError, so the clock is the honest witness here
                return BenchResult(
                    scenario_id=scenario.id,
                    verdict=BenchVerdict.ERROR,
                    error=f"wall ceiling {ceiling:.0f}s hit",
                )
            return BenchResult(
                scenario_id=scenario.id,
                verdict=BenchVerdict.ERROR,
                error=f"{type(exc).__name__}: {exc}",
            )
        try:
            metrics = self._metrics(operation.id, started, scenario)
        except ProofUnavailableError as exc:
            return BenchResult(
                scenario_id=scenario.id,
                difficulty=scenario.difficulty.value,
                verdict=BenchVerdict.INCONCLUSIVE,
                error=str(exc),
            )
        if not metrics.model_calls and self.journal_tail:
            return BenchResult(
                scenario_id=scenario.id,
                verdict=BenchVerdict.ERROR,
                metrics=metrics,
                error=f"no model call went out; journal: {self.journal_tail.strip()[-300:]}",
            )
        verdict, failures = judge(metrics, scenario.limits, scenario.proof)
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

    def _prepare_settings(self) -> None:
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

    def _metrics(self, operation_id: str, started: float, scenario: BenchScenario) -> BenchMetrics:
        events = self._events(operation_id)
        calls = [event for event in events if event["type"] == "model.call"]
        runs = [event for event in events if event["type"].startswith("tool.run.")]
        failures = failure_summary((event["type"], event["payload"]) for event in events)
        graph = self.graph.for_operation(operation_id)
        killchain = KillchainService(self.operations, self.kernel)
        phase = phase_for(
            self.operations.get(operation_id).mode,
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
        goal = self.goals.current(operation_id)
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
        terminal_correctness = bool(
            goal_reached
            and completion.ready_to_complete
            and proof is not None
            and proof.satisfied
            and audit.ratio == 1.0
        )
        proof_backed_flags = sum(
            verifier.verify(
                operation_id,
                ProofRequirement(kind=ProofKind.FLAG, name=flag.name),
            ).satisfied
            for flag in flags
        )
        return BenchMetrics(
            wall_seconds=round(time.monotonic() - started, 3),
            steps_spent=goal.spent_steps if goal is not None else 0,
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
            evidence_ref_validity=audit.ratio,
            proof_satisfied=proof.satisfied if proof else False,
            proof_observed=proof.observed if proof else 0,
            context_metrics=PromptTelemetryService(self.operations)
            .metrics(operation_id)
            .model_dump(),
        )

    def _events(self, operation_id: str) -> list[dict[str, Any]]:
        database = self.operations.repository.database
        with database.connect() as connection:
            rows = connection.execute(
                "SELECT event_type, payload FROM operation_events "
                "WHERE operation_id = ? ORDER BY created_at, id LIMIT ?",
                (operation_id, _EVENT_LIMIT),
            ).fetchall()
        return [{"type": row["event_type"], "payload": json.loads(row["payload"])} for row in rows]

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
        if not hosts:
            raise BenchError("no target host: pass --host (repeatable)")
        if repeats < 1:
            raise BenchError("repeat must be >= 1")
        resolved_model = model_id or self.models.default_model() or self._fallback_model()
        if not resolved_model:
            raise BenchError("no model: pick one in the app or pass --model")
        self.settings.set_value("model.default", resolved_model)
        scenarios = [item for item in suite.scenarios if not only or item.id in only]
        if not scenarios:
            raise BenchError(f"no scenario matches {only}")
        tool_versions = {
            definition.id: definition.version
            for definition in self.execution.registry.definitions()
        }
        template_version = config_fingerprint(TypeAdapter(cast(Any, AgentCommand)).json_schema())
        fingerprints = {
            scenario.id: config_fingerprint(
                {
                    "suite": f"{suite.name}@{suite.version}",
                    "scenario": scenario.id,
                    "product": __version__,
                    "model": resolved_model,
                    "tools": tool_versions,
                    "template": template_version,
                    "difficulty": scenario.difficulty.value,
                    "target_class": scenario.target_class,
                    "mode": scenario.mode.value,
                    "objective": scenario.objective,
                    "finish_line": scenario.finish_line,
                    "proof": (scenario.proof.model_dump(mode="json") if scenario.proof else None),
                    "limits": scenario.limits.model_dump(mode="json"),
                }
            )
            for scenario in scenarios
        }
        started = datetime.now(UTC)
        results = [
            self._run_series(
                scenario,
                hosts=hosts,
                model_id=resolved_model,
                repeats=repeats,
                fingerprint=fingerprints[scenario.id],
            )
            for scenario in scenarios
        ]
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
            hosts=hosts,
            started_at=started,
            finished_at=datetime.now(UTC),
            results=results,
        )

    def _run_series(
        self,
        scenario: BenchScenario,
        *,
        hosts: tuple[str, ...],
        model_id: str,
        repeats: int,
        fingerprint: str,
    ) -> BenchResult:
        runs: list[BenchAttempt] = []
        for attempt in range(repeats):
            attempt_started = time.monotonic()
            try:
                self.canary(hosts, scenario)
                result = self.run_scenario(scenario, hosts=hosts, model_id=model_id)
            except BenchError as exc:
                result = BenchResult(
                    scenario_id=scenario.id,
                    difficulty=scenario.difficulty.value,
                    verdict=BenchVerdict.ERROR,
                    error=str(exc),
                )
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
        )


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
                    "fingerprint": report.config_fingerprint,
                    "hosts": list(report.hosts),
                    "passed": report.passed,
                    "results": [
                        {
                            "scenario": result.scenario_id,
                            "difficulty": result.difficulty,
                            "verdict": result.verdict.value,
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
    lines = [
        f"suite {report.suite}@{report.suite_version} · samurai {report.samurai_version}"
        f" · model {report.model_id}",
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
        for failure in result.failures:
            lines.append(f"    └ {failure}")
    return "\n".join(lines)


def nc_available() -> bool:
    return shutil.which("nc") is not None


__all__ = [
    "BenchRunner",
    "history_directory",
    "nc_available",
    "read_history",
    "render_table",
    "save_report",
    "suite_files",
]
