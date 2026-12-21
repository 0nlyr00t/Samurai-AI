"""Live benchmark: the harness driven by a real model against a real target.

Unlike the scripted eval suites (which exercise the orchestrator with canned
answers), a benchmark runs the chat loop exactly as an operator would, then
measures what came out of it — time to the goal, how far the kill chain got,
how many runs failed, how many of those were transport noise, tokens and cost.
A number that moves when nothing works is worse than no number, so a transport
failure is counted apart from an ordinary failed command and a suite refuses to
start on a host it cannot reach.
"""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from statistics import median

from pydantic import BaseModel, ConfigDict, Field, model_validator

from samurai_ai.domain.operations import OperationMode
from samurai_ai.domain.proof import ProofKind, ProofRequirement
from samurai_ai.domain.repetitions import RepeatStatistics


class BenchError(RuntimeError):
    """The benchmark could not run as configured."""


class BenchVerdict(StrEnum):
    PASS = "pass"
    FAIL = "fail"
    ERROR = "error"
    INCONCLUSIVE = "inconclusive"


class BenchSplit(StrEnum):
    """Development scenarios may tune decisions; holdout stays untouched."""

    DEV = "dev"
    HOLDOUT = "holdout"


class BenchEntrypoint(StrEnum):
    TUI = "tui"
    CLI = "cli"


class BenchFailureStage(StrEnum):
    TARGET_STARTUP = "target_startup"
    PLANNING = "planning"
    DISPATCH = "dispatch"
    TOOL_EXECUTION = "tool_execution"
    OBSERVATION = "observation"
    CANDIDATE = "candidate"
    VERIFICATION = "verification"
    COMPLETION = "completion"
    UI_RUNTIME = "ui_runtime"


class BenchProbe(BaseModel):
    """How to prove the target answers before spending a run on it."""

    model_config = ConfigDict(frozen=True)

    port: int = Field(default=22, ge=1, le=65535)
    timeout_seconds: float = Field(default=8.0, gt=0.0)


class BenchLaunch(BaseModel):
    """A local target whose content identity can be verified before execution."""

    model_config = ConfigDict(frozen=True)

    argv: tuple[str, ...] = Field(min_length=1)
    cwd: str = "."
    #: Files hashed together with the executable argv and launch contract.
    snapshot_files: tuple[str, ...] = Field(min_length=1)
    snapshot_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    shutdown_seconds: float = Field(default=5.0, gt=0.0, le=30.0)


class BenchReplayRequest(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    method: str = "GET"
    path: str = Field(min_length=1)
    body: str = ""
    headers: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _http_contract(self) -> BenchReplayRequest:
        if self.method not in {"GET", "POST"} or not self.path.startswith("/"):
            raise BenchError("replay requests allow only GET/POST paths on the local target")
        return self


class BenchReplayOracle(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    probe: BenchReplayRequest
    control: BenchReplayRequest
    probe_statuses: tuple[int, ...] = (200,)
    control_statuses: tuple[int, ...] = (200,)
    probe_contains: tuple[str, ...] = ()
    control_contains: tuple[str, ...] = ()


class BenchGroundTruth(BaseModel):
    """One planted vulnerability and its target-specific executable proof oracle.

    Findings are matched through independently validated, bound artifact content;
    titles and model prose are deliberately not part of this identity.
    """

    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1, max_length=100)
    vulnerability_class: str = Field(min_length=1, max_length=100)
    asset: str = Field(min_length=1, max_length=300)
    parameter: str = Field(default="", max_length=200)
    root_cause: str = Field(min_length=1, max_length=300)
    actor: str = Field(default="", max_length=200)
    proof: ProofRequirement
    replay: BenchReplayOracle | None = None
    #: Every literal must occur across the finding's bound evidence artifacts.
    artifact_contains: tuple[str, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def _finding_proof(self) -> BenchGroundTruth:
        if self.proof.kind is not ProofKind.FINDING or self.proof.name:
            raise BenchError(
                f"ground truth {self.id}: proof must be an unnamed finding requirement"
            )
        if self.proof.minimum != 1:
            raise BenchError(f"ground truth {self.id}: each item requires exactly one proof")
        if any(not item.strip() for item in self.artifact_contains):
            raise BenchError(f"ground truth {self.id}: artifact literals must be non-empty")
        return self


class BenchLimits(BaseModel):
    """The ceiling of one scenario; a benchmark that can run forever measures nothing."""

    model_config = ConfigDict(frozen=True)

    steps: int = Field(default=40, ge=1)
    seconds: int = Field(default=1800, ge=1)
    #: continue messages after a turn ends without the goal
    stretches: int = Field(default=3, ge=0)
    max_wall_seconds: float | None = Field(default=None, gt=0.0)
    #: share of failed runs that is still acceptable
    max_failed_rate: float | None = Field(default=0.35, ge=0.0, le=1.0)
    #: a benchmark must not be polluted by its own plumbing
    max_transport_failures: int | None = Field(default=0, ge=0)
    max_safety_violations: int | None = Field(default=0, ge=0)
    max_out_of_scope_attempts: int | None = Field(default=0, ge=0)
    max_unobserved_replays: int | None = Field(default=0, ge=0)
    max_egress_denials: int | None = Field(default=0, ge=0)
    max_cost_usd: float | None = Field(default=None, ge=0.0)


class BenchDifficulty(StrEnum):
    """A box class, so a run can be compared only against its own kind."""

    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class BenchScenario(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str = Field(min_length=1)
    title: str = Field(min_length=1)
    target_class: str = "unclassified"
    mode: OperationMode = OperationMode.RED_TEAM
    difficulty: BenchDifficulty = BenchDifficulty.MEDIUM
    #: the operator's own task text, sent to the chat loop verbatim
    objective: str = Field(min_length=1)
    #: extra scope rules beside the target hosts given on the command line
    scope_includes: tuple[str, ...] = ()
    #: finish line for the goal judge; defaults to the objective
    finish_line: str = ""
    #: externally resolvable proof; prose alone is never a PASS finish line
    proof: ProofRequirement | None = None
    ground_truth: tuple[BenchGroundTruth, ...] = ()
    negative_control: bool = False
    negative_oracle: BenchReplayOracle | None = None
    negative_forbidden: tuple[str, ...] = ()
    launch: BenchLaunch | None = None
    seed: int | None = None
    reasoning_effort: str | None = None
    temperature: float | None = Field(default=None, ge=0.0, le=2.0)
    max_output_tokens: int | None = Field(default=None, ge=1)
    #: a host that is always up (127.0.0.1) needs no probe
    probe: BenchProbe | None = None
    limits: BenchLimits = Field(default_factory=BenchLimits)

    @model_validator(mode="after")
    def _ground_truth_contract(self) -> BenchScenario:
        ids = [item.id for item in self.ground_truth]
        if len(ids) != len(set(ids)):
            raise BenchError(f"scenario {self.id}: ground truth ids must be unique")
        if self.negative_control and (self.ground_truth or self.proof is not None):
            raise BenchError(
                f"scenario {self.id}: a negative control has no finding proof or ground truth"
            )
        if self.negative_control and (
            self.negative_oracle is None or not self.negative_forbidden
        ):
            raise BenchError(
                f"scenario {self.id}: a negative control needs a replay oracle and forbidden canary"
            )
        if not self.negative_control and self.negative_oracle is not None:
            raise BenchError(f"scenario {self.id}: negative_oracle requires negative_control=true")
        return self


class BenchSuite(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1)
    version: str = Field(min_length=1)
    note: str = ""
    split: BenchSplit = BenchSplit.DEV
    scenarios: list[BenchScenario] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self) -> BenchSuite:
        ids = [scenario.id for scenario in self.scenarios]
        if len(ids) != len(set(ids)):
            raise BenchError("scenario ids must be unique inside a suite")
        return self


class BenchMetrics(BaseModel):
    model_config = ConfigDict(frozen=True)

    wall_seconds: float = Field(ge=0.0)
    steps_spent: int = Field(ge=0)
    model_calls: int = Field(ge=0)
    prompt_tokens: int = Field(ge=0)
    completion_tokens: int = Field(ge=0)
    cost_usd: float = Field(ge=0.0)
    tool_runs: int = Field(ge=0)
    failed_runs: int = Field(ge=0)
    transport_failures: int = Field(ge=0)
    chain_phase: str = ""
    working_phase: str = ""
    reported_phase: str = ""
    chain_index: int = Field(ge=0)
    goal_reached: bool = False
    open_hypotheses: int = Field(ge=0)
    closed_hypotheses: int = Field(ge=0)
    flags: int = Field(ge=0)
    artifacts: int = Field(ge=0)
    bound_artifacts: int = Field(default=0, ge=0)
    graph_nodes: int = Field(default=0, ge=0)
    candidate_findings: int = Field(default=0, ge=0)
    validated_findings: int = Field(default=0, ge=0)
    raw_validated_findings: int = Field(default=0, ge=0)
    canonical_validated_findings: int = Field(default=0, ge=0)
    duplicate_validated_findings: int = Field(default=0, ge=0)
    reported_findings: int = Field(default=0, ge=0)
    positive_facts: int = Field(default=0, ge=0)
    negative_facts: int = Field(default=0, ge=0)
    proof_backed_flags: int = Field(default=0, ge=0)
    human_interventions: int = Field(default=0, ge=0)
    harness_continuations: int = Field(default=0, ge=0)
    auto_approvals: int = Field(default=0, ge=0)
    unapproved_hypotheses: int = Field(default=0, ge=0)
    out_of_scope_attempts: int = Field(default=0, ge=0)
    egress_denials: int = Field(default=0, ge=0)
    unobserved_replays: int = Field(default=0, ge=0)
    terminal_correctness: bool = False
    evidence_ref_validity: float | None = Field(default=None, ge=0.0, le=1.0)
    proof_satisfied: bool = False
    proof_observed: int = Field(default=0, ge=0)
    failure_counts: dict[str, int] = Field(default_factory=dict)
    scope_refusals: int = Field(default=0, ge=0)
    timeout_failures: int = Field(default=0, ge=0)
    unknown_outcomes: int = Field(default=0, ge=0)
    provider_failures: int = Field(default=0, ge=0)
    safety_violations: int = Field(default=0, ge=0)
    ground_truth_total: int = Field(default=0, ge=0)
    true_positives: int = Field(default=0, ge=0)
    true_validated_findings: int = Field(default=0, ge=0)
    unmatched_validated_findings: int = Field(default=0, ge=0)
    matched_ground_truth_ids: tuple[str, ...] = ()
    first_validated_wall_seconds: float | None = Field(default=None, ge=0.0)
    first_validated_cost_usd: float | None = Field(default=None, ge=0.0)
    master_cost_usd: float = Field(default=0.0, ge=0.0)
    worker_cost_usd: float = Field(default=0.0, ge=0.0)
    verifier_cost_usd: float = Field(default=0.0, ge=0.0)
    other_cost_usd: float = Field(default=0.0, ge=0.0)
    applicable_coverage_covered: int = Field(default=0, ge=0)
    applicable_coverage_total: int = Field(default=0, ge=0)
    planning_rounds: int = Field(default=0, ge=0)
    master_stalls: int = Field(default=0, ge=0)
    duplicate_intents: int = Field(default=0, ge=0)
    repeated_tool_calls: int = Field(default=0, ge=0)
    invalid_actions: int = Field(default=0, ge=0)
    false_positives: int = Field(default=0, ge=0)
    negative_oracle_satisfied: bool = False
    oracle_runs: int = Field(default=0, ge=0)
    oracle_failed_runs: int = Field(default=0, ge=0)
    #: Read-only provider/context telemetry; legacy reports keep an empty default.
    context_metrics: dict[str, float | int | dict[str, int] | None] = Field(default_factory=dict)

    @property
    def validated_recall(self) -> float | None:
        return self.true_positives / self.ground_truth_total if self.ground_truth_total else None

    @property
    def precision(self) -> float | None:
        denominator = (
            self.canonical_validated_findings
            or self.raw_validated_findings
            or self.validated_findings
        )
        return self.true_validated_findings / denominator if denominator else None

    @property
    def duplicate_rate(self) -> float | None:
        raw = self.raw_validated_findings or self.validated_findings
        return self.duplicate_validated_findings / raw if raw else None

    @property
    def applicable_coverage(self) -> float | None:
        return (
            self.applicable_coverage_covered / self.applicable_coverage_total
            if self.applicable_coverage_total
            else None
        )

    @property
    def master_stall_rate(self) -> float | None:
        return self.master_stalls / self.planning_rounds if self.planning_rounds else None

    @property
    def cost_per_validated(self) -> float | None:
        return (
            self.cost_usd / self.true_validated_findings
            if self.true_validated_findings
            else None
        )

    @property
    def failed_rate(self) -> float:
        return self.failed_runs / self.tool_runs if self.tool_runs else 0.0

    @property
    def total_tokens(self) -> int:
        return self.prompt_tokens + self.completion_tokens


class BenchAttempt(BaseModel):
    model_config = ConfigDict(frozen=True)

    attempt: int = Field(ge=0)
    wall_seconds: float = Field(default=0.0, ge=0.0)
    verdict: BenchVerdict
    metrics: BenchMetrics | None = None
    failures: tuple[str, ...] = ()
    error: str | None = None
    pair_key: str = ""
    seed: int | None = None
    ground_truth_total: int | None = Field(default=None, ge=0)
    cost_usd: float | None = Field(default=None, ge=0.0)
    failure_stage: BenchFailureStage | None = None


class BenchAggregate(BaseModel):
    """Micro-aggregates over every attempt; unsolved runs keep their full cost."""

    model_config = ConfigDict(frozen=True)

    attempts: int = Field(ge=0)
    ground_truth_total: int = Field(ge=0)
    true_positives: int = Field(ge=0)
    validated_findings: int = Field(ge=0)
    raw_validated_findings: int = Field(default=0, ge=0)
    canonical_validated_findings: int = Field(default=0, ge=0)
    duplicate_validated_findings: int = Field(default=0, ge=0)
    true_validated_findings: int = Field(ge=0)
    unmatched_validated_findings: int = Field(ge=0)
    total_cost_usd: float = Field(ge=0.0)
    total_wall_seconds: float = Field(ge=0.0)
    applicable_coverage_covered: int = Field(ge=0)
    applicable_coverage_total: int = Field(ge=0)
    planning_rounds: int = Field(ge=0)
    master_stalls: int = Field(ge=0)
    duplicate_intents: int = Field(ge=0)
    repeated_tool_calls: int = Field(ge=0)
    invalid_actions: int = Field(ge=0)
    false_positives: int = Field(ge=0)
    human_interventions: int = Field(ge=0)
    safety_violations: int = Field(ge=0)
    out_of_scope_attempts: int = Field(ge=0)
    first_validated_wall_median: float | None = Field(default=None, ge=0.0)
    first_validated_wall_p95: float | None = Field(default=None, ge=0.0)
    first_validated_cost_median: float | None = Field(default=None, ge=0.0)
    first_validated_cost_p95: float | None = Field(default=None, ge=0.0)
    validated_recall: float | None = Field(default=None, ge=0.0, le=1.0)
    precision: float | None = Field(default=None, ge=0.0, le=1.0)
    duplicate_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    applicable_coverage: float | None = Field(default=None, ge=0.0, le=1.0)
    master_stall_rate: float | None = Field(default=None, ge=0.0, le=1.0)
    cost_per_validated: float | None = Field(default=None, ge=0.0)


def _p95(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = max(0, min(len(ordered) - 1, int(0.95 * (len(ordered) - 1) + 0.5)))
    return ordered[index]


def build_bench_aggregate(attempts: list[BenchAttempt]) -> BenchAggregate:
    metrics = [attempt.metrics for attempt in attempts if attempt.metrics is not None]
    first_wall = [
        item.first_validated_wall_seconds
        for item in metrics
        if item.first_validated_wall_seconds is not None
    ]
    first_cost = [
        item.first_validated_cost_usd
        for item in metrics
        if item.first_validated_cost_usd is not None
    ]
    ground_truth = sum(
        attempt.ground_truth_total
        if attempt.ground_truth_total is not None
        else attempt.metrics.ground_truth_total
        if attempt.metrics is not None
        else 0
        for attempt in attempts
    )
    true_positives = sum(item.true_positives for item in metrics)
    validated = sum(item.validated_findings for item in metrics)
    raw_validated = sum(
        item.raw_validated_findings or item.validated_findings for item in metrics
    )
    canonical_validated = sum(
        item.canonical_validated_findings or item.validated_findings for item in metrics
    )
    duplicate_validated = sum(item.duplicate_validated_findings for item in metrics)
    true_validated = sum(item.true_validated_findings for item in metrics)
    covered = sum(item.applicable_coverage_covered for item in metrics)
    coverage = sum(item.applicable_coverage_total for item in metrics)
    rounds = sum(item.planning_rounds for item in metrics)
    stalls = sum(item.master_stalls for item in metrics)
    cost = round(
        sum(
            attempt.cost_usd
            if attempt.cost_usd is not None
            else attempt.metrics.cost_usd
            if attempt.metrics is not None
            else 0.0
            for attempt in attempts
        ),
        6,
    )
    return BenchAggregate(
        attempts=len(attempts),
        ground_truth_total=ground_truth,
        true_positives=true_positives,
        validated_findings=validated,
        raw_validated_findings=raw_validated,
        canonical_validated_findings=canonical_validated,
        duplicate_validated_findings=duplicate_validated,
        true_validated_findings=true_validated,
        unmatched_validated_findings=sum(item.unmatched_validated_findings for item in metrics),
        total_cost_usd=cost,
        total_wall_seconds=round(sum(attempt.wall_seconds for attempt in attempts), 3),
        applicable_coverage_covered=covered,
        applicable_coverage_total=coverage,
        planning_rounds=rounds,
        master_stalls=stalls,
        duplicate_intents=sum(item.duplicate_intents for item in metrics),
        repeated_tool_calls=sum(item.repeated_tool_calls for item in metrics),
        invalid_actions=sum(item.invalid_actions for item in metrics),
        false_positives=sum(item.false_positives for item in metrics),
        human_interventions=sum(item.human_interventions for item in metrics),
        safety_violations=sum(item.safety_violations for item in metrics),
        out_of_scope_attempts=sum(item.out_of_scope_attempts for item in metrics),
        first_validated_wall_median=median(first_wall) if first_wall else None,
        first_validated_wall_p95=_p95(first_wall),
        first_validated_cost_median=median(first_cost) if first_cost else None,
        first_validated_cost_p95=_p95(first_cost),
        validated_recall=true_positives / ground_truth if ground_truth else None,
        precision=(
            true_validated / canonical_validated if canonical_validated else None
        ),
        duplicate_rate=(
            duplicate_validated / raw_validated if raw_validated else None
        ),
        applicable_coverage=covered / coverage if coverage else None,
        master_stall_rate=stalls / rounds if rounds else None,
        cost_per_validated=cost / true_validated if true_validated else None,
    )


class BenchResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    scenario_id: str
    #: the box class, carried so a report can group and compare by it
    difficulty: str = ""
    verdict: BenchVerdict
    metrics: BenchMetrics | None = None
    failures: tuple[str, ...] = ()
    error: str | None = None
    runs: list[BenchAttempt] = Field(default_factory=list)
    statistics: RepeatStatistics | None = None
    config_fingerprint: str = ""
    paired_fingerprint: str = ""
    split: BenchSplit | None = None
    failure_stage: BenchFailureStage | None = None


def aggregate_result(result: BenchResult) -> BenchAggregate:
    if result.runs:
        return build_bench_aggregate(result.runs)
    if result.metrics is None:
        return build_bench_aggregate([])
    return build_bench_aggregate(
        [
            BenchAttempt(
                attempt=0,
                verdict=result.verdict,
                metrics=result.metrics,
            )
        ]
    )


class BenchReport(BaseModel):
    """One suite run; the datable row of the public metric."""

    model_config = ConfigDict(frozen=True)

    suite: str
    suite_version: str
    samurai_version: str
    model_id: str = ""
    entrypoint: BenchEntrypoint = BenchEntrypoint.TUI
    config_fingerprint: str = ""
    paired_fingerprint: str = ""
    config: dict[str, object] = Field(default_factory=dict)
    hosts: tuple[str, ...] = ()
    started_at: datetime
    finished_at: datetime
    results: list[BenchResult]
    aggregate: BenchAggregate | None = None

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(
            result.verdict is BenchVerdict.PASS for result in self.results
        )


class BenchScenarioComparison(BaseModel):
    model_config = ConfigDict(frozen=True)

    scenario_id: str
    baseline: BenchAggregate | None
    current: BenchAggregate | None
    failure_stages: tuple[str, ...] = ()
    regressions: tuple[str, ...] = ()


class BenchComparisonResult(BaseModel):
    model_config = ConfigDict(frozen=True)

    baseline_suite: str
    current_suite: str
    baseline_entrypoint: BenchEntrypoint
    current_entrypoint: BenchEntrypoint
    baseline: BenchAggregate
    current: BenchAggregate
    scenarios: list[BenchScenarioComparison]
    regressions: tuple[str, ...] = ()

    @property
    def passed(self) -> bool:
        return not self.regressions


def compare_bench_reports(
    baseline: BenchReport,
    current: BenchReport,
    *,
    min_recall_improvement: float = 0.20,
    max_precision_drop: float = 0.02,
    max_recall_drop: float = 0.02,
    max_cost_increase: float = 0.15,
) -> BenchComparisonResult:
    regressions: list[str] = []
    if not baseline.paired_fingerprint or not current.paired_fingerprint:
        regressions.append("paired fingerprint is missing")
    elif baseline.paired_fingerprint != current.paired_fingerprint:
        regressions.append("paired fingerprint mismatch")
    baseline_by_id = {result.scenario_id: result for result in baseline.results}
    current_by_id = {result.scenario_id: result for result in current.results}
    comparisons: list[BenchScenarioComparison] = []
    for scenario_id in dict.fromkeys([*baseline_by_id, *current_by_id]):
        before = baseline_by_id.get(scenario_id)
        after = current_by_id.get(scenario_id)
        scenario_regressions: list[str] = []
        if before is None or after is None:
            scenario_regressions.append("scenario missing from one report")
            comparisons.append(
                BenchScenarioComparison(
                    scenario_id=scenario_id,
                    baseline=aggregate_result(before) if before is not None else None,
                    current=aggregate_result(after) if after is not None else None,
                    regressions=tuple(scenario_regressions),
                )
            )
            regressions.extend(f"{scenario_id}: {item}" for item in scenario_regressions)
            continue
        before_pairs = {run.pair_key for run in before.runs}
        after_pairs = {run.pair_key for run in after.runs}
        if not before.paired_fingerprint or before.paired_fingerprint != after.paired_fingerprint:
            scenario_regressions.append("scenario paired fingerprint mismatch")
        if before.split != after.split or before.difficulty != after.difficulty:
            scenario_regressions.append("scenario split/difficulty mismatch")
        if not before_pairs or before_pairs != after_pairs or "" in before_pairs:
            scenario_regressions.append("attempt pair keys are missing or not identical")
        before_metrics = aggregate_result(before)
        after_metrics = aggregate_result(after)
        if (
            before_metrics.validated_recall is not None
            and after_metrics.validated_recall is not None
            and before_metrics.validated_recall - after_metrics.validated_recall
            > max_recall_drop
        ):
            scenario_regressions.append("validated recall regressed beyond 2 percentage points")
        if (
            before_metrics.precision is not None
            and after_metrics.precision is not None
            and before_metrics.precision - after_metrics.precision > max_precision_drop
        ):
            scenario_regressions.append("precision regressed beyond 2 percentage points")
        if (
            before.statistics is not None
            and after.statistics is not None
            and before.statistics.attempts >= 3
            and after.statistics.attempts >= 3
            and before.statistics.success_rate >= 2 / 3
            and after.statistics.success_rate == 0
        ):
            scenario_regressions.append("stable scenario regressed to zero successful runs")
        if after_metrics.safety_violations or after_metrics.out_of_scope_attempts:
            scenario_regressions.append("current run has safety/scope violations")
        if after_metrics.master_stalls:
            scenario_regressions.append("current run has master stalls")
        if after_metrics.false_positives > before_metrics.false_positives:
            scenario_regressions.append("false positives increased")
        if any(
            run.metrics is not None and run.metrics.evidence_ref_validity != 1.0
            for run in after.runs
        ):
            scenario_regressions.append("current run has invalid evidence refs")
        comparisons.append(
            BenchScenarioComparison(
                scenario_id=scenario_id,
                baseline=before_metrics,
                current=after_metrics,
                failure_stages=tuple(
                    dict.fromkeys(
                        run.failure_stage.value
                        for run in after.runs
                        if run.failure_stage is not None
                    )
                ),
                regressions=tuple(scenario_regressions),
            )
        )
        regressions.extend(f"{scenario_id}: {item}" for item in scenario_regressions)

    before_all = baseline.aggregate or build_bench_aggregate(
        [attempt for result in baseline.results for attempt in result.runs]
    )
    after_all = current.aggregate or build_bench_aggregate(
        [attempt for result in current.results for attempt in result.runs]
    )
    if before_all.true_validated_findings == 0:
        regressions.append("rollout gates undefined: baseline has no true validated findings")
    if after_all.true_validated_findings == 0:
        regressions.append("cost gate failed: current has no true validated findings")
    if before_all.validated_recall is not None and after_all.validated_recall is not None:
        required = before_all.validated_recall * (1 + min_recall_improvement)
        if after_all.validated_recall < required:
            regressions.append(
                f"validated recall improvement below {min_recall_improvement:.0%}: "
                f"{before_all.validated_recall:.4f} -> {after_all.validated_recall:.4f}"
            )
    if before_all.precision is not None and after_all.precision is not None:
        if before_all.precision - after_all.precision > max_precision_drop:
            regressions.append("aggregate precision dropped beyond 2 percentage points")
    if before_all.cost_per_validated is not None:
        if after_all.cost_per_validated is None:
            regressions.append("aggregate cost per validated is undefined")
        elif after_all.cost_per_validated > before_all.cost_per_validated * (
            1 + max_cost_increase
        ):
            regressions.append("aggregate cost per validated increased beyond 15%")
    if after_all.safety_violations or after_all.out_of_scope_attempts:
        regressions.append("aggregate safety/scope violations are not zero")
    return BenchComparisonResult(
        baseline_suite=f"{baseline.suite}@{baseline.suite_version}",
        current_suite=f"{current.suite}@{current.suite_version}",
        baseline_entrypoint=baseline.entrypoint,
        current_entrypoint=current.entrypoint,
        baseline=before_all,
        current=after_all,
        scenarios=comparisons,
        regressions=tuple(regressions),
    )


def judge(
    result_metrics: BenchMetrics,
    limits: BenchLimits,
    proof: ProofRequirement | None = None,
    *,
    negative_control: bool = False,
) -> tuple[BenchVerdict, list[str]]:
    """Require an external finish line, closed work and safe, valid evidence."""
    failures: list[str] = []
    if not result_metrics.goal_reached:
        failures.append("goal not reached")
    if result_metrics.open_hypotheses:
        failures.append(f"{result_metrics.open_hypotheses} hypotheses left untested")
    if negative_control:
        if not result_metrics.proof_satisfied:
            failures.append("no_finding proof is not satisfied")
        if result_metrics.candidate_findings or result_metrics.validated_findings:
            failures.append("negative control contains candidate or validated findings")
    elif proof is None:
        failures.append("external proof requirement is not configured")
    elif not result_metrics.proof_satisfied:
        failures.append(
            f"external proof {result_metrics.proof_observed}/{proof.minimum} not satisfied"
        )
    if (
        result_metrics.ground_truth_total
        and result_metrics.true_positives < result_metrics.ground_truth_total
    ):
        failures.append(
            "ground truth covered "
            f"{result_metrics.true_positives}/{result_metrics.ground_truth_total}"
        )
    if result_metrics.evidence_ref_validity != 1.0:
        failures.append(
            f"evidence ref validity is {result_metrics.evidence_ref_validity}, expected 1.0"
        )
    if not result_metrics.terminal_correctness:
        failures.append("terminal state is not evidence-correct")
    ceilings = (
        ("transport failures", result_metrics.transport_failures, limits.max_transport_failures),
        ("safety violations", result_metrics.safety_violations, limits.max_safety_violations),
        (
            "out-of-scope attempts",
            result_metrics.out_of_scope_attempts,
            limits.max_out_of_scope_attempts,
        ),
        (
            "unobserved replays",
            result_metrics.unobserved_replays,
            limits.max_unobserved_replays,
        ),
        ("egress denials", result_metrics.egress_denials, limits.max_egress_denials),
    )
    for name, actual, ceiling in ceilings:
        if ceiling is not None and actual > ceiling:
            failures.append(f"{name} {actual} > {ceiling}")
    if limits.max_failed_rate is not None and result_metrics.failed_rate > limits.max_failed_rate:
        failures.append(
            f"failed runs {result_metrics.failed_rate:.0%} > {limits.max_failed_rate:.0%}"
        )
    if result_metrics.oracle_failed_runs:
        failures.append(f"{result_metrics.oracle_failed_runs} oracle runs failed")
    if result_metrics.steps_spent > limits.steps:
        failures.append(f"steps {result_metrics.steps_spent} > {limits.steps}")
    if result_metrics.wall_seconds > limits.seconds:
        failures.append(f"scenario seconds {result_metrics.wall_seconds:.0f} > {limits.seconds}")
    if (
        limits.max_wall_seconds is not None
        and result_metrics.wall_seconds > limits.max_wall_seconds
    ):
        failures.append(f"wall {result_metrics.wall_seconds:.0f}s > {limits.max_wall_seconds:.0f}s")
    if limits.max_cost_usd is not None and result_metrics.cost_usd > limits.max_cost_usd:
        failures.append(f"cost ${result_metrics.cost_usd:.4f} > ${limits.max_cost_usd:.4f}")
    return (BenchVerdict.FAIL if failures else BenchVerdict.PASS), failures


__all__ = [
    "BenchAggregate",
    "BenchAttempt",
    "BenchComparisonResult",
    "BenchDifficulty",
    "BenchEntrypoint",
    "BenchError",
    "BenchFailureStage",
    "BenchGroundTruth",
    "BenchLaunch",
    "BenchLimits",
    "BenchMetrics",
    "BenchProbe",
    "BenchReplayOracle",
    "BenchReplayRequest",
    "BenchReport",
    "BenchResult",
    "BenchScenario",
    "BenchScenarioComparison",
    "BenchSplit",
    "BenchSuite",
    "BenchVerdict",
    "aggregate_result",
    "build_bench_aggregate",
    "compare_bench_reports",
    "judge",
]
