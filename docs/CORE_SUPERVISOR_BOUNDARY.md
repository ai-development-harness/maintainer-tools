# Разработка AI Development Harness

Этот репозиторий содержит документы разработки самого Harness. Они не входят в Harness Distribution, не копируются через **Use this template** и не являются обязательными документами устанавливаемого проекта.

## ADR-H-001. Границы Core, Supervisor и Runtime Adapters

- Статус: принято для программы [#392](https://github.com/ai-development-harness/ai-development-harness-template/issues/392).
- Дата: 2026-12-30.
- Основание: [#393](https://github.com/ai-development-harness/ai-development-harness-template/issues/393).

### Компоненты и ответственность

| Компонент | Отвечает за | Не отвечает за |
| --- | --- | --- |
| Project Knowledge | REQ, ADR, STEP, code, tests, reviews и Evidence в Git проекта | Процессы AI runtime и локальные сессии |
| Deterministic Core | State machine, CTS, transitions, validation, canonical writers, execution state и side-effect safety | Запуск Claude/Codex, сессии, worktrees и параллельное планирование |
| External Supervisor / Runtime Host | Запуск и остановку AI runtime, независимые jobs/sessions, worktrees, scheduling и process logs | Изменение canonical state в обход Core |
| Runtime Adapters | Provider-specific lifecycle, auth и normalized events | Семантику STEP, команд и переходов |

Core остаётся в `.harness/tools/**` и связанных canonical contracts. `harness-dispatch.py` и другие Core tools не запускают AI runtime и не управляют его процессами. В целевой архитектуре Supervisor является отдельным внешним компонентом и должен использовать публичный машинный интерфейс Core, а не прямую запись в execution state или canonical artifacts.

Существующий [`RUNTIME_ADAPTER_CONTRACT.md`](https://github.com/ai-development-harness/ai-development-harness-template/blob/v0.16.2/.harness/docs/RUNTIME_ADAPTER_CONTRACT.md) задаёт provider-neutral контракт. Его deterministic helpers описывают решения adapter, но не становятся process supervisor.

### Единый lifecycle и машинный интерфейс

1. Интерактивный и unattended режимы используют одну STEP state machine и одну CTS. Автономность не создаёт параллельную state machine.
2. В рамках [#394](https://github.com/ai-development-harness/ai-development-harness-template/issues/394) основным машинным входом должен стать типизированный versioned JSON API. Canonical строковые команды сохраняются как UX/compatibility surface над той же семантикой.
3. Supervisor должен передавать структурированные proposals и получать typed handoff/result. Он не повторяет validation и transition rules собственной реализацией.
4. Runtime metadata не меняет содержание REQ/ADR/STEP и не попадает в их semantic fingerprints.

### Историческая совместимость

Новые правила применяются к новым задачам и executions в соответствии с их policy. Завершённые REQ/ADR/STEP/REVIEW/Evidence и historical completion proofs не инвалидируются задним числом. Миграции обязаны читать поддерживаемые исторические схемы без пересмотра прежнего PASS.

Изменение ADR-H-001 требует нового maintainer-решения; существующий текст не переписывается задним числом для оправдания уже выполненного изменения.

## Freeze на время программы [#392](https://github.com/ai-development-harness/ai-development-harness-template/issues/392)

Перед реализацией и review каждого логического PR проверить:

- [ ] Новые canonical команды не добавляются без отдельного ADR, меняющего границы этой программы.
- [ ] Новые Python scripts не создаются, если функциональность может жить в существующем модуле или параметре.
- [ ] Новые self-test файлы не создаются ради одного сценария, если case можно добавить в существующий test harness.
- [ ] Release pin, `harness.lock.json`, `harness-update-graph.json` и генерируемые release-файлы не изменяются вручную в логическом PR.
- [ ] Release notes и release-артефакты собираются централизованно, а не в отдельных задачах программы.
- [ ] Каждый затрагивающий format, ownership или updater PR прогоняет upgrade fixture из реального tag `v0.16.2`.
- [ ] Старый интерактивный workflow Codex/Claude продолжает работать; новые unattended-ограничения включаются только для новых задач и режимов.
- [ ] В Core не добавляются unbounded event log, transcripts или полные выводы процессов; process observability принадлежит будущему Supervisor.
- [ ] Patch release не выпускается на каждый косметический PR; изменения накапливаются в один release candidate.
- [ ] Один PR содержит один логический пласт; future/unrelated cleanup в него не включён.

## Защита trust boundary

[`CODEOWNERS.example`](CODEOWNERS.example) задаёт owners для Core tools, policy, transitions, runtime settings и GitHub integration в `ai-development-harness-template`. При переносе в `ai-development-harness-template/.github/CODEOWNERS` необходимо учитывать updater ownership `.github/**`: maintainer identity не должна распространяться в consumer-проекты. Это ownership-изменение относится к [#396](https://github.com/ai-development-harness/ai-development-harness-template/issues/396) и не выполняется неявно вместе с ADR-H-001.

CI warning `Flag Harness trust boundary changes` в [`harness-integrity.yml`](https://github.com/ai-development-harness/ai-development-harness-template/blob/v0.16.2/.github/workflows/harness-integrity.yml) помогает reviewer увидеть затронутые пути. Warning не блокирует merge и не заменяет CODEOWNERS, required checks и независимое review.

### Checklist владельца репозитория

Проверяются фактические настройки `ai-development-harness-template`, а не только наличие файлов в Git:

- [ ] `main` защищён от force-push и удаления; изменения проходят через Pull Request.
- [ ] Для `main` включены required checks `Validate Harness`, `Validate Windows boundaries` и `Validate Python 3.11 compatibility`; устаревший или отсутствующий check не допускает merge.
- [ ] После изменения updater ownership в [#396](https://github.com/ai-development-harness/ai-development-harness-template/issues/396) пример CODEOWNERS перенесён в `ai-development-harness-template/.github/CODEOWNERS`, owners заменены на актуальных maintainers и для trust-boundary paths требуется code-owner review.
- [ ] Новый commit после review отзывает устаревший approve для trust-boundary paths.
- [ ] Release tags `v*` защищены от перезаписи и удаления; создание допускается только release maintainers.
- [ ] CI warning о trust boundary сохранён и описан как вспомогательный сигнал.
- [ ] Дата проверки и ссылки на действующие rulesets записаны в PR или issue [#393](https://github.com/ai-development-harness/ai-development-harness-template/issues/393).

Публикация release candidate до завершения этого checklist не допускается.
