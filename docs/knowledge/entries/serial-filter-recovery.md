# A completed filter journal can contain an earlier retry stop

- ID: serial-filter-recovery
- Status: verified
- Scope: Serial filter deployment with a saved plan and checkpoint
- Trigger: Issue #25, filters.delete, repeated HTTP 500, reconciliation_failed
- Last verified: 2026-12-28, synthetic CLI and SDK tests in PR #44
- Evidence: [Issue #25](https://github.com/Yuto-24/GmailFilterAPIDeployer/issues/25), [CLI replay](../../../tests/test_cadence.py), [recovery and transport tests](../../../tests/test_recovery.py), [recovery procedure](../../../README.md#6-一時的なapi障害からの復旧)

## Observation and cause

The November 4 journal ended verified with 115 distinct successful deletion IDs. Its ordered events still showed the earlier stop. Before the 28th successful deletion, steps 25, 27 and 28 recorded one, two and three HTTP 500 failures respectively. Step 28 reached the three-attempt limit after five checks that still found the pre-write state. The historical events do not establish the Google reason, Retry-After header or cause of the slow requests.

## Next-time action and limits

Group events by operation and step, then inspect attempt order and the before/after-wait checks within the affected run. Check for a later success before counting failures across restarts. Use aggregate counts only in reports. A final completed count cannot reconstruct a previous stop by itself.

The synthetic replay checks 33 sends, 27 completed deletions, and only 88 more sends after reapproval. A separate timeout test covers a deletion already applied when the first recovery read also fails. Only a fresh match against the saved plan and checkpoint can establish what remains to send. Do not infer a retry policy change from latency or assume that an available SDK header was present in a past response.
