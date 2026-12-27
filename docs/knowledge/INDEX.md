# Knowledge index

Read [the workflow](README.md) before adding or applying lessons. Search by the task, affected paths, tool, or error; inspect applicability before reuse.

## Existing canonical sources
- [Existing verification reports](../reports/)

## Reusable entries

Entries below are supported by repository regression tests; recheck their scope before reuse.

| ID / entry | Trigger and scope | Status | Last verified / evidence |
| --- | --- | --- | --- |
| [message-planning-consistency](entries/message-planning-consistency.md) | Interrupted planning, history intervals, query caches and counts | verified | 2026-11-18; PR #30 and checkpoint regression tests |
| [message-reconciliation-checkpoint](entries/message-reconciliation-checkpoint.md) | Fixed-plan reconciliation resume, history invalidation and pending-write durability | verified | 2026-11-28; Issues #31 and #35, checkpoint and system drift regressions |
| [offline-test-log-directory](entries/offline-test-log-directory.md) | Offline Docker suite, CLI exit 3 and mounts masking missing image files | verified | 2026-12-19; PR #42 Compose smoke test and batch argument regression |
| [serial-filter-recovery](entries/serial-filter-recovery.md) | Earlier serial delete stops in completed journals, lost responses and safe resume | verified | 2026-12-28; Issue #25 and PR #44 synthetic CLI and SDK tests |

Use [TEMPLATE.md](TEMPLATE.md); keep details in their canonical document and link here. Do not turn this index into a transcript or broad file inventory.
