---
id: module-tui
type: module-design
title: "TUI оператора"
status: draft
tags: [tui, ux]
---

# TUI оператора

## Назначение

TUI показывает ход управляемой операции и оставляет оператору решения по scope,
риску и продолжению работы. Журнал, доски и модальные экраны — представления
доменных сервисов; политика и исполнение остаются вне интерфейса.

Верхняя навигация использует прямые вкладки без More/overflow picker; Tabs сам
обрабатывает горизонтальный overflow. Bounty показывается только в bug-bounty и
содержит assets/findings без повторения Scope; правая колонка имеет вертикальный
scroll и keyboard focus; на средней ширине Рой/Цели/Loot сворачиваются до badges,
а клик открывает полный список. Alt+D переключает compact/comfortable density,
Alt+M — reduced motion; обе настройки сохраняются в `preferences.json`. План
содержит таблицу PlanTask с progress
bar, статусами, зависимостями, риском и недостающими артефактами, затем gates и
только unresolved Coverage checks. Отдельной дублирующей Coverage вкладки нет.
ATT&CK доступен для Red Team или при существующих AttackStep и имеет собственный
view с technique/status/detection, зависимостями, ожидаемой телеметрией и
критериями обнаружения. Hypotheses — компактная таблица state/title/evidence/age;
клик по строке открывает node inspector с next_test, stop_condition и facts.
Alt+N листает bounded страницы гипотез; comfortable добавляет next_test под строкой.
Колонки state/title/evidence/age используют terminal-cell width, evidence и age
выравниваются вправо и сохраняют позицию при кириллице/длинных названиях.
Общие `status_mark`/`progress_bar` задают одинаковую семантику цветов для Plan,
Hypotheses, Coverage и Роя.

Основной `#thinking` spinner отображает и chat turn, и активный ExplorationEngine
(`PlanningState.ACTIVE`), а не только spinner в status bar. Во время engine drive
UI каждые 250ms читает bounded `events_since` cursor с SQL allowlist activity event
types (без JSON decode остальной истории) и складывает новые agent/step, model и
tool события в один collapsible process block; worker threads в Journal не пишут.
Toolbar фильтрует этот поток по All/Tools/Model/Facts/Errors (клик или Alt+F) и
показывает sparkline только по реальным terminal tool outcomes. Скрытый runtime
накапливает не более 120 записей без render видимого toolbar; activation делает
один replay. Context gauge получает `prompt_tokens + completion_tokens` из
`model.call` автономного engine, показывает точное текущее значение (`33.8k`, не
округлённый `0k`) и игнорирует summary/title calls; на активном ходе leading edge
gauge пульсирует каждую секунду, reduced motion отключает пульс. Spinner показывает
текущее действие с theme-aware анимацией. Time extensions/cancel requests видны в
Journal, а inspector intent показывает hard/review/idle budgets и extensions.
Рой показывает текущий tool или intent/последний наблюдаемый step, а ID
остаются в tooltip и detail view. «Далее» выбирает running/open intent и его
next_test вместо PlanTask, дублирующего цель; клик открывает node inspector.

Scope дополняет правила structured open services из ObservationKind.SERVICE:
host/port/protocol/service/product/version, scope-filtered и deduplicated по
host/port с latest observation. Компактная группа показывает до 3 портов и до 5
хостов; overflow открывает Inspector с полным списком и provenance. Constraints —
динамическая вкладка только при существующих `ConstraintService` rows. Deny и
Allow группируются и подсвечиваются; `/constraint deny|allow|rm` создаёт/снимает
и сразу обновляет view. Inspector read-only; исполнение остаётся под общей policy.

## Surface coverage

Coverage board и HUD читают CoverageService snapshot, когда у операции есть
SurfaceGraph. TUI только отображает domain state, причину и bounded
Observation/EvidenceRef provenance; она не вычисляет applicability, version
prior или covered totals. Pending, stale, blocked и not-applicable различимы.
Enter открывает существующий task board, не запускает draft. Для старых операций
без surface observations сохраняется compatibility projection по scope/plan.

## Hunt ranking

Hypotheses view читает ActionScheduler для всех tasks операции. Порядок и
recommended intent совпадают с shadow executor; UI не имеет второй scoring formula.
Для live intents отображаются ordinal EV total и impact/information/cost/risk/
repeat/staleness components, а не процентная вероятность. Evidence links и bounded
provenance остаются доступны; score не выполняет open/test/close или tool call.

## Tool retrieval

Chat получает catalog_list/catalog_schema как read-only governed tools. При explicit
shortlist UI передаёт максимум два дополнительных non-core ToolSpecs; scope, evidence,
intents, finalization, plan/operator и active experiment controls не исчезают. Full
и shadow сохраняют идентичные specs. Discovery call создаёт обычный ToolRun, поэтому
находка не получает execution authority просто из-за возвращённой schema.

## Контекст и prompt cache

Stable system prompt не переписывается каждый round. Operation snapshot содержит
constraints/frontier/state/goal и bounded persisted Observation tail; последний
redact-ится и ссылается на store, а не заменяет его. Fold не разрывает tool pairs,
narrative остаётся unverified, vault secrets удаляются до summary model и brief.
Cache hit, compaction reasons и calibration читаются из ModelService/PromptMetrics,
а не из самоприсвоенного verdict. Artifact reads журналируют только IDs.

## Ориентация и обратная связь

Нижний chrome отвечает на текущий контекст, а не перечисляет все возможности.
Подсказки клавиш различают простой, работающий ход и модальный экран и берут
клавиши из действующего keymap. Палитра, справка и подсказки используют одни
идентификаторы действий и локализованные подписи, поэтому сырой i18n-ключ в
интерфейсе считается дефектом.

Статус-бар имеет бюджет ширины. Второстепенная телеметрия сокращается и
исчезает раньше часов хода, текущего инструмента, заполнения контекста и
счётчика важных событий. Статический хвост строки нельзя считать приоритетным:
важность задаётся сегменту явно. Primary содержит permission, nonzero context,
elapsed/tool и notices; model/provider/reasoning и health находятся непосредственно
у composer и сокращаются по cell width, начиная со вторичных полей. Cwd, tokens,
cache, cost и version остаются доступны в read-only F2 Status/Usage inspector.

Next Action выбирает один существующий объект по приоритету approval → blocker →
required validation → ready gate → todo. Click/Ctrl+Y открывает Inspector, board
или view этого объекта и никогда не выполняет approval, gate или phase mutation.

Основной selector содержит Journal, Plan, Findings, Scope и Loot. Specialized
ATT&CK, Bounty, Tasks/Hypotheses, Coverage и dynamic Swarm получают прямые tabs
в стабильном порядке, если локализованные labels помещаются по cell width;
непоместившиеся остаются в More. More с уже выбранным specialized view открывает
его сразу, отдельный `▾` всегда открывает picker, а при пустом выборе picker
открывает и сам More. Resize, смена locale/операции и dynamic Swarm пересчитывают
видимость без потери текущего view. Второй pane store не создаётся; прежние
команды и view ids сохраняются. Tab state хранит выбранный specialized view, а
active tab различается bold/underline, не только цветом. Название операции живёт
в operations strip и не заменяет Journal.

Findings показывает сводку и группирует записи по действию: candidate/validating
требуют проверки, validated/reported подтверждены, fixed/false-positive/duplicate
закрыты. Пустые группы скрыты; внутри группы severity идёт от critical к info,
затем recency и id для стабильного порядка. Scope/assets и entity links сохраняются,
а доменные evidence и статусы не переименовываются.

Модальные экраны ограничены 96% ширины терминала. На узком экране model/reasoning
переходит из двух колонок в вертикальный layout; длинные RU-строки и model id не
выходят за границы диалога. Адаптация меняет только представление, не выбор.

Обычный текст имеет контраст не ниже 4.5:1 на `surface`, `panel` и `panel-alt`
во всех built-in темах. Выделение использует отдельные `selection`/
`selection-text` tokens, поэтому high-contrast режим не ставит белый текст на
белый фон. Custom themes получают те же fallback tokens и contrast diagnostics.
Built-in `samurai` сохраняет ink/steel/copper/jade. `samurai-ink` добавляет
нейтральные surfaces и vermilion accent и является default только для fresh
installs; `dark`, `light`, `samurai`, `high-contrast` и сохранённый выбор
пользователя не перезаписываются.

Находка, захваченный секрет и ошибка принадлежат одному notice-контуру:
выделенный блок журнала, счётчик `⚑` и переход `/last`. Ошибка не должна
обходить этот контур как обычная процессная строка; красный rail отличает её от
результата операции. Эти представления не меняют доменные статусы и не заменяют
approvals или inspector.

Journal follow действует и при mount, и при updates уже существующих
Stream/LiveAnswer/Tool blocks: после layout один coalesced scroll удерживает live
tail. Ручная прокрутка вверх отключает follow и streaming не сдвигает viewport;
возврат на bottom включает его снова. `Ctrl+T` принадлежит только plan board,
`End` переключает follow; marker `follow off · End` виден и при пустой steer-
очереди. Default/effective keymap не допускает двух действий на одной клавише,
конфликтные overrides получают явную диагностику.

Отдельный setup checklist не отображается: trust, model health и отсутствие
операции выражаются своими prompts и состоянием у composer, не дублируются
блоком над рабочей областью. Empty primary views предлагают конкретный следующий
action. Help сначала показывает текущий контекст, затем полный reference.
Palette recent/frequent использует отдельный recorder всех slash/palette invokes,
а не deduplicated shell history.

Selection copy превращает leading `shell.exec ` tool label в paste-ready command;
остальной выделенный текст копируется без изменений. Inspector `C` использует
исходные command parameters, а не display text. `C` на ToolHeader тоже берёт
команду по `run_id` из governed run record; `/copy code` при нескольких fenced
blocks открывает picker, а при одном копирует его сразу.

Clipboard результат различает подтверждённый native backend, отправленный без
подтверждения OSC52, headless no-op и error. Базовый Textual `copy_to_clipboard`
сохраняет прежний `None` contract и последний результат для mocks/embedders;
`copy_result` предоставляет структурированные данные новым вызовам.

Provider API keys вводятся в masked field и вставляются туда же: built-in prompt
и custom endpoint не показывают символы секрета и не пишут его в журнал.

На macOS `super+c` отображается как Cmd+C и копирует selection, если терминал
передаёт extended keyboard event; Ctrl+Shift+C остаётся fallback на обеих ОС и
основным copy на Linux. Ctrl+C всегда cancel/stop, включая selection и modal;
повторный Ctrl+C выходит, а copy этот таймер не вооружает. Часть терминалов
перехватывает Cmd+C или native selection, поэтому TUI также копирует выделение
при отпускании кнопки и показывает короткий toast. Копирование на каждом шаге
drag запрещено; повтор того же выделения не копируется заново. `/autocopy`
отключает поведение и включает подсказку с платформенной copy-клавишей.
Clipboard-команды выбираются по сессии (WAYLAND_DISPLAY/DISPLAY) и перебираются
при неудаче; headless-запуски системный буфер не трогают.

## Окно контекста и бюджет токенов

История хода ограничивается токенным бюджетом активной модели, а не числом
сообщений: лимит в 240 сообщений — последний резерв. Выше 50% окна tool results
вне новейшей четверти схлопываются до заголовка на месте, пара call/result
остаётся целой. Elision применяется, только если освобождает ≥10% окна (или окно
почти полное), чтобы не сбрасывать provider cache каждый раунд. Выше 70% старая
история сворачивается в один brief, который начинается с подтверждённых
facts/findings операции и перечисляет уже сделанные вызовы; воспоминание модели
добавляется как недоверенное только в интерактивном режиме. Свыше 85% порога
воспоминание пишется заранее в фоне (prefold), поэтому сам fold не паузит ход
модельным вызовом; фон выключен там же, где механический brief (headless).
Разрез никогда не
проходит между вызовом и его результатом. Отказ провайдера «prompt too long»
вызывает более глубокий fold и один повтор хода. `/compact` строит тот же brief;
каждый fold пишет событие `chat.compact` с причиной.

Индикатор заполнения контекста и пороги compaction считаются по окну модели, на
которой чат реально работает, а не по модели по умолчанию: после `/model` или
handoff они меняются. Ollama получает явный `num_ctx`: `model.context_limit.<id>`
оператора, иначе обученное окно из `/api/show`, ограниченное 16384, иначе 16384;
это же значение используется для compaction и output cap.

Custom и discovered-only облачные модели без известного окна получают operational
default 1000000 токенов; это бюджетный fallback, а не гарантия provider metadata.
Curated presets сохраняют собственные значения, а `model.context_limit.<id>`
позволяет уменьшить окно конкретной модели. При меньшем фактическом окне остаётся
обычный provider error `prompt too long` с более глубоким fold и одним retry.

`fit_output_tokens` подгоняет лимит ответа под оставшееся место в окне (нижняя
граница 1024). Ответ, оборванный по `length`/`max_tokens`/`MAX_TOKENS`, не
выполняет ни одного вызова: аргументы могли быть обрезаны. Модель просят
повторить вызовы с короткими аргументами; после двух таких повторов ход
останавливается. Правило действует и на streaming-путь.

## Очередь сообщений оператора

Сообщение, отправленное во время хода, не форкает второй воркер: оно встаёт в
steer-очередь и вливается в историю на границе раунда (steer), а если модель
уже закончила без вызовов — продолжает тот же ход (followUp). Очередь владеет
сообщением до момента вливания; bar над вводом показывает только сообщения
оператора. ESC просит остановку на ближайшей границе, и недоставленные
сообщения оператора возвращаются в строку ввода для правки, а не становятся
неожиданным контекстом следующего хода. ESC по пустому полю снимает новейшее
сообщение из очереди.

## Запуск и Home

Bare startup начинается с текущей директории и не открывает ProjectPicker.
Неизвестная locale и untrusted cwd сохраняют свои явные prompts. Активен новый
draft, а не последняя операция: до восьми recent operations видны вкладками, но
их runtimes и journals создаются только при открытии. Overflow ведёт в полный
keyboard-accessible список. `+` и `/cd` используют ProjectPicker уже внутри
создания операции, предлагая current cwd первым.

Home показывает адаптивный wordmark (56×6, compact, ASCII и hidden при высоте
<12), cwd и поле первой задачи. Kill chain, side rail и рабочий journal на
пустом Home скрыты и возвращаются с операцией. Модель и её
состояние видны у composer; submit без модели сохраняет точный draft и открывает
connect flow до создания domain operation.

## Общая работа и handback

Native graph/finalization tools и JSON orchestrator используют один
WorkApplicationService. `record_impact` создаёт proposal без points и без
подтверждённого level; independent validation не делегируется модели.

## Engine-операции и общий completion

Goal-driven ход persisted engine операции запускает `SwarmService.drive_engine` в
worker thread, не блокируя event loop; legacy `_chat_loop` для такой операции не
вызывается и mutating legacy writes не принимаются. Compatibility API
`ChatController._chat_loop()` оставлен для persisted legacy/rollback операций и
делегирует в `tui/legacy_chat.py` (окно поддержки — `md/compatibility.md`). Follow-up security текст создаёт
operator intent через engine (кроме `continue`/текущей цели) и reopen-ит terminal/stalled
planning state; `continue` возобновляет engine drive. Completion идёт через
`CompletionPolicy.complete_if_proven`/`complete_goal`, а не прямой GoalService.complete.
Runtime получает projection revisions через engine report callback и passive
`ExplorationEngine.on_progress` observer (claim/settlement/failure/stale): скрытая
вкладка только инкрементит revision/unread и сохраняет тот же cached progress без UI
timer/widget writes, активная — инвалидирует chrome/hunt view. Engine продолжает
работу в скрытой вкладке; лимит четырёх main turns, steer, pending prompts и
close/delete semantics сохраняются.
F2 Status/Usage Inspector и `/status` показывают engine mode/scheduler/epoch,
state, reason, next wake, ready/running/failures/round, goals/gaps, round owner/lease,
last result и updated/version/fingerprint из одного bounded чтения
`operation_exploration` + `planning_progress`; status bar несёт компактный cached
сегмент `engine state · wake · reason`. Master/provider/heartbeat для этого не
вызываются, strip не делает snapshot-запросов, а 60 active ticks и 100 strip
refresh используют cache и дают 0 SQLite. Новые строки — RU/EN; SQLite observer
классифицирует `planning_progress` чтения как `engine_status`.
Новые операции, созданные из TUI (new-operation, первый chat или shell), один раз
получают default из `agent.exploration_mode` (engine) / `agent.scheduler_mode`
(shadow); rollback setting действует только на новые операции и не меняет writer
или scheduler уже открытой.

## Параллельные операции

Каждая открытая операция имеет собственный runtime: cwd, history, model route,
main worker, steer/stop, streaming blocks, usage, reviewer/compaction,
shell/subagent controls и per-operation session allowances. Runtime владеет
persistent BlockJournal: скрытый worker
не пишет в видимую вкладку, а переключение не пересоздаёт live blocks и не
останавливает ход. Compatibility facade приложения делегирует команды только
активному runtime; доменные repositories, настройки и ModelService остаются
общими и адресуют записи по operation id.

Автоматически созданная операция начинается с локализованного neutral title,
а не с первых слов prompt. В interactive режиме один async worker сначала
получает короткий gist через fast/main model, затем запускает основной ход;
ожидание не блокирует UI. Ошибка title call оставляет neutral title и не отменяет
основной ход, headless не тратит отдельный вызов. Late result не перезаписывает
ручное rename и не меняет чужой runtime.

Одновременно допускаются до четырёх main turns, idle tabs не ограничены и
скрытой очереди нет. Отказ на лимите происходит до provider/history mutation и
сохраняет точный draft. Сообщение в занятой вкладке использует прежний steer
path, второй main worker той же операции не создаётся.

Approval/question принадлежит операции. Фоновый request ждёт свою вкладку и
ставит approval badge, не открывая modal над другой работой. Переключение
снимает экран без deny/approve и восстанавливает тот же pending request;
completion/error скрытой операции дают разные unread indicators. Busy current,
background и close-others delete paths отказывают без частичного удаления.
Close/Ctrl+W лишь выгружает idle tab и сохраняет operation, events, runs,
transcript и cwd для reopen. Delete — отдельное destructive действие с default
Cancel и повторной busy-проверкой после подтверждения; только оно вызывает
domain delete. Close-others также сохраняет domain records.

`+` и `/new` ведут через ProjectPicker → NewOperationScreen → новый runtime →
поле задачи. `/cd <path>` входит в тот же сценарий с выбранной папкой, bare
`/cd` начинает с picker. Неверный путь и отмена ничего не меняют; cwd существующей
операции неизменен и сохраняется в settings для reopen. Startup использует cwd
напрямую и не переназначает его через список прошлых проектов.

## Потоковые ответы

OpenAI-compatible, Anthropic и Gemini отдают ответ потоком (Ollama остаётся
целым ответом): текст появляется по мере поступления, tool call fragments
передаются stream guard как
накопленные сырые аргументы, поэтому `interrupt` действует во время записи
вызова. Usage (включая cache read/write) и stop/finish reason берутся из
последнего chunk; finish reason сохраняется и на OpenAI-совместимом потоке, чтобы
ограничение output cap срабатывало и на основном пути чата. Ошибочный
HTTP-статус классифицируется как у обычного ответа, `Retry-After` сохраняется;
шлюз без streaming откатывается на обычный вызов.

## Стабильный префикс и снимок операции

Системный промпт содержит только стабильные части (база, доктрина, память,
уроки). Ограничения оператора, frontier, targets/scope/tasks и условие цели
собираются в снимок `<operation-state>` на каждый запрос и добавляются последним
сообщением раунда с инструментами; в историю он не сохраняется и не
накапливается. Ведущие system-сообщения поднимаются в top-level system, поздние
(memory recall) остаются на месте как `<system-reminder>`, не переписывая
префикс. Anthropic получает cache breakpoints на последнем tool, system и двух
новейших turn (максимум 4).

## Маршрут модели

Ключ провайдера, сохранённый для операции, важнее OAuth-токена и глобального
ключа для всех вызовов внутри неё (чат, subagents, reviewer, судья, tool
drafts). `model.call` пишет `key_scope` без значения ключа; политика `own`
запрещает платные вызовы на чужой ключ, локальные провайдеры освобождены. Смена
ключа не меняет маршрут модели и бюджет.

Операция может один раз перейти от модели планирования к `model.execution`:
переход разрешён после созданного чек-листа и наблюдаемого shell-результата и
происходит только на границе раунда. Маршрут хранится в событиях операции и
переживает восстановление; ручной выбор модели или `/handoff restart` начинает
новый цикл. Без execution-настройки маршрут отключен, а `model.fast` остаётся
независимой вспомогательной ролью. Смена модели не меняет approvals, scope,
бюджет, доказательства и правила завершения.

Custom endpoint проходит через draft: discovery использует временный provider и
не меняет endpoint, vault, custom models или default model. Существующий id
требует повторного подтверждения тем же неизменным набором полей; пустой key при
замене сохраняет прежний secret. Постоянная запись происходит только после
выбора модели или явного manual fallback. Ошибка commit восстанавливает снимок
прежнего endpoint, secret и default model, а первичная ошибка discovery остаётся
на экране вместе с ручным продолжением.

`/model` сразу открывает модели active/default provider, а `/connect` управляет
providers, credentials и health. После сохранения ключа открываются модели того
же provider. Discovery видим и отменяем; Back сохраняет draft. Сохранённый ключ
не означает healthy: connectivity имеет отдельные состояния и generation guard
против stale workers. Suspended picker получает результат под временным overlay.

Model metadata показывается только для curated static definitions. Custom и
discovered-only registrations имеют unknown capabilities/price вместо выдуманных
guarantees. Fuzzy filter не меняет routing. Reasoning levels — запросы с
provider-dependent поддержкой; Ollama `off` явно отключает thinking.

Удаление custom provider атомарно удаляет его custom models и endpoint и при
необходимости чинит persisted default выбранной заменой/reset; temporary route
проверяется независимо. Пустой default читается как отсутствие модели. Удаление
provider не удаляет vault secret автоматически: ownership нельзя вывести из имени,
поэтому credential сохраняется до явного отдельного удаления оператором.

## Правила генерации

Явные правила операции проверяют текст и аргументы tool calls без скрытых
содержательных запретов. `remind` возвращает замечание после результата или
одним дополнительным раундом; `interrupt` отбрасывает частичный ответ и
повторяет раунд без выполнения вызова. Четыре неудачных повтора дают `BLOCKED`.
Правила и срабатывания восстанавливаются из событий операции; совпавший текст и
секреты в события не пишутся. Guard не заменяет scope/permissions, а stop
оператора и вспомогательные модели не наследуют его прерывание.

## Независимый рецензент

Reviewer включается явно на операцию и получает только новые redacted сообщения,
а не историю до opt-in. Queue и task принадлежат operation id, поэтому вкладки не
смешивают заметки. `info|concern|blocker` возвращаются основной модели отдельным
`<reviewer-note>`. Заметки имеют id; открытые blockers выводятся из журнала
(`reviewer.note` минус `reviewer.resolved`).

Blocker закрывает sign-off, а не работу: пока он открыт, ход не может завершиться
обычным ответом. Модель получает `resolve_review` только при открытом blocker и
обязана указать, как замечание снято, со ссылками на id записей; после двух
проигнорированных nudges ход останавливается как blocked. Оператор выше
рецензента: `/reviewer dismiss <id> <reason>` закрывает blocker записью,
`/reviewer` перечисляет открытые. Рецензент видит рядом с дельтой переписки
записи операции (подтверждённые facts/findings, последние runs, свои открытые
blockers), поэтому утверждение проверяется по хранилищу, а не по прозе. Review не
меняет terminal verdict, scope или approvals; перед terminal получает bounded
drain и не оставляет собственных новых заметок после него.

## Измеримые эксперименты

Experiment изменяет только shadow-гены и никогда не делает in-place restore
операции. Operator-approved benchmark неизменен и хранится в vault; baseline и
каждый candidate проходят один и тот же governed run. Keep требует строгого
измеренного улучшения, discard/crash переводит только candidate в retired.
Auto-resume ограничен числом logged runs, stop/pause имеют приоритет, promotion
остаётся отдельным GeneService gate.

## Результаты инструментов

Сводка прогона сохраняет смысл команды и измеренный исход: при нехватке ширины
сокращается середина, а не цель или output path; exit и длительность берутся из
run record. Провал раскрывается сам и начинается со stderr. Длинный вывод
листается внутри блока с явным сокращением середины; bounded view не заменяет
полный artifact и не меняет model-facing digest.

## Kill chain

Фазы и критерии выхода выводятся из плана и подтверждённых доказательств. Ссылка
фазы ведёт на связанную задачу или gate, но не продвигает операцию и не создаёт
работу. `working_phase` использует keywords только как подсказку текущей работы;
`achieved_phase` меняется только идемпотентным `capability.achieved` с typed
predicate и resolved EvidenceRefs; `reported_phase` следует finding status.
Compatibility `current` остаётся working, benchmark читает achieved. Широкий HUD
показывает achieved/reported при наличии. На узком терминале текущая фаза и
счётчик сохраняются, а второстепенные описания отбрасываются.

Evidence Rail добавляет к `PhaseView` агрегированные candidate/validated, фактическое
число artifacts и stale по существующему `_evidence_stale`. Findings не получают
фазу по догадке: их summary не присваивается этапу, а ссылки открывают реальные
finding/artifact records. Candidate/validated/blocked дублируются знаком и текстом,
missing остаётся явным. Основной chrome использует тонкие rails; modal type, focus
и selection сохраняются. Rail получает keyboard focus, Left/Right выбирает entry,
Enter и mouse открывают тот же read-only Inspector.

Compact renderer сохраняет localized candidate/validated/blocked/missing, ART,
stale и counter в пределах терминала. Secondary phase/reason prose сокращается;
ASCII использует `...`, Unicode — `…`. `/ascii` или `SAMURAI_ASCII=1` включает
ASCII markers, `tui.ascii` сохраняет явный выбор и имеет приоритет над env.

## SWARM

Swarm открывается через More при наличии child sessions и сохраняет завершённые runs
в рамках операции. Он показывает active/total, run status, specialization, task и
последнюю note; member link ведёт в SessionDetail. Без children активный Swarm view
возвращается в Journal, а More больше не предлагает этот pane.

Explicit `agent_spawn` оставляет parent turn активным до handback и затем
автоматически продолжает model loop с результатом child. Agent link в chat сразу
открывает SessionDetail: steps, notes, findings и tool calls доступны без нового
transcript store и без изменения domain state. Auto-strategist по новым facts тоже
завершается до terminal event; child после `chat.turn.end` не создаётся.

Результат завершённого subagent — `SubagentReport`, собранный из хранилища после
run, а не его собственные заметки: статус задачи и прошла ли она evidence gate,
runs в её окне времени, findings со статусами и evidence ids, привязанные
артефакты, число отклонённых команд и причина завершения. Модель получает записи
JSON с id для ссылок; собственные заметки subagent следуют отдельно и помечены
как непроверенные, недоказанная задача — как lead. Добавлены typed outcome,
EvidenceRefs и observation IDs. Parent повторно разрешает refs; невалидное
evidence не принимается как proven. `subagent.handback` сохраняет records до
model message и идемпотентен по child run ID, поэтому stop/callback не создают
второе завершение. При сбое чтения результат остаётся unavailable/unproven,
а прежние заметки не выходят за статус unverified.

## LOOT

Credential и flag в основной вкладке LOOT являются entity links: клик сразу
открывает полный read-only Inspector, `C` копирует точное значение, `Esc`
закрывает детали. Список не раскрывает secret value; чтение секрета происходит
только для явно открытой записи и не попадает в общий journal. Подсказка
взаимодействия локализована, findings используют обычный drill-down.

LOOT — это только забранное: credentials из vault и флаги CTF. Уровень доступа
лутом не является: typed current Capability graph аннотирует строку TARGETS
(` · level`), а legacy keyword projection по подтверждённым фактам применяется
только к hosts без typed chain. Stale/revoked typed host не получает current level
из старого free-text fact; последний privilege transition определяет текущий
уровень. Отдельных строк LOOT уровень не создаёт. Отдельная attack-map над
журналом не дублирует те же факты и не занимает основной экран.

## Scope

Свободный текст задачи и панель TARGETS используют то же распознавание хостов,
что execution guard: кандидат проверяется по TLD/file-правилам и парсится
контрактом, поэтому обычные `.dev`, `.app`, `.ai` и multi-part TLD не теряются,
а имена файлов не становятся целями. Цель, названная в цели операции, имеет
сигнал принадлежности даже при пустом include list; это не безусловное
разрешение, а вход в обычные analyst/budget/exclude проверки.

Кеш отказа не переживает изменение контракта, которое уже разрешило цель.
Остальные declined-цели не переспрашиваются; operator exclude по-прежнему
запрещает автономный повтор до явного восстановления.

Операция без явной цели создаётся с пустым include list (fully denied), без
placeholder для loopback или другой сети. Явный `127.0.0.1` остаётся обычной
разрешённой целью; provider endpoints и infra не являются target scope.

Auto-added правило показывает автора, короткую причину, ссылки на finding/artifact
и время. `operation.scope.auto` остаётся единственным журналом: payload содержит
`decision`, `target`, `reason`, `author`, `finding_ids`, `artifact_ids`, но не тела
секретов. Полная причина доступна в меню правила; узкая строка только сокращается.
Enter/click открывает только read-only Inspector с details/rationale и не пишет
событие даже при повторном Enter. Mutation menu остаётся на правом click;
мутации с клавиатуры требуют явных `x` exclude/restore, `e` edit, `a` add или
Delete remove и используют прежние governed service paths. Refresh сохраняет
выбранное правило по id, чтобы фоновый рендер не превращал следующую клавишу в no-op.
Operator exclude скрывает активную цель, но не стирает аудит и запрещает повторное
автодобавление. Явный `/scope add` или restore записывает новый include от
`operator`, поэтому прежняя agent-запись не присваивает действие пользователя.

Боковой TARGETS показывает достигнутую поверхность, а не копию контракта: только
in-scope доменные имена из параметров успешных runs (`exit_code == 0`). IP,
wildcard, exclude и ещё не достигнутые правила остаются во вкладке Scope. При
wildcard показывается конкретный достигнутый поддомен, даже если отдельное
include-правило для него не создавалось. До первого отклика список пуст.

Исходный guard error и повторный `previously skipped` являются обратной связью
модели, а не строками журнала оператора. Причина остаётся в `tool.run.failed`.
Malformed variable target сразу возвращается модели с подсказкой и не вызывает
scope analyst или operator prompt. Сообщения о фактическом изменении scope
сохраняются; enforcement и полный редактор контракта во вкладке Scope не меняются.

## Контекст операции

Системный промпт несёт ограниченный снимок авторитетных записей: активные
TARGETS, include/exclude SCOPE и TASKS со статусами. Модель не должна узнавать
о пустой операции только из отказа инструмента. Пустой SCOPE сопровождается
конкретным `add_scope` для цели задачи; снимок не содержит секретов и тел
артефактов и обновляется из сервисов на каждом ходе.

До появления плана `propose_plan` сохраняет полное описание даже на ранней
стадии. Первый успешный shell-результат при пустом TASKS даёт один nudge на
ход с предложением записать следующие проверки; принятие плана остаётся за
оператором.

Tool calls хранятся в истории как родные пары call/result: модель видит собственные
вызовы, а провайдеры используют tool_use/tool_result формат. Перед каждым запросом
`repair_tool_pairs` нормализует историю: результат стоит сразу за вызовом,
вызов без ответа получает placeholder, потерянный результат деградирует в текст;
запрос без tool specs разворачивается в текст. Elision, fold и trim не оставляют
результат без вызова. Сохранённый transcript остаётся простым текстом, миграция
не требуется.

`/rewind [n]` откатывает n сообщений оператора и оставляет одну заметку
`[abandoned branch]` с отброшенными запросами и уже выполненными вызовами: их
эффекты и записи остаются, событие `chat.rewind` фиксирует ветку. `/undo` и
`/rewind` считают только сообщения, имеющие сохранённую строку, поэтому чистый
вызов или brief в памяти не удаляют чужие старые записи.

## Process circuit breaker

`CircuitBreakerOpenError` — terminal fault process transport для текущего хода, а
не model-correctable tool rejection. Параллельные вызовы раунда дописывают
сопряжённые tool results, после чего loop останавливается до handoff, compaction
и следующего model request. Ход получает `needs_operator`, код
`process_circuit_open` и `next_action=check_transport`; повторная запись того же
fault подавляется latch. Сырой circuit error не печатается в пользовательский
журнал: tool/reason сохраняются один раз в `process.circuit.open` для replay и
diagnostики, а model-facing pairing сохраняется. Пользователь видит нейтральную
финальную рамку «хост недоступен, собранные результаты сохранены» и обычные
did/remaining из хранилища; OperationStatus.COMPLETE и goal proof не форсируются.

Background fault пробуждает drain и действует по тому же правилу. Отдельный
`should_cancel` доходит до ModelRouter, поэтому backoff, fallback, guard retry,
judge и finalization не открывают новый provider attempt и не исполняют поздние
writes; operator ESC сохраняет заключительный round через прежний `should_stop`.
Subagent завершает run и передаёт один handback; по сохранённой причине parent
останавливается. Перед terminal event parent без model calls дожидается parked
results и tracked child handback. Cooldown не возобновляет работу: требуется
новое явное сообщение/команда оператора после проверки VPN/VM. Обычный nonzero
exit и validation error остаются обратной связью модели.

## Финализация

Каждый терминальный путь хода заканчивается закрывающей рамкой: причина,
сделано за ход, что осталось открытым, что мешает и следующий шаг. Рамку
собирает `services/closure.py` из хранилища (подтверждённые факты и claim'ы хода,
находки, успешные прогоны, открытые интенты и гипотезы, план-задачи, missing
proof, ожидающие approval/исполнения) до и независимо от прозы модели: пустой
путь `_block_finalization` без ответа модели больше не существует, и падение,
guard или ESC тоже оставляют рамку. Сбой сбора деградирует в пустую рамку и не
ломает ход. `chat.turn.end` несёт машинные `code`, `next_action`, `did`,
`remaining`, `blockers`. Записи хода не теряются: `record_fact` принимает валидное
подмножество `run_ids` и называет отклонённые (невалидный `artifact_id` по-прежнему
отказывает целиком), а wrap-up-промпт получает id завершённых прогонов хода,
чтобы модель их не угадывала.

`/finalize` показывает доменный snapshot: eligible facts, незакрытые hypotheses,
pending execution/approvals и готовность к завершению. Просмотр не вызывает модель.
`/finalize resume` продолжает сохранённые ожидания из прошлых сессий. Обычное
новое сообщение оператора — решение продолжить: исчерпанный budget получает
свежий транш автоматически, без `/goal extend` (команда остаётся ручным
override). Ответ-отказ без tool calls получает один bounded
retry с исходным запросом до финализации; повторный отказ остаётся BLOCKED.
Автоматически принятая цель с конкретным хостом требует судьи даже при нуле
вызовов, поэтому такой ход не рапортует COMPLETED. Итоговое сообщение содержит
domain findings, hypothesis coverage и число artifacts, а не только вывод модели.

В engine mode внутренние 32-step/15-minute drive windows ограничивают один batch,
а не цель: пока состояние ACTIVE и нет operator stop, TUI сразу запускает следующее
окно; STALLED/NEEDS_ATTENTION/доказанное завершение остаются терминальными.
Бюджет никогда не останавливает работу сам: исчерпанный транш пополняется на
чекпоинте — прогресс (новый fingerprint work ledger) покупает полный транш,
сухой транш пополняется в счёт stall-счётчика. Единственный бюджетный стоп —
явный потолок оператора (`/goal hard`): он и только он вводит ограниченную
финализацию посреди хода. Сухие чекпоинты превращаются в re-plan nudge модели,
а не вопрос оператору; после 3 безрезультатных ход паркуется с кодом `stalled`
— resumable одним сообщением. Закрывающий путь ограничен: не более 2 settle-
попыток и 3 циклов финализации за ход, дальше — честная парковка
(`work_open`/`proof_missing`) с рамкой, а не вечный круг «модель готова —
судья нет». Недоступный судья (`judge_unavailable`) — единственный
operator gate: подписать завершение некому. Цель с недоказанным условием не
рапортует COMPLETED молча: при непустом `missing_proof` ход входит в
ограниченную финализацию независимо от судьи. Исчерпание бюджета раундов хода
тоже не стоп: контекст компактизируется и раунды пополняются (до 5 раз за ход,
дальше — честное закрытие). Вызовы, отклонённые во время финализации, получают
ответ-результат, а не исчезают из истории.

Auto-strategist запускается только для attack-цели с запасом больше 5 steps и
60 seconds. Document QA и неактивная цель не порождают вспомогательный
offensive-run: иначе generic гипотезы и субагент съедают closing budget и
блокируют завершение чужой работой.

## Доказательность завершения

`domain/evidence.py` задаёт единственное определение «доказано» для обоих
агентных циклов, `domain/completion.py` — правила финишной черты. Факт
`confirmed` только при проверяемом run или привязанном артефакте; иначе он
`claimed` lead и не закрывает интент как done. Positive fact не принимает FAILED
без ExpectedFailureRule с проверяемым exit/output assertion; negative observation
может использовать FAILED. Finding validation требует typed source+reproduction
refs, а post-validation evidence проходит resolver и меняет evidence version.
Импорт артефакта без
`source_run_id` — заявление агента; с ним run должен принадлежать операции, быть
завершённым и упоминать файл в параметрах. Задача закрывается только
собственными привязанными артефактами или подтверждёнными фактами её графа.

Условие цели читается как `Goal.finish_line`, затем `Goal.objective`, затем
`operation.goal`. Строки `require: finding>=<severity>` и `require:
artifact=<kind>` проверяются детерминированно по хранилищу, `require: none` —
явный отказ оператора от доказательств. STOP судьи без хранимого доказательства,
появившегося после начала доказательного окна цели, даёт `UNPROVEN`, а модель
получает список недостающего. Для follow-up окно начинается у корня
`parent_goal_id`-цепочки, поэтому продолжение сохраняет доказательства;
независимая цель использует собственный `created_at`. Судья видит доказательства из хранилища, хвост переписки помечен
недоверенным, ответ принимается только целиком `STOP`/`CONTINUE`.
`FinalizationService.missing_proof` — единственный ответ «чего не хватает» для
чата, `/finalize` и `samurai eval readiness`.

## Производительность и baseline T1

`tui/perf.py` ведёт app-scoped потокобезопасные counters вокруг существующих
seams без изменения поведения представления. Он считает token callbacks/reset,
journal `update/mount/scroll` (включая hidden-состояние), live flushes и
максимальную частоту за секунду, strip refresh/rebuild и создание/монтирование
OperationTab, runtime/worker/timer handles, а также latency samples
`token.visible`/`token.hidden` и `switch.warm`/`switch.cold`. Пассивный
`Database.query_observer` классифицирует SQLite-чтения по categories
`get`, `list_runs`, `settings`, `events`, `chat_tail`, `engine_status`; `resource_snapshot` и
`tool_block_snapshot` дают handles/widgets/retained ToolBlock lines. Снимок
метрик JSON-serialisable и не влияет на доменные события.

Repeatable benchmark запускается отдельно от efficacy:
`uv run python -m samurai_ai.tui.perf_bench --json report.json --markdown report.md`
(`--quick` для короткого smoke). Он поднимает реальный `SamuraiApp` и сценарии
8 idle tabs, 4 скрытых потока по 10k tokens, 100 переключений, 100 open/close
циклов, 60 status ticks, stream reset/tool update/finalize и retained ToolBlock
lines, записывая reference profile. Детерминированные counters проверяются в
CI (`tests/tui/test_perf_metrics.py`); timing/RSS сравниваются на зафиксированном
reference profile. T1 фиксирует baseline до T2–T4: скрытые вкладки ещё делают
Rich updates, strip пересоздаёт tabs, warm switch превышает целевой p95; gates
раздела 5 плана остаются критериями T2–T4.

## Coalesced invalidation и keyed strip (T2)

`OperationRuntime` разделяет domain state и view invalidation: dirty flags
`journal`, `chrome`, `view`, `strip` копятся под lock, а `invalidate()` просит
app о flush. `SamuraiApp` схлопывает любое число invalidation в один
`call_after_refresh` callback (с передачей из worker thread через
`call_from_thread`). Активный runtime дренирует свои flags один раз; скрытый
runtime очищает только `strip`, а `chrome/view` сохраняет до активации. Поэтому
скрытый specialized pane только помечается dirty и рендерится один раз при
активации; повторный отложенный `TabActivated` для уже показанного pane не рендерит
его второй раз.

Operations strip хранит persistent keyed `OperationTab` виджеты, persistent draft и
`OperationOverflow`; refresh больше не вызывает `remove_children()` и не пересоздаёт
вкладки (`strip.rebuild` остаётся зарезервированным counter для fallback полного
rebuild, сейчас 0). Компактный кэш хранит `name`, `cwd` и `agent_busy` по операции; cold
snapshot заполняет их один раз (bounded recent list/opening operation), а dirty
runtime или rename инвалидируют запись. `OperationTab.update_summary()` обновляет
widget только когда изменились label/busy/current/approvals/unread/activity/notice,
а tooltip — только при изменении текста. Resize/locale/Swarm пересчитывают
visibility через display/order без remount и без второго pane store.

1 Hz `_status_tick` больше не вызывает полный chrome refresh и не читает SQLite: он
перерисовывает только активный elapsed/tool/notices через `_render_status_bar(tick=True)`
из кэшированных mode/context-limit/autonomy/ascii и обновляет busy/activity keyed-вкладки
активной операции через lightweight strip cache. Остальные HUD поля обновляются по
событиям, а не тиком. 60 idle и 60 active ticks дают ноль chrome-related
`get/list_runs/settings/events` queries; 100 strip refresh после cold snapshot дают
ноль create/mount/update/rebuild и ноль SQLite-запросов. Journal writes помечают
`journal` dirty и один раз обновляют queue/status без SQLite. Переключение на
другую операцию в том же specialized pane рендерит pane заново по owner-паре
`(pane, operation_id)`, поэтому содержимое всегда принадлежит активной операции.
T2 результат сохранён в `.thinkrail/context/TUI-performance-T2.md` (+ JSON); T3.

## Suspended journal, live projection и память (T3)

`tui/live_projection.py` задаёт canonical live projection вне bounded UI queue:
`LiveProjection` под lock хранит полный partial text, latest tool states (не более
`MAX_LIVE_TOOL_STATES`), block/operation ID, generation, монотонный revision и
bounded счётчик dirty revisions с overflow marker. `LiveSnapshot` и `LiveToolState`
immutable; `STREAM_RESET` очищает text, finalize атомарно фиксирует final revision,
acknowledge освобождает marker, а token после finalize отбрасывается. Worker thread
обновляет только projection — без per-token app-thread hop и без Rich updates.

`BlockJournal` имеет visible/suspended режимы. В suspended режиме `write`,
`add_block`, `add_tool_block`, `add_notice`, `set_lines`, `clear` складывают
ограниченную очередь UI-операций и не вызывают Rich `mount/update/scroll`;
live-block widget создаётся один раз и монтируется при активации. Overflow очереди
или projection оставляет resync marker до drain: `resync` восстанавливает
finalized blocks из bounded persisted transcript (`chat_history.tail`, только как
редкое исключение) и накладывает актуальный canonical live snapshot; deferred mount
возвращает тот же live-block widget после prune. Warm switch не перечитывает
transcript и не пересоздаёт runtime/live block. Скрытая вкладка сохраняет domain
state/history и один canonical snapshot, поэтому 4×10k tokens дают ноль hidden
update/mount/scroll и точный drain один раз.

Активный runtime дренирует projection timer-ом каждые `LIVE_FLUSH_INTERVAL=0.06s`
(≤20 Hz с запасом на final flush); visible latency измеряется от последнего token до
UI apply. `_end_live_answer`/`_present_final_response` финализируют projection
атомарно и для streamed ответа показывают final text в том же live block без
дублирующего Markdown (streamed ответ остаётся plain Text; Markdown сохраняется для
non-streamed ответа); follow-режим сохраняется (при follow off final text всё равно
материализуется без scroll). `update_live_tool_state` подключён к `_thinking` и
`_write_tool_block`: tool-state снимок переживает resync, а drain применяет/создаёт
ToolBlock с тем же `block_id` и восстанавливает ссылку `_thinking_block`. Resync
пропускает последний persisted assistant record, совпадающий с finalized live text
(сравнение идёт по нормализованному `ChatHistoryService.stored_content`: redaction,
8k truncation и tool-header collapse для `[tool `-префикса), чтобы ответ не дублировался; при queue-overflow resync skip также
передаётся до `resume`. Persisted transcript bounded и tool-сообщения сохраняются как
user-role строки, поэтому после редкого resync старые ToolBlock восстанавливаются как
текст, а tool-result/nudge — как обычные блоки (cosmetic trade-off).

`ToolBlock` удерживает bounded head/tail (120 + 119 строк, `_body` ≤239) и
metadata: `run_id`, `block_id`, `artifact_ids`, `total_lines`. Полный output не
хранится постоянно: он читается governed-путём (`kernel.read_artifact` с digest/
ownership и `context.artifact.read`) только при expand (loader кэшируется лишь пока
block expanded, collapse сбрасывает) или в Inspector. Windowing старых finalized
blocks не добавляется: T1/T3 замеры показывают bounded retention. T3 отчёт
`.thinkrail/context/TUI-performance-T3.md`: hidden streams 40k tokens — 0 hidden
Rich ops, drain exact once, 4 resyncs; active 200 tokens — max 13 flush/s, visible
p95 14ms; ToolBlock 20×1000 хранит 4780 строк (total metadata 20000); open/close
100 cycles — tracemalloc delta 4.5 MiB. Warm switch p95 остаётся выше 50ms цели
(≈160ms) и фиксируется как оставшийся timing gate. T3 gate tests —
`tests/tui/test_suspended_journal.py` (14 tests).

## Lifecycle, races и утечки (T4)

`OperationRuntime` владеет lifecycle registry: `run_worker` регистрирует
`main`/`auxiliary` Textual workers, `register_task` — asyncio задачи (`main`,
`tool`, `auxiliary`), `set_interval`/`set_timer` — runtime timers. Title,
reviewer и prefold идут как auxiliary tasks; governed shell-tool tasks и engine
drive — как `tool`/`main`. `handle_snapshot()` отдаёт counts по kinds, generation
и disposed без вмешательства в доменные события. Runtime `is_busy` включает
main/tool workers/tasks, `_running_tools`, запущенный shell, subagent, pending
prompts и открытые sessions; auxiliary работа закрытие не блокирует.

Close (`Ctrl+W`, `/close`, меню) только выгружает runtime и сохраняет операцию;
Delete — отдельное destructive действие с default Cancel. Обе операции требуют
quiescent main/tool execution: busy-проверка стоит до открытия подтверждения и
повторяется после него. Shell busy (`_shell_running`) выставляется синхронно
до запуска worker, поэтому подтверждение Delete, пришедшее в том же кадре, видит
shell task и не выгружает операцию.

`dispose()` увеличивает `generation`, помечает runtime disposed, отменяет
auxiliary tasks/workers, останавливает все runtime timers (включая live drain и
thinking), очищает reviewer/prefold queues и разрешает pending futures; main/tool
работа не отменяется молча. `_discard_runtime` затем снимает provisioner watch,
detach'ит journal (late writes no-op), удаляет его, если остались открытые
вкладки, либо переиспользует для draft с повторным bind, если закрыта последняя
активная вкладка, и обнуляет `runtime.journal`; settled parked tool results перед
close/delete дописываются в persisted transcript. Каждый late callback (title, reviewer note, prefold result,
engine projection, parked tool result, terminal delivery, pending prompt, journal
write/scroll, runtime invalidation) проверяет operation ID и generation; запись
в удалённый journal не меняет его содержимое.

T4 gate tests — `tests/tui/test_lifecycle.py` (7 tests: handle registry,
auxiliary-only dispose, close blockers/aux cancel, synchronous shell busy and
Delete recheck, late callbacks, settled parked result persistence, repeated
open/close baseline). T4 report `.thinkrail/context/TUI-performance-T4.md`: 100
open/close cycles — open runtime handles `0 → 0`, last closed runtime handles
zero with `generation 1`/`disposed 1`, app handles before/after identical
(`workers 0`, `timers 2`, `tasks 68`, `widgets 59`), tracemalloc delta `4.1 MB`,
peak RSS `102.4 → 110.0 MB`.

## Engine status в Inspector и Status (T5)

`ExplorationEngine` принимает optional passive `on_progress(PlanningProgress)`:
observer вызывается в engine thread после claim раунда и после settlement/failure
(включая stale conflict), ошибки observer не ломают планирование. TUI передаёт его
через `_create_tui_engine` в runtime; `_engine_progress_changed` проверяет operation
ID/generation, обновляет per-runtime cache под dirty lock и вызывает существующий
`_engine_projection_changed`, поэтому hidden/active runtime получают одинаковый
persisted progress revision; активная вкладка сразу перерисовывает chrome, скрытая
материализует представление при активации. Cache также засевается одним bounded
чтением при создании runtime и в начале engine turn.

`tui/engine_status.py` форматирует mode/scheduler/epoch, state, reason, next wake,
counts, open goals/gaps/prerequisites, round owner/lease, last result и
updated/version/fingerprint. F2 Status/Usage Inspector добавляет секцию Engine,
`/status` печатает те же `[engine]` строки, а status bar показывает компактный
сегмент по cached progress. Явное открытие F2 или `/status` делает одно
`planning_progress` чтение (`engine_status` category) и не вызывает master,
provider, heartbeat или новые domain events. Operations strip остаётся на keyed
summary cache: 100 refresh и 60 активных ticks с engine progress дают 0 SQLite;
runtime-owned handles не растут. T5 gate tests — `tests/tui/test_engine_status.py`
(4 tests: EN/RU F2 и `/status`, cache/zero-query strip+tick, hidden/active progress
parity и materialization, narrow terminal permission-mode priority). Следующий TUI workstream stage — T5 завершает T1–T5;
warm switch p95 остаётся отдельным timing gate.

## Граница

Представления получают факты через сервисы и не принимают решений за модель или
оператора. Адаптация к ширине терминала меняет только компоновку: она не скрывает
ожидающее решение, не отменяет действие и не изменяет журнал событий.
