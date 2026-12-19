# Offline CLI tests need a writable, disposable log directory

- ID: offline-test-log-directory
- Status: verified
- Scope: Docker runs of the full unittest suite, including CLI argument rejection
- Trigger: read-only filesystem, exit 3 instead of 2, test_invalid_limit_rejected_before_api_access
- Last verified: 2026-12-19 on main b5fdeba with the Issue #39 offline tests and PR #42 Compose entry point
- Evidence: [argument test](../../../tests/test_batch.py), [command_log and main](../../../gmail_filter_deployer.py), [Docker image](../../../Dockerfile), [Compose smoke test](../../weekly-audit.md)

## Observation and cause

With a read-only image and only a writable /tmp, the invalid batch limit test returned 3. The CLI opens its run log before checking the limit. The test uses the default /app/local, so a log preparation error takes precedence over the expected argument rejection (2). Adding an empty writable /app/local to the same run passed all 425 tests.

## Next-time action and limits

For a read-only container running the full suite as the image's app user, add `--tmpfs /app/local:rw,uid=1000,gid=1000,mode=0700` alongside the writable /tmp. Keep networking disabled. Never mount the operator's local directory for these tests. Recheck the image UID and the CLI log setup if either changes. Other causes of exit 3 require separate diagnosis.

At `46740ba`, mounting the whole scripts directory let all 425 tests pass even though the image lacked `/app/scripts/weekly_audit.py`. To verify packaging, mount tests and only the two benchmark modules read-only. Run the Compose example without a scripts mount. The updated image passed the same suite and validated the synthetic candidate with one addition and no removals.
