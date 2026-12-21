# Возможности и состояние

Детальный перечень того, что реализовано, и операторские команды ночной волны. Витрина — в `README.md`.

## Текущее состояние

Завершены **Stage 0**, **Stage 1/1b**, **Stage 2a/2b**, **Stage 3**, **Stage 4 целиком — Bug Bounty, CTF/HTB, Red Team и Operation Planning playbooks**, **Stage 5 целиком — параллельные специализированные агенты, campaign memory, custom playbooks/skills, CALDERA/VECTR exports, headless/CI и HTML reports** и **Stage 6a — evaluation harness с метриками и regression-гейтами**, **Stage 6b — fault injection, prompt-injection containment, soak и migration/backup/restore suites** и **Stage 6c — standalone binary, воспроизводимые сборки, подписанные релизы и политика совместимости (`md/compatibility.md`)** и **Этап 7 (волна 1) — governed security tools adapters `recon.httpx-probe` и `scan.nuclei` по threat review**, **Этап 7 (волна 2) — env-канал секретов и `recon.subfinder-passive` (ключи уезжают именем, а не значением)**, **Этап 7 (волна 3) — `recon.dnsx-resolve` через закреплённый DoH и SOCKS5-вход egress-прокси** и **Этап 7 (волна 3b) — подпись allowlist без ручного шага (`sandbox verify`)** и **Этап 7 (волна 4) — сканер портов `scan.nmap` и класс сети `direct`**, **Этап 7 (волна 5) — фаззер путей `fuzz.ffuf`**, **разведка через браузер `research.search`/`research.read` с цитатами**, **операционная волна — туннели, ssh/SMB/RDP/ADB, виртуалки, сборка эксплойтов, лестница импакта и гены** и **Этап 8 — TUI UX: стрелочная навигация (выбор языка, `/model` picker модели и reasoning), чёрная тема по умолчанию и цветной журнал** , **Stage 8+ — вкладки Журнал/План/Находки/Доступ, автодополнение slash-команд, выделение и копирование текста, режим `/yolo`, доверие к директории (`/trust`) и отображение cwd в статус-баре** и **Этап 9 — harness UX: режимы разрешений, plan mode, goal mode, steering, shell-режим, `/undo` и `/compact`**.

Уже реализовано:

- четыре режима операций и проверяемый lifecycle;
- include/exclude scope для domain, wildcard, URL origins и IP/CIDR;
- plans, tasks, dependencies, stage gates и artifact requirements;
- approvals R0–R4 и approval-gated tool execution;
- immutable evidence artifacts с SHA-256 и redaction;
- findings workflow от candidate до reported;
- snapshots/restore/fork, recovery reconcile и plan/scope diff;
- versioned tool registry, `process.exec` без shell и `http.fetch` через scope broker;
- локальный Tool Fabric: read-only детект окружения (`tool capabilities`), каталог рецептов (`assets/recipes`), детерминированный резолвер native → project-local → container → provision → отказ, нативное исполнение по argv без shell поверх `ProcessManager` (`status/tail/collect` для долгих процессов), управляемая установка с dry-run, отдельным approval, `sudo -n`, healthcheck, замком и персистентным состоянием (`tool provision`, `tool verify`), команда агента `request_tool_provision` с одной попыткой на прогон;
- Docker sandbox profiles со signed allowlist, scoped egress proxy с DNS pinning;
- MCP stdio/HTTP client и persistent secrets vault (AES-256-GCM);
- prompt-injection warnings и `untrusted-external` trust label;
- LLM provider abstraction (openai-compatible, anthropic, gemini, ollama),
  ModelRouter с retry/fallback, per-operation budgets и оркестратор
  Planner/Executor/Parser/Verifier с закрытой command schema;
- Bug Bounty playbook: program rules, scope-enforced asset ledger с diff,
  dedup находок по fingerprint, governed gates;
- отчеты (Markdown/JSON) только из validated findings, evidence package
  с manifest SHA-256, redaction секретов и блокировка out-of-scope данных;
- CTF/HTB playbook: категории по BRD, hypothesis log с конечным автоматом,
  immutable flag ledger с regex-валидацией формата и proof-артефактами,
  replay из журнала событий, writeup (Markdown/JSON) с redaction и export;
- Red Team playbook: ROE с blocking approval до старта исполнения, attack path
  с ATT&CK mapping и зависимостями, detection expectations и outcomes,
  checkpoints, debrief с open gaps, redaction и SHA-256 export;
- Operation Planning playbook: сценарии без активных действий, test cases
  с ATT&CK/kill chain mapping и detection expectations, stop points,
  runbook (Markdown/JSON) в статусе planning с redaction и export;
- параллельные специализированные агенты (swarm): bounded thread pool по
  независимым задачам плана, специализации general/recon/testing/analysis
  (prompt-level, governance идентичен), авто-выбор ready-задач, preflight
  model approval, отчет wall time vs sequential estimate со speedup,
  SQLite v13, CLI `swarm ready/run/list/show` и TUI `/swarm`;
- campaign memory: workspace-scoped записи (methodology/decision/failure/note)
  с retention и удалением, read-only для агентов (bounded redacted digest в
  prompts, аудит в agent.run.start), CLI `memory` и TUI `/memory`;
- custom playbooks (JSON templates со структурной валидацией, immutable
  хранилище, `playbook install/use/list-custom`) и trusted versioned skills
  (`--trusted` обязателен, sha256, инжекция в executor prompt), TUI
  `/playbooks` и `/skills`, SQLite v17;
- стабильный контракт exit codes (0/1/2, зафиксирован тестами), экспорт
  журнала в NDJSON (`events export`), headless mode для CI (`headless run`
  с JSON summary), GitHub Actions CI (ruff, strict mypy, pytest, build);
- CALDERA export (adversary pack из executed attack steps с ATT&CK tactics)
  и VECTR export (`vectr-campaign@v1` JSON) с redaction и sha256 manifest;
- HTML bug bounty report и self-contained read-only HTML dossier операции
  (`operation export --format html`) с escaping и redaction;
- evaluation harness (Stage 6a): декларативные JSON-сьюты сценариев на
  детерминированном scripted provider, метрики solve/validation rate, cost,
  wall time, interventions, invalid actions и false positives из журнала
  событий, сравнение с baseline для регрессий (`eval run`, `eval compare`),
  smoke-сьют `evals/smoke.json` в CI;
- воспроизводимый live baseline: автоматический launch/teardown loopback
  vulnerable/patched targets с verified snapshot, dev/holdout split, seed и
  фактическими model settings; ground truth по independent proof artifacts;
  paired CLI/TUI reports с validated recall/precision, first-proof cost,
  coverage/stalls/repeats, failure stages и `eval bench-compare` rollout gates
  (`md/harness-benchmark.md`);
- proof correctness: candidate не закрывает vulnerability task/goal, строгий
  proof требует independent actor и отдельный verification ToolRun; canonical
  dedup по asset/parameter/root cause/actor, SQLite migration 46, идемпотентные
  positive/negative learning outcomes только по journaled verdicts;
- persistent exploration foundation: strict bounded Planner/IntentDraft contracts,
  admission/dedup/serial prerequisites, scoped negative и evidence-based reopen,
  atomic worker leases/checkpoints, paginated IntentContext и CAS PlanningProgress;
  migration 47 фиксирует per-operation writer. Structured Planner и single-flight
  ExplorationEngine поддерживают coalesced wake, trailing replan и bounded recovery;
  shadow-private telemetry не создаёт domain mutations. A5 добавляет fenced
  `run_intent`, normalized UNKNOWN replay guard и CLI/headless/daemon/Swarm intent
  dispatch за явным `--exploration-mode engine`; A8 подключает TUI/Bench, A9 делает
  engine+shadow default для новых операций с persisted writer/scheduler и rollback setting.
  A6 добавляет автоматическую verification queue: finding.created создаёт system
  `kind=verification` intent, отдельный worker run с `verifier:<verification_run_id>`
  исполняет governed replay или VerificationService и применяет только строгий
  validated/false-positive/blocked outcome с идемпотентным learning reward;
- coverage и completion gate (A7): применимые methodology cells различают covered,
  exact scoped negative, reasoned not-applicable, waiting и explicit operator waiver
  (`coverage.waived`); клетку закрывают covered, exact scoped negative или waiver,
  reasoned `not-applicable` исключён из denominator, а waiting/blocked/exhausted/stale
  остаются unresolved; Planner выбирает drafts в пределах `MAX_OPEN_INTENTS`, а
  engine completion блокируется pending coverage, candidate findings, open work,
  executions/approvals, missing proof и projection issues. Worker получает все parent
  facts и continuations через пагинацию, не увеличивая 1200-символьный frontier;
- единый production path (A8): goal-driven TUI engine операции вызывает
  `SwarmService.drive_engine` в worker thread, legacy loop остаётся для persisted legacy,
  follow-up создаёт operator intent и reopen-ит terminal planning state, скрытая вкладка
  работает без UI timer и получает projection revisions. `CompletionPolicy` — единый
  владелец guarded/operator GoalService.complete; `eval bench` выбирает CLI/TUI adapter и
  `--exploration-mode legacy|engine` и `--scheduler-mode shadow|ranked`, CLI/TUI scripted
  engine scenarios дают одинаковую последовательность доменных событий. A8T decision
  gate отложил пять условных tooling-расширений до paired tool-specific evidence; A9
  добавил короткие doctrines и A/B `legacy`/`Planner-only`/`Planner + scheduler`;
- TUI performance baseline (T1): app-scoped thread-safe counters для token callbacks,
  journal update/mount/scroll (visible и hidden), live flush rate, strip refresh/rebuild
  и OperationTab creation/mount, SQLite `get/list_runs/settings/events/chat_tail`,
  switch/token latency, runtime/worker/timer/widget handles и retained ToolBlock lines;
  repeatable `python -m samurai_ai.tui.perf_bench` сценарии с reference profile и
  JSON/Markdown отчётом; детерминированные counters проверяются в CI (`tests/tui/test_perf_metrics.py`),
  а T2–T4 gates используют baseline как before;
- coalesced invalidation и keyed strip (T2): runtime dirty flags `journal/chrome/view/strip`
  схлопываются в один Textual callback; persistent keyed `OperationTab`/draft/overflow
  обновляют только изменившиеся поля через compact summary cache, без `remove_children()`
  и без SQLite на каждый refresh; 1 Hz tick перерисовывает только активный elapsed/status
  без chrome SQLite; hidden specialized panes остаются dirty до активации; resize/locale/
  Swarm меняют visibility без remount. T2 benchmark: 100 strip refresh — 0 create/mount/
  rebuild и 0 SQLite, 60 idle/active ticks — 0 chrome SQLite;
- suspended journal и ограниченная память (T3): canonical `LiveProjection` под lock
  хранит полный partial text, latest tool states, block/operation/generation/revision и
  bounded overflow marker; worker не делает per-token UI hop, активный журнал дренирует
  ≤20 Hz, скрытый не выполняет Rich update/mount/scroll и дренирует точно один раз при
  активации, overflow-resync восстанавливает persisted blocks и накладывает live snapshot;
  atomic `STREAM_RESET`/finalize и concurrent drain не теряют/дублируют текст. ToolBlock
  хранит bounded head/tail + run/artifact metadata, полный output читается governed
  artifact read только при expand/Inspector. T3 report: hidden 40k tokens — 0 hidden Rich
  ops и exact drain; active max 13 flush/s, visible p95 14ms; retained 4780 из 20000 lines;
  100 open/close tracemalloc delta 4.5 MiB;
- TUI lifecycle, races и утечки (T4): runtime registry для main/tool/auxiliary workers,
  asyncio tasks и timers; close/delete разрешены только при quiescent main/tool
  execution, auxiliary title/reviewer/prefold отменяются при dispose; generation
  fences late callbacks, removed journal не принимает writes, shell busy выставляется
  синхронно, Delete повторно проверяет busy после подтверждения. Close выгружает
  runtime, Delete отдельно удаляет операцию (FR-118 исправлен). T4 report: 100 open/close
  cycles — open runtime handles 0→0, last closed runtime handles zero at generation 1/
  disposed 1, app handles baseline (0 workers, 2 timers, 68 tasks, 59 widgets),
  tracemalloc delta 4.1 MB, peak RSS 102.4→110.0 MB;
- TUI engine status (T5): passive `ExplorationEngine.on_progress` observer + per-runtime
  cache дают hidden/active вкладкам одинаковый persisted planning progress без polling
  planner/heartbeat/provider; F2 Status/Usage Inspector, `/status` и status bar показывают
  engine state/reason/next wake и counts из bounded `planning_progress` чтения; strip/tick
  остаются на cache (0 SQLite). Новые строки RU/EN, SQLite category `engine_status`;
- A10 cleanup legacy planning loop: production `AgentOrchestrator._plan()` удалён, старый
  goal-driven TUI loop вынесен в `tui/legacy_chat.py`; compatibility API `run_task`,
  `resume`, `repair_interrupted`, `_chat_loop` работают через `agents/legacy_planner.py` и
  `tui/legacy_chat.py` для persisted legacy/rollback операций до 0.21.x
  (`md/compatibility.md`), engine path их не вызывает; recovery drill и отчёт —
  `.thinkrail/context/A10-cleanup-report.md`;
- режимы разрешений `ask`/`yolo`/`never` с переиспользованием approval и бейджами чувствительных путей, plan mode (`Shift-Tab`) по признаку `read_only`, goal mode с бюджетом шагов и времени, steering `Ctrl-S`, shell-режим `!`, `/undo` и `/compact`;
- три темы (тёмная, светлая, высокий контраст) и свои файлы тем, перебиндинг глобальных клавиш;
- доски плана и находок (`/tasks`, `/findings`) с действиями и деталями;
- сессии субагентов `/subagent` и `Ctrl-G`: субагент берёт задачу плана, работает в фоне, виден, останавливается;
- палитра всех действий `Ctrl-P`, оверлей клавиш `?`, инспектор запуска (`/inspect`, `Ctrl-I`) на восемь групп с пере-проверкой scope, экран приветствия и пустые состояния;
- RU/EN first-run выбор языка и переключение через `/lang`;
- SQLite migrations v1–v48, append-only events и optimistic concurrency;
- CLI и TUI с реальными kernel/recovery/tool/agent/playbook-представлениями;
- Kill Chain HUD на доказанном состоянии: состояния фаз с критериями из gates и
  артефактов, LOOT со ссылкой на источник, гипотезы с evidence и планом
  проверки, покрытие методологии, evidence-first доска находок;
- полный approval (команда целиком, риск, cwd, путь исполнения, таймаут), `@file`
  с trust/лимитом/redaction, стриминг с отменой, стоимость по маршрутам с `n/a`;
- transport-таймауты для `nxc`/`ssh` и запрет повторного запуска идентичной
  команды после `TIMEOUT` с run id; явный повтор оператором через `!cmd` остаётся;
- exclusion скрывает цель из TARGETS, не отменяется `add_scope` модели и не
  вызывает повторный ScopeAskScreen после skipped; LOOT не падает на AccessRow;
- 1193 unit/integration/CLI/TUI tests.

Еще не реализовано: PDF reports (нет stdlib-пути), live API интеграции
CALDERA/VECTR (только export), secondary-источники вне матрицы (
технические блокеры в `md/threat-review-security-tools.md`), LLM streaming,
doom-loop guard для авторазрешённых петель, shell-режим в фоне на уровне ОС,
extension seams/плагины (инструменты уже добавляются манифестами),
web-поверхность операции (сокет-демон уже есть), distributed runners и air-gapped модели, полный
egress enforcement на Docker Desktop for Mac и OS-пакеты installers (есть
bare standalone binary). ADB и VBoxManage проверены только mock-прогонами,
гены пока не мерялись полевой серией; результаты живых проверок хранятся локально.

## Живая сессия: демон и второй терминал

Работа больше не умирает вместе с командой. `samurai serve` поднимает сессионный
демон на unix-сокете `~/.config/samurai/run/serve.sock` (0600), к нему
подключаются с другого терминала:

```bash
samurai serve &                                        # демон
samurai attach <op>                                    # поток событий, read-only
samurai send <op> --message "смотри 22 порт"           # записка в журнал
samurai send <op> --approve                            # одобрить ожидающий шаг
samurai send <op> --answer <call> --pick target=app    # ответить агенту
```

`attach --from <seq>` продолжает с курсора, `--once` печатает накопленное и
выходит. В TUI то же самое открывает `Ctrl-D`. Обрыв клиента работу не
останавливает; остановка — отдельно, `samurai call run.cancel --params …`.
Сокет локальный: право подключения равно праву читать state-каталог, права не
размываются — read-only пир не может писать, и всё равно решает общая таблица
доступа.

## От цели до прогона одной командой

```bash
samurai run "Lab" --mode ctf-htb --include 192.0.2.1 \
  --include target.internal --task "Скан портов" --task "Разобрать веб"   --model kimi/kimi-k3@v1
```

Команда создаёт операцию, план-цепочку, одобряет план и ведёт работу до конца
плана. `--detach` оставляет её демону. Vhost без DNS описывается алиасом —
`samurai scope host add <op> target.internal 192.0.2.1` (имя резолвится внутри
песочницы, scope судит его по адресу). Если что-то не отвечает вообще,
`samurai sandbox check <op>` покажет, с какой стороны обрыв; для подсетей,
которые не роутит бридж, есть `SAMURAI_SANDBOX_NETWORK=host` (мимо прокси, но
проверка scope остаётся).

## Операторские команды ночной волны

- `samurai finding impact attempt <id> <read|write|auth-bypass|data-export|rce> --evidence <id> [--rollback "…"]` — поднять импакт находки; `finding impact grade <id>` показывает уровень, баллы, порог отчётности и бюджет.
- `samurai gene list|add|fitness|promote|rollback` — пул эволюционирующих подсказок: ген рождается в тени, фитнес берётся из отчёта eval (`--report`), в промпт идут только активные.
- `samurai settings get|set <key> <value>` — rollout defaults для новых операций: `agent.exploration_mode=legacy|shadow|engine`, `agent.scheduler_mode=shadow|ranked`.
- `samurai rules list|add|rm` — поаргументные правила `allow|ask|deny`.
- `samurai tool install <file> --trusted` и `tool manifests` — инструменты манифестами, правка после установки видна как `tampered`.
- `samurai sandbox verify` — сходится ли подпись профилей, без записи.
- `samurai report generate <op> --min-impact 3` — не выпускать отчёт по находкам ниже порога импакта.
- `samurai policy set|list|rm <op>` — поднять роль, нужную для команды внутри одной операции (только ужесточение, владелец).
- `samurai agent questions <op>` / `samurai agent answer <call> --select id=Метка` — открытые вопросы агента и ответы на них (вопрос ждёт ограниченно и не останавливает прогон).
- Белт разложен на два образа — `remote` (админка) и `exploit` (компилятор и библиотеки); RDP-проба своя, на X.224 и TLS, поэтому freerdp и Xvfb в образах нет; оба публикуются из CI (`ghcr.io/<owner>/samurai-*`, amd64+arm64, по digest индекса), локально — `packaging/sandbox/build.sh remote|exploit`. Пакет в GHCR по умолчанию приватный. Видимость переключается вручную на странице пакета (`Settings` → `Change visibility`): ни `GITHUB_TOKEN`, ни токен `gh` через REST её не меняют (эндпоинт видимости отвечает 404). Пока пакет закрыт, `pull` требует `docker login ghcr.io` с токеном, у которого есть `read:packages`. PR с пином от бота требует approve прогона проверок (PR создан `GITHUB_TOKEN`).



## Внешняя разведка (shodan, censys)

`intel.shodan` и `intel.censys` — пассивный lookup по in-scope IP или домену. Ключ лежит в vault и подставляется по имени переменной, в argv не попадает; исполняется stdlib-драйвером в закреплённом python-образе, прокси передаётся через `HTTP(S)_PROXY`.

## Ключи провайдеров инструментов

`/settings` — каталог ключей OSINT-источников и WPScan: значения хранятся в vault, исполнитель подставляет их в объявленные `env_names` сам, поэтому модель вызывает инструмент без секретов в параметрах. Без ключа соответствующие источники просто не отвечают.

## Предохранители второй линии

Scope проверяется дважды: адаптером и общим guard'ом по всем параметрам (сеть обязана лежать внутри авторизации). Прогон переживает переполнение контекста, урезая промпт с маркером, и останавливается на лупе «одно место, новый payload».

## Префлайт и фолбэк

`run` сначала проверяет, что хоть одна цель отвечает (порты + ICMP), и при полной тишине не стартует; `--no-preflight` обходит, `--fallback <модель>` подставляет вторую модель, если первая висит на чтении.

## Удалённый демон

`attach|send|call --ssh [user@]host` ходят к демону на другой машине через ssh-форвард его сокета; `samurai tunnel <host>` держит форвард и печатает локальный путь для `--socket`. Прогон живёт на удалённой стороне, обрыв туннеля его не останавливает.

## Air-gapped режим

`operation create --offline` (и `run --offline`) запрещает удалённые модели и инструменты, которые ходят в интернет по назначению; отказ приходит с причиной до попытки, `offline check` печатает, что отказано, и какие локальные модели есть.

## Web-поверхность

`samurai web <op>` — браузерный просмотр операции: сводка со scope, журнал с авто-обновлением, план, находки и скачивание отчётов. Слушает только `127.0.0.1`, доступ по одноразовому токену из ссылки, ничего не пишет.

## PDF-отчёт

`samurai report generate <op> --format pdf` печатает HTML-отчёт закреплённым headless-Chromium внутри песочницы (профиль `sandbox.pdf@v1`, сеть `none`, `nobody`) и кладёт PDF рядом с исходным `.source.html`; PDF регистрируется артефактом с sha256. `--min-impact` работает так же, как для остальных форматов.

## Плагины

Расширение без правки ядра и без чужого Python: `samurai plugin install <каталог> --trusted` ставит пакет с `plugin.json` — инструменты-манифесты, профили, плейбуки, sha256 на каждый файл. Имя инструмента обязано начинаться с имени плагина, профиль держит жёсткость и закреплённый образ, занятое имя — отказ. `plugin list|show|check` показывают состав и ловят правку как `tampered`, `plugin rm` снимает всё принесённое и не трогает чужое. Пример — `examples/plugins/demo-webscan`.

## Установка и снос

`install.sh` и `uninstall.sh` — единственные штатные пути установки и удаления (macOS/Linux, без root): подписанный бинарник релиза, обязательный sha256, Sigstore при наличии `cosign`, откат на uv только при отсутствии ассета под платформу. Деинсталлятор снимает то же, что поставил, включая состояние, если не передан `--keep-state`; без терминала сначала показывает план. Разбор решений — `md/threat-review-security-tools.md` §3i.

## Поставка

Standalone per-platform `samurai` (PyInstaller one-file, без Python и uv на машине): локальная сборка — `bash packaging/build_binary.sh`, релизы linux-x86_64/darwin-arm64/windows-x86_64 собираются в `.github/workflows/release.yml` по тегу `v*` и подписываются Sigstore keyless (проверка — `md/compatibility.md`). sdist/wheel воспроизводимы побитно (`packaging/check_reproducible.sh` в CI). Docker, security tools, MCP servers и Ollama — optional dependencies с health checks.

## Модели

Расширяемый registry провайдеров с согласованием возможностей: OpenAI, Anthropic, Google Gemini, Azure OpenAI, AWS Bedrock, DeepSeek, xAI, Qwen, Moonshot/Kimi, Mistral, OpenRouter, OpenAI-compatible endpoints и first-class Ollama. Playbook не зависит от vendor-specific API.

## Локализация

RU/EN предлагается при первом запуске, выбор сохраняется и переключается через `/lang`. Новые operator-facing строки добавляются сразу в оба набора.

## Разработка

Требования: Python 3.12+ и uv.

```bash
git clone https://github.com/0nlyr00t/Samurai-AI.git
cd Samurai-AI
uv sync --locked
uv run pytest
```

Операция и TUI локально:

```bash
uv run samurai operation create "Lab" --mode ctf-htb \
  --objective "Solve the authorized lab" --include 192.0.2.10
uv run samurai tui
```

Проверки качества: `uv run ruff check .`, `uv run mypy src`, `uv build`.

Скриншот для README пересобирается из кода: `uv run python ops/screenshot.py [--lang en]`.
