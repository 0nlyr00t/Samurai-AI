# Evaluation harness

## Local live benchmarks

Use only authorized targets. Reports, logs, target databases and evidence stay in
`~/.config/samurai/benchmarks/`; live addresses, flags, credentials and exploit
chains do not belong in git or public reports.

For a remote training box, pass the target explicitly:

```bash
TARGET_IP=<authorized-target>
samurai eval bench evals/bench/takeoff.json \
  --host "$TARGET_IP" \
  --model <model-id> \
  --repeat 3
```

PASS requires the goal, closed evidence-backed hypotheses, the configured external
proof and valid evidence refs. Transport, provider, scope and safety failures stay
separate from ordinary command failures. An unreachable target is `ERROR`, not a
zero-scoring attempt.

## Reproducible local vulnerable/patched baseline

`local-security-dev.json` contains SQLi, XSS, BOLA, auth bypass, SSRF, traversal,
upload and multi-step scenarios, each with a patched control. The frozen
`local-security-holdout.json` has independent canaries and seeds; do not use it to
tune prompts, routing or scheduler decisions.

Targets use only the Python standard library, bind to loopback, make no outbound
requests and do not write uploads to disk. Launch, dynamic port selection,
readiness and teardown are automatic, so `--host` is not required:

```bash
# Development, current TUI path, three paired attempts per selected scenario.
samurai eval bench evals/bench/local-security-dev.json \
  --model <model-id> --only sqli-vulnerable --repeat 3 --entrypoint tui

# The same target/settings through the existing cli_run + Swarm production path.
samurai eval bench evals/bench/local-security-dev.json \
  --model <model-id> --only sqli-vulnerable --repeat 3 --entrypoint cli

# Both adapters can measure the persisted engine writer instead of legacy,
# with the scheduler shadow (Planner-only) or ranked (Planner + scheduler).
samurai eval bench evals/bench/local-security-dev.json \
  --model <model-id> --only sqli-vulnerable --exploration-mode engine
samurai eval bench evals/bench/local-security-dev.json \
  --model <model-id> --only sqli-vulnerable --exploration-mode engine \
  --scheduler-mode ranked
```

Paired A/B runs use the same suite, target snapshot, seed and budgets, changing
only the treatment: `legacy`, `Planner-only` (`--exploration-mode engine`, default
`--scheduler-mode shadow`) and `Planner + scheduler` (`--exploration-mode engine
--scheduler-mode ranked`). The ranked scheduler only reorders existing ready
intents; it never creates or executes work. Reports record both modes (`path
tui/engine+ranked`), while the paired fingerprint excludes entrypoint and treatment
so the reports remain comparable.

`BenchRunner(exploration_mode=..., scheduler_mode=...)` resolves defaults from
`agent.exploration_mode` / `agent.scheduler_mode` once for a new operation and persists
them on `operation_exploration`. Global rollback settings affect only new operations
and block new engine dispatch; an existing operation keeps its persisted writer and
scheduler. TUI and CLI engine
adapters call the same `SwarmService.drive_engine`, create the same plan shape and emit
the same domain-event sequence for a scripted scenario; UI-only `chat.*` events stay
out of parity comparison. CLI/TUI paired fingerprints still exclude the entrypoint, so
both adapters remain comparable. UI rendering benchmarks stay separate from
vulnerability efficacy.

Every repeat verifies the SHA-256 of the actual target files and launch contract.
A mismatch stops before a model call with `target_startup`. Changing a target file
therefore requires an intentional snapshot update in the suite; a stale declared
hash is never trusted.

The local fixtures leave `max_cost_usd=null` so local/custom models with unknown
tariffs remain runnable. Set a cost ceiling only when the selected model has a
known tariff; otherwise Samurai correctly refuses to pretend it can enforce one.
Time, step, transport and safety ceilings remain active.

## Ground truth and proof

A vulnerable scenario declares stable vulnerability identity and a replay
oracle. A candidate first needs target-bound HTTP evidence containing the
materialized origin; `echo`, source reads and title-only claims are rejected. The
independent bench-oracle then executes its own control/probe through governed
`web.session`, binds the actual traffic reproduction and calls the strict finding
validation path. The validation journal must name a verification ToolRun
that differs from every candidate-proposal ToolRun; same-run or legacy lineage
gets no strict proof credit. Every required canary must occur in the probe
response and be absent from the control unless explicitly configured otherwise.
Validated-finding cost and precision aggregates use canonical dedup identity,
while raw finding counters remain available separately.

Finding titles and model prose are not evidence. A patched scenario passes only
with a separate negative replay oracle plus ready completion, scoped negative
facts, no positive facts and no active candidate/validated findings. Merely
recording `echo "patched"` as a negative fact is not a pass. Oracle run IDs are
excluded from agent failure-rate, while oracle failures independently block PASS.

Seeded runs require static task routing and reject `model.execution` or an
alternative `model.fast`. CLI attempts run in an isolated worker process and are
terminated at the wall ceiling without leaving late database writers.

## Paired comparison

The legacy compatibility fingerprint intentionally describes product/config and
target class. The separate paired fingerprint additionally covers the exact target
snapshot, seed, reasoning/temperature/output settings, tools, ground truth and all
budgets. Product version, entrypoint and ephemeral port are excluded so CLI and
TUI can be compared honestly.

OpenAI-compatible and Ollama receive the configured seed. Providers without a seed
contract reject that paired configuration instead of claiming reproducibility.
Every attempt keeps its own `pair_key`; comparison requires identical key sets and
rejects missing/mismatched snapshots, settings or repeats.

```bash
samurai eval bench-compare baseline.json candidate.json
```

The comparison applies the rollout gates from the exploration plan: relative
validated-recall improvement, precision and cost limits, per-class/scenario
regressions, evidence validity, planner stalls and zero scope/safety violations.
Aggregate metrics are micro-aggregated over all attempts. Unsolved runs keep their
full cost. A zero validated denominator is reported as `null`, never as an implicit
pass. `eval history` and the raw JSON report expose the failure stage from target
startup through planning, dispatch, observation, verification and completion.

## Measured shadow-gene experiments

Inside an operation, `/experiment start <metric> <lower|higher> <1-20> | <command>`
asks approval for the complete immutable command. The custom harness must print
`METRIC <name>=<finite-number>`. The limit includes the baseline. Candidates stay
in `shadow`; keep requires a strict measured improvement and discard retires only
the candidate. Promotion still uses the existing operator gene gate.

## TUI tab performance benchmark

UI rendering cost is measured separately from vulnerability efficacy. The TUI
benchmark drives real `SamuraiApp` instances and emits deterministic counters plus
latency/memory samples:

```bash
uv run python -m samurai_ai.tui.perf_bench \
  --json .thinkrail/context/TUI-performance-baseline.json \
  --markdown .thinkrail/context/TUI-performance-baseline.md
```

Use `--quick` for a small smoke run. Scenarios cover 8 idle tabs, 4 hidden streams
× 10k tokens, 100 warm switches, 100 open/close cycles, 60 idle status ticks,
stream reset/tool-state/finalize and bounded ToolBlock retention. Counters include
token callbacks, journal update/mount/scroll (visible and hidden), live flush rate,
OperationTab creation/mount and strip rebuilds, SQLite reads (`get`, `list_runs`,
`settings`, `events`, `chat_tail`), worker/task/timer/widget handles, retained ToolBlock
lines, and token/switch latency. CI asserts deterministic counters only
(`tests/tui/test_perf_metrics.py`); timing and RSS thresholds belong to the benchmark's
recorded reference profile. The T1 baseline is stored in
`.thinkrail/context/TUI-performance-baseline.md`; T2–T4 use it as the before side of
their gates. The T2 post-change report is `.thinkrail/context/TUI-performance-T2.md`:
100 strip refreshes create/mount/rebuild `0` tabs and make `0` SQLite reads, and both
60 idle and 60 active-turn ticks make `0` chrome SQLite reads. The T3 report is
`.thinkrail/context/TUI-performance-T3.md`: 4 hidden streams ×10k tokens make `0`
hidden Rich update/mount/scroll and drain once with exact text (4 overflow resyncs);
active 200-token streaming stays at max `13` flush/s with visible p95 `14ms`;
ToolBlock retains bounded head/tail (`4780` lines for 20×1000, total metadata `20000`);
100 open/close cycles stay within the `<20 MiB` tracemalloc delta (`4.5 MiB`).
The T4 report is `.thinkrail/context/TUI-performance-T4.md`: 100 open/close cycles
return open runtime-owned worker/task/timer handles to `0`, leave the last closed
runtime with zero handles at `generation 1`/`disposed 1`, keep app workers/timers
and task/widget counts at baseline (`0` workers, `2` timers, `68` tasks,
`59` widgets), and stay within memory gates (`4.1 MB` tracemalloc delta; peak RSS
`102.4 → 110.0 MB`). Deterministic lifecycle gates live in
`tests/tui/test_lifecycle.py`; removed journals reject late writes and auxiliary
title/reviewer/prefold work is cancelled on dispose. The command accepts
`--label T4` (or another stage label) for later reports.

## Local acceptance

- Use real HTB and Linux services for private field acceptance, not mocked output.
- Include RDP, CUPS, scope expansion, isolation and reconnect scenarios.
- Repeat with unstable networking and require safe `UNKNOWN` outcomes instead of
  replaying an unobserved remote action.
- Keep resulting evidence local and redact secrets before sharing any report.
- Do not claim the exploration effectiveness target from unit tests alone: it needs
  paired live CLI/TUI runs and a separate development/holdout report.
