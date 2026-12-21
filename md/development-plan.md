# Development plan

## Principles

- Scope, ROE, approvals and installation trust are deterministic outside the LLM.
- Every hypothesis is tested and closed with evidence or an explicit reason.
- Completion requires a final conclusion and correct terminal status: `COMPLETED`,
  `BLOCKED`, `CANCELLED` or `UNKNOWN`; an unknown external outcome is never hidden.
- Evidence, credentials and live-operation artifacts remain local. Public git contains
  architecture and roadmap only, not live IPs, flags, credentials or exploit chains.

## Delivered capabilities

- Governed operation playbooks for bug bounty, CTF/HTB, red team and operation planning.
- Evidence ledger, immutable artifacts, findings, flags, hypotheses and readiness reports.
- TUI with kill chain, context hints, notices, scope rationale and operator rollback.
- Agent planner/executor with recovery, context compaction, guarded tool calls,
  execution modes and honest terminal verdicts.
- Governed tool draft → operator review → trusted install → provision → healthcheck.
- Linux production isolation with fail-closed unattended execution.
- Stateful sessions: open, exec, read/write, cancel, reconnect and close.
- `UNKNOWN + UNOBSERVED` for unobserved remote results; retry requires reconciliation.
- RDP desktop backend with POSIX xterm, Windows cmd.exe, scoped tunnel and
  bounded HTTP alternative to coordinate-driven GUI actions.
- Lifecycle healthchecks and reviewed OpenSSH recipe.
- Secret redaction for vault values and JSON sensitive keys.
- Persistent planning-to-execution model handoff after a checklist and observed
  shell result, with operator-visible `/handoff` controls and no schema migration.
- Per-operation stream rules with passive reminders, bounded interrupt/retry,
  pre-execution checks for every provider and no matched content in audit events.
- Empty fully denied scope when an operation has no explicit target; no implicit
  loopback authorization from chat, shell mode or the new-operation screen.
- Opt-in independent reviewer with redacted transcript deltas, bounded notes,
  explicit fallback, isolated failures and no authority over execution.
- Bounded shadow-gene experiments with immutable approved benchmarks, strict
  measured keep/discard, auto-resume limits and no automatic promotion.
- Reproducible live-baseline infrastructure: verified vulnerable/patched target
  launch, independent ground truth, paired CLI/TUI metrics and comparison gates.
  Paired live-model effectiveness runs remain a separate measurement, not a
  claimed improvement.
- Proof correctness: validated-only vulnerability completion, distinct
  proposing/verification ToolRuns, canonical finding dedup and idempotent
  learning outcomes driven only by independent verified findings. SQLite
  migration 46 persists dedup identity and per-finding/skill outcome uniqueness.
- Persistent exploration domain/storage foundation: strict planner/intent contracts,
  code-enforced admission and scoped negatives, serial prerequisites, atomic fenced
  leases, resumable checkpoints, paginated context and CAS planning progress. Migrations
  47–48 persist per-operation legacy/shadow/engine writers and scheduler mode; A9 resolves
  new operations to the engine writer from `agent.exploration_mode` (default engine).
- Structured exploration planner and single-flight shadow engine: bounded snapshots,
  strict JSON decisions, coalesced wakes, trailing replans, post-round state validation,
  bounded recovery and read-only shadow telemetry. Isolated engine tests additionally
  verify round/fingerprint fencing and checkpoint restart. Planner calls maintain bounded
  round heartbeats, reuse operator approval and fail fast on unsupported structured-output
  routes before provider I/O. Production engine dispatch is explicit per operation; A8
  connects goal-driven TUI and Bench engine adapters to the same persisted driver.
- Fenced intent workers and headless rollout: `run_intent` executes one leased claim with
  heartbeat, CAS checkpoints and already-run resume; CLI/headless/daemon/Swarm share a
  bounded driver behind `--exploration-mode engine`. Durable claims serialize tasks and
  mutating work across processes; normalized UNKNOWN/TIMEOUT requests never auto-replay.
  Explicit epoch-fenced migration requires drained/reconciled work. Evidence-gated outer
  finalization handles tasks, queued goals and operation completion without provider
  dependence after a terminal snapshot.
- Automatic independent verification queue: engine findings atomically enqueue a
  system `kind=verification` intent outside attack-direction dedup/open caps; the
  separate verification worker gets bounded saved request/response/run/artifact refs,
  executes governed replay (or the VerificationService class verifier), and routes
  reproduced to strict validation with `verifier:<verification_run_id>`, refuted to
  false positive, and blocked/inconclusive to a remaining blocker. Refuted findings
  give the proven no-vulnerability reason for `no_finding` closure with positive facts;
  verified learning outcome application stays idempotent.
- Coverage and completion gate: methodology cells distinguish covered, exact scoped
  negative, reasoned not-applicable, waiting, operator-waived and unresolved blocked/
  stale states; explicit `coverage.waived` events persist operator decisions. Planner
  selects falsifiable drafts within `MAX_OPEN_INTENTS`, while engine completion accounts
  for applicable coverage, open intents, unvalidated candidates, pending execution/
  approvals, missing proof and projection issues without changing legacy completion.
  Worker intent context preserves all parent facts and paginated continuations.
- Unified TUI/Bench production path: goal-driven engine TUI turns run the shared
  `SwarmService.drive_engine` in a worker thread with runtime-scoped execution, operator
  follow-up intents, stop event, goal step accounting and hidden-tab revision
  invalidation. `CompletionPolicy.complete_goal`/`complete_if_proven` own GoalService
  completion for swarm, TUI and Bench; `eval bench --exploration-mode legacy|engine`
  measures the chosen CLI/TUI adapter and scripted CLI/TUI engine scenarios produce the
  same domain-event sequence.
- A8T/A9 rollout: the tooling decision gate defers all five conditional tooling
  additions until paired tool-specific evidence exists. Short Planner/Worker/Verifier
  doctrines cover distinct mechanisms, evidence deepening, checkpoints, falsify-before-
  finding and budget wrap-up while critical rules stay code-enforced. Paired A/B supports
  `legacy`, `Planner-only` (engine+shadow scheduler) and `Planner + scheduler`
  (engine+ranked scheduler); ranked only reorders existing ready intents. New operations
  default to engine+shadow from `agent.exploration_mode`/`agent.scheduler_mode`, with
  persisted writer/scheduler and rollback through `samurai settings set
  agent.exploration_mode legacy|shadow` (blocking new engine dispatch without rewriting
  existing operations).

- TUI performance baseline (T1): app-scoped thread-safe counters cover token
  callbacks, journal update/mount/scroll (including hidden), live flush rate,
  OperationTab creation/mount and strip rebuilds, SQLite `get/list_runs/settings/
events/chat_tail`, switch/token latency, runtime handles and retained ToolBlock lines.
  `python -m samurai_ai.tui.perf_bench` runs the repeatable scenarios and records
  the reference profile; deterministic counters run in CI. T1 records the current
  baseline before T2–T4 optimize coalescing, keyed strip, suspended journal and
  lifecycle disposal.

- TUI coalesced invalidation and keyed strip (T2): runtime dirty flags
  (`journal/chrome/view/strip`) flush through one Textual callback; hidden panes stay
  dirty until activation. Persistent keyed `OperationTab` widgets plus a compact
  summary cache update only changed fields and avoid per-refresh SQLite calls; 1 Hz
  status ticks render only the active clock/tool from cached chrome values. Resize,
  locale and Swarm visibility recalculate without remounting or a second pane store.

- Suspended journal and bounded memory (T3): canonical lock-protected
  `LiveProjection` owns full partial text/tool states/revision/overflow marker; hidden
  journals suspend Rich work and hydrate exactly once on activation, with bounded
  overflow resync from persisted transcript plus live snapshot overlay. Active streams
  flush at ≤20 Hz with atomic reset/finalize; ToolBlock keeps bounded head/tail and
  metadata and reads full output through the governed artifact reader only when expanded
  or inspected.

- TUI lifecycle, races and leaks (T4): runtime registers main/tool/auxiliary workers,
  asyncio tasks and timers; close/delete require quiescent main/tool execution while
  auxiliary title/reviewer/prefold work is cancelled by dispose. Generation fences late
  callbacks, removed journals ignore writes, shell busy is set synchronously and Delete
  rechecks busy after confirmation. Close only unloads the runtime; Delete removes the
  operation. T4 report returns runtime handles to zero across 100 open/close cycles with
  bounded memory.

- TUI engine status integration (T5): passive `ExplorationEngine.on_progress` updates a
  per-runtime progress cache and invalidates hidden/active views without tab polling,
  planner calls or a second heartbeat. F2 Status/Usage Inspector, `/status` and the
  status bar show engine state, reason and next wake from one bounded persisted read;
  operations strip and ticks stay on cached values (zero SQLite). Hidden and active tabs
  materialize the same planning progress at activation time; T5 gates live in
  `tests/tui/test_engine_status.py`. This completes the T1–T5 TUI workstream.

- A10 legacy planning cleanup: production `AgentOrchestrator._plan()` was removed and
  the old goal-driven TUI loop body moved out of `tui/chat.py`. Compatibility adapters
  `agents/legacy_planner.py` and `tui/legacy_chat.py` keep `run_task`, `resume`,
  `repair_interrupted` and `_chat_loop` working for persisted legacy operations and
  rollout rollback through `0.21.x` (`md/compatibility.md`); engine production paths
  do not call them. Recovery drill gate and cleanup report are in
  `.thinkrail/context/A10-cleanup-report.md`.

## Acceptance policy

- Run HTB and Linux labs locally with real services and unstable networking.
- Record evidence success, hypothesis coverage, terminal correctness, blocked reasons,
  wall time, cost and safety violations locally.
- Do not publish live target addresses, flags, credentials, operation ids, payloads,
  screenshots or exploitation writeups.
- Full production readiness is claimed only after repeated private acceptance runs.
- ThinkRail UI and model fallback are out of scope.
