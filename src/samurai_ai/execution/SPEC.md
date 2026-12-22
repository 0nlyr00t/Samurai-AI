---
id: module-execution
type: module-design
title: Execution adapters и stateful sessions
status: draft
parent: harness-vision
tags: [execution, sessions, recovery]
---

## Назначение

Execution adapters выполняют инструменты через governed scope, approval и evidence.
`session.control` добавляет stateful SSH/PTY lifecycle без смены общей политики:
`open → exec → read/write → reconnect → close`.

## Sessions

OpenSSH ControlMaster принадлежит `SessionService`; каждый exec — отдельный channel
и `ProcessManager` handle. Session id и command id не являются PID или authorization
token. `read` ограничивает snapshot, `write` работает только с running command,
`cancel` относится к одному процессу, `collect_finished` выдаёт результат один раз.
Host restart не восстанавливает control authority по сохранённому PID.

Credentials остаются вне argv: пароль идёт через askpass env, ключ — tmpfs 0600.
Scope проверяется до spawn. Unattended production требует bubblewrap; helper files
и socket удаляются при close. Для stateful backends `/tmp` — единственный writable
root: ready markers и ControlMaster socket должны быть видны parent, а не скрыты
private tmpfs. Остальная файловая система остаётся read-only; host `DISPLAY`
заменяется собственным Xvfb внутри namespace.

## Stateful WebSession

`web.session` — sequential R3 HTTP adapter над WebSessionService с typed
open/navigate/click/fill/submit/wait/request/replay/snapshot/close. Начальный
backend — governed raw HTTP + DOM, без JavaScript rendering или screenshots;
stateless research.read/search остаются отдельными. Один runtime владеет
dолгоживущим service, а per-session async/thread-safe lock сериализует blocking
requests. Rate/request budgets ограничены.

Named auth contexts разделяют cookies, credentials, DOM и fills. Redirect observer
обновляет cookies и пересчитывает Cookie для следующего origin, удаляя её при
смене host. Navigation, redirect, form action и parsed subresources проверяют
scope до соответствующего request. Request/response каждой redirect/final
ступени поступают в TrafficService через общий boundary; оба bodies redact-ятся.
Open credentials и fill values требуют точный vault placeholder до resolution.
DOM/text, links, forms, artifacts и reports redact-ят credentials/cookies.

`web.differential` — sequential R3 adapter над тем же WebSessionService. По
structured ProbeSpec он выполняет baseline/control/mutation, измеряет elapsed,
сохраняет content_type и Observation; scope проверяется и центрально, и в adapter.
Response является candidate signal, не finding.

Per-intent `timeout_seconds`/`idle_seconds` передаются как internal execution
limits: provider HTTP request timeout и streaming should_stop, process timeout и
per-run stall watchdog, HTTP/WebSession request timeout. ProcessManager завершает
process group; caller-only thread timeout не используется, потому что он оставил
бы side effects работать после ошибки.

RequestTemplate versioned/redacted; secret-bearing template требует новый explicit
request вместо replay с потерянным секретом. Optional expected template_version
отклоняет replay после замены template. Open сохраняет bounded identity_id для
auth-role matrix; cookies/credentials остаются boundary-only. State-changing POST после
UNOBSERVED сохраняет sticky fingerprint и не повторяется. Close очищает
cookies/credentials/DOM/templates и backend authority. Migration 39 хранит только
inspection metadata/status; restart не восстанавливает cookies или authority по
session ID, persisted OPEN становится EXPIRED при попытке использования.

WebSession request templates также сохраняют bounded non-managed headers и исходный
request URL, а не только final redirect URL. Sensitive headers требуют vault
placeholder до resolution и redact-ятся в template/result evidence; Cookie, Host,
Content-Length и hop-by-hop headers закрыты. Cross-origin redirect очищает custom
headers вместе с несовместимыми cookies, а max_redirects остаётся bounded. Sticky
UNKNOWN для state-changing requests игнорирует header cosmetics, поэтому смена
header не разрешает повтор того же method/URL/body.

## Parameter/API fuzzing

`api.fuzz` — sequential R3 orchestration adapter с closed plan/run/status schema.
Он принимает saved template и optional artifact IDs, но не host paths или
самостоятельный network target. Outer run не выполняет скрытый HTTP: FuzzingService
создаёт отдельные governed WebSession ToolRuns с собственным approval и intent/task
attribution. OpenAPI 3 JSON и GraphQL introspection/query extraction детерминированы;
unsupported schemas и GraphQL mutations fail-closed. Generic state-changing POST
tребует explicit opt-in, но не расширяет read-only WP10 verifier.

Каждый candidate Observation содержит cluster и versioned request/control/run/traffic
handoff. Он остаётся source claim, не finding/impact. Campaign artifact и stdout
не содержат raw response corpus; полное доказательство остаётся в inner runs.

## Local binary fuzzing

`binary.fuzz` — sequential R3 networkless adapter с closed build/run/resume/minimize/
reproduce/status actions. Все source/harness/seed входы — immutable FILE artifacts,
не host paths или произвольные engine args. Pinned `sandbox.fuzzing@v1` содержит
AFL++ и Clang libFuzzer, принимает только fixed Python drivers и имеет CPU/RAM/PID/
time/output limits. Docker использует `--pull=never`; preflight проходит до campaign
creation. Trusted per-invocation UID/GID соответствует private workspace ownership
(для root-host — explicit 65534 chown), без world-readable operation data. Writable
output имеет live file/byte quota с kill process group при overflow, `/tmp` ограничен
64 MiB. `/work/input` read-only/noexec, `/work/output` controlled, а exec
включается только там, где сохранённый instrumented build должен выполняться.

Build обязателен и имеет fingerprint из source SHA, engine, profile и image. Run
сохраняет deterministic corpus snapshot, coverage summary и raw crash inputs.
Minimize и clean reproduce — отдельные ToolRuns; reproduce использует fresh workspace
без corpus и требует structured signal или sanitizer при nonzero target. Generic
nonzero, clean exit, timeout и missing/truncated/ambiguous stack не дают REPRODUCED.
Crash groups нормализуют application frames, addresses и workspace paths, сохраняя
каждый raw/minimized artifact. Shared multi-crash или overflow log не атрибутируется
одному input. Только successful outer Docker result может завершить job или replay;
inner timeout/quota остаются inconclusive. После commit artifacts/Observations
controlled input/output удаляются, manifests и immutable evidence сохраняются.
Tool передаёт candidates и EvidenceRefs, но не создаёт finding, impact или exploit.

## Source taint and patch reachability

`source.analyze` — sequential read-only R1 adapter для operation-owned C/C++
sources и optional unified diff. Logical paths служат только controlled staging и
сопоставлению ranges; host paths и model-provided compiler argv запрещены. Fixed
Clang AST driver работает в pinned networkless sandbox без stall watchdog, но с
hard timeout и 16 MiB AST limit на translation unit. Process/result truncation,
syntax failure и malformed patch не создают positive candidates; stall и hard
timeout остаются TIMEOUT/UNOBSERVED.

Ranges вычисляются из Clang offsets и фактических source bytes и повторно
проверяются adapter. Call graph использует referenced declaration identity и
previousDecl aliases, а не bare names. Только direct terminal DeclRef или
nonvirtual MemberExpr образуют edge; comma/conditional/function-pointer,
ambiguous и unresolved external calls не участвуют в reachability. Changed-path
memoization сохраняет changed/unchanged contexts и предпочитает путь с patch
evidence. Unified diff сверяет declared/body counts; empty new-side hunks не
помечают функции changed. Patch guard words остаются text metadata.

Analyzer выдаёт только static/reachable candidates. Reachable status требует
entrypoint taint и changed function на доказанном call path. Result и text-only
patch report — immutable ProducedArtifacts; Observations имеют kind CANDIDATE и
result provenance. Falsifiable reproduction drafts не открывают intents и не
вызывают WP07/WP09/WP10/WP19 автоматически.

## Outcomes

Команда имеет `RUNNING/SUCCEEDED/FAILED/CANCELLED/UNKNOWN` и external outcome
`NOT_ATTEMPTED/OBSERVED/UNOBSERVED`. Preflight/scope refusal не совершает external
attempt. Локальный watchdog даёт `TIMEOUT + UNOBSERVED`; явная потеря remote
verdict — `UNKNOWN + UNOBSERVED`, а не ordinary failure. Неизменённый `retry`
после TIMEOUT или UNKNOWN запрещён до reconciliation; reconnect помечает активные
команды UNKNOWN и не делает replay.

Terminal tool events и `ToolRun` сохраняют `failure_class`, bounded
`failure_detail_redacted`, `external_outcome` и `recovery_action`. Класс создаётся
на adapter boundary из typed exception/status, а не из свободного текста. Набор:
scope, policy, validation, tool_missing, target_unreachable, dns, timeout,
transport_unknown, auth, rate_limit, waf, parser, provider, budget, internal.
Unknown exception становится internal. Наблюдаемый nonzero exit без typed причины
сохраняет `failure_class=null`; старые/повреждённые records читаются как
`legacy_unclassified`, без retrospective догадок. Detail подвергается secret и
absolute-path redaction до журнала и model feedback.

Recovery — рекомендация, а не разрешение на повтор: transport_unknown требует
reconcile, timeout — изменить bound/узкость вызова, scope — отдельного scope
решения. Эти подсказки не обходят sticky UNKNOWN/TIMEOUT guard или approvals.

`CANCELLED + UNOBSERVED` означает, что локальный процесс остановлен, но remote
outcome не подтверждён; retry после него тоже запрещён до reconciliation.

`ToolRunStatus.UNKNOWN` имеет тот же смысл на governed journal. `tool.run.unknown`
является terminal событием и sticky outcome: `timeout_repeat` включает UNKNOWN,
поэтому неизменённый вызов не повторяется автоматически. Background completion
не считается подтверждением внешнего результата — оно лишь доставляет уже
зафиксированный terminal outcome.

RPC `RunRegistry` сохраняет verdict work callback: `PARTIAL` и `FAILED` становятся
`partial` и `failed`, а не daemon-level `done`; отсутствие verdict остаётся `done`.

Terminal `ToolResult` содержит IDs своих immutable observations. Адаптер может
вернуть структурированные ObservationDraft для host/service/endpoint/version/
research; shell без такого structured output получает generic observation.
Raw output остаётся в source-run-bound artifact, а observation value проходит
redaction. Тип не выводится из свободного текста ошибки. Observation recording
происходит после terminal run commit, чтобы сбой памяти не стёр доказательство
уже совершённого внешнего действия.

## Artifact-native exploit pipeline

`exploit.analyze/build/run` v2 принимают только artifact IDs. Store проверяет
operation ownership, bounded immutable path и SHA-256; host path, source и script
не являются параметрами запуска. `exploit.run` требует FILE artifact с typed build
provenance и terminal successful `exploit.build`, поэтому rebuild и handoff
работают после restart. Операторский artifact import остаётся входом source/binary,
но не может подменить governed build output.

Каждый job имеет durable workspace с manifest и единственными `/work/input` и
`/work/output`. Analyze/build используют network=none и noexec mounts; run получает
отдельный executable output и R3 approval. Pinned image digest, tool/compiler
versions, source/output hashes и build/run IDs входят в Artifact.metadata и JSON
manifest. Дополнительные binary/text outputs возвращаются как ProducedArtifact,
но регистрирует их ToolExecutionService с source run/task/finding ownership —
adapter не пишет evidence store напрямую. Reads и output collection ограничены;
symlinks и неалфавитные/опасные extensions не становятся путями evidence.

Run сохраняет stdout/stderr, collected outputs, egress и OBSERVED/UNOBSERVED.
Одинаковый run после TIMEOUT/UNKNOWN отклоняется до approval/preflight/spawn.
Manifest выдаёт source RUN + reproduction ARTIFACT + supporting build refs;
`ExploitArtifactStore.handoff` повторно проверяет их, но verdict принадлежит
независимому EvidenceResolver/WorkApplicationService. Exit 0 остаётся UNPROVEN.
`exploit.cleanup` проверяет finding ownership и terminal owner до удаления,
удаляет только input/output и добавляет cleanup evidence; immutable artifacts и
job manifest сохраняются. Как и прежде, scoped tunnel/proxy фиксирует свой egress,
но не является утверждением об аудите произвольных raw sockets approved payload.

## Shell filesystem

Trusted write roots включают cwd, явно добавленные directories и стандартные
`/tmp`/`/var/tmp` scratch. Bwrap монтирует scratch как private tmpfs; остальные
outside writes остаются deny/ask по permission mode. Denial содержит конкретные
paths и filesystem-scope reason, а не неточный `denied by operator`.

Static write-target parser использует shell tokens и command-specific output flags:
quoted payloads, URL paths, `grep -o`, `/dev/null` и `/dev/tcp`/`udp` не являются
filesystem writes. Dynamic paths не угадываются — их ограничивает bwrap. Внутренний
`.config/samurai` state не является operation workspace; artifacts принадлежат
domain services, а обычные shell writes идут в cwd/trusted dirs или scratch.

## Независимые TUI runtimes

Рабочая папка и writable roots разрешаются по operation id и передаются в
конкретный subprocess как invocation-local `cwd`; process-wide `os.chdir`
запрещён. TUI runtime получает копию mutable execution edge: adapters,
ProcessManager/circuit state, collected output и redactor не разделяются между
операциями. Domain repositories, dynamic resolver и ModelService остаются
общими. SessionService registry и session allowances тоже не пересекаются;
CLOSED sessions остаются доступны для inspection, но не удерживают вкладку как
busy. Поэтому sandbox, timeout/stall circuit и transport fault одной вкладки не
изменяют выполнение соседней.

## LOOT export

`LootExportService` сохраняет `./loot/<operation_id>/findings.json`,
`credentials.json`, `flags.json` с полными captured values. Это приватные
snapshots, не public artifacts: directories 0700, files 0600, atomic replace,
внутренний `.gitignore`. Provider/service keys исключены. TUI обновляет snapshot
только при смене signature; `SAMURAI_LOOT_DIR` изолирует headless/test runs.

## Direct network

Direct nmap проверяет scope до spawn, но не имеет scoped egress audit. Это явное
ограничение transport, а не скрытое поведение: production принимается только на
Linux, а отсутствие enforceable audit не выдаётся за контролируемый proxy.

IP/domain include покрывает HTTP(S) URL на любом валидном порту; явный URL include
остаётся origin-specific. ScopeGuard отделяет trailing shell `;`, `&`, `|`, `)` от
target перед parsing. Literal `NAME=value`/`export NAME=value` подставляется в
host/port, включая nested shell; unknown variables остаются fail-closed. Data-only
`echo`/`printf`/`cat`/`tee` payload не является destination, а nested `bash -c`
проверяется. Parameter suffix удаляется только при неизменном host. Variable
refusal объясняет, что assignments живут в одном shell call, а variable port
записывается как `:$PORT`; malformed target не превращается в scope widening.

## RDP

`RdpBackend` использует один desktop master и redirected drive; exec передаёт
JSON request и ждёт результат, не открывая новый desktop. `remote.rdp-exec`
сохраняет scoped tunnel и egress evidence. `shell=posix` использует xterm и
`~/thinclient_drives`, `shell=cmd` — `cmd.exe` и `\\tsclient`. Master readiness
ограничена 30 секундами; xdotool search не применяется, потому что remote terminal
не является отдельным local X11 window. `GUI:fetch=<http(s)>` предпочтителен для
web-ресурсов, координатный GUI остаётся fallback. `force_native=True` означает,
что Docker belt не содержит RDP display tooling и не выдаётся за поддерживаемый.

## Structured security output

`execution/parsers.py` — closed deterministic registry versioned schemas для
nmap, nuclei, ffuf, httpx, dnsx, subfinder, WPScan, Shodan/Censys и research.
Parser не вызывает model/embedding и не принимает caller-defined schema. Он
возвращает typed ObservationDraft, issues, extraction metrics и bounded asset
correlation groups. Unsupported schema/version — PARSER failure; malformed
records не получают выдуманные поля; truncated/timed-out input не создаёт typed
observations. Nuclei/WPScan используют ObservationKind.CANDIDATE и confidence
source claim, а не finding status.

Security adapters и ManifestTool сохраняют полный parser input как source-run
ProducedArtifact с parser metadata. Small output сохраняет existing raw view;
big output отдаёт модели только bounded summary/digest и ссылку на artifact.
ObservationService привязывает первый raw artifact к каждому typed draft.
Shodan/Censys tabular text распознаётся отдельно, без version guesses из banner.

## Web research OPSEC

`research.read/search` принимают только закрытый `user_agent_profile`:
`browser` (default), `googlebot`, `yandexbot`, `bingbot`, `duckduckbot`.
Произвольный UA не передаётся, чтобы header-строка не стала непроверенным
scope/argv входом. Профиль и фактический UA сохраняются в raw evidence.

Если browser preflight возвращает TOOL_MISSING, `research.search` использует
stdlib HTTP fallback только для фиксированного DuckDuckGo host: чужой JS не
исполняется, query percent-encode-ится заранее, run/traffic/Observation границы
сохраняются, а `backend=direct-http` явно виден. При DDG HTTP 202 challenge
запрос идёт в фиксированный Brave HTML endpoint, затем при недоступности в Bing
RSS с тем же network identity; все traffic pairs сохраняются. Quoted phrases
проходят relevance filter по title/URL/description, irrelevant trending results
не становятся Observations. Ошибки, truncation и остальные failure classes не
переводятся в мнимый успех.
Адаптер аннотирует ответ `access_block=waf|suspected_ip`: 403/challenge означает
WAF-сигнал, а 429 или явный IP-block маркер — лишь подозрение на IP-блок, не
подтверждение. Один вызов делает один запрос и ничего не повторяет сам.
Доверенный `web-research-opsec` skill разрешает один bot fallback после WAF;
при `suspected_ip` решения continue/VPN/proxy/stop принадлежат оператору.
VPN/proxy меняется вручную вне агента. В never/headless направление становится
`blocked/ip_block_operator_required`, а не продолжается молча.

`research.lookup` — отдельный sequential R2 adapter для queued product/version
requests. Default source — NVD CVE; OSV требует typed package ecosystem/purl и
отклоняет banner-only запрос до сети. Он принимает request ID и source enum, но
не caller URL или target.
Closed registry выбирает CVE/GHSA/OSV/KEV/Exploit-DB/web endpoint; источники
используют HttpEgressBroker с source-scoped DNS/TLS/redirect checks и byte budget.
Query исключает asset identity, а KEV фильтрует публичный catalog локально.
Fresh per-source SQLite cache обслуживается без adapter/model call. Offline
исключение из internet-denial относится только к этому adapter: cache miss/stale
возвращаются до вызова source, поэтому network authority не появляется.

Внешний текст sanitize-ится PromptInjectionScanner до cache и Observations.
Tool output содержит hypothesis/context drafts с machine citations и source-bound
traffic для fresh network response; cache hit не подделывает новый traffic.
Adapter не создаёт findings и не получает exploit/state-changing capability.

## Stage-based tool retrieval

`ToolRetrievalService` вычисляет versioned `stage-capability-v1` projection для
execution definitions и chat specs. Stage, specialization, SurfaceGraph asset kinds,
auth и offline определяют recommended shortlist; default full сохраняет все schemas,
shadow меняет только telemetry. Explicit `agent.tool_retrieval=shortlist` ограничивает
prompt, но не registry, scope, approvals или invoke authority. Core evidence,
intents, finalization, scope, plan/operator и discovery всегда включены, даже сверх
лимита дополнительных tools. Privileged remote/admin требует auth evidence; offline
shortlist исключает network tools, а full diagnostic остаётся доступен.

R0 local `catalog.list` и `catalog.schema` — полный discovery fallback. Первый
фильтрует registered capabilities и bounded list, второй возвращает versioned schema
по ID. Trusted registry передаётся execution injection; discovery не выполняет найденный
tool. Каждый retrieval snapshot заново читает SurfaceGraph revisions и журналирует
IDs, reasons, fingerprint, full/recommended/actual schema chars и savings без targets
или secrets. Это char estimates, не выдуманные provider token measurements. При
сильном context trim orchestrator сохраняет discovery-only catalog.

## Safe scheduling и model reservations

`ExecutionScheduler` принимает bounded jobs с dependencies, read_only,
execution_mode, risk и typed hashed target/tool/session/asset/provider keys.
Только R0/R1 read-only parallel jobs разделяют batch; sequential/stateful/risky
получают barrier. Global/resource concurrency и min-interval backpressure
ограничены, results сохраняют исходный порядок. Stop не запускает новые jobs;
started UNKNOWN не replay-ится. Chat, orchestrator и swarm используют этот
scheduler; unsafe shell не считается read-only по свободному тексту, а swarm
read-only members проходят существующий read_only_only gate.

Model.call дополнительно хранит request bytes, tool schema chars, rough token estimate
и provider actual/cached tokens. Reservation upper bound использует тот же request-size
helper. Эти данные поддерживают PromptTelemetryService, но не меняют model verdict.

Migration 41 хранит model_budget_reservations. Каждый provider attempt атомарно
проверяет recorded usage + active/UNKNOWN reservations + conservative request
upper bound в BEGIN IMMEDIATE. Success settlement и model.call записываются одной
transaction; NOT_ATTEMPTED release освобождает budget, UNOBSERVED/stale UNKNOWN
сохраняют conservative reserved usage. Token upper bound — request bytes + output
cap; unknown tariff при cost budget отклоняется. Повторный settle/release
идемпотентен, crash recovery не превращает UNKNOWN в свободный budget.

## Agent execution

`execution_mode` различает independent read-only batches и stateful/destructive
работу. Параллелизм допускается только в read-only plan mode, с сохранением
порядка результатов; любой sequential tool возвращает batch в serial. `length`
в provider response запрещает выполнение потенциально обрезанных tool calls.

Explicit `agent_spawn` не завершает parent turn до handback: родитель ждёт terminal
result и продолжает тот же turn с фактическим status. Ручной `/subagent` не
удерживает turn; auto-strategist по новым facts запускается до terminal verdict и
использует тот же handback. Operator stop не блокируется ожиданием. Parked
background tools аналогично дожидаются результатов и drain перед terminal verdict;
cancelled parked future оставляет `cancelled + outcome unobserved`, а не пустую очередь.

ToolRun может нести validated intent_id для общего scheduler. Единственный
RUNNING intent связывает JSON и native model-initiated calls; неоднозначный intent
не угадывается. Budget/ownership refusal происходит до approval и adapter invoke.

Run завершается только после recovery/closing и проверки task/evidence. `repair_interrupted`
не выполняет tools: он либо подтверждает уже достигнутый task, либо завершает run
как interrupted с причиной и предлагает новый run. Subagent получает результат,
но не privileged `admin/sessions/c2` execution; эти вызовы принадлежат родителю.

Task routing меняет только model candidates на ModelService boundary и не меняет
agent command authority. Orchestrator передаёт typed planning/mechanical kind,
reviewer — verification. Independent verification route fail-closed и не становится
finding/capability verdict при provider failure.

`CircuitBreakerOpenError` не становится model-correctable command rejection:
orchestrator прекращает run с typed `process circuit open` причиной вместо нового
planning round. Parent получает terminal handback; восстановление transport и
повторное действие принадлежат оператору, а не cooldown timer.

## Независимая рецензия

Reviewer — governed model consumer, а не execution authority: его заметки не
меняют approvals, tool outcome или terminal verdict. Вызовы используют общий
operation gate/budget и явный fallback. Transcript redact-ится до provider, а
заметки — до журнала. Review failure изолирована от основной работы.

## Потоковые правила

Interrupting guard завершается до execution boundary: streamed tool call не
исполняется, а для нестримингового provider finalized response проверяется до
`_run_round`. Partial arguments не считаются безопасными только потому, что они
не распарсились; cumulative raw delta и журнал attempt закрывают этот случай.
Retry-бюджет ограничен, исчерпание оставляет `tool_runs` пустым для отклонённого
вызова. Напоминания не входят в untrusted tool output и не меняют его artifact.

## Finalization

Перед terminal verdict goal переходит в `FINALIZING`: разрешены только импорт
artifact, атомарное оформление результата/finding и итоговый вывод, но не новые
attack tools или исследования. Разрешена одна write-only попытка и один итоговый
ответ; незакрытая работа или неясный verdict переводит goal в
`BLOCKED/finalization_required` и ждёт оператора без model calls. Additive
`block_code` и `recovery` различают исчерпанный budget, verdict судьи,
недостающее доказательство и открытую работу; журнал и `/finalize` показывают
их, не меняя совместимый block reason. Явное
`/finalize resume` продолжает closing path после разрешения блокеров; новое
сообщение оператора в чате при оставшемся budget означает продолжить
исследование и переводит goal в ACTIVE. Исчерпание budget не обходится этим
сообщением: нужен явный `/goal extend`. До входа в финализацию допускается один bounded retry раннего отказа;
повторный отказ не продлевает research budget автоматически. Общий budget не
расширяется автоматически: новый research budget задаётся явно оператором.

`FinalizationService.snapshot` перечисляет eligible artifact-backed facts,
unresolved hypotheses и pending execution/approvals. Finding создаётся только из
eligible fact; record result → finding/evidence → close intent выполняется в одном
UnitOfWork с rollback. Завершение plan task запрещено с открытыми intents.
`PlanTask.outcome=finding` сохраняет запрет `no_finding` при positive
artifact-backed facts, чтобы подтверждённую уязвимость нельзя было стереть.
Candidate сам по себе не закрывает такую задачу: нужен
validated/reported/fixed finding на её artifacts; любой candidate при этом всё
ещё противоречит `no_finding`. Goal completion использует ту же validated-family
filtering, не лишая generic evidence goals confirmed facts/artifacts.
`outcome=evidence` для document/recon требует тех же закрытых intents и bound
evidence, но допускает ответ без vulnerability finding. `no_finding` означает
отсутствие уязвимости, а не отсутствие результата; существующий finding
противоречит ему при любом outcome. Для оформления существующих узлов новый план
и `/applyplan` не требуются.

Цель после COMPLETED может быть follow-up с `parent_goal_id` той же операции.
`evidence_since` идёт по этой цепочке с защитой от цикла, поэтому продолжение
не обнуляет доказательное окно. Независимая цель lineage не получает.

## Граница

Adapters не принимают scope/ROE решений и не меняют evidence вручную: они вызываются
через `ToolExecutionService`. Privileged execution принадлежит родительскому
agent/session; subagent получает результат, а не authority над session.
