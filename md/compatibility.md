# Политика совместимости Samurai AI

Действует с релиза 0.1.0. До версии 1.0.0 minor-релизы могут менять детали,
помеченные ниже как «pre-1.0»; все ломающие изменения фиксируются в changelog
релиза.

## Публичный контракт (стабильный в пределах major-версии)

- **CLI**: команды верхнего уровня (`operation`, `plan`, `task`, `tool`,
  `model`, `agent`, `swarm`, `playbook`, `report`, `challenge`, `roe`,
  `scenario`, `memory`, `skill`, `events`, `headless`, `eval` и др.).
  Переименование или удаление команды — только в major-релизе. Флаги —
  pre-1.0.
- **Exit codes**: 0 — успех, 1 — негативный доменный исход (deny, regression,
  unmet expectations), 2 — ошибка использования/домена/approval. Контракт
  зафиксирован тестами (`tests/integration/test_exit_codes.py`) и не меняется
  никогда внутри major-версии.
- **Журнал событий**: типы событий (`operation.created`, `model.call`,
  `agent.run.*`, …) только пополняются; существующие типы и семантика
  payload не удаляются и не меняют значение. Новые поля в payload —
  additive, потребители обязаны игнорировать неизвестные поля.
- **Экспорты**: NDJSON журнала (одно событие на строку, поля
  id/created_at/event_type/payload), VECTR subset `vectr-campaign@v1`,
  CALDERA pack layout (`adversaries/*.yml` + `abilities/<tactic>/*.yml`),
  eval suite/report JSON — версионируются полем `version`/`suite_version`;
  reader старой версии формата не обязан читать новую.

## Legacy planning compatibility (A10)

- Production-планирование новых операций идёт через `ExplorationEngine` и
  `AgentOrchestrator.run_intent()`. Compatibility API для persisted `legacy`
  операций и rollback `agent.exploration_mode=legacy|shadow`:
  `AgentOrchestrator.run_task()`, `resume()`, `repair_interrupted()`,
  `ChatController._chat_loop()`, CLI `agent run` и legacy path `SwarmService`.
- `_plan()` больше не метод production orchestrator: fixed-step planning живёт в
  `agents/legacy_planner.py`; старый goal-driven TUI loop — в
  `tui/legacy_chat.py` за тонким делегатом `_chat_loop()`.
- Окно поддержки: legacy compatibility API сохраняются через `0.21.x`
  (включительно); удаление возможно не раньше `0.22.0` и только с записью в
  changelog. Persisted `legacy` операции продолжают исполняться в этом окне.

## База данных (SQLite)

- Миграции только вперёд и применяются автоматически при открытии БД
  (`Database.initialize` идемпотентен, цепочка v1→vN покрыта
  `tests/integration/test_migration_chain.py`).
- Downgrade БД (открытие базы новой версии старым бинарём) не
  поддерживается. Перед апгрейдом делайте снапшот через
  `Database.backup()` (sqlite online backup) или копию файла при остановленном
  приложении.

## Production autonomy и платформы

Unattended режим (`agent.autonomy`, live bench, `--auto-approve`) имеет более
строгую границу, чем development ASK. Reference platform — Linux с bubblewrap
и/или Docker. `shell.exec` требует `sandbox write|strict` и trusted root; native
recipe запускается под bwrap; remote driver без Docker требует bwrap. Если
изоляции нет, запуск отклоняется с причиной вместо unconfined fallback. На macOS
интерактивный ASK сохраняет прежние предупреждения, но unattended fallback без
Docker/bwrap запрещён. Direct-network инструменты (nmap) по-прежнему проверяют
scope только до spawn и не получают scoped egress audit; production readiness
не утверждает обратное.

## Модели и провайдеры

- Model id имеет формат `<provider>/<model>@v<N>`; регистрация модели без
  версии отклоняется.
- Смена провайдера/endpoint для существующего model id — конфигурационное
  изменение, отражается в журнале (`model.call` payload), но не ломает
  чтение старых журналов.

## Сборки и подписи

- sdist/wheel воспроизводимы побитно при фиксированном `SOURCE_DATE_EPOCH`
  (проверяется `packaging/check_reproducible.sh` в CI).
- Целевые платформы релиза: linux-x86_64, linux-arm64, darwin-arm64,
  windows-x86_64. linux-arm64 собирается кросс-сборкой под QEMU в контейнере и
  там же проходит smoke-тест. Intel-маки готового артефакта не получают:
  установщик на `darwin-x86_64` уходит на сборку из тега через uv — PyInstaller
  не умеет `--target-arch` вместе с `.spec`, а отдельный раннер под уходящую
  платформу не окупается.
- Standalone-бинарники (PyInstaller) побитно не воспроизводимы; доверие к
  ним обеспечивается keyless-подписью Sigstore в release workflow
  (сертификат выдаётся на GitHub Actions OIDC-identity репозитория).
- Проверка артефакта релиза:
  `cosign verify-blob --bundle <file>.bundle <file>
  --certificate-oidc-issuer https://token.actions.githubusercontent.com
  --certificate-identity-regexp
  https://github.com/0nlyr00t/Samurai-AI/.github/workflows/release.yml`
