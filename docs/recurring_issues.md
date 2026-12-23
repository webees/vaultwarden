# Recurring Engineering Decisions

Each decision links a past failure to its implementation and a test that detects regression.
Revisit it only when an upstream contract changes or a replacement passes the same controls.

## Target-Mode Prompt

Every new, resumed, review, optimization, scoring, release, and post-merge round starts here.
Keep a ten-row evidence matrix in the review without creating per-round files. For each class,
identify the historical failure, current implementation, relevant diff and test outcome.

## Every-Round Goal Gate

Check reachable history, including merges. Run positive, boundary, negative, and mutation-control tests.
Run the named mutation control in isolation. A weakened implementation must be distinguishable from
the real one. If a regression appears, repair the invariant in the same round and update the decision.
Do not optimize, score, merge, deploy, or claim completion while required evidence is missing.

## Bounded Diagnostics

History: `5cd1219` lost the capture limit. `6751d9e` checked retention only before backup.
In `4d0dedd` hidden logs escaped truncation and a newline in a filename could stall cleanup.
In `d165e2e` a successful append masked a failed read and discarded earlier entries.

Final decision: bound capture and disk usage. Separate jobs by PID. Check retention before work,
before backup success, after alerts and after short jobs. Replace logs atomically only after successful reads
and writes. Count every regular file once per pass, skip links and remove only old log files.
Keep the active log and fail if cleanup stalls.

Authority: `scripts/container/restic.sh:trim_logs`, `write_log_entry`, `log` and `run_command`.

Mutation control: `tests/runtime_smoke.py:check_post_backup_trim_failure`.

Regression gate: `check_log_mode` covers private, hidden and multiline names.
`check_restic_output_and_limit_failures` injects stream and file read errors. Both must fail.
A failed append must keep the old log and remove the temporary file.

## Outbound Network Bounds

History: `12d9215` left an unbounded fallback on systems without GNU timeout. It survived `376f55f`.

Final decision: validate deadlines before network access and bound retries. Absence of a supported timeout command fails closed.

Authority: `scripts/ci/dependencies.sh:gh_api` and `bounded`.

Mutation control: `tests/test_repository_contracts.py:test_missing_timeout_fails_closed_and_mutation_control_catches_fallback`.

Regression gate: try invalid limits, both timeout binaries, missing tools and a child that ignores TERM.

A timed-out read stopped a local replay at `c9072c1`. `automation_health.py:gh_api` discards partial
output and retries that GET once (20 seconds, then 5). CLI errors and invalid JSON fail immediately.
`test_api_retries_only_timed_out_reads` checks the request count and both deadlines.

## One Address Policy

History: host checks diverged before `0b62eb3`. An address that looks like a DNS name can be numeric.

Final decision: share address validation between startup, backup and the offline audit. Validate the
entire authority, scheme and path for each setting before starting work. Report counts and kinds only.

Authority: `scripts/container/entrypoint/config.sh:valid_dns_name` and `audit_addresses`.

Mutation control: `tests/test_address_audit.py:test_negative_control_detects_a_disabled_numeric_host_guard`.

Regression gate: check numeric forms, ports, label limits, whitespace, duplicate names and redaction.

## Restore Isolation

History: `35f6371` through `eba14c9` addressed unsafe swaps. After `10fc593` and `0a43c8d`, a moving
`latest` could select different snapshots for sizing and restoration. A previous backup on disk
could also hide a missing database. In `b9b972d`, an invalid key passed the file check and an
interrupted copy could pair live data with a restored key before the restart marker existed.

Final decision: resolve one full ID and check capacity at the destination. Check the RSA key,
configuration and SQLite copy. Use `query_only` because this CLI can skip CHECK constraints under
`-readonly`. Drills cold boot a private copy with a sentinel and loopback only. Confirmed restores
publish a directory on the volume. Only startup may replace live entries. Undo incomplete moves
before retrying and refuse to start on failure. Keep file markers compatible with older images.

Authority: `scripts/container/restic.sh:restore_test` and `scripts/container/entrypoint/restore.sh:apply_staged_restore`.

Mutation control: `tests/runtime_smoke.py:check_snapshot_argument_boundaries` redirects only a stub restore.

Regression gate: `check_restore_commit` interrupts publication and installation, checks the old files
and retries after restart. Reject corrupt keys, malformed configuration and unsafe SQLite paths.

## State And Process Supervision

History: `508f17a` restored lock recovery. `1249cba` separated drill failures from backup freshness.
A held lock could still conceal an overdue job. `af51b96` restored prune diagnostics.
In `d165e2e` changing the log path selected another lock. Snapshot listing took no lock.

Final decision: Status writes are atomic or fail without truncating the previous marker. Only a valid
backup may initialize a missing repository. Retry one explicit lock error after normal Restic unlock.
Backup, snapshot listing, verification and both restore modes share `/data/restic-logs/backup.lock`
regardless of `RESTIC_LOG_DIR`. A running job needs a live lock and a recent start. Read the
marker under lock before declaring abandonment. Keep the prior success time on failure.
Stop the container on a vault exit or five consecutive short exits of either supervised service.

The restart probe from `d4cd093` accepted any new PID, even alongside the old process.
`tests/runtime_smoke.py:service_pid` requires one process per service with the intended user
and arguments. Recheck both after restarting Caddy or Supercronic.

Authority: `scripts/container/restic.sh:repository_access`, `lock_database`, `write_status` and `scripts/container/services.sh:supervise`.

Mutation control: `tests/test_recurring_gate.py:test_repository_access_recovers_only_from_explicit_lock`
and `tests/test_recurring_gate.py:test_state_write_mutation_allows_previous_marker_loss`.

Regression gate: a failed start marker must leave the old state intact, skip the database and
repository, and alert once per configured channel. `tests/runtime_smoke.py:check_status_write_failure`
extends the write failures from `644f4d9`. `check_backup_transitions` holds the shared lock across
both log paths. No competing job may reach the backend or replace the marker. Test stale or
duplicate fields, failed prune and restart loops separately.

## Runtime Harness Lifecycle

History: run `40674101240` lost a container result. Shell conditions also masked intermediate failures.

Final decision: run assertions in a separate fail-fast shell. Require start, successful exit and pass
markers. Retry a missing completion only within the harness limit. Never retry a failed assertion.

Authority: `tests/runtime_smoke.py:expect_shell`.

Mutation control: `tests/test_recurring_gate.py:test_runtime_lifecycle_mutation_accepts_missing_pass_marker`.

Regression gate: test interrupted runs, missing markers and a failed command followed by success.
Removing APK probe images once pruned the untagged input before benchmarking. Delete each probe
by ID with `--no-prune`. Run smoke and performance tests back to back on the same untagged image.

### Runtime Probe Configuration

Run `50995911735` exposed a change to the disabled admin page. Configure a synthetic admin token
in the smoke stack. Require success through the trusted fixture and rejection of the other admin paths.
Removing the token should fail `tests/runtime_smoke.py:check_admin_access_boundary`.

## Cloudflare Ranges

History: `a911a74` automated a static list. `748c7e8` and `93a1cb5` tightened acceptance.

Final decision: retain the last reviewed list until both official responses pass validation.
Replace the file atomically and sync the directory. Route changes through the protected dependency PR.

Authority: `scripts/ci/cloudflare_ranges.py:sync_ranges`.

Mutation control: `tests/test_cloudflare_ranges.py:test_cloudflare_truncation_mutation_allows_unsafe_update`.

Regression gate: test truncation, wrong families, overlaps, limits, retries and failed writes or syncs.

## Privacy And Public History

History: `0ab0f23` through `c690cac` removed identifiers from tracked files and history.
The original patch check missed binary files and changes made only during a merge.

Final decision: use reserved examples. Keep private configuration, identities and logs outside Git.
Classify public registry data, official ranges and synthetic fixtures separately from production data.

Authority: `tests/test_recurring_gate.py:scan_for_sensitive_data`.

Mutation control: `tests/test_recurring_gate.py:test_privacy_mutation_detects_planted_identifier`
and `test_removed_binary_in_merge_is_detected`.

Regression gate: reject shallow clones. Check tracked paths and contents, commit messages and
reachable patches, including binary files and merges against their first parent. Report unavailable
logs and caches separately. A clean result covers only the checked patterns and local references.

The header test in `e7861c9` passed with no log records. `runtime_smoke.py:check_access_log` now
requires a direct and a forwarded request from the same probe before checking addresses, headers
and query values. `test_log_probes_need_distinct_complete_records` rejects missing, stale or duplicate evidence.

## Script Boundary

History: before `ca36bbd`, image code and repository automation shared a directory.

Final decision: copy only runtime scripts and configuration. Keep CI tools, local prompts, tests,
credentials and documentation out of the Docker context.

Authority: `tests/test_repository_contracts.py:script_boundary_errors`.

Mutation control: `tests/test_repository_contracts.py:test_script_boundary_mutation_detects_ci_copy`.

Regression gate: check copy paths and ignore rules. Require a successful container exit with proof
that runtime tools exist and CI scripts are absent. Empty output alone used to pass both exclusions.

## Simplification Rule

History: `5cd1219` and `6751d9e` reduced code while losing failure handling.

Final decision: delete duplication only after a negative control demonstrates the same behavior.

Authority: `tests/test_recurring_gate.py:assert_recurrence_contract`.

Mutation control: `tests/test_recurring_gate.py:test_contract_mutation_removes_authoritative_field`.

Regression gate: removing a decision, implementation reference or required field must fail the suite.

### Test Discovery

The package imports in `1180192` and `0b62eb3` relied on the project root being on Python's search
path. An installed `tests` package could hide local helpers. Run discovery with `python3 -IB` and
`-s tests`. Resolve siblings locally and scope changes to `sys.path` to the import.

### Actions Cleanup

`83b90b9` shared tag expiry across two workflows. Since `f42b4da`, builds request cleanup through
`ghcr_cleanup.yml`. Keep the retention policy there unless another workflow needs to run it directly.

`6f0cbaf` selected legacy build records. `b9b972d` restricted caches, but a later invalid artifact
could still interrupt deletion after earlier entries were removed. Validate both paginated lists
before deleting any item. Keep non-build artifacts and caches outside the main BuildKit scope.
`tests/test_automation_health.py` checks exact requests, malformed pages and failed deletions.

### Upstream Releases

After `9a2b54f`, `daca082` and `20d7640`, choosing the highest visible version could still
accept incomplete results or roll back Supercronic. The `base` and `tools` commands in
`scripts/ci/dependencies.sh` check all pages and reject downgrades. If either binary changes
under the same Supercronic tag, verify its origin before updating the checksum in a reviewed PR.
`DependencyResolverTest` covers pagination, changed assets and version selection.

### Published Package Probe

After `f64c7ef`, `7854f9f` dropped the failure check. Even after `88f262e`, an empty stream could
look like zero updates. `scripts/ci/dependencies.sh apk` requires both Alpine indexes (`main` and
`community`), a complete version table and a successful exit. A failed probe stops the job.
Skip the published image on `workflow_run` to avoid a rebuild loop. Build decisions read `--count`.
`tests/test_repository_contracts.py` covers truncated results. `tests/runtime_smoke.py` exercises
a failed refresh and a missing repository list in isolated containers.

### Dependabot Auto-Merge Trust

After `7bc1c48` and `f91bbc3`, file paths alone still authorized unrelated edits. Validate each hunk
on the trusted base, accept only remote pins and their version comments, and bind merge to the reviewed
head. `tests/test_action_pin_update.py` covers mixed edits, incomplete patches and changed actions.

### Public Repository Event Policy

Run `47903544933` failed before jobs started. On a new repository, check the Actions event policy
for the dependency workflow. Keep write access scoped to jobs that need it. Confirm an ordinary PR
skips the privileged job and verify the next Dependabot update separately.

### Scheduled Automation Convergence

Run `50995834418` turned a failed validation into multiple alerts. Stop waiting on a failed
required check, a closed PR or a changed head. Check both targets independently. Only exit 3
permits recovery. Exit 4 requires a verified failure and successful delivery of any required alert.
At `57759e0` swapping these codes passed the tests. Check the CLI at the age limit and one second past it.

At `b9b972d` a missing count could trigger a duplicate build. At `d9ed5b1` filtering an incomplete
record could select an older run for approval. Before filtering, `dependencies.sh workflow-run`
requires a complete list, unique positive IDs and a valid event, commit SHA and path on every run.
`test_dependency_merge_waits_fail_fast_only_on_required_check` covers approval and dispatch.

Only scheduled runs on `main` prove liveness. At `1173cdf` a title filter hid duplicate IDs.
At `0fece6b` it hid invalid times and states, and a newer success hid a stalled run. Check IDs,
times and status against the response time before filtering. Block retries and alert suppression
if any matching run is overdue and still active. Other valid schedules keep their own deadlines.

At `63cc687` a successful job masked a contradictory one. At `92595d4` only promotion checked
job ownership. For monitoring, recovery and promotion, `scripts/ci/automation_health.py:verified_jobs`
requires every job, even a skipped one, to carry the requested integer `run_id`. Cleanup and
watchdog are mutually exclusive. Older runs lack `registry_window`.

Allow one recovery per stale interval. Require complete history when the first 100 runs omit
the target. At `b9b972d` manual drills consumed retries. Exempt only proven maintenance with
the dependency check skipped. Cover mixed runs in `tests/test_automation_health.py`.

### Image Promotion

Run `40985898001` stopped after publishing an unverified image. After `f47a69d` the tag check
still accepted extra tags. Push only a 12-digit Shanghai timestamp. Use metadata for labels.
`test_image_timestamp` covers invalid values. The promotion test checks the write and readback.

Run `51266410273` failed on a second pull by index. Match the index to the build and check
packages by Linux child digest (`test_package_count_workflow_gates`). Promote to `latest` only
after the amd64 smoke test. Verify both digests again before deployment.

At `82734d2` an incomplete run list or missing build job could let a retry replace `latest`.
Bind the run number to its ID, commit and event on `main`. A newer push or manual run takes
precedence. Only a successful schedule with a verified skipped build lets the retry proceed.
Keep the promotion guard and `test_build_order_requires_complete_evidence` aligned if jobs change.

### Documentation-only commits stay outside production builds

Keep documentation, CI scripts and tests in the build ignore list. Include runtime inputs and
`fly.toml`. The repository tests remove an ignored path and check the difference.

### Alert Delivery

In `7164a6c`, `notify-test` sent an empty log before its first entry. Checking mail arguments
missed the empty body. `restic.sh:notify_rare` sends the operation label before the bounded log
and records only the mailer's exit status. `tests/runtime_smoke.py:check_smtp_delivery` checks
the envelope, headers and body over STARTTLS for a test and a failed maintenance task.

The test sink accepted unauthenticated mail in `be5aca2` and hid duplicate recipients by using
sets in `079d50b`. Require the synthetic login after TLS. Each address must appear once in the
envelope and once in a single `To` header, in any order. `SmtpSinkBindingTest` checks rejection,
retry and envelope reset.

Run `40983432496` corrupted JSON by masking an identifier before parsing. Require HTTP 200 and a
true top-level boolean on the raw response. Never print a raw response. Test malformed and nested
success, transport failures and redaction separately.
