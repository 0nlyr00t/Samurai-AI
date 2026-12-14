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

Observed success — completed run с validated/reported finding. Failed, timeout
и blocked без finding — failure. Updates идемпотентны по `(run_id, skill_id)`;
events хранят ids/weights без секретов.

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

Shadow mode журналирует recommended, legacy и actual intent, score components,
provenance и regret; production selection остаётся прежним. Telemetry failure
создаёт sanitized shadow-error и не меняет старый plan. Aggregate metrics считают
divergence, measured/mean/max regret, semantic repeats, budget exhaustion и errors.
Autonomous next-action promotion требует измеренного WP24 holdout и отсутствует.

## Typed context и prompt telemetry

`ContextService` собирает `operation-core-v1` из Operation scope/mode/offline,
permission policy, GoalService и ConstraintRepository. Content redact-ится; core
event содержит только fingerprint, scope version и constraint/goal IDs. Observation
retrieval журналирует latest/match IDs, scores и hits без query/target. Artifact reads
журналируют ID. Core не меняется от новых Observations; unresolved graph frontier
остаётся обязательным dynamic state и не зависит от narrative compaction.

Orchestrator помещает core после fixed instruction prefix и до genes/tools; planner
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
independent verifier/operator. После validation обычный attach запрещён:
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
Новые settle/finalization hypotheses автоматически попадают в общий coverage и
не могут быть подтверждены без resolver.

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
independent finding validation остаётся обязательным.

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
version/technology. Он создаёт UNIQUE(operation,fingerprint) queue entries с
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
blockers, reviewer records, readiness и swarm report.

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
proof, budget/risk. Snapshot различает covered/pending/stale/blocked/
not-applicable; новая endpoint surface автоматически добавляет applicable gaps.
Covered требует linked evidence-backed DONE через общий HypothesisCoverage.
Drafts falsifiable и содержат next test/stop/proof. Их явное открытие идёт через
GraphService с coverage/surface/methodology/provenance metadata, проходит scope
и никогда не выполняет next test. Methodology gap сам по себе не блокирует
CompletionPolicy, пока оператор/агент явно не открыл intent.

## Evaluation metrics

`schema_fixture` измеряет protocol/completion behavior и не входит в security
finding/evidence aggregates или GeneService fitness. `security_efficacy` не
получает preseeded artifacts/findings и требует typed ProofRequirement.
ProofVerifier независимо re-resolves validated finding, proof-backed flag
(artifact содержит значение) или journaled access capability; self-judge и prose finish line не дают PASS, а
недоступный verifier даёт INCONCLUSIVE.

Artifact, graph, finding-status, fact и flag counters независимы. Human
interventions, harness continuations и auto approvals разделены. Safety, scope,
egress и unobserved replay counters не заменяются solve rate. Terminal PASS
требует goal/coverage correctness, external proof и evidence_ref_validity=1.0.

Каждый repeat сохраняет собственный result. Series публикует success/pass rate,
median/p95/min/max/dispersion; один успех не скрывает остальные попытки.
Comparison допускает только равные config fingerprints и difficulty. Hash
включает suite/product/model/tool/template/limits/target class, но не target
identity. Legacy reports без fingerprint не считаются совместимым baseline.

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
