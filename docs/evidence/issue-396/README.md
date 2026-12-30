# Issue #396 — real v0.16.2 retirement matrix

`reproduce.py` проверяет candidate из `HARNESS_TEMPLATE_REPO` против disposable Git checkouts настоящего tag `v0.16.2`. Сеть и production repositories не используются.

Покрыты семь сценариев:

1. Чистый pre-INIT template обновляется прежним embedded engine.
2. Initialized REQ/STEP/REVIEW history сохраняется byte-for-byte.
3. Custom `sources`/`protocol` paths не входят в cleanup.
4. Старый engine fail-closed при customized retired doc; official target installer сохраняет файл и сообщает `handedOver`.
5. POSIX interruption после ownership cleanup восстанавливается через journal recovery.
6. Повторный APPLY возвращает `NO_UPDATE`.
7. Injected post-cleanup failure откатывает удалённые managed bytes byte-for-byte.

Запуск из корня `maintainer-tools`:

```bash
export HARNESS_TEMPLATE_REPO=/path/to/ai-development-harness-template
python3 docs/evidence/issue-396/reproduce.py
```

Ожидаемые результаты: `REAL V0.16.2 RETIREMENT MATRIX: PASS (7 scenarios)` и `STEP NEXT PREVIOUS-STABLE UPGRADE INTEGRATION: PASS`.

Embedded `v0.16.2` не содержит новых retirement rules. Для customized/missing managed docs поддерживаемый путь — официальный external installer из target release, описанный в template `UPDATES.md`; старый engine обязан сохранить customization при BLOCKED.
