# Maintainer evidence

Здесь хранятся исторические отчёты и измерения разработки Harness. Эти материалы не входят в Harness Distribution, не копируются через **Use this template** и не требуются consumer-проекту во время работы.

Актуальные требования находятся в runtime contracts `ai-development-harness-template`, issues и Pull Requests. Ссылки здесь ведут на сохранённые доказательства, а не создают второй нормативный источник.

## Maintainer operational contracts

- [Release Qualification](../RELEASE_QUALIFICATION.md)
- [Initialized Upgrade Qualification](../INITIALIZED_UPGRADE_QUALIFICATION.md)
- [Repository Hardening Test Budget](../HARDENING_TEST_BUDGET.md)

## Verification reports

- [Issue #382 — high-risk FIX Verification](ISSUE_382_VERIFICATION.md)
- [Issue #385 — manual Verification continuation](ISSUE_385_VERIFICATION.md)
- [Issue #387 — lifecycle test fixtures](ISSUE_387_VERIFICATION.md)

## Измерения и воспроизведение

- [Issue #363 — repository hardening budget](issue-363/README.md)
- [Issue #389 — Verification isolation и Windows CI budgets](issue-389/README.md)
- [Issue #396 — real v0.16.2 retirement matrix](issue-396/README.md)
- [Issue #403 — v0.16.2 upgrade matrix и distribution report](issue-403/README.md)

Captured numeric fields и hashes сохранены; proof paths в `benchmark-evidence.json` обновлены только для relocation в новое хранилище. Команды восстановления fixtures запускаются из корня проверяемого template checkout, benchmark validation — из корня `maintainer-tools`. `MAINTAINER_TOOLS` и `HARNESS_TEMPLATE` задают соответствующие checkouts. Release notes должны ссылаться на issues, PR и commits вместо копирования отчётов в consumer-проекты.
