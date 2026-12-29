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

## Scheduled audit packaging (Issue #39, PR #45)

The suite now also needs the host-only `scripts/run_weekly_audit.sh` mounted at its repository path to test host file replacement. Mount that one file, the tests and the two benchmarks. Keep all Python audit modules in the built image. The [Compose smoke test](../../../tests/compose_audit_smoke.sh) replaces the worker network with `none`, mounts synthetic settings and runs the packaged code in two separate containers. Copying only the external state to a new directory produced one mock post before migration and zero after, without another Gmail read. Running twice in one process alone would not detect dependence on in-memory state.

The scheduled audit smoke test also exercises the Sunday UTC / Monday JST boundary and a year rollover. Normalize the timestamp supplied to the audit itself before deriving year-to-date periods and rendering the JST report. Normalizing only the due-week key can leave a correct deduplication key but an incorrect report timestamp on a host in another zone. The [clock regression](../../../tests/test_audit_worker.py) checks the timezone of the actual audit argument.

For the shared Slack secret, keep the Docker context via `DOCKER_CONFIG`, isolate `HOME` and disregard the real .env file. A path override alone would miss regressions in the default path and could mount a real file if the override name changes. The Compose smoke test exercises both default and overridden locations with independent synthetic files and checks the read-only filesystem flag inside each worker.

At `ca11d2d` the disabled worker still mounted the entire input directory. Run Compose from a disposable copy with decoy sibling files and exercise the default `./local` path. Check actual file mount points and reject a directory substituted for the Master. Recreate the worker after an atomic host file replacement because a single-file bind can retain the old inode.

The [recovery tests](../../../tests/test_audit_worker.py) also reproduce two identical reports from independent histories and two lost acknowledgements in the same week. A lock serializes recovery commands but the operator checks Slack outside the lock. Save the audit and attempt IDs before sending and compare both under the lock when applying that earlier decision.

## Offline audit CLI output (Issue #39)

At `54ea39d`, a rejected sender expression appeared in the offline audit error, and an unknown option echoed the supplied path before the audit ran. Check both paths with synthetic markers in [the offline CLI tests](../../../tests/test_weekly_audit.py). Keep raw exceptions and argument values out of stdout and stderr, including successful output paths. The CLI keeps exit 2 for argument errors and 1 for failed audits. The [offline report and candidate](../../weekly-audit.md) still require private storage.
