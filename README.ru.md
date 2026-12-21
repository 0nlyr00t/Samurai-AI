<p align="center">
  <img src="src/samurai_ai/assets/samurai-logo.jpg" width="560" alt="Samurai AI — самурай с катаной в красном росчерке-кольце и вордмарк SAMURAI-AI">
</p>

<p align="center">
  <strong>Русский</strong> · <a href="README.md">English</a>
</p>

<p align="center">
  <a href="https://github.com/0nlyr00t/Samurai-AI/actions/workflows/ci.yml"><img src="https://github.com/0nlyr00t/Samurai-AI/actions/workflows/ci.yml/badge.svg" alt="Статус CI"></a>
  <a href="https://github.com/0nlyr00t/Samurai-AI/releases/latest"><img src="https://img.shields.io/github/v/release/0nlyr00t/Samurai-AI" alt="Последний релиз"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/license-Apache--2.0-blue" alt="Лицензия Apache-2.0"></a>
  <img src="https://img.shields.io/badge/platform-macOS%20%7C%20Linux-lightgrey" alt="macOS и Linux">
</p>

# Samurai AI

**Атакующий харнесс для ИИ-агентов — от разведки до эксплуатации.**

Samurai AI соединяет LLM с offensive-инструментами: разведка, сканирование, фаззинг, эксплуатация и удалённый доступ. Для **Red Team, участников bug bounty, исследователей безопасности и игроков CTF/HTB**.

TUI и CLI. Локальное состояние и секреты. Docker-песочницы, контроль scope и подтверждение опасных действий.

## Что внутри

- **Атакующие сценарии:** bug bounty, CTF/HTB, Red Team и планирование операций.
- **Настоящие security-инструменты:** Nmap, Nuclei, FFuf, WPScan, Subfinder, Shodan, Censys, SSH, SMB, RDP, ADB и exploit tooling.
- **Контроль оператора:** проверка scope, одобрения R0–R4, закреплённые контейнеры и журнал всех действий.
- **Любая подходящая модель:** OpenAI, Anthropic, Gemini, Ollama и OpenAI-compatible endpoints.

<p align="center">
  <img src="src/samurai_ai/assets/samurai-demo.en.gif" width="1100" alt="Анимированное демо Samurai AI: модели и health, read-only скоуп, approval, Evidence Chain, копирование с клавиатуры, F2, ASCII и подтверждённый отчёт">
</p>

<p align="center">
  <sub>Демо с английским интерфейсом: план → одобрение → запуск инструмента → находка · <a href="src/samurai_ai/assets/samurai-tui.ru.png">Статичный скриншот</a></sub>
</p>

## Установка

macOS и Linux, без root и без Python:

```bash
curl -fsSL https://raw.githubusercontent.com/0nlyr00t/Samurai-AI/main/install.sh | bash
```

Установщик берёт бинарник последнего релиза, сверяет sha256 и, если установлен `cosign`, проверяет Sigstore-подпись с привязкой к identity release-workflow; расхождение — отказ до установки. Ставит в `~/.local/bin` и добавляет каталог в PATH.

- конкретный релиз: `... | bash -s -- --ref <tag>`
- `--dry-run` — показать план без изменений
- `--force-uv` — поставить из тега через uv вместо бинарника

Релизы собираются под linux-x86_64, linux-arm64, darwin-arm64 и windows-x86_64. На платформах без артефакта (Intel Mac) установщик собирает из тега через uv. Для песочницы нужен Docker.

Обновление: `samurai update` (`--check` — только проверка версии). Проверка подписей — [`md/compatibility.md`](md/compatibility.md).

## Быстрый старт

Проверьте окружение и запустите детерминированную разведку на собственной машине. Модель и API-ключ не нужны; при первом запуске Docker может загрузить образы инструментов.

```bash
samurai doctor
samurai discover 127.0.0.1 --yes
```

Для операции с ИИ-агентом против сервиса, запущенного на вашей машине:

```bash
export OPENAI_API_KEY="ваш-ключ"
printf '%s' "$OPENAI_API_KEY" | samurai secret add openai-api-key --stdin

samurai run "Local lab" \
  --mode ctf-htb \
  --include 127.0.0.1 \
  --task "Найти открытые сервисы и описать поверхность атаки" \
  --model openai/gpt-4o-mini@v1
```

Нужен интерактивный режим? Запустите `samurai tui` из рабочей директории. Откроется новый draft с логотипом Samurai и данными модели; прошлые операции остаются вкладками. Если доверия к директории нет, появится trust-диалог, а не стартовый выбор проекта.

<details>
<summary><strong>Удаление</strong></summary>

```bash
curl -fsSL https://raw.githubusercontent.com/0nlyr00t/Samurai-AI/main/uninstall.sh | bash
```

Сносит бинарник, PATH-блок, состояние (`~/.config/samurai`) и образы белтов. `--keep-state` оставляет состояние, `--yes` не спрашивает, `--dry-run` показывает план; без терминала скрипт ничего не удаляет молча.

</details>

## Возможности

<details>
<summary><strong>Открыть полный список возможностей</strong></summary>

**Операция.** Без явной цели операция начинается с пустого fully denied scope — loopback не добавляется неявно. Scope расширяется только с подтверждением: `scope add` спрашивает, если правило действительно расширяет границы, и молчит, если цель уже покрыта. Четыре режима (Bug Bounty, CTF/HTB, Red Team, Operation Planning), проверяемый lifecycle, include/exclude scope для домена, wildcard, URL origin и IP/CIDR, неизменяемые доказательства с SHA-256, находки от кандидата до отчёта, снимки, откат, форк, сверка восстановления.

**План и одобрения.** Задачи с зависимостями, стадии и гейты, артефакты-требования, риски R0–R4. Исполнение выше R0 ждёт одобрения оператора; режимы `ask`, `yolo`, `never` и поаргументные правила `allow|ask|deny` держат политику вне модели.

**Маршрут модели.** Необязательная `model.execution` принимает ход после чек-листа и первого наблюдаемого shell-результата. Передача происходит между раундами, сохраняется после перезапуска и управляется через `/handoff`; `model.fast` остаётся независимой настройкой.

**Правила генерации.** Per-operation `/guard` проверяет текст и аргументы инструментов. `remind` возвращает замечание после результата; `interrupt` отбрасывает частичный ответ и повторяет раунд без выполнения вызова — с ограниченным числом попыток и честным `BLOCKED`.

**Независимая рецензия.** `/reviewer on <model> [fallback]` включает фоновую проверку новых redacted сообщений только для одной операции. Короткие заметки возвращаются основной модели и в журнал; blocker — видимый совет, а не скрытая власть над выполнением. Ошибки рецензента изолированы от операции.

**Измеримые эксперименты.** `/experiment start <metric> <lower|higher> <limit> | <command>` одобряет и фиксирует benchmark. Агент итерирует shadow-гены со строгим measured keep/discard и ограниченным auto-resume; неудачные кандидаты retire-ятся, active genes и promotion остаются вне цикла.

**Парные бенчмарки.** `eval bench` измеряет TUI chat loop или существующий CLI/Swarm path. Локальные vulnerable/patched suites запускаются автоматически с проверенными target snapshots, seed и ground truth; validated recall и precision вычисляются по независимым proof-артефактам, а не по заголовкам находок. `eval bench-compare` применяет efficacy/cost/regression/safety gates ко всем повторам. Подробнее — [`md/harness-benchmark.md`](md/harness-benchmark.md).

**Корректность доказательств.** Candidate-находки не закрывают vulnerability tasks и goals. Строгое доказательство требует независимого verifier и отдельного от proposal verification ToolRun. Находки дедуплицируются по asset, parameter, root cause и actor; learning rewards идемпотентны и начисляются только за независимо подтверждённые находки.

**Инструменты.** `recon.subfinder-passive`, `recon.dnsx-resolve`, `recon.httpx-probe`, `scan.nmap`, `scan.nuclei`, `scan.wpscan`, `fuzz.ffuf`, `research.search`, `research.read`, `intel.shodan`, `intel.censys`, `loot.scan` (креды из тела), удалённое администрирование (ssh, SMB, RDP-проба, ADB), виртуалки и диски, сборка и запуск эксплойтов. Новый инструмент описывается JSON-манифестом; пакеты инструментов, профилей и плейбуков ставятся плагинами с sha256 на каждый файл.

**Песочница.** Docker-профили с закреплённым digest, `--cap-drop ALL`, read-only корень, лимиты CPU, памяти и PID, scoped egress-прокси с DNS pinning и аудитом соединений. Белт разложен по радиусу поражения: админский образ без компилятора, exploit-образ без чужих ключей.

**Импакт.** Лестница `read → write → auth-bypass → data-export → rce` с баллами, порогом отчётности и бюджетом эскалации; отчёт не выпускается по находкам ниже порога. Трафик, вывод и файлы сохраняются артефактами.

**Ход поисков.** Вкладка «Ход» показывает, сколько задач на брутфорс, фазинг и password spray сделано из всего (полоса, процент, счётчик, обновление раз в три минуты) и держит на виду главные находки — по severity, живьём, без глухих дедлайнов.

**Остановка и журнал.** `Ctrl+C` всегда означает cancel, даже при выделении: он останавливает прогон, а не приложение — текущий шаг доходит до результатов, гипотезы проверяются, вывод печатается, и только потом работа встаёт. Второе нажатие выходит. На macOS выделение копируется через `Cmd+C`, в Linux — через `Ctrl+Shift+C` (тоже доступно на macOS). Отпускание мыши также копирует выделение по умолчанию, поэтому копирование работает и в терминалах, перехватывающих `Cmd+C`. Серые строки процесса свёрнуты в одну строку и раскрываются `Ctrl+E`, Enter или кликом; при сбое раскрываются сами. Двойной клик выделяет слово.

**Сессия.** Демон на локальном unix-сокете: работа переживает закрытый терминал, второй клиент или экран TUI (`Ctrl-D`) подключается к потоку, отвечает на вопросы агента и одобряет шаги. Сокет 0600, read-only клиенты, права решает общая таблица доступа.

**Удалённый демон.** `attach --ssh host` работает с демоном на другой машине через форвард его сокета; права остаются на удалённой стороне.

**Локальные инструменты.** На машине оператора `samurai` берёт уже установленные инструменты нативно, без shell: executable и argv выбирает проверенный рецепт каталога, scope и одобрения остаются обязательными. `samurai tool capabilities` показывает окружение и найденные бинари, ничего не меняя; отсутствующий инструмент ставится по рецепту — `tool provision <id> --dry-run` печатает платформу, пакет, команды, привилегии и healthcheck и ничего не меняет, установка идёт отдельным одобрением (`sudo -n`, без пароля в модели) и без успешного healthcheck инструмент не считается готовым. Повторная установка — no-op, после сбоя нужен новый запуск. Модель называет только `tool_id`: ни имён пакетов, ни install-команд. Подробности — [`md/local-tools.md`](md/local-tools.md).

**Оффлайн-режим.** `--offline` у операции запрещает удалённые модели и инструменты, которым нужен интернет; отказ с причиной приходит до попытки, `offline check` показывает, что отказано.

**Просмотр в браузере.** `samurai web <op>` — сводка, журнал, план, находки, скачивание отчётов. Только `127.0.0.1`, одноразовый токен в ссылке, без записи.

**Без модели.** `samurai discover <цели>` — порты, проба, шаблоны: детерминированный конвейер без ключа и без единого вызова модели, для CI и оффлайна. `samurai doctor` проверяет окружение (docker, права каталога, образы, ключи) и печатает команду установки под ОС.

**Запуск.** `samurai run "<имя>" --mode … --include … --task … --model …` создаёт операцию, план и ведёт его до конца; `--detach` оставляет работу демону. Префлайт проверяет достижимость цели, `--fallback` задаёт вторую модель. Новые операции по умолчанию используют persisted engine writer (scheduler shadow), один раз вычисляемый из `agent.exploration_mode`/`agent.scheduler_mode` и сохранённый за операцией; `run` или `operation create --exploration-mode legacy|shadow|engine --scheduler-mode shadow|ranked` переопределяет режим, а structured Planner требует проверенный OpenAI-compatible маршрут с structured output. `operation explore <id> --to engine --expected-epoch <n>` — явная миграция после остановки и drain/reconciliation; restart или флаг другой команды никогда не меняет writer существующей операции. `settings set agent.exploration_mode legacy|shadow` откатывает default для новых операций и блокирует новый engine dispatch, не переписывая существующие; `agent.scheduler_mode=ranked` — opt-in A/B scheduler, который только ранжирует уже готовые intents. В engine-операции новая находка ставит системный verification intent, который выполняет отдельный verification worker: только независимо воспроизведённая находка становится validated, опровергнутая — false positive, а blocked/inconclusive остаются видимыми блокерами. Применимые methodology cells планируются в пределах лимита открытых intents, закрываются доказательством, exact scoped negative или явным waiver оператора (`operation waive-coverage`) и блокируют engine completion, пока не разрешены; worker получает все parent facts и старые continuations без увеличения компактного frontier. Goal-driven ход TUI для engine-операции запускает тот же persisted driver в фоновом worker thread, продолжает работу в скрытой вкладке, отправляет follow-up через operator intents и разделяет guarded завершение цели с CLI/Swarm; `eval bench --exploration-mode legacy|engine` измеряет выбранный TUI или CLI adapter.

**Отчёты и экспорт.** Markdown, JSON, HTML, PDF и досье операции только из проверенных находок, redaction секретов, NDJSON-экспорт журнала, экспорт кампании в CALDERA и VECTR.

**Автономность.** Шаг внутри плана выбирает агент, включая оценку импакта; снаружи рамки: scope, риск-классы, одобрения, субагенты на задачах, память кампании, уроки из закрытых находок, навыки, которые агент сам выучивает из своих успешных операций (с гейтом перед переиспользованием), genes с фитнесом из eval, evaluation harness, headless-режим для CI.

**Интерфейс.** TUI с лентой из блоков: прогон инструмента — свёрнутый блок со статусом и ошибкой в заголовке, клик или Enter раскрывает; текст выделяется и копируется в любой момент (`Cmd+C` / `Ctrl+Shift+C`); id задач, находок, артефактов и одобрений кликабельны — сводка в ленте, Enter открывает полный экран деталей. Модель, провайдер и reasoning находятся у поля ввода; статус-бар сохраняет часы хода, текущий инструмент, контекст и notices, подробный usage и статус движка открываются по F2 (также `/status`). `Ctrl+W` закрывает вкладку без удаления операции; необратимое удаление требует явного подтверждения. Вкладки журнала, плана, находок и доступа, палитра действий, доски, оверлей клавиш; RU/EN; пять тем; перебиндинг клавиш. CLI с устойчивым контрактом кодов возврата.

</details>

## Как это устроено

1. Операция фиксирует режим, цель и scope.
2. План разбивает работу на задачи с зависимостями и гейтами.
3. Агент предлагает шаги; риск выше R0 ждёт одобрения.
4. Инструмент исполняется в контейнере, выход за scope режет прокси.
5. Результат становится артефактом с хешем и парой трафика.
6. Находка поднимается по лестнице импакта только с доказательством.
7. Отчёт собирается из подтверждённого.

Детали реализации и ограничения — [`md/capabilities.md`](md/capabilities.md) и [`md/threat-review-security-tools.md`](md/threat-review-security-tools.md).

## Документация

- [`md/local-tools.md`](md/local-tools.md) — локальные инструменты, установка и её границы.
- [`md/optin-platform-checks.md`](md/optin-platform-checks.md) — ручные проверки на живых платформах.
- [`md/requirements.md`](md/requirements.md) — требования.
- [`md/development-plan.md`](md/development-plan.md) — этапы, acceptance criteria, статус.
- [`md/threat-review-security-tools.md`](md/threat-review-security-tools.md) — разбор инструментов и остаточные риски.
- [`md/compatibility.md`](md/compatibility.md) — совместимость и проверка подписей релизов.
- [`md/capabilities.md`](md/capabilities.md) — полный перечень возможностей и операторские команды.
- [`SECURITY.md`](SECURITY.md) — как сообщать об уязвимостях.
- [`Agent.md`](Agent.md) — handoff для разработки.

## Поддержать проект

Если подход Samurai AI вам полезен, **поставьте репозиторию звезду**: так вы сможете следить за новыми релизами и поможете другим специалистам найти проект. Замечания и вклад приветствуются через [issues](https://github.com/0nlyr00t/Samurai-AI/issues) и pull request.

## Лицензия

Apache-2.0 — см. [`LICENSE`](LICENSE). Использование, форк и вклад в код допускаются на условиях лицензии; патентный грант включён.

## Состояние

Активно развивается. Основной режим — локальный. Удалённый доступ к демону по SSH и плагины на манифестах уже поддерживаются.

## Авторизация

Только авторизованный security research: CTF/HTB, Bug Bounty в рамках правил программы, Red Team с явным разрешением владельцев систем. Вне согласованного scope не используйте.
- рельс стадий атаки, блоки доступов/секретов, чек-лист хода модели
