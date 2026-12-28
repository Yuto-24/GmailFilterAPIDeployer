# Knowledge index

Read [the workflow](README.md) before adding or applying lessons. Search by the task, affected paths, tool, or error; inspect applicability before reuse.

## Existing canonical sources
- [Existing verification reports](../reports/)

## Reusable entries

Entries below are supported by repository regression tests; recheck their scope before reuse.

| ID / entry | Trigger and scope | Status | Last verified / evidence |
| --- | --- | --- | --- |
| [message-planning-consistency](entries/message-planning-consistency.md) | Interrupted planning, history intervals, query caches and audit counts | verified | 2026-12-26; PR #30 and Issue #39 search drift regression |
| [message-reconciliation-checkpoint](entries/message-reconciliation-checkpoint.md) | Fixed-plan reconciliation resume, history invalidation and pending-write durability | verified | 2026-11-28; Issues #31 and #35, checkpoint and system drift regressions |
| [offline-test-log-directory](entries/offline-test-log-directory.md) | Offline Docker suite, CLI exit 3, packaging, shared secret isolation, migration and JST rollover | verified | 2026-12-28; PR #42 and PR #45 Compose smoke tests |
| [serial-filter-recovery](entries/serial-filter-recovery.md) | Serial delete stops, failed readback, 403 reasons and safe resume | verified | 2026-12-28; Issue #25 and PR #44 synthetic CLI and SDK tests |

Use [TEMPLATE.md](TEMPLATE.md); keep details in their canonical document and link here. Do not turn this index into a transcript or broad file inventory.
