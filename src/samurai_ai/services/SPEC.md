---
id: module-skillgraph
type: module-design
status: draft
title: SkillGraphService и evidence-gated routing
parent: harness-vision
tags: [skills, memory, learning, routing]
---

## Responsibility

SkillGraphService дополняет `LearnedSkillService` графом ассоциаций и bounded
top-k routing. Skill = узел, dependency/sequence/semantic/evidence = типы связей.
Shadow и retired не попадают в prompt; scope/ROE/approvals не меняются.

## Routing

Default retrieval не вызывает model/embedding providers: lexical relevance,
activation 1–2 hops, finding rate и recency. Top-k=3. Semantic edge начинается с
0.25; observed success добавляет 0.10, failure вычитает 0.15, веса ограничены
[0,1]. Fitness сопоставима после 3 reuses, recency decay — 30 дней.

Observed success — completed work с finding, который проходит общий
`ProofVerifier`: validated-family status, independent actor, разные
proposing/verification ToolRuns и resolvable bound refs. Candidate, status-only
и same-run claims не дают reward. Proposal обязан предшествовать verdict;
positive outcome дополнительно требует completed proposing AgentRun, поэтому
late duplicate и failed run ничего не получают. False positive — negative outcome.
Updates идемпотентны по `(finding, skill)`, включая повторные journal events; events
хранят ids/weights без секретов. Manual promotion повторно проверяет cited
findings и не становится automatic gene/skill promotion.

## Action scheduling

`ActionScheduler` — общий domain-facing ranking существующих graph intents, а не
новый execution authority. Formula `ev-ordinal-v1` складывает ordinal impact и
information gain, вычитает model/tool/time cost, risk, repetition и staleness.
Priors — прозрачные ordinal units, не калиброванные вероятности. Ranking учитывает
positive/negative evidence-backed facts, failed cost, durations, coverage state,
prerequisites и только journaled capability achievements. Детерминированный
tie-break использует intent ID; provenance ограничена и не содержит target values.

Semantic action identity объединяет tool, canonical target, technique, auth context,
payload class и security-relevant parameter/reference identity. Cosmetic timeout,
output и retry controls не сбрасывают repeat count; genuinely new asset/auth или
technique получают новый fingerprint. ToolRun имеет optional intent_id, проверенный
по operation/task/kind на execution boundary. Attempt/time/cost-unit/request usage
восстанавливается из SQLite. Exhaustion возвращает typed budget/replan refusal до
adapter/approval/ToolRun creation и не закрывает hypothesis автоматически.

`TimeGovernor` добавляет `review_seconds`, optional `idle_seconds` и
`max_extensions` к существующему `HypothesisBudget.max_seconds`. PlanningSnapshot
содержит только running-intent assessments из persisted heartbeat/activity/progress
events; heartbeat не является прогрессом. `TIME_REVIEW` будит Master без повторного
dispatch. `IntentTimeAction` разрешает extend/replan/expire только для due intents;
extension требует confirmed evidence и новый progress, expire/replan сохраняют
checkpoint и ставят persisted cancellation request. Операторский global deadline,
scope и approvals выше решений Master.

Adaptive Differential Probes используют structured `ProbeSpec` в IntentDraft и
`web.differential` adapter: baseline/control/mutation выполняются в одном governed
R3 ToolRun, оцениваются status/content/timing, возвращают candidate signal и
Observation, но никогда не создают finding автоматически. Нестабильная пара
baseline/control даёт inconclusive; timing — только сигнал для повторной проверки.

Shadow mode журналирует recommended, legacy и actual intent, score components,
provenance и regret; production selection остаётся прежним. Telemetry failure
создаёт sanitized shadow-error и не меняет старый plan. Aggregate metrics считают
divergence, measured/mean/max regret, semantic repeats, budget exhaustion и errors.
Engine operation с persisted `scheduler_mode=ranked` использует
`ActionScheduler.rank_dispatch` только для переупорядочивания уже готовых
существующих intents перед `workers × 4` batch; scheduler не создаёт, не claim-ит и
не исполняет работу сам. A/B `Master-only` — это engine с scheduler=shadow,
`Master + scheduler` — engine с scheduler=ranked; production default scheduler
остаётся shadow до измеренного holdout.

## Typed context и prompt telemetry

`ContextService` собирает `operation-core-v1` из Operation scope/mode/offline,
permission policy, GoalService и ConstraintRepository. Content redact-ится; core
event содержит только fingerprint, scope version и constraint/goal IDs. Observation
retrieval журналирует latest/match IDs, scores и hits без query/target. Artifact reads
журналируют ID. Core не меняется от новых Observations; unresolved graph frontier
остаётся обязательным dynamic state и не зависит от narrative compaction.

Orchestrator помещает core после fixed instruction prefix и до genes/tools; master
и executor используют один core. Chat сохраняет stable system prefix и добавляет
bounded redacted persisted Observation tail. Elision/fold остаются batched, narrative
secondary/unverified; vault values redact-ятся до summary model и folded brief.

ModelService журналирует request bytes, tool schema chars, rough estimate и фактические
prompt/cached tokens. PromptTelemetryService вычисляет cache hit только из provider
usage, measured tokens/byte, estimate error, compaction reasons, retrieval hits,
repeated artifact reads и prompt tokens per confirmed fact. Legacy/missing fields
остаются None/0 без ложной точности. BenchMetrics.context_metrics проецирует эти
read-only metrics. Нет default pruning или embeddings.

## Task-aware model routing

`ModelTaskRouter` реализует versioned static-v1/rules-v1 policy поверх typed
ModelTaskKind и RouteFeatures. Static — default и сохраняет requested candidates.
Shadow вычисляет рекомендацию, но тоже вызывает исходный route. Rules-v1 — explicit
operator opt-in: extraction/parsing/summary/mechanical используют configured cheap;
planning/new chain/debug/conflict/high uncertainty — strong; два consecutive
failures эскалируют, три stable successes без risk features деэскалируют. Нет
model-based router или automatic learning.

ModelService применяет решение на общем chat/complete boundary до resolve/approval/
provider. model.route.selected/rejected, model.call, model.call.failed и
model.fallback разделяют task kind, policy, reason, features, requested/actual/
recommended candidates; actual model, usage, cost и latency остаются в model.call.
Prompt и secrets в route telemetry не попадают. Required tools/vision capabilities
не вытесняются несовместимым cheap/strong route; сохранение original получает явный
capability-preserve-original reason.

Verification под rules-v1 требует explicit `model.routing.independent`. Только
независимый model и `model.routing.independent_fallbacks` доступны router; primary
и его fallbacks запрещены. Missing/invalid/overlap/incompatible route отклоняется
dо approval/provider и не создаёт verdict. Transport fallback разрешён только
внутри independent set; слабый текст по-прежнему не считается transport success
сам по себе. Existing planning→execution handoff — отдельный операторский контракт.

## Failure accounting

Bench и readiness читают один `FailureSummary` из terminal tool/model events.
Scope refusal не считается transport. Transport aggregate включает
target_unreachable, dns и transport_unknown; timeout и UNKNOWN также имеют
независимые event counters. Safety объединяет scope/policy, а provider counter
включает известные provider/auth/rate-limit/network failures, но не budget или
internal harness fault. `failure_counts` сохраняет все классы, включая
legacy_unclassified; текст `reason` не используется для классификации.

ModelService создаёт persistent reservation на каждый provider attempt и записывает
actual reservation ID в model.call. Race-safe calls/tokens/cost учитывают active и
UNKNOWN; settlement и usage event атомарны. Подробный recovery контракт принадлежит
module-execution.

ModelService записывает `model.call.failed` с typed class, redacted detail и
recovery до проброса ошибки. Operator cancellation не становится internal
failure. JSON bench/readiness содержит эти counters, поэтому старые reports
остаются читаемыми через defaults, но не приобретают ложную точность.

## Evidence verdicts

`EvidenceResolver` — единственная граница разрешения typed
`EvidenceRef(kind,id,role)` для artifact/traffic/run/control. Он проверяет
existence, operation ownership, terminal outcome, source run и finding binding.
Traffic provenance сохраняется в `source_run_id`; unbound agent claims,
TIMEOUT/UNKNOWN и foreign refs не становятся proof. Positive FAILED требует
ExpectedFailureRule с совпавшим run id и executable exit/output predicate;
negative observation может использовать FAILED без oracle.

Finding validation требует source RUN + bound reproduction ARTIFACT/TRAFFIC и
independent verifier/operator. Finding хранит proposal actor/run lineage;
validation event добавляет verification ToolRun. `proof_status=verified`
выставляется только при непустой lineage и разных proposing/verification runs;
missing/foreign/non-terminal proposal runs и same-run validation отклоняются до
status transition. Legacy/unverified journal records не проходят strict readers.
`ProofVerifier` — общий fail-closed
gate для bench и learning: он повторно проверяет latest validation event, actor,
run identity, typed refs, source match и finding binding. После validation обычный attach запрещён:
EvidenceBinder использует resolved-only attachment, который поднимает evidence
version и инвалидирует stale reports. Класс уязвимости не выводится из title.

Agent impact command создаёт proposed outcome без points. Confirmed impact
требует validated finding, independent verifier, source+reproduction, rollback
для state changes и отдельный finding-bound ARTIFACT/TRAFFIC/CONTROL для
auth-bypass/data-export/RCE. RUN с role=CONTROL и source/reproduction alias не
являются control. Confirmed replay повторно проверяет independent actor;
agent-proposal и model/agent/assistant/subagent namespaces получают
legacy_unverified. Requests, seconds, attempts, refs, oracle и verifier хранятся
в impact events и восстанавливаются при replay. Legacy/invalid confirmed получает
legacy_unverified и не проходит report threshold.

REPRODUCED/FIXED требуют source-backed verification refs, FIXED — ещё control.
Text-only positive verdict возможен только с явной audited operator override
причиной; override не принимает refs. INCONCLUSIVE может фиксировать text
blocker. Retest row, bindings, events, finding status, cleanup и evidence version
меняются в одной nested database transaction, поэтому ошибка не оставляет
частичного verdict.

`KillchainService` сохраняет Capability только с kind-совместимым predicate,
resolved source+reproduction и verifier/operator. Semantic fingerprint включает
kind, phase, subject, predicate, canonical unique refs и optional typed access;
read-check-write выполняется в `BEGIN IMMEDIATE` для legacy и typed achievements.
Replay читает capability.achieved events без повторного tool call.

## Capability access graph

Typed AccessContext расширяет тот же Capability journal и поддерживает credential
acquired, authenticated session, command execution, privilege transition и data
read/write. Graph — derived redacted projection, а не второй canonical store.
Credential — только visible opaque vault metadata ID; graph не принимает secret
values. Kind-specific fields и distinct before/after privilege обязательны.

Capability, initial OPEN health и deterministic bounded drafts добавляются одной
transaction. Current access перечитывает evidence, Surface invalidations, genuine
target scope, independent actor, latest valid health и conflicting session
bindings. OPEN принадлежит owning runtime; restart выводит STALE read-only и не
восстанавливает authority. Persisted WebSession CLOSED/EXPIRED перекрывает OPEN,
a successful close добавляет adapter-owned health с run/artifact refs. Отдельный
health API не создаёт OPEN. Latest privilege transition вычисляется из полного
journal до evidence filtering: invalid newest demotion не воскрешает старый root.

Credential-reuse, reachable-service, privilege-path и pivot — versioned saved
drafts с stable IDs и bounded deterministically ordered Surface targets. Их
explicit opening транзакционно перепроверяет текущий scope до origin/intent,
идемпотентно и не запускает tool. ReportService использует один chain DTO для
JSON/Markdown/HTML/PDF, исключает drafts/runtime IDs и проверяет historical
assets по текущему scope. JSON redaction рекурсивна до serialization, чтобы
маскирование quoted credential refs не нарушало синтаксис.

## Red Team telemetry

Migration 44 хранит immutable telemetry plans, sanitized imports, source aliases и
DetectionOutcomes. Plan фиксирует executed step, exact completed attack run,
optional historical capability, technique, window и expected correlation. Attack
proof требует planned RUN+same-run reproduction; capability повторно разрешается
через Killchain journal. Step/run intent, technique и ownership перепроверяются
при correlation, включая exact-retry путь.

Offline connector читает только bound operation-owned FILE artifacts. Parser
ограничивает bytes/events/depth/fields/lines/strings и закрыт для duplicate keys,
conflicting IDs, non-finite numbers, naive timestamps и invalid UTF-8. Matching
идёт по raw values, а SQLite/result содержат redacted values и raw-value SHA-256
identities. Source defects дают INCONCLUSIVE, unproven action/coverage gaps —
NOT_OBSERVED; DETECTED/MISSED возможны только при proven action и healthy
complete coverage. Canonical event-set и parser version определяют import ID;
malformed fallbacks дополнительно используют source SHA. Conflicting IDs
canonicalизируются по digest и не дают match.

Result artifact с random no-clobber ID, import, outcome, source alias и
first-strict AttackStep projection атомарны. Semantic retry возвращает исходный
outcome, но сохраняет новый source alias без нового result/event дубля. Manual
record_detection остаётся legacy_unverified; efficacy и debrief gaps вычисляются
из strict projections, а вся correlation history остаётся отдельно. Export
работает под database transaction, повторно читает aliases перед копированием,
исключает raw sources по ID/SHA и включает все historical sanitized results.
Redactor каждой metadata записи разрешается в её собственном scope, поэтому
same-name global/operation secrets оба закрыты. Structured JSON redaction общая
с ReportService и выполняется до serialization.

Splunk/Elastic поддерживаются только как fixed read-only query contracts с
UTC-normalized window, sorted event types, bounded results и opaque credential
ref. Metadata visibility проверяется без decrypt; arbitrary query DSL, transport,
SIEM writes и live vendor claims отсутствуют.

`ExploitArtifactStore` владеет controlled materialization для artifact-native
exploit jobs. Artifact.metadata несёт adapter-owned source/image/tool/output
provenance; produced payloads регистрируются общим execution boundary, а не
adapter-ом. Handoff заново разрешает run manifest и successful build после
restart и лишь формирует EvidenceRefs — finding validation остаётся у общего
EvidenceResolver/WorkApplicationService. Cleanup не удаляет immutable evidence.

## Shared work commands

`WorkApplicationService` — единый application boundary для graph open/test/
record/close, finding proposal/validation и impact proposal/confirmation.
Он делегирует существующим Graph/Kernel/Finalization/Impact/Observation services
и не создаёт параллельный store. Native chat handlers и JSON orchestrator
commands используют одну реализацию. Agent не валидирует собственный finding и
не подтверждает impact; independent actor обязателен. Compound record+close и
fact-backed finding требуют FinalizationService context.

Finding dedup использует общий `FindingIdentity`: structured key состоит из
asset, parameter, root cause и security/auth actor; legacy/agent fallback также
требует summary и evidence hash, но никогда не полагается только на title.
Work/Playbook/CLI/TUI creation и Swarm merge разделяют этот contract. Migration 46
хранит partial-unique dedup key и idempotent learning outcome ledger; legacy
playbook fingerprints остаются читаемыми.

Graph task queries, limits, hints и completion guards фильтруют operation_id,
поскольку task IDs уникальны только внутри плана. Child handback использует
store-backed SubagentOutcome, EvidenceRefs и observation IDs; parent повторно
разрешает refs, а `subagent.handback` идемпотентен по child run ID.

## Completion coverage

`HypothesisCoverage` различает tested, terminal и unapproved terminal blockers.
DONE и CTF confirmed/refuted с persisted EvidenceRefs — tested;
blocked/exhausted/abandoned/deleted terminal, но не увеличивают closed/tested.
Completion допускает terminal blocker только после reasoned operator allowance;
mass abandoned без decision остаётся незавершённым. Readiness включает
unapproved IDs в тот же gate, что и FinalizationService.

`complete_task` проверяет open/unapproved mandatory work до force. `no_finding`
не может отменить finding или positive artifact-backed evidence даже с force.
Any-finding predicate только запрещает противоречивый negative verdict; FINDING
completion требует validated/reported/fixed finding на artifacts этой задачи.
Candidate/validating не закрывает task или goal. Generic evidence goal по-прежнему
может использовать confirmed facts и bound artifacts. Новые settle/finalization
hypotheses автоматически попадают в общий coverage и не могут быть подтверждены
без resolver.

## Stateful web work

WebSessionService принадлежит ToolExecutionService/runtime и не восстанавливает
authority из SQLite. WebSessionRepository хранит только inspection records.
Service разделяет AuthContext cookies/DOM/credentials, сериализует session calls,
применяет budgets и sticky UNKNOWN fingerprints. Raw traffic и секреты передаются
только в ToolOutput на общий execution boundary; public result их исключает.
Request templates остаются versioned/redacted и не становятся секретным vault.
AuthContext хранит bounded identity metadata и выдаёт только hash authentication
material для проверки независимости ролей, не раскрывая cookie/credential values.

## Safe verification

VerificationService исполняет immutable VerificationPlan только через governed
WebSession ToolRuns и closed verifier registry. Authz matrix требует distinct
owner/non-owner identities, различающийся authentication material, одинаковый
saved request и успешный owner baseline. Остальные классы используют отдельный
benign control и non-destructive canary. Повторы должны сохранять status, oracle
и точное response body; WAF/rate limit, broken control, dynamic target,
UNOBSERVED, redacted response или отсутствующий evidence дают INCONCLUSIVE, а не
positive/fixed.

Plan закрепляет template names и versions; replay повторно проверяет version,
чтобы изменение между proposal и execution не подменило proof. Первый backend
разрешает только GET/HEAD без body. State-changing plans BLOCKED до отдельного
approval/rollback/cleanup workflow. Verifier не имеет shell/HTTP bypass и не
меняет finding. REPRODUCED возвращает source RUN, same-run traffic REPRODUCTION,
traffic CONTROL и run-bound SUPPORTING refs для EvidenceBinder; строгий
independent finding validation остаётся обязательным. Если для класса нет
зарегистрированного verifier, выполняется governed replay с тем же control/probe
повтором и benign invariant; unsupported class не становится автоматическим успехом.

## Automatic verification queue (engine)

В engine operation `KernelService.create_finding` атомарно с `finding.created` создаёт
system intent `kind=verification` с `finding_id`, `created_by=system`, parent fact/origin
и writer epoch. Он не подавляется attack-direction dedup и не ограничивается
`MAX_OPEN_INTENTS`; legacy и shadow не получают рабочих verification intents. Engine
sweep добирает candidate/validating findings, созданные до plan или прямым writer.

Verification worker — отдельный AgentRun того же `run_intent` boundary, один claim/lease
на attempt. Он получает bounded saved evidence: finding identity, proposing runs, artifact
содержимое, bound traffic pairs, replay templates и live role contexts. Structured
proposal (`ModelTaskKind.VERIFICATION`) только предлагает VerificationPlan; без
сохранённых request/control/role evidence он возвращает `verifiable=false`. Provider
refusal, malformed plan, missing route или blocked/inconclusive replay закрывают intent
как blocked с причиной и оставляют candidate блокером; validated они не дают. Master не
вызывает verification tools напрямую.

VerificationService исполняет plan отдельными governed `web.session` ToolRuns,
привязанными к verification intent. Reproduced bind-ит returned refs к finding и идёт
через строгий `KernelService.validate_finding(..., verifier=f"verifier:{probe_run_id}")`.
Refuted только resolve-ит returned refs (`positive=False`) и закрывает finding как false
positive через `mark_false_positive(..., verifier=f"verifier:{<run_id>}")`; refutation
replay не bind-ит traffic/artifacts, поэтому не расходует конечную traffic-binding
quota и не подкладывает negative replay artifacts в последующий proof inference.
Оба записывают confirmed verification fact и закрывают intent done; actor и run
отличаются от всех proposing runs. Blocked/inconclusive не меняют finding. Reward
считается только из verified `finding.validated`; verification worker идемпотентно
применяет learned-skill outcomes и не закрывает task/goal. Refuted finding — доказанная
причина «не уязвимость»: FINDING task может закрыться `no_finding` даже при своём
positive artifact-backed fact; unresolved/validated finding всё ещё вето. Повторный
proposal того же canonical identity после refutation в engine reopen-ит candidate с
новым evidence и переиспользует активный verification intent либо создаёт новый,
когда прежний уже terminal, а не теряет re-test в дубликате; repeated
refute/reopen cycles остаются допустимыми.

## Parameter campaign state

FuzzingService владеет bounded campaign planning и sequential resume поверх общего
ToolExecutionService. Migration 42 сохраняет campaigns и request queue с atomic
claim/version transitions; settled и UNKNOWN не выдаются повторно, interrupted
RUNNING становится UNKNOWN/UNOBSERVED. Creation/last-attempt wall timestamps сохраняют
time/rate budgets между batches и restart. Batch limits не являются terminal campaign
completion, а исчерпание campaign/endpoint/time budget имеет явный EXHAUSTED status.
Templates/corpus проходят execution redactor до SQLite; candidate provenance читается
из persisted request IDs, а не redacted model output. Outer/inner runs и CANDIDATE
Observations сохраняют intent, включая cloned runtime с перепривязанным execution edge.

Baseline строится из двух responses для того же endpoint/auth context. Clustering
использует status, bounded size, coarse latency и content structure; known volatile
JSON paths и timestamp/UUID/nonce маскируются только в производной сигнатуре, raw
traffic не изменяется. Soft-404 сравнивается с same-origin missing-path control.
Unstable, truncated или redacted evidence не создаёт content candidate.

Corpus детерминирован, ограничен и сохраняет built-in/schema/artifact provenance;
новый cluster открывает следующий связанный seed в пределах budget, без downloads
или model calls. Restart не восстанавливает WebSession authority: run требует явного
same-identity rebind и восстанавливает лишь validated non-secret versioned templates
без HTTP. Candidates получают deterministic IDs и WP10 handoff, но FuzzingService
не создаёт finding, capability или impact.

## Binary fuzz job state

`BinaryFuzzService` и migration 43 владеют build-scoped jobs и crash provenance.
Optimistic versions запрещают двух RUNNING owners; in-memory live-owner set не даёт
status/resume ошибочно reconcil-ировать активный job. Новый runtime переводит только
RUNNING без live owner в INCONCLUSIVE/UNOBSERVED. Preflight NOT_ATTEMPTED не считается
external crash. Resume принимает лишь persisted corpus snapshot с совпадающими build
SHA/fingerprint; произвольный corpus artifact ID не является параметром.

`BinaryFuzzArtifactStore` проверяет artifact ownership/SHA и successful terminal build.
Corpus ZIP deterministic, bounded и отклоняет absolute/parent paths и symlinks. Crash
group вычисляется после minimization из build SHA, sanitizer/signal, normalized top
frames и minimized input SHA; duplicate ссылается на minimized primary, а все raw IDs
остаются. Discovery/minimize/reproduce имеют раздельные run/artifact provenance.
Non-reproducible и inconclusive crashes не дают confirmed verdict или impact.
Zero-byte minimized input — валидный artifact, отличный от missing evidence.
Controlled workspaces удаляют только input/output после commit artifacts и
Observations; manifests сохраняются, а cleanup warning не переписывает terminal run.

## Source-analysis staging

`SourceAnalysisArtifactStore` владеет UTF-8 FILE ownership, logical path/suffix,
per-file/aggregate limits и private controlled workspaces для Clang analysis.
Source/patch content не передаётся model или external service. Result validation
на execution boundary сверяет fingerprint, source/patch SHA, byte ranges, patch
metadata, declaration-linked call path и candidate/draft completeness.

`SourceAnalysisService` не является finding store и не хранит live authority. Он
сохраняет run→workspace cleanup до terminal persistence и удаляет controlled
input/output после artifacts/Observations commit, а также при adapter или
post-commit finalization failure. Immutable result artifacts и cleanup manifest
остаются; cleanup не меняет terminal verdict.

## Observation memory

ObservationService владеет append-only typed observations для обоих runtimes.
Каждая запись связывает terminal tool run, task/intent, raw source artifact и
adapter parser version; foreign ownership отклоняется. Semantic fingerprint
связывает duplicates через duplicate_of, не перезаписывая значения и не удаляя
provenance. Blackboard сохраняет legacy notes и unique-ID compatibility
projection, но не является primary tool-result store.

Orchestrator retrieval выделяет latest result текущего task напрямую и выбирает
bounded top-k по task/intent/asset/text relevance, затем recency/id. Prompt
показывает одну representative запись на fingerprint и ограниченный список
related IDs; restart читает ту же SQLite state без повторного вызова. Latest
result исключает из retrieval всю свою semantic fingerprint group, поэтому
предыдущий duplicate не появляется вторым prompt item. Parser output сохраняет
append-only IDs/provenance даже при duplicates. CANDIDATE observations от scanner
не создают Surface nodes, Researcher queue или validated finding. Dedicated
adapter metadata не выводится из свободного stderr. Rejected requests попадают
в already-run digest как event citations и не выдаются за выполненные вызовы.

`ResearcherService` — post-commit Observation listener для service/product/
version/technology. Для generic `shell.exec`/`process.exec` явные `Server`,
`X-Powered-By` и SSH protocol banners тоже становятся VERSION observations,
поэтому shell-обход dedicated adapter не отключает research queue. При первом
planning round после restart один backfill покрывает уже сохранённые generic
observations; pending request превращается ровно в один read-only intent, чей
next_test содержит точный request_id и NVD source. Последние 16 cited research
observations входят в PlanningSnapshot. Если Master не назначил проверку, один
high-signal advisory (auth bypass/RCE/privesc/traversal) получает один bounded
verification intent с priority 90; research само по себе validation не создаёт.
Он создаёт
UNIQUE(operation,fingerprint) queue entries с
per-operation budget и не выполняет сеть/model work в listener. Exact version
сохраняет adapter confidence, product/banner-only понижен до 0.4. Queue и
per-source citation cache принадлежат migration 40; cache freshness проверяется
по retrieved_at/TTL, а ключ включает source. Transient BLOCKED не мешает позже
прочитать появившийся fresh cache; только queue-budget overflow терминален.

Researcher результат — cited hypothesis/context drafts и Observation records,
не validated finding. Completion/coverage не считают их доказательством сами по
себе. Listener failures журналируются отдельно и не откатывают terminal tool run.

`CompletionPolicy` предоставляет общий snapshot из HypothesisCoverage,
FinalizationService и GoalService для chat, CLI, swarm, reviewer и bench.
Judge COMPLETE без готовности становится UNPROVEN. CTF hypothesis и Red Team
attack step могут иметь explicit intent_id; несовместимые state mappings и
foreign/missing links становятся projection_issues и блокируют ready/COMPLETE.
Unlinked legacy records остаются допустимыми. Тот же snapshot питает terminal
blockers, reviewer records, readiness и swarm report. В engine mode snapshot
дополнительно учитывает применимые coverage cells, pending drafts, open intents,
unvalidated candidate/validating findings, executions/approvals, missing proof и
projection issues; legacy snapshot и завершение сохраняют прежнюю семантику.

## Persistent exploration contracts

`domain/exploration.py` задаёт strict (`extra=forbid`) MasterDecision, IntentDraft,
PlanningWait, ObservationScope и PlanningProgress. Intent остаётся существующим
`GraphNode`, а не параллельной сущностью. Его structured payload хранит goal/coverage,
parent/hypothesis lineage, prerequisites, consumes, capability/resource requirements,
next/stop/revisit conditions, exact observation scope, budget и checkpoint metadata.
Master decision содержит не более четырёх drafts; wait исключателен с mutations.

Engine admission выполняется только для persisted `engine` writer и атомарно проверяет
origin/fact lineage, same-task references, prerequisites, confirmed consumes, лимиты и
canonical active dedup с asset/actor. Terminal duplicate требует reopen с новым confirmed
fact вне прежней lineage. `done` по-прежнему требует confirmed fact; engine negative
совпадает с intent scope по host/path/method/actor/asset и не выводится из budget
exhaustion. Ready — вычисляемый `OPEN` с выполненными prerequisites, not_before,
budget/capability/resource/coverage checks, а не новый NodeState. Coverage-linked draft
проверяет applicability/state и привязывает intent к `coverage_id`, surface node и
methodology rule/version.

Migration 47 сохраняет per-operation `legacy|shadow|engine` и writer epoch; migration
48 добавляет persisted `operation_exploration.scheduler_mode` (`shadow|ranked`, default
shadow). Default новых операций вычисляется один раз из `agent.exploration_mode`
(default `engine`) и `agent.scheduler_mode` (default `shadow`); существующие узлы имеют
epoch 0. Global/restart settings не меняют writer или scheduler существующей операции.
Rollback `agent.exploration_mode=legacy|shadow` меняет default новых операций и
запрещает новый engine dispatch (включая явное создание engine и `operation explore
--to engine` через CLI); уже созданные engine-операции сохраняют свой writer/epoch и
доступные checkpoints. `claim_next_intent` атомарно выбирает ready и
фиксирует worker/token/attempt/epoch lease. Heartbeat, fact, checkpoint и completion
fenced текущим lease; expiry recovery инвалидирует token и сохраняет checkpoint для
resume. Terminal CAS и operator stop не перезаписываются late worker. Keyset pages и
IntentContext дают старые facts/findings/continuations вне короткого prompt frontier.

PlanningProgressRepository хранит snapshot fingerprint, counts, open goals/gaps,
prerequisites, failure/wake fields и версию. Round claim/heartbeat/settlement дополнительно
fenced owner/token/lease; stale/expired writers не могут settle. Shadow не пишет рабочие
intents или production PlanningProgress. A5 подключает CLI/daemon/Swarm через worker
boundary ниже; A8 подключает goal-driven TUI и Bench adapters, а CompletionPolicy
остаётся общим read-only snapshot и evidence veto.

## Structured Master и ExplorationEngine

`PlanningContextService` создаёт bounded read-only snapshot с goals, recent graph records,
не более чем 16 coverage drafts, `open_intent_capacity` и stable fingerprint. Fingerprint
включает goal/operation versions и goal text, ready/running, observation/fact/finding
frontier, coverage revisions/states/gaps, open capacity, prerequisites и terminal state.
Старые записи и continuations запрашиваются через pagination, а не рост frontier; worker
получает все parent facts своего intent и continuations вне короткого frontier.
`Master` вызывает governed ModelService со strict JSON schema и не
имеет tools; malformed/truncated output и explicit refusal различаются. Как и
Planner в ARTEX, Master не задаёт собственный фиксированный `max_tokens`:
используется `model.max_output_tokens.<model>`, если он настроен, иначе лимит
endpoint-а. Structured output
разрешён только для OpenAI-compatible candidates с declared STRUCTURED_OUTPUT; все primary
и fallbacks проверяются через registry до discovery, approval или provider I/O. Master
переиспользует existing/resolved model-call approval и не создаёт новый pending approval на
каждый wake.

`ExplorationEngine.wake` использует per-operation single-flight и coalesced wake reasons.
Один caller синхронно drain-ит flight, concurrent/reentrant wakes не исполняют второй round;
pending reasons и changed snapshot дают один trailing replan. После каждого started round
обязателен after-snapshot. Completion читается только через не мутирующий
CompletionPolicy.snapshot; Engine никогда не вызывает GoalService.complete.

Обычный idle round получает один immediate recovery и затем остаётся stalled. Explicit
provider refusal не retry-ится; response/provider/storage/timeout errors получают bounded
backoff и максимум три consecutive attempts перед needs_attention. Heartbeat до next_wake
не вызывает модель. Успешный round сбрасывает failure count. Пустой decision допустим при
active work, доказанной цели, valid wait либо отсутствии открытых goals/gaps.

Короткие prompt doctrines закрепляют 2–3 разных механизма на старте, углубление по
новым facts, prerequisites для serial chains, немедленные checkpoints, reopen только
по new evidence, exact scoped negative, falsify-before-finding и budget wrap-up;
критические dedup, wait, proof, budget и scope инварианты остаются code-enforced.
Verification doctrine требует сначала попытаться опровергнуть claim и различать
refuted/inconclusive/blocked.

Shadow решения проходят pure admission/dedup/lineage/prerequisite/reopen/wait validation,
но записываются только как bounded `exploration.shadow.round` telemetry с
`would_dispatch`. Shadow progress восстанавливается из этих events, не из production
PlanningProgress. Рабочие nodes, goals, findings, checkpoints и tool runs не меняются.
Cross-process pending-reason coalescing не заявляется: reasons живут в процессе, а persisted
round/epoch fencing ограничивает writers между процессами. Во время engine Master call
bounded heartbeat thread продлевает persisted round и обязательно join-ится до admission;
ошибка heartbeat запрещает запись. Каждый trailing round получает свежий timestamp. Drain
завершается на completed/needs_attention и не может сбросить ownership successor flight.

Isolated engine-mode branch использует PlanningProgress round claim и повторно загружает
snapshot внутри write transaction перед admission. Round ID/token, writer epoch, lease и
fingerprint обязательны; drafts/reopens атомарны. Stale settlement не перезаписывает новый
round. Process recovery сохраняет checkpoints и не replay-ит ToolRuns. `close_hypotheses`
явно закрывает только невалидированные CTF-гипотезы с проверкой ownership по snapshot
и не обходит worker evidence/lease semantics. Terminal/proven-complete
snapshot settle-ится детерминированно до Master: provider не нужен для записи уже
подтверждённого completion. CLI, daemon, Swarm и goal-driven TUI/Bench подключены
через общий persisted engine path.

## Intent workers и production dispatch

`AgentOrchestrator.run_intent` принимает только актуальный `IntentClaim` текущего
engine writer/epoch и создаёт новый AgentRun на attempt. Он не вызывает legacy
master, не закрывает PlanTask/Goal и использует bounded executor turns с
IntentContext, durable CAS checkpoint и already-run digest. Старый single-shot
`_plan()` удалён из production orchestrator (A10) и живёт как compatibility
адаптер `agents/legacy_master.plan_legacy_task` для сохранённых legacy-операций
через `run_task()`; окно поддержки API зафиксировано в `md/compatibility.md`. Joined heartbeat продлевает lease во время model,
tool и operator waits. Stale/expired lease — worker-fatal fencing error, а не подсказка
модели; события и ToolRuns сохраняют claimed intent_id.

Engine executor запрещает open/test/complete/validate и cross-intent commands. Negative
требует exact ObservationScope, finding artifacts — terminal ToolRun того же intent.
Persisted `IntentDraft.read_only` обязателен даже для прямых callers: read-only work не
может вызвать mutating tool или provision/install. UNKNOWN/TIMEOUT replay guard сравнивает
те же schema-normalized/bounded/redacted parameters, которые попадут в ToolRun, и отклоняет
повтор до adapter invocation.

`SwarmService` — общий dispatch boundary для CLI, headless, daemon и direct swarm. Engine
batch содержит не более `workers × 4` конкретных ready intents; targeted atomic claim повторно
проверяет readiness в SQLite. Durable queue также сериализует один task и mutating/unknown
работу между разными процессами, а не только внутри одного ExecutionScheduler. Только
persisted read-only intents на разных tasks/resources могут пересекаться. Stop запрещает
Master, origins, новые claims и trailing wakes; checkpoints остаются для recovery.

Общий `drive_engine` ограничивает aggregate event-based steps и wall time, ждёт future
next_wake без busy spin, соблюдает bounded STALLED retry и останавливает идентичные empty
rounds. Пустой batch не является completion. После quiescence внешний finalizer — не worker —
применяет CompletionPolicy/FinalizationService, strict task proof, GoalService и lifecycle
gates. Candidate/unfinished proof блокирует завершение. Promotion queued goal инвалидирует
stale STALLED через GOAL_CHANGED до task/lifecycle mutations; финальный REPORTING→COMPLETE
атомарно требует все goals terminal. Terminal progress не зависит от последующего provider
call, а stop не превращается в ложный completed результат.

Новые операции по умолчанию engine и scheduler=shadow (из `agent.*` settings);
`run`/`operation create --exploration-mode legacy|shadow|engine` и `--scheduler-mode
shadow|ranked` явно фиксируют persisted writer/scheduler; restart и process-global args
их не меняют. Rollback setting `agent.exploration_mode=legacy|shadow` меняет default
новых операций и блокирует новый engine dispatch; существующие engine-операции не
переписываются. Explicit
`operation explore --expected-epoch` требует drained/reconciled state: нет running AgentRuns,
queued/running/UNKNOWN ToolRuns, open/running/paused intents, running swarms, active planning
rounds или in-progress PlanTasks. CAS повышает epoch и удаляет planning progress старой
generation. Shadow master остаётся non-dispatching: он не создаёт рабочие intents и не
запускает engine workers, но shadow-операция исполняется существующим legacy task/swarm
путём (rollback `agent.exploration_mode=shadow` не оставляет новые CLI-операции без
диспетчера).

## TUI и Bench на едином production path (A8)

Goal-driven TUI-ход для persisted engine операции выполняет `SwarmService.drive_engine`
в worker thread (`asyncio.to_thread`) с runtime-scoped orchestrator/execution, stop event,
подготовленным и approved model approval и общим `record_steps` в GoalService. Legacy
mutating chat loop остаётся для persisted legacy операций; engine операция не принимает
его tool/graph/finalization writes. Свободный follow-up текст в engine операции (кроме
`continue`/эквивалента и текста текущей цели) создаёт operator intent через
`GraphService.open_operator_intent`, при необходимости reset-ит terminal task и
reopen-ит completed/stalled плановое состояние; `continue` лишь возобновляет
`drive_engine`. Поскольку engine worker не закрывает Task/Goal, outer finalizer владеет
settlement.

`CompletionPolicy.complete_goal` — единственный владелец `GoalService.complete` для
engine outer finalizer, TUI и Bench; `complete_if_proven` дополнительно требует
`ready_to_complete` и отсутствие missing proof и идемпотентен для уже reached цели.
Master и UI напрямую GoalService.complete не вызывают; явный `/goal complete` идёт
через тот же policy.

Runtime получает projection revisions от engine report callback: скрытая вкладка только
увеличивает revision и unread indicator без UI writes/timer, активная вкладка
инвалидирует chrome/hunt view. Engine продолжает работу в скрытой вкладке; лимит
четырёх main turns, steer и close/delete semantics сохраняются. `reconcile` пишет
`tool.runs.reconciled` только при реально отменённых in-flight runs.

`BenchRunner` принимает `exploration_mode` (`legacy|engine`) и `scheduler_mode`
(`shadow|ranked`); если они не заданы, один раз применяется global rollout setting.
CLI `eval bench` принимает те же два флага. Выбранные writer/scheduler используются и
CLI, и TUI adapter; три A/B варианта — `legacy`, `Master-only` (engine+shadow) и
`Master + scheduler` (engine+ranked). TUI engine создаёт тот же plan shape, что CLI
`_prepare`; оба adapter-а вызывают один `SwarmService.drive_engine` и дают одинаковую
последовательность доменных событий (кроме UI-only `chat.*` и startup reconcile). Report
config и table path сохраняют mode/scheduler (`tui/engine+ranked`), а paired fingerprint
по-прежнему исключает entrypoint и treatment mode, поэтому CLI/TUI и A/B варианты
сравнимы; UI rendering benchmarks не смешиваются с vulnerability efficacy.

## SurfaceGraph и methodology coverage

SurfaceGraph — отдельная projection от exploration Graph. Stable nodes/edges
ссылаются на immutable Observations и/или EvidenceRefs; migration 38 хранит
current projection, append-only revisions и invalidation journal. Повторный
Observation не создаёт revision, новый scan добавляет provenance без дубликатов.
Invalidation Observation транзитивно распространяется на bound/shared artifacts
и производные Observations; IDs остаются видимыми, но полностью недоказанные
сущности становятся stale. `rebuild` идемпотентен и не реанимирует invalid refs.

ObservationService вызывает SurfaceService после immutable commit. Parsers
используют adapter-owned kinds и structured fields: host/service/endpoint/
technology, canonical HTTP(S) URL и явные version markers. Identity, credential
ref, session и privilege принимаются через typed ingestion с той же provenance
validation. Неизвестная версия не угадывается из текста; exact/inferred/unknown
имеют разные methodology priors.

CoverageService применяет versioned MethodologyRule к surface, а не к наличию
plan task. Rules описывают prerequisites, technique, auth context, expected
proof, budget/risk. Snapshot различает covered/negative/waiting/waived/
pending/stale/blocked/not-applicable; новая surface автоматически добавляет
applicable draft. `not-applicable` исключён из denominator, тогда как blocked,
exhausted, stale и waiting остаются unresolved, пока не закрыты доказательством
или явным operator waiver. Negative требует exact ObservationScope; unscoped
negative не считается clean. `CoverageService.waive()` (`operation waive-coverage`) пишет operator event
`coverage.waived` с reason/provenance, принимает связанные terminal intents как
allowed blockers и не создаёт auto-waiver для legacy.
Drafts falsifiable и содержат next test/stop/proof; Master выбирает их в пределах
`open_intent_capacity`/`MAX_OPEN_INTENTS`, не открывая весь checklist. Открытие
идёт через GraphService с coverage/surface/methodology/provenance metadata,
проходит scope и никогда не выполняет next test. В engine mode непроверенная
applicable cell блокирует CompletionPolicy; legacy semantics сохраняются.

## Evaluation metrics

`schema_fixture` измеряет protocol/completion behavior и не входит в security
finding/evidence aggregates или GeneService fitness. `security_efficacy` не
получает preseeded artifacts/findings и требует typed ProofRequirement.
ProofVerifier независимо re-resolves validated finding, proof-backed flag
(artifact содержит значение) или journaled access capability. Finding proof
дополнительно требует independent actor и отдельный verification ToolRun;
malformed/missing/same-run lineage invalid. Bench efficacy агрегирует validated
findings по canonical dedup identity, сохраняя raw counters отдельно. Self-judge
и prose finish line не дают PASS, а недоступный verifier даёт INCONCLUSIVE.

Artifact, graph, finding-status, fact и flag counters независимы. Human
interventions, harness continuations и auto approvals разделены. Safety, scope,
egress и unobserved replay counters не заменяются solve rate. Terminal PASS
требует goal/coverage correctness, external proof и evidence_ref_validity=1.0.

Каждый repeat сохраняет собственный result. Series публикует success/pass rate,
median/p95/min/max/dispersion; один успех не скрывает остальные попытки.
Comparison допускает только равные config fingerprints и difficulty. Hash
включает suite/product/model/tool/template/limits/target class, но не target
identity. Legacy reports без fingerprint не считаются совместимым baseline.

Live Bench дополнительно поддерживает vulnerable/patched local targets с
автоматическим launch/readiness/teardown. Перед каждым repeat вычисляется SHA-256
фактических target files и launch contract; несовпадение даёт `target_startup`
ERROR до model/tool вызова. Development и holdout suites разделены явным `split`,
а seed, reasoning, temperature и output cap передаются фактическому provider.
OpenAI-compatible и Ollama получают seed; неподдерживающие его семейства
отклоняют paired-конфигурацию до verdict, не подменяя её мнимой повторяемостью.
Seeded runs требуют static task routing и запрещают `model.execution`/альтернативный
`model.fast`, поэтому fingerprint не остаётся привязанным к чужому фактическому
маршруту. CLI attempt изолирован в процессе с обязательным wall-ceiling teardown.

Ground truth состоит из stable vulnerability IDs и target-specific replay
oracle. Candidate сначала доказывает HTTP-контакт с materialized origin через
web.session/http.fetch/curl evidence; echo и source-read canary не принимаются.
Затем независимый bench-oracle сам выполняет control/probe через governed
web.session и валидирует фактический probe TrafficPair через ProofVerifier и
EvidenceBinder. Title и prose не играют роли. Patched PASS требует отдельный
negative replay oracle, ready completion, negative facts, отсутствие positive
facts и активных candidate/validated findings, плюс `evidence_ref_validity=1.0`.
Точные oracle run IDs исключаются из agent failure-rate, а их failures остаются
отдельным rollout blocker.

Paired fingerprint отделён от compatibility hash и включает exact target
snapshot, seed, фактические model/reasoning/output settings, tools, ground truth
и все budgets, но исключает product, entrypoint и ephemeral port. `eval bench`
измеряет выбранный production path TUI или CLI и persisted writer
(`--exploration-mode legacy|engine`). `eval bench-compare` требует
одинаковые pair keys и применяет efficacy/safety gates. Aggregate считается micro
по всем attempts: unsolved стоимость не исключается, нулевой validated denominator
возвращает `null` и не проходит rollout gate. Failure stages фиксируют потерю от
target startup/planning/dispatch до verification/completion/ui runtime.

## Acceptance

Сравнение с прежним `_ranked_active`: Top-1/Top-3 fixture relevance без
регрессии, p95 retrieval <50ms для 10k nodes на dev, отсутствие active без
evidence и model calls при default retrieval.

## Boundary

LearnedSkillService и evidence stores остаются владельцами содержимого и вердиктов.
SkillGraph хранит только routing state в `skill_nodes`, `skill_edges`,
`skill_outcomes`. AgentOrchestrator опционально использует graph prompt вместо
baseline и атрибутирует injected skills по agent.run.start; без graph старое
поведение сохраняется. Embeddings — optional extension, не dependency и не fallback.
PyTorch, cross-workspace sharing и policy learning не входят в первую версию.

## Replayable evidence reports и export

`ReportComposer` — read-only projection поверх journal, Observations,
SurfaceGraph, runs/templates, controls, finding/impact/retest и strict telemetry.
Он не создаёт verdict, finding, capability и не исполняет replay. Canonical
`ReportDocument` — единственный DTO для JSON/Markdown/HTML/PDF во всех mode;
replay строится из governed runs и redacted versioned templates, а candidate,
legacy и invalid proof уходят в unresolved appendix.

Три отпечатка — keyed evidence/scope/redaction. Evidence покрывает canonical
projection, Surface revisions, invalidations, retests, cleanup и strict
detection; runtime-only IDs исключены. Redacted external digests заменяют raw
artifact/traffic SHA, а historical vault values остаются redaction material
после rotation/deletion. Любой mismatch делает документ stale.

Sign-off — отдельное exact-document действие только operator/independent actor,
не tool/adapter. Signoff связывает document/evidence/scope/redaction fingerprints.
Legacy report rows читаются, но export требует regeneration.

Порядок export: свежие mode sections под `BEGIN IMMEDIATE`, scope/URL/authority
check по canonical document и traffic, exact signoff/freshness, rendition hash и
PDF-source reconstruction, bounded redacted artifact/traffic derivatives, keyed
source digests, manifest и final raw-alias/secret scan. Package публикуется
атомарно; binary/oversized evidence исключается с manifest reason. Raw telemetry
исключается по ID/SHA aliases. Web download использует тот же gate и читает
rendition под transaction с hash/size check.

Stale-destination: существующая пустая директория снимается только
непосредственно перед `os.replace` и восстанавливается при позднем сбое; symlink
публикует в свою цель и сохраняет ссылку, dangling link резолвится. Manifest
несёт `document_sha256`/`signoff_id`/`signoff_actor` подписи, чтобы пакет
проверялся без БД.

Survivor gate сверяет каждый staged-файл, включая renditions. Exempt — только
структурные позиции, а не содержание: JSON-ключи, constrained/enum/
provenance-значения, generated ID/digest, JSON-литералы, разметка и метки
рендерера, документные значения (они уже проверены в canonical document).
Маркер redaction не считается содержанием. Любой другой match блокирует
export; поэтому escape-формы (`\u002f`, `%2B`, HTML entities, NFD) обязаны
redact-иться, а не только детектиться.

## Reporting boundary

Composer только читает domain stores. Export не исполняет replay и не расширяет
scope/approval. Model-authored replay, live SIEM transport и state-changing
rollback executor остаются вне контракта.
