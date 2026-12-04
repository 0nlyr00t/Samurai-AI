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

## Outcomes

Команда имеет `RUNNING/SUCCEEDED/FAILED/CANCELLED/UNKNOWN` и external outcome
`OBSERVED/UNOBSERVED`. Timeout или потеря transport без наблюдаемого remote verdict
дают `UNKNOWN + UNOBSERVED`, а не ordinary failure. `retry` после UNKNOWN запрещён
до reconciliation; reconnect помечает активные команды UNKNOWN и не делает replay.

`CANCELLED + UNOBSERVED` означает, что локальный процесс остановлен, но remote
outcome не подтверждён; retry после него тоже запрещён до reconciliation.

`ToolRunStatus.UNKNOWN` имеет тот же смысл на governed journal. `tool.run.unknown`
является terminal событием и sticky outcome: `timeout_repeat` включает UNKNOWN,
поэтому неизменённый вызов не повторяется автоматически. Background completion
не считается подтверждением внешнего результата — оно лишь доставляет уже
зафиксированный terminal outcome.

RPC `RunRegistry` сохраняет verdict work callback: `PARTIAL` и `FAILED` становятся
`partial` и `failed`, а не daemon-level `done`; отсутствие verdict остаётся `done`.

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

## Web research OPSEC

`research.read/search` принимают только закрытый `user_agent_profile`:
`browser` (default), `googlebot`, `yandexbot`, `bingbot`, `duckduckbot`.
Произвольный UA не передаётся, чтобы header-строка не стала непроверенным
scope/argv входом. Профиль и фактический UA сохраняются в raw evidence.

Адаптер аннотирует ответ `access_block=waf|suspected_ip`: 403/challenge означает
WAF-сигнал, а 429 или явный IP-block маркер — лишь подозрение на IP-блок, не
подтверждение. Один вызов делает один запрос и ничего не повторяет сам.
Доверенный `web-research-opsec` skill разрешает один bot fallback после WAF;
при `suspected_ip` решения continue/VPN/proxy/stop принадлежат оператору.
VPN/proxy меняется вручную вне агента. В never/headless направление становится
`blocked/ip_block_operator_required`, а не продолжается молча.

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

Run завершается только после recovery/closing и проверки task/evidence. `repair_interrupted`
не выполняет tools: он либо подтверждает уже достигнутый task, либо завершает run
как interrupted с причиной и предлагает новый run. Subagent получает результат,
но не privileged `admin/sessions/c2` execution; эти вызовы принадлежат родителю.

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
