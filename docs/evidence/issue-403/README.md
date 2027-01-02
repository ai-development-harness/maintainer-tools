# Issue #403 — матрица реального upgrade с `v0.16.2` и distribution report

`qualify.py` — воспроизводимый maintainer-only runner квалификации #403 и сборщик distribution-отчёта. Это доказательство (evidence) разработки, а **не** нормативный runtime contract: скрипт и отчёты живут в `maintainer-tools` (`docs/evidence/**`), не входят в Harness Distribution, не копируются в consumer-проекты и не меняют freeze программы (`docs/CORE_SUPERVISOR_BOUNDARY.md`).

Скрипт использует только Python 3.11+ stdlib. Модули конкретного checkout (`harness_update`, `planning_contract`, `review_contract`, `control_api`, `execution_status` и др.) никогда не импортируются в процесс runner-а: все их вызовы выполняются в отдельных `python3 -B -c` subprocess-ах с явным `sys.path.insert(0, tools_dir)` и `cwd=root`, либо штатными CLI. Внешний updater вызывается **только CLI**: `python3 <candidate_tools>/harness-update.py check|apply --root <scenario> --to <candidate_tag> --source-url <mirror> --json`. Запуск строго последовательный (без `--jobs`); timeouts: управляющие git — 60 с, updater/recover/validate — 300 с, ожидание marker в interruption-точке — 120 с; subprocess-ы запускаются с `start_new_session=True`, при timeout и для SIGKILL-проб убивается вся process group.

Все теги, ветки, коммиты и изменения создаются **только** во временных git-копиях и ephemeral mirror в `/tmp`. Основные checkout-ы (`ai-development-harness-template`, `maintainer-tools`, `release-canary` и их worktree) не получают ни тегов/веток, ни коммитов, ни правок release pin/lock/graph.

## Подготовка кандидата, baseline tag и mirror

- В начале runner проверяет локальный `git rev-parse refs/tags/v0.16.2^{commit}` в `--template-repo` (равен `--baseline-commit`, default `16e0ab8d30f65687c4ff2e5b6210d37d318513c0`) и сверяет с `git ls-remote origin refs/tags/v0.16.2` (при доступности remote; OID фиксируется в JSON вместе с `remoteVerified`). Точный commit OID baseline пишется в JSON.
- Каждый сценарий стартует из clean checkout тега `v0.16.2`. Сначала собирается `fixture_base` (эталонное fixture-дерево, baseline коммитится в отдельной temp git repo). Для каждого подпрогона instance создаётся через `git clone --no-local fixture_base instance` и к нему применяется детерминированный `apply_scenario_overlay(instance)` (dirty/staged/untracked/local state и mode-специфичные изменения вроде `chmod 0o600`). Перед каждым подпрогоном снимается `S0 = snapshot(root)` и сверяется с эталонным `S0`.
- **Влияние host umask**: на хосте с umask `0002` `git checkout` создаёт файлы `0o664`, а retirement в `harness_update` сравнивает полные POSIX permissions (`stat.S_IMODE`) с Git `100644` (`0o644`) — иначе все pristine файлы выглядят mode-modified и передаются в `handedOver` вместо удаления (та же нормализация используется в `issue-396/reproduce.py`). Runner нормализует tracked file modes к `0o644`/`0o755` по `git ls-files --stage` после каждого clone/checkout. Поэтому `0o600` для файла сценария 6 ставится в overlay **после** clone, а не в коммите fixture (git хранит только `100644`/`100755`).
- `release.py prepare` (`<maintainer_tools>/scripts/release.py --config config/release.json prepare --repo-dir ... --version v0.17.0 --transition-kind standard`) **не делает commit** (в workflow commit выполняет отдельный шаг). Runner в режиме `--prepare-disposable` клонирует `--candidate-source` во временную копию, при необходимости делает checkout `--candidate-source-sha`, запускает `prepare` и `release.py verify`, проверяет что изменены ровно 3 release-файла (`.harness/manifest.yaml`, `.harness/harness.lock.json`, `.harness/harness-update-graph.json`), коммитит их в disposable копии и проверяет `validate.py --mode ci` (PASS). `HEAD` этой копии — prepared commit кандидата. Release pin/lock/graph нигде не редактируются вручную.
- Ephemeral mirror (`git clone --mirror` из disposable/кандидат-репозитория в `/tmp`): `refs/tags/<candidate_tag>`, `refs/heads/<default_branch>` и `refs/remotes/origin/<default_branch>` обновляются через `git update-ref` на `prepared_commit`. Оба branch ref важны, потому что `GitSource.resolve_branch()` предпочитает `refs/remotes/origin/<default_branch>` локальному branch ref (образец — `_prepare_mirror` в `release-upgrade-qualification.py` кандидата). Runner проверяет `source.default_branch` из policy кандидата, все три routing ref и `refs/tags/v0.16.2` в mirror (последний обязан указывать на реальный `16e0ab8...`).
- Retired managed paths вычисляются как пересечение удалённых между `v0.16.2` и кандидатом путей с `harness_owned` в policy `v0.16.2` (класс ownership считается через `classify_ownership` (на `v0.16.2` — `_classify`) кода каждого ref в отдельном subprocess с policy каждого ref). Фактический список — **26 путей** (проверяется в runner и пишется в отчёт), включая `.harness/docs/ISSUE_382_VERIFICATION.md` и `.harness/docs/RELEASE_QUALIFICATION.md`.

## Семь сценариев

Все ID: `s1-uninitialized`, `s2-after-init`, `s3-in-progress-local-state`, `s4-completed-v1-v2-v3`, `s5-custom-paths-local-skills`, `s6-modified-retired-docs`, `s7-dirty-worktree`.

Общие проверки на внешнем installer пути (для всех 7 сценариев):
- `snapshot(root)` = `{rel_posix: [sha256_hex, mode_oct]}` для всех файлов вне `.git`, `__pycache__`, `*.pyc` и временного `.harness/local/update-journal` (наличие/отсутствие `journal.json` проверяется явно), плюс ключ `__git_index__` с sha256 байт `.git/index`. Symlink учитывается по хешу target и lstat mode.
  - При сравнении между разными clone (эталон `S0` и новый instance) `__git_index__` исключается, так как Git index содержит inode/mtime stat cache; при сравнении до/после на **одном и том же** instance (CHECK, BLOCKED, recover, rollback, повторный NO_UPDATE) сравнивается полный snapshot **включая** `__git_index__`.
- External `CHECK` → фактический `status: "PASS"`, exit 0, read-only (полный snapshot до/после идентичен, включая `.git/index`).
- External `APPLY` через `settle` (повторяет до 5 попыток пока результат `UPDATER_RELOAD_REQUIRED` в `status` или `reasonCode`) → итог `status: "UPDATED"`.
- Повторный `APPLY` → `status: "NO_UPDATE"` (`repositoryMutated: false`), snapshot до/после не меняется.
- Lock и manifest после update: `.harness/harness.lock.json` имеет `release == candidate_tag[1:]`, `source.ref == candidate_tag`, `source.commit == prepared_commit` (updater пишет `source.commit` из `resolve_tag` immutable тега в mirror); `manifest.yaml` `release` равен plain-версии. В самом release snapshot кандидата `lock.source.commit` намеренно отсутствует (это проверяет `release.py verify`: self-pin невозможен до создания release commit).
- Все pristine retired удалены (кроме явно сохранённых customization-файлов s6); явный список `protected_paths` сценария сохранён по exact bytes и mode.

Содержимое сценариев:

1. **s1-uninitialized**: чистый tag, `initialized: false`, без INIT. External CHECK/APPLY/`NO_UPDATE` + отдельная копия с **embedded** updater `v0.16.2` (`harness-update.py` внутри сценария без `--root`, `cwd=scenario`): legacy CHECK (`PASS`) + APPLY (`UPDATED`) + `NO_UPDATE`, retired удалены, lock обновлён.
2. **s2-after-init**: реальный INIT — `docs/PROJECT.md`, `REQ-001` с обратной ссылкой `steps`, валидный `ADR-001` (`status: accepted`, `requirements: [REQ-001]`, `steps` + обратные ссылки `adrs` в REQ/STEP), `STEP-001` без `mutation_paths`, projections через `write_projections` и 2 INIT-REVIEW по `init_review_basis`, затем CLI `finalize-project-init.py --name ... --json` → `INITIALIZED`, commit, `validate.py --mode ci` PASS на `v0.16.2` до upgrade. Пост-upgrade: STEP `completed` не становится (остаётся исходным), `mutation_paths` не появился, `mutation_scope_issues(root, task, required=False) == []`; новый Machine API `control_api.invoke` `StartOrResumeStepRun` для старого STEP без `mutation_paths` возвращает `status: "BLOCKED"` и `error.code == "MUTATION_PATHS_REQUIRED"`. Дополнительно `write_plan_draft` кандидата с `mutationPaths: None` проверяется на typed ошибку `SemanticArtifactError.code == "MUTATION_PATHS_INVALID"` (ошибка возникает до записи файла).
3. **s3-in-progress-local-state**: initialized проект с `STEP-001` `status: in_progress` и активной реальной execution от `start_dispatch(root, "STEP PLAN STEP-001")` (`status: SEMANTIC`, execution `running`, `execution-status.json` непустой). Сохранённые bytes `execution-status.json` применяются в overlay каждого instance, поэтому `S0` воспроизводим между подпрогонами. После CHECK/APPLY STEP остаётся `in_progress` и `execution-status.json` (и локальный state в целом) не изменились байт-в-байт относительно `S0`; lock/manifest на кандидате. На `after_cleanup` прерывании **до** `recover` проверяется, что иностранный writer `execution_status.execution_state_lock(root)` падает с `UPDATE_IN_PROGRESS`, а последующий `recover` отрабатывает штатно.
4. **s4-completed-v1-v2-v3**: initialized baseline + 3 реально завершённых STEP `STEP-001/002/003` через `plan`/`run_step_verification`/`review` (`verification-high-risk-self-test` тега): REVIEW v1 (без `finding_contract` и секции `## Machine-readable findings`), v2 (`finding_contract: 2`, `"schemaVersion": 2`), v3 (исходная v3). Каждый STEP коммитится отдельным коммитом после своего REVIEW, существующий REVIEW после своего первого commit никогда не меняется. До upgrade: `step_completion_proof` `complete=True`, `validate_review_report == []` для всех, immutability `[]`, `validate.py --mode ci` PASS на `v0.16.2`. После upgrade на кандидате: все 3 STEP `completed`, REVIEW файлы побайтно равны pre-update (`s0`), `mutation_paths` не добавился, `step_completion_proof` `complete=True`, `validate_review_report == []`, `validate_review_immutability(ci_mode=False) == []`, `validate.py --mode manual` PASS; затем managed update changes коммитятся в disposable копии и `validate.py --mode ci` проходит PASS. Non-retroactivity проверяется также через Machine API (`MUTATION_PATHS_REQUIRED`) и `MUTATION_PATHS_INVALID` — новые правила и `host attestation` не применяются задним числом к историческим REVIEW.
5. **s5-custom-paths-local-skills**: перенесены `sources.requirements` → `custom/requirements`, `protocol.taskDirectory` → `custom/tasks`, `protocol.reviewDirectory` → `custom/reviews` (scaffolding `TEMPLATE.md`/`README.md` скопирован в custom каталоги; canonical `REQ-001`/`ADR-001`/`STEP-001` созданы в custom каталогах). Реальный INIT `finalize` прошёл `INITIALIZED`, `validate.py --mode ci` PASS на `v0.16.2` с 0 ошибок (проверено фактическим прогоном — fallback на другие `protocol.*` не понадобился).
   - **`protocol.file` не меняется**: это bootstrap-fixed путь (`.harness/docs/EXECUTION_PROTOCOL.md`); `validate.py` (`fixed_bootstrap_paths`) явно запрещает relocation `protocol.file` (равно как `repository.harnessPolicy`, `harnessUpdatePolicy`, `harnessValidation`, `harnessCI`) до того, как project configuration может быть применена. Runner проверяет, что после upgrade `protocol.file` остался `.harness/docs/EXECUTION_PROTOCOL.md`, а перенесённые `sources`/`protocol` пути неизменны.
   - Добавлен project/third-party skill `.agents/skills/local-custom-skill/SKILL.md` с валидным frontmatter (`name`, `description`) и пользовательские файлы `docs/local-user-notes.md` и `custom/data/keep.bin` (произвольные binary bytes, mode `0o600` в overlay). Класс ownership skill проверяется через `harness_update.classify_ownership` — фактическое значение `null` (не `harness_owned`, т.к. policy перечисляет core skills поимённо и не владеет соседними project skills); класс записывается в JSON (`localSkillOwnershipClass` и `candidateSkillOwnershipClass`). Все custom/user/skill файлы побайтно и по mode неизменны после upgrade.
6. **s6-modified-retired-docs** и точная семантика расхождения:
   - Два retired файла — `.harness/docs/ISSUE_382_VERIFICATION.md` и `.harness/docs/RELEASE_QUALIFICATION.md` — изменены customization-строкой и закоммичены; для второго overlay ставит mode `0o600` (проверено, что `preserve` в `_path_plan` кандидата не переписывает файл и сохраняет и bytes, и `0o600`).
   - **(a) Embedded updater `v0.16.2`** на отдельной копии: и `check`, и `apply` возвращают JSON `status: "BLOCKED"` (фактический `reasonCode`: `CURRENT_RELEASE_DRIFT`, CLI exit code `2`), полный snapshot до/после (включая `.git/index`) идентичен.
   - **(b) Внешний installer кандидата**: `CHECK` (`status: PASS`, read-only, snapshot неизменен) содержит оба изменённых пути в `hops[].handedOver` (проверяется объединение по hops; `hops[0]` содержит оба).
   - **(c) External `APPLY`** → `UPDATED`: оба файла существуют с точными pre-update customization bytes и mode (`0o600` для второго), остальные 24 pristine retired удалены, lock/manifest на кандидате, повторный `APPLY` → `NO_UPDATE` без изменений.
7. **s7-dirty-worktree** и точная семантика расхождения формулировки #403:
   - **Основной dirty flow**: перед update есть unstaged изменение tracked user файла `docs/local-user-notes.md`, staged новый `docs/user-staged.md` (`git add` — в index), untracked `docs/user-untracked.txt` (mode `0o640`) и локальный ignored файл `.harness/local/user-scratch/keep.txt`. По действующему контракту `UPDATES.md` («Никакое состояние рабочих артефактов не блокирует обновление») dirty project/user files **не вызывают** BLOCKED: `CHECK` проходит (`PASS`, read-only — snapshot и `.git/index` не меняются), external `APPLY` возвращает **`UPDATED`**, все dirty user файлы сохраняются побайтно и по mode, повторный `APPLY` → `NO_UPDATE`. Это расхождение с сокращённой формулировкой #403 «dirty worktree → preflight BLOCKED» фиксируется в README и Markdown/JSON отчёте явно.
   - **Обязательные preflight `BLOCKED` subchecks** на отдельных копиях `S0` (два варианта — unstaged и staged `harness_owned` drift): к dirty user state дополнительно изменяется managed `.harness/tools/validate.py`. Проверяются 4 комбинации на каждой копии: embedded updater `check`/`apply` и external updater `check`/`apply`. Все 8 возвращают JSON `status: "BLOCKED"`, `reasonCode: "CURRENT_RELEASE_DRIFT"`, CLI exit code `2`, и **полный snapshot включая `.git/index`, lock, manifest, правку managed файла и dirty user файлы полностью неизменен**.

## Interruption matrix и rollback (по умолчанию включены, строго последовательно)

Для каждого из 7 сценариев (если не передан `--skip-interruptions`) на свежих копиях того же эталона (`clone fixture_base` + `apply_scenario_overlay`, `S0` сверен с эталоном по file entries):

- **`before_cleanup`**: child на candidate `.harness/tools` патчит `harness_update.WorkingTree.write_bytes(self, path, content, *, mode=None)`. Перед первым вызовом удаления retired (`path in retired and content is None`) marker JSON пишется **вне** scenario root и child засыпает на 60 с. Проверяется, что ни один pristine retired ещё не удалён (часть managed writes уже произошла — order 0 по путям пишет `.agents/...`, `.claude/...` и др. до `.harness/docs/...`).
- **`during_cleanup`**: child патчит тот же метод; после успешного завершения 2-го retired delete (`_apply_hop` удаляет через `tree.write_bytes(item.path, None)`; N=2, т.к. pristine retired 24–26, больше 3) пишет marker и засыпает. Проверяется ровно `pristine_count - 2` оставшихся pristine retired на диске.
- **`after_cleanup`**: child патчит `harness_update._run_validator(root, *, phase)` — вызывает original, а при `phase == "postcondition"` (validator PASS уже получен, `_apply_hop` вызвал его после записи всех файлов и `_write_lock`) пишет marker и засыпает. Marker фиксирует `journalState: "verifying"`, `retiredPresent: 0` и уже обновлённый `lock.release`; runner дополнительно проверяет эти факты на диске, а `finish_journal` (commit point) ещё не выполнен.

Общие шаги прерывания: родитель ждёт marker с deadline 120 с (если child завершился раньше — FAIL с хвостом stderr), затем `os.killpg(child.pid, SIGKILL)` и `child.wait(timeout=15)`. Проверяется существование marker и `.harness/local/update-journal/journal.json`. Затем вызывается recovery CLI `<scenario>/.harness/tools/harness-update.py recover --json` (stdlib-only `update_recovery`, journal schema 1; на момент прерывания `.harness/tools/harness-update.py` уже может быть заменён кандидатом — это совместимо, а для проверки обратной совместимости все вызовы используют embedded в scenario CLI). Проверяется exit 0 и JSON `status == "RECOVERED"`, `rolledBack is True`, отсутствие `journal.json`, и `snapshot(root) == S0` **полностью** (все старые managed bytes/mode, lock, manifest, `.git/index`, local `execution-status.json`). Затем внешний `APPLY` → `UPDATED` с повторной проверкой retired и `protected_paths`, и повторный `APPLY` → `NO_UPDATE`.

Дополнительно в s1 на `before_cleanup` проверяется, что external `CHECK` при pending journal read-only возвращает `BLOCKED` с `reasonCode: "UPDATE_JOURNAL_PENDING"`.

**In-process failure rollback** (выполняется для всех 7 сценариев даже при `--skip-interruptions`): на свежей копии `S0` child вызывает candidate `harness_update.apply_update` с monkeypatch `_run_validator`, который вызывает original и при `phase == "postcondition"` бросает `UpdateError("POSTCONDITION_FAILED", "injected rollback probe")` (штатный `UpdateError`, а не `RuntimeError`). Проверяется: child завершился ненулевым кодом (3 — из-за перехваченного исключения в скрипте пробы, сам `apply_update` пробросил исключение после rollback), JSON пробы подтверждает `code == "POSTCONDITION_FAILED"`, в `_apply_hop` отработал `except BaseException: rollback_journal(...)` (синхронный rollback без ручного recover), `journal.json` отсутствует и `snapshot(root) == S0` полностью.

## Команды запуска

Запуск из корня worktree `maintainer-tools` (`docs/evidence/issue-403/qualify.py`).

1. Полный прогон на disposable release-prepared кандидате из конкретного commit template main (для квалификации #403 используйте точный исходный SHA; без `--candidate-source-sha` берётся HEAD `--candidate-source`):

```bash
python3 -B docs/evidence/issue-403/qualify.py \
  --candidate-source /path/to/ai-development-harness-template \
  --prepare-disposable \
  --candidate-source-sha 9b0222babcfb9ce0dd936853dcd86a79a323db83 \
  --candidate-tag v0.17.0 \
  --json-out /tmp/issue-403-matrix.json \
  --markdown-out /tmp/issue-403-matrix.md
```

2. Прогон на официальной ветке `release/v0.17.0` (уже release-prepared checkout на точном SHA):

```bash
python3 -B docs/evidence/issue-403/qualify.py \
  --candidate-dir /path/to/checkout-release-v0.17.0 \
  --candidate-sha <exact_release_prepared_commit_sha> \
  --candidate-tag v0.17.0 \
  --json-out /tmp/issue-403-matrix.json \
  --markdown-out /tmp/issue-403-matrix.md
```

В режиме `--candidate-dir` runner требует чистый `git status --porcelain`, точный `HEAD == --candidate-sha` (если задан), `manifest.release` == plain candidate, `lock.release` == plain, `lock.source.ref` == candidate tag, `graph.latest` == candidate tag, и прогоняет `validate.py --mode ci` в кандидате. `--candidate-dir` и `--prepare-disposable` взаимно исключаются на уровне argparse; неизвестный ID в `--scenarios` отклоняется до начала любой работы. При необходимости можно передать `--reload-required` (тогда `release.py prepare` получает `--reload-required`; основной прогон выше использует штатный default workflow).

3. Только distribution report (без `release.py prepare` сравнивается `--candidate-sha` или HEAD источника; вместе с `--prepare-disposable` — prepared commit):

```bash
python3 -B docs/evidence/issue-403/qualify.py \
  --distribution-only \
  --candidate-sha 9b0222babcfb9ce0dd936853dcd86a79a323db83 \
  --json-out /tmp/issue-403-distribution-preview.json \
  --markdown-out /tmp/issue-403-distribution-preview.md
```

Отладочные флаги (не для финального evidence PASS): `--scenarios s1-uninitialized,s6-modified-retired-docs`, `--skip-interruptions`, `--keep-tmp` (сохраняет временную директорию для диагностики; по умолчанию она удаляется всегда, а диагностика остаётся в отчёте).

## Что пишется в stdout, JSON и Markdown

В **stdout** идут только короткие строки прогресса по одной на этап/сценарий/interruption-точку и финальный итог (число PASS сценариев, interruptions, rollback, время; при FAIL — краткие причины и пути отчётов). Полные stdout/stderr subprocess-ов в stdout не печатаются.

В **JSON** (`--json-out`):
- `status` — `PASS`, если все выбранные сценарии прошли (при запуске без `--scenarios` выбраны все 7, то есть только 7/7). Exit code runner-а `0` при `status == "PASS"`, иначе `1`.
- `qualificationStatus` — **`PASS` для квалификации #403 ставится только** при 7/7 сценариев PASS, `interruptionsIncluded: true` (без `--skip-interruptions`) и запуске без явного `--scenarios`. Частичный/отладочный зелёный прогон получает `qualificationStatus: "INCOMPLETE"`, упавший — `"FAIL"`. Для `--distribution-only` пишется `"DISTRIBUTION_ONLY"`.
- `baseline` (tag, expected/local/remote commit, `remoteVerified`), `candidate` (mode, `sourceCommit`, `preparedCommit`, `manifestRelease`, `lockRelease`, `graphLatest`, список изменённых release-файлов, CI статус).
- `scenarios[]`: статус, `durationMs`, `protectedPathsCount`, факты сценария (`embeddedLegacyUpdater`, `embeddedBlocked`, `preflightBlockedSubchecks`, `customPaths`, `localSkillOwnershipClass` и др.), `mainFlow` (`check`/`apply`/`postconditions`/`scenarioExtra`/`repeatNoUpdate` с `status`, `exitCode`, `durationMs`, `attempts` и reasonCode), `interruptions[]` (по каждой точке marker-факты, результат recover, `snapshotEqualsS0`, повторные APPLY/NO_UPDATE), `rollback`. При ошибках — `reasons` и короткий `diagnosticTail` (до ~1–1.5 тыс. символов, без секретов), а не полные логи subprocess-ов.
- `summary` и `contractsObserved`: агрегаты фактических контрактов (`checkStatuses: ["PASS"]`, `checkExitCodes: [0]`, `applyStatuses: ["UPDATED"]`, `repeatNoUpdateStatuses: ["NO_UPDATE"]`, `blockedReasonCodes`, `blockedExitCodes`, `recoverStatuses: ["RECOVERED"]`, `lockSourceCommitEqualsPreparedCommit` и др.).
- `distribution` — раздел 5 отчёта (см. ниже), автоматически включён в полный прогон.

В **Markdown** (`--markdown-out`): шапка с commit OID и флагами, сводная таблица 7 сценариев, список фактически наблюдаемых контрактов и честных оговорок (s6 `handedOver` vs embedded BLOCKED, s7 dirty user files `UPDATED` + отдельный preflight `BLOCKED` на `CURRENT_RELEASE_DRIFT`, `protocol.file` bootstrap-fixed, non-retroactivity), причины FAIL и раздел **Distribution report**.

### Distribution report (`distribution` в JSON и раздел в Markdown)

Сравниваются git tree `--base-tag` (default `v0.16.2`) и проверенный candidate ref/commit. Ownership классифицируется `classify_ownership` кода каждого ref с policy `harness-update.toml` каждого ref (subprocess с exact checkout каждого ref). Метрики:
- всего tracked файлов и в `.harness`; `harness_owned` (весь репо / `.harness`); все managed (`harness_owned`+`shared`+`marker_merge`) (весь репо / `.harness`);
- Core Python (`*.py` в `.harness/tools` без `*-self-test.py`) и Test Python (`*-self-test.py`) — файлы и LOC (число `\n`), суммарно LOC и файлы;
- `.harness/docs` — всего файлов и `.md`, chars UTF-8 (`len(text)`) и bytes — отдельно для всех и только `.md`, плюс список `.harness/docs/evidence/**` tracked путей;
- `SKILL.md` (`.agents/skills/*/SKILL.md`) — количество и суммарно chars;
- always-on budget через штатный CLI `python3 .harness/tools/context-budget.py --root <checkout> --json` на clean checkout каждого ref в `/tmp` (detached): `status`, `claude`/`codex` `controlledChars` и `maxChars` ceilings, `phaseContext` `status`/`referenceFixture` и phase budgets (`plan`/`implement`/`review`: `skillChars`, `handoffChars`, `totalChars`, `maxHandoffChars`, `maxTotalChars`, `withinBudget`); Markdown содержит таблицу `Метрика | v0.16.2 | candidate | Δ` и отдельную таблицу ceilings по фазам;
- полный список удалённых `.harness/docs` через `git diff --diff-filter=D --name-only <base> <candidate> -- .harness/docs` с разбиением на `.md` (8) и остальные (18), список 26 retired managed paths и добавленные/переименованные через `git diff --name-status ...` (A/R записи со статусом и путём, для переименований — исходный путь);
- проверка release tree кандидата от временных/issue-specific artifacts: фактические совпадения по паттернам `.harness/docs/evidence/**`, `.harness/docs/ISSUE_*.md`, `.harness/docs/*QUALIFICATION*.md`, `.harness/docs/HARDENING_TEST_BUDGET.md` (все должны быть пустыми списками) и список tracked `.github/workflows/*` (на кандидате ожидаются только 2 постоянных workflow — флаг `workflowCountOk`).

Unit-тесты быстрых pure helpers (`snapshot`, delta/Markdown distribution, `SCENARIO_IDS`, CLI валидация, stdlib-only импорт через `importlib.util.spec_from_file_location`) находятся в `tests/test_issue403_qualification.py` и запускаются штатной командой `python -m unittest discover -s tests` из корня `maintainer-tools`.
