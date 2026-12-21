# Граф исследования

Статус: слой данных и сервис с инвариантами реализованы (`domain/graph.py`, `storage/graph.py`,
`services/graph.py`, миграции 19 и 47); инструменты модели, блок границы в промпте и доска `/graph` реализованы. Migration 47 добавляет bounded engine contracts, writer/lease fencing, checkpoints и PlanningProgress. A5 добавляет opt-in engine workers для CLI/daemon/Swarm, A6 — системную verification queue и независимого verification worker, A7 — coverage outcomes/operator waiver, engine completion gate и continuations без роста frontier; A8 подключает TUI/Bench, а A9 делает engine+shadow default новых операций с persisted writer/scheduler и rollback setting. Заменяет слой blackboard **в чате** и
вводит вид «Граф» в TUI. Заимствовано у ARTEX (`db/constants.go`, `db/exploration*.go`,
`agent/tools.go`, `agent/coldgraph.go`), адаптировано под наш governed kernel.

## Задача

Сегодняшний чат держит рассуждение в трёх рассыпающихся местах: сообщения в переписке,
`agent.note`-заметки blackboard (строки вида `key=value` без источника) и артефакты, ни с
чем не связанные. Из-за этого:

- не видно, **зачем** делался вызов, — только его команда и вывод;
- факт без артефакта неотличим от догадки модели, а находка не знает, из чего выросла;
- застой считается по повтору команд, потому что направлений в модели данных нет;
- оператор не может посмотреть «где мы вообще», кроме ленты.

Граф даёт цепочку **зачем → что вышло → чем доказано → что из этого следует**, и делает
её проверяемой кодом.

## Модель

Граф живёт **под задачей плана**: задача — корень, гейты и playbook'и остаются как есть.
Задача без графа ведёт себя ровно как сегодня.

Узлы (`exploration_nodes`):

| вид | смысл | состояния | кто создаёт |
|---|---|---|---|
| `origin` | корневой факт задачи, заводится при создании задачи | `origin` | код |
| `intent` | направление работы, одна проверяемая гипотеза | `open`, `running`, `paused`, `done`, `blocked`, `exhausted`, `deleted` | модель |
| `fact` | результат интента: положительный или отрицательный | `confirmed`, `dismissed` | модель |
| `finding` | подтверждённая уязвимость, висит на факте | `confirmed`, `dismissed` | модель (`propose_finding`) |
| `hint` | подсказка оператора: куда смотреть или чего не трогать | `active`, `consumed` | оператор |

Рёбра (`exploration_edges`, `src→dst`, `rel`): `spawns` (факт → выросший из него интент),
`yields` (интент → его факт), `proves` (факт → находка), `derived_from` (факт → факт, если
выведен из другого). Направление всегда «вверх по течению → вниз».

## Инварианты

Проверяются сервисом, а не промптом.

1. У каждого интента есть родительский факт; первый интент задачи растёт из `origin`.
2. `intent` открывается только в `open`; переход `open → running` — compare-and-set по
   состоянию, конфликт возвращается модели текстом «интент уже взят», а не молчанием.
3. `done` требует факта; `blocked` и `exhausted` требуют причины. Пустой интент закрыть нельзя.
4. Факт ссылается на артефакты (`artifact_ids`, существующие и из этой операции) или честно
   помечен как «без артефакта» — оба состояния видит модель, второе даёт бейдж в UI.
5. Находка требует `proves` на факт и хотя бы один артефакт у этого факта. Дедуп остаётся
   прежним, по fingerprint.
6. `hint` потребляется, когда после него открыт новый интент. В промпт hint'ы идут выше
   эвристик: активные первыми, следом два последних потраченных с пометкой `(done)` — иначе
   модель теряет указание через ход после того, как послушалась.
7. Задачу нельзя закрыть, пока есть интенты в `open`/`running`/`paused` — отказ называет их.
8. Границы: ≤ 40 интентов и ≤ 8 открытых на задачу, текст интента ≤ 200, тело факта ≤ 2000,
   ≤ 8 ссылок на артефакты. Превышение — отказ, а не обрезка молча.
9. Для явно созданной engine-операции PlannerDraft проходит кодовый admission: parent/origin
   и prerequisites принадлежат задаче, active dedup учитывает asset/actor, terminal reopen
   требует новый confirmed fact. Negative действителен только в точном observation scope.
10. Ready — это `open` с выполненными prerequisites и допустимыми not_before/budget/
   capability/resource/coverage условиями, не отдельное состояние. Атомарный claim пишет
   lease owner/token/expiry и attempt; stale worker не может писать fact/checkpoint/verdict.
   Просроченный lease возвращается в `open` с recovery reason и сохранённым checkpoint.
   Targeted claim не подставляет другой intent и применяет implicit task/resource и
   mutating-work exclusion между процессами. Только persisted read-only intents могут
   выполняться параллельно; read-only worker не может ставить инструменты или вызывать
   mutating tools. Resume читает IntentContext и checkpoint, а не повторяет fixed steps.
11. В engine mode `finding.created` атомарно создаёт системный `kind=verification`
   intent с `finding_id`, `created_by=system` и writer epoch. Он не подавляется
   attack-direction dedup и не зависит от `MAX_OPEN_INTENTS`; sweep добирает
   candidate/validating findings, созданные без plan или прямым writer. Verification
   worker — отдельный claim/AgentRun: он получает bounded saved refs, воспроизводит
   plan отдельными governed ToolRuns и закрывает intent только через strict validated
   proof (`verifier:<verification_run_id>`), false-positive workflow или blocked с
   причиной. Blocked/inconclusive оставляют candidate; refuted finding разрешает
   `no_finding` даже при positive artifact-backed fact. Legacy/shadow verification
   intents не создают.
12. Coverage-linked intent привязывается к `coverage_id`, surface node и methodology
   rule/version; Planner видит pending drafts в пределах `open_intent_capacity` и не
   открывает весь checklist. Применимая клетка закрывается covered, exact scoped negative
   или explicit operator waiver; blocked/exhausted/stale/waiting остаются unresolved,
   `not-applicable` исключён из denominator. В engine mode непроверенная клетка,
   candidate finding, open intent, pending execution/approval, missing proof или
   projection issue запрещают completion. Operator waiver пишется `coverage.waived`
   с причиной; legacy операции auto-waiver не получают. Worker получает все parent facts
   и continuations вне 1200-символьного frontier.

## Инструменты модели (закрытая схема)

- `open_intent(title, parent_fact, priority?)`
- `record_fact(intent, summary, artifact_ids[], result: success|negative, observation_scope?)`
- `close_intent(intent, outcome: done|blocked|exhausted, reason?)`
- `propose_finding(...)` получает обязательный `fact` (в чате) и остаётся опциональным для
  CLI-агентов, у которых графа нет.

Оператор работает из доски: создать hint, остановить (`blocked`), вернуть в `open` (`reset`),
удалить (`deleted` с причиной), закрыть факт как `dismissed`.

## Промпт

На каждый ход собирается блок границы — только открытые интенты и последние три факта,
≤ 1200 символов: «открытые направления», «последние результаты», «подсказки оператора».
Блок ставится **выше** эвристик расширения: объявленная граница должна выигрывать у
«посмотри ещё что-нибудь». Старые записи и continuations доступны через paginated
`IntentContext`/`list_continuations`, а worker получает все parent facts и continuations
своего intent без увеличения `FRONTIER_MAX_CHARS`. Детектор застоя (`tui/progress.py`)
при наличии графа считает повторы по интентам, а не по строкам команд.

## Вид в TUI

Новая доска «Граф» (`/graph` и палитра, без нового глобального биндинга): список с
фильтром по виду и состоянию, `Enter` — детали узла с линией до `origin`, действиями
intent'а и связанными артефактами/находками. Пустое состояние объясняет, как начать.
Доска читает то же, что видит модель, — расхождений между «что в промпте» и «что на экране»
быть не должно.

## Хранение и совместимость

- Миграция 19: `exploration_nodes`, `exploration_edges` с индексами по `(task_id, kind,
  state)` и `(src, rel)`; каскадное удаление от операции и задачи.
- Миграция 47: `operation_exploration` (`legacy|shadow|engine`, writer epoch), dedicated
  dedup/lease/attempt columns, `intent_checkpoints` и versioned `planning_progress` с
  round fencing. Миграция 48 добавляет persisted `scheduler_mode` (`shadow|ranked`, default
  shadow): ranked только переупорядочивает готовые существующие intents, Planner-only
  использует shadow. Новые операции по умолчанию engine+shadow из `agent.exploration_mode`;
  rollback `agent.exploration_mode=legacy|shadow` меняет только default новых операций и
  блокирует новый engine dispatch, не переписывая существующий writer. Старые операции
  остаются legacy; shadow не создаёт рабочие intents или production progress. Pagination и
  `get_intent_context` читают старые записи без расширения 1200-символьного prompt frontier.
- Граф получают только задачи, созданные после включения; у старых задач `origin` нет, и
  инструменты отвечают «у задачи нет графа» — планы без графа продолжают работать.
- Blackboard (`agent.note`) остаётся у субагентов и CLI-агентов: субагентская сводка в чат
  читает его, как сейчас. Чат перестаёт писать `agent.note` вовсе.
- Находки, созданные вне чата, получают `fact = null`; это допустимо.

## Отказы и крайние случаи

- Модель спамит интентами → лимиты и требование факта на закрытие давят на качество.
- Модель закрывает интент «done» без факта → отказ с подсказкой записать факт.
- Конфликт состояний (оператор остановил, пока модель работала) → `GraphConflictError`,
  текст возвращается модели как результат инструмента, а не как падение хода.
- Удалённый предок: узел остаётся, `deleted` — терминальное состояние; доска помечает.
- Операция без чата (только CLI) графа не получает и ничего не теряет.

## Приёмка

- Юнит-прогон каждого инварианта: родитель-факт обязателен, `done` без факта отклоняется,
  CAS-конфликт возвращается текстом, лимиты срабатывают, находка без артефакта у факта отклоняется.
- Gate-тест: задача с открытым интентом не закрывается и отказ называет интент.
- Промпт-тест: блок границы укладывается в 1200 символов и hint стоит выше эвристик.
- Доска: список, фильтр, детали с линией до `origin`, действия меняют состояние.
- Регресс: задача без графа проходит прежний сценарий задачи и гейтов байт-в-байт по поведению.

## Отложено

- `digest`-узлы и сжатие холодных ветвей (вторая половина идеи ARTEX, отдельная спека).
- A5 включает `run_intent` и CLI/headless/daemon/Swarm за persisted per-operation engine
  flag, A6 — автоматическую verification queue, A7 — coverage/continuations/completion
  gate, A8 — TUI/Bench на едином engine path, A9 — engine default для новых операций,
  короткие prompt doctrines и opt-in ranked scheduler A/B. A10 удалил production
  `_plan()` и вынес старый TUI goal loop в compatibility адаптеры
  (`agents/legacy_planner.py`, `tui/legacy_chat.py`) с окном поддержки до 0.21.x.
- Shadow telemetry `exploration.shadow.round` содержит would-dispatch decisions и
  shadow-private progress, но не создаёт узлы, goals, checkpoints или production
  PlanningProgress и никогда не запускает workers.
- Экспорт графа в отчёт.
- Force-directed вид; в v1 — список с линией родословной.
