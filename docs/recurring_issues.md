# Recurring Engineering Decisions

For a live incident, start with [troubleshooting](../README.md#troubleshooting) or a
[restore drill](../README.md#restore-drill). Use the table to find the rule behind a failure.
**Authority** links to the code that enforces the rule. **Mutation control** names the test
that must catch a deliberate change to a copy of that code.

| Symptom | Start here |
| --- | --- |
| Backup failed or never finished | [Locks and restarts](#state-and-process-supervision), [log limits](#bounded-diagnostics) |
| Snapshot missing or restore failed | [Restore isolation](#restore-isolation) |
| Host rejected or client IP incorrect | [Address validation](#one-address-policy), [proxy ranges](#cloudflare-ranges) |
| Notification failed or arrived twice | [Alert delivery](#alert-delivery) |
| Job missing or repeated | [Schedule deadlines and exit codes](#scheduled-automation-convergence) |
| Dependency PR stalled | [PR ownership](#dependency-pr-ownership), [Dependabot](#dependabot-auto-merge-trust), [event policy](#public-repository-event-policy) |
| Upstream change produced no build | [Releases](#upstream-releases), [Alpine](#published-package-probe), [build triggers](#documentation-only-commits-stay-outside-production-builds) |
| Image digest differs | [Promotion](#image-promotion), [reproducing a digest](#reproduce-a-platform-digest) |
| Unexpected files or sensitive data | [History](#privacy-and-public-history), [image contents](#script-boundary), [cleanup](#actions-cleanup) |
| Test hung or passed unexpectedly | [Timeouts](#outbound-network-bounds), [container tests](#runtime-harness-lifecycle), [test discovery](#test-discovery) |

## Target-Mode Prompt

Every new, resumed, review, optimization, scoring, release, and post-merge round starts here.
Keep a ten-row evidence matrix in the review without creating per-round files. For each class,
record the original failure, the current implementation, the diff and the test result.

## Every-Round Goal Gate

1. Check reachable history, including merges. Run positive, boundary, negative, and mutation-control tests.
2. Run the named mutation control in isolation. Prove the test detects the broken behavior.
3. If a regression appears, repair the invariant in the same round and update the decision.

Do not optimize, score, merge, deploy, or claim completion while required evidence is missing.

## Bounded Diagnostics

**Final decision:** Bound memory and disk use. Give each job its own log. Check retention before work,
before recording success, after alerts and after short jobs.

Count regular files once per pass. Skip links, preserve the active log and stop if cleanup stalls.
Replace a log only after a complete read and write.

**Regression gate:** `check_log_mode` covers permissions, hidden files and multiline names.
`check_restic_output_and_limit_failures` checks failed reads. An append failure must leave the
old log intact and remove the temporary file.

- **Authority:** [`scripts/container/restic.sh:trim_logs`](../scripts/container/restic.sh), `write_log_entry`, `log` and `run_command`.
- **Mutation control:** [`tests/runtime_smoke.py:check_post_backup_trim_failure`](../tests/runtime_smoke.py).

**History:** `5cd1219` lost the capture limit. `6751d9e` checked retention only before backup.
In `4d0dedd` hidden logs escaped truncation and a newline in a filename could stall cleanup.
In `d165e2e` a successful append masked a failed read and discarded earlier entries.

## Outbound Network Bounds

**Final decision:** Validate time limits before requests. Bound retries.
Absence of a supported timeout command fails closed.

**Regression gate:** Test missing tools, invalid limits and an unresponsive child.
`scripts/ci/automation_health.py:gh_api` retries a timed-out read once (20 s, then 5 s).
`test_api_retries_only_timed_out_reads` rejects retries for CLI or JSON errors.

- **Authority:** [`scripts/ci/dependencies.sh:gh_api`](../scripts/ci/dependencies.sh) and `bounded`.
- **Mutation control:** [`tests/test_repository_contracts.py:test_missing_timeout_fails_closed_and_mutation_control_catches_fallback`](../tests/test_repository_contracts.py).

**History:** `12d9215` left an unlimited fallback that survived `376f55f`. A timed-out read later
stopped a local replay at `c9072c1`.

For [Fly SSH](../scripts/ci/run_fly_operation.sh), retry exit 1 only for one isolated tunnel or
transient API error. In `2b1d52d`, a matching line anywhere could replay a completed backup.
[Transport tests](../tests/test_fly_operation.py) check both line orders, exact status codes and call counts.

## One Address Policy

**Final decision:** Startup, backups and the offline audit use the same parser. Check each setting's
scheme, host, port and path before starting work. Report only counts and kinds.

**Regression gate:** Check numeric forms, ports, label limits, whitespace, duplicate names and redaction.

- **Authority:** [`scripts/container/entrypoint/config.sh:valid_dns_name`](../scripts/container/entrypoint/config.sh) and `audit_addresses`.
- **Mutation control:** [`tests/test_address_audit.py:test_negative_control_detects_a_disabled_numeric_host_guard`](../tests/test_address_audit.py).

**History:** Host checks diverged before `0b62eb3`. An address that looks like a DNS name can be numeric.

## Restore Isolation

**Final decision:** Resolve one full snapshot ID after lock recovery. Use it for capacity checks and
restore. Validate the key, configuration and SQLite copy. Use `query_only` because this SQLite CLI
can skip CHECK constraints under `-readonly`.

- **Drill** a private copy on loopback. A sentinel proves that the server opened the restored database.
- **Stage** a confirmed snapshot on the volume. Only startup may replace live entries. Undo incomplete
  moves before retrying. Block startup on failure. Keep legacy file markers readable.

**Regression gate:** `check_restore_commit` interrupts publication and installation, checks the old files
and retries after restart. Reject corrupt keys, malformed configuration and unsafe SQLite paths.

- **Authority:** [`scripts/container/restic.sh:restore_test`](../scripts/container/restic.sh) and [`scripts/container/entrypoint/restore.sh:apply_staged_restore`](../scripts/container/entrypoint/restore.sh).
- **Mutation control:** [`tests/runtime_smoke.py:check_snapshot_argument_boundaries`](../tests/runtime_smoke.py) redirects only a stub restore.

**History:** `35f6371` through `eba14c9` addressed unsafe swaps. After `10fc593` and `0a43c8d`,
`latest` could change between sizing and restore. An old copy could hide a missing database.

In `b9b972d`, an invalid key passed the file check. An interrupted copy could pair live data with
a restored key before the restart marker existed.

## State And Process Supervision

**Final decision:** Status writes are atomic or fail without truncating the previous marker.

- **Repository access.** Only a valid backup may initialize a missing repository (exit 10). On an
  explicit lock error, run `restic unlock` once and retry the probe once. Never force an unlock.
- **Local lock.** Repository commands share `/data/restic-logs/backup.lock` regardless of
  `RESTIC_LOG_DIR`. In-place restore fails fast on contention. Other repository commands wait up to
  `RESTIC_QUICK_TIMEOUT`.
- **Freshness.** A running backup needs a held lock and a recent start. Check the marker under lock
  before declaring abandonment. Keep the previous success time on failure.
- **Restarts.** Stop the container if Vaultwarden exits or if Caddy or Supercronic exits five times
  in a row after running for less than 60 seconds each time.

**Regression gate:** Run these [container checks](../tests/runtime_smoke.py) alongside the lock tests.

- `check_status_write_failure` extends `644f4d9`. A failed start marker must preserve state, skip
  the database and repository and alert once per configured channel.
- `check_backup_transitions` checks both log paths. Competing jobs must leave the backend and marker
  untouched. Test stale and duplicate fields, failed prunes and restart loops.
- `service_pid` requires one process per service with the expected user and arguments after restart.

- **Authority:** [`scripts/container/restic.sh:repository_access`](../scripts/container/restic.sh), `lock_database`, `write_status` and [`scripts/container/services.sh:supervise`](../scripts/container/services.sh).
- **Mutation control:** [`tests/test_recurring_gate.py:test_repository_access_recovers_only_from_explicit_lock`](../tests/test_recurring_gate.py)
  and [`tests/test_recurring_gate.py:test_state_write_mutation_allows_previous_marker_loss`](../tests/test_recurring_gate.py).

**History:** `508f17a` restored lock recovery. `1249cba` separated drills from freshness checks.
A lock could still hide an overdue backup. `af51b96` restored prune diagnostics.

In `d165e2e`, the lock moved with the log path and listings skipped it. In `d4cd093`, the
restart test missed a surviving process.

## Runtime Harness Lifecycle

**Final decision:** Use a separate fail-fast shell. Require a start marker, a successful end marker
and exit code zero. Retry interrupted probes at most twice. Never retry a failed assertion.

**Regression gate:** Test interruptions, missing markers and failures followed by success.
Run smoke and performance tests on one untagged image. Remove probes by ID with `--no-prune`
to preserve the input for benchmarking.

- **Authority:** [`tests/runtime_smoke.py:expect_shell`](../tests/runtime_smoke.py).
- **Mutation control:** [`tests/test_recurring_gate.py:test_runtime_lifecycle_mutation_accepts_missing_pass_marker`](../tests/test_recurring_gate.py).

**History:** Run `40674101240` lost a container result. Shell conditions also masked intermediate failures.

### Runtime Probe Configuration

Use a synthetic admin token. Check that the trusted fixture reaches the admin page. Deny direct
requests, forged headers and requests missing the Access assertion. Run `50995911735` exposed a
change to the disabled page. Removing the token must fail `tests/runtime_smoke.py:check_admin_access_boundary`.

## Cloudflare Ranges

**Final decision:** Keep the reviewed ranges until both official lists pass validation. Update the
file atomically, sync the directory and route changes through a protected dependency PR.

**Regression gate:** Test truncation, wrong families, overlaps, limits, retries and failed writes or syncs.

- **Authority:** [`scripts/ci/cloudflare_ranges.py:sync_ranges`](../scripts/ci/cloudflare_ranges.py).
- **Mutation control:** [`tests/test_cloudflare_ranges.py:test_cloudflare_truncation_mutation_allows_unsafe_update`](../tests/test_cloudflare_ranges.py).

**History:** `a911a74` automated a static list. `748c7e8` and `93a1cb5` tightened acceptance.

## Privacy And Public History

**Final decision:** Use reserved example addresses. Keep private settings, identities and logs out of Git.
Distinguish public registry metadata, official address ranges and fixtures from deployment data.

**Regression gate:** Reject shallow history. Check tracked paths, contents, commit messages and reachable
patches, including binary changes and first-parent merge diffs. Report inaccessible logs and cache
contents separately. Results cover only the checked patterns and local refs.

`tests/runtime_smoke.py:check_access_log` requires direct and forwarded records from the same probe.
`test_log_probes_need_distinct_complete_records` rejects missing, stale and duplicate evidence.

- **Authority:** [`tests/test_recurring_gate.py:scan_for_sensitive_data`](../tests/test_recurring_gate.py).
- **Mutation control:** [`tests/test_recurring_gate.py:test_privacy_mutation_detects_planted_identifier`](../tests/test_recurring_gate.py)
  and `test_removed_binary_in_merge_is_detected`.

**History:** `0ab0f23` through `c690cac` removed identifying data. Patch checks missed binary
files and merge-only changes. In `e7861c9` the header test passed with an empty log.

The storage check in `cbcb78f` required an S3 URL. Match the account hostname instead, including
HTTPS URLs, bare hosts and jurisdiction-specific endpoints.

## Script Boundary

**Final decision:** Copy only runtime scripts and configuration into the image. Exclude CI tools,
local prompts, credentials, tests and docs from the Docker build context.

**Regression gate:** Check copy paths and ignore rules. Require a successful container exit and proof
that runtime tools are present and CI scripts absent. Empty output used to pass both checks.

- **Authority:** [`tests/test_repository_contracts.py:script_boundary_errors`](../tests/test_repository_contracts.py).
- **Mutation control:** [`tests/test_repository_contracts.py:test_script_boundary_mutation_detects_ci_copy`](../tests/test_repository_contracts.py).

**History:** Before `ca36bbd`, image code and repository automation shared a directory.

## Simplification Rule

**Final decision:** Before deleting duplicate code, deliberately break the behavior in a test copy.
The test must fail. Preserve accepted inputs, rejected inputs, side effects and cleanup.

**Regression gate:** Removing a decision, implementation reference or required field must fail the suite.

- **Authority:** [`tests/test_recurring_gate.py:assert_recurrence_contract`](../tests/test_recurring_gate.py).
- **Mutation control:** [`tests/test_recurring_gate.py:test_contract_mutation_removes_authoritative_field`](../tests/test_recurring_gate.py).

**History:** `5cd1219` and `6751d9e` reduced code while losing failure handling.

### Test Discovery

Use [isolated test discovery](../CONTRIBUTING.md#scripts-and-unit-tests). Import siblings locally.
Restore `sys.path` after use. In `1180192` and `0b62eb3`, an installed `tests` package could hide
local helpers.

In `ca36bbd` and `7d1a55d`, Bash process substitution hid failures while listing scripts or staged files.
Propagate discovery errors through `pipefail` or a checked assignment. Disable rename detection when
checking staged paths so both sides must be allowed.

### Actions Cleanup

Keep retention in [GHCR Cleanup](../.github/workflows/ghcr_cleanup.yml). In `83b90b9` two workflows
called the same action. Since `f42b4da`, builds request cleanup through that workflow. Keep the
policy there while it has a single caller.

Validate every page of both lists before deleting anything. Remove `.dockerbuild` artifacts of any age.
Delete only BuildKit v1 blobs and indexes on `main` last accessed more than seven days ago.

Prefix matching in `63cc687` could select unrelated caches. Match the entire key. Keep unknown formats
until their ownership and retention rules are verified.

`6f0cbaf` selected legacy build records. After `b9b972d`, a later invalid entry could stop a partial
cleanup. [Automation tests](../tests/test_automation_health.py) check exact requests, malformed pages
and failed deletions.

### Upstream Releases

The [resolver](../scripts/ci/dependencies.sh) checks every page and rejects downgrades. In
`6cc94ba`, missing release flags could hide a Supercronic update. Validate tags and flags before
filtering out drafts and prereleases.

Require a completed, nonempty upload for each architecture before accepting new checksums.
`DependencyResolverTest` covers incomplete lists and changed assets after `9a2b54f`, `daca082` and `20d7640`.

### Published Package Probe

Accept an `apk` result only after both Alpine indexes (`main` and `community`), a complete version
table and a successful exit. Build decisions use `--count`. Skip the published image probe on
`workflow_run` to avoid a rebuild loop.

After `f64c7ef`, `7854f9f` lost the exit check. Even after `88f262e`, empty output could look like
zero updates. [Repository tests](../tests/test_repository_contracts.py) cover truncated output.
[Container tests](../tests/runtime_smoke.py) cover a failed refresh and a missing repository list.

### Dependabot Auto-Merge Trust

If automatic merge stops, check the [validation step](../.github/workflows/dependency_updates.yml)
before retrying. It runs the [validator](../scripts/ci/validate_action_pin_update.py) from the trusted base.

1. Match the open Dependabot PR to the event's base and head. Count each workflow file once
   and compare the total with GitHub's file count.
2. Check the line counts and positions in each diff hunk. Only the commit SHA and version
   comment may change. Keep the same action, indentation and position.
3. Request automatic merge for the reviewed head. Branch protection still applies.

After `7bc1c48` and `f91bbc3`, path checks allowed unrelated edits. At `ddfbf68`, a missing page
or a step moved past unchanged lines could still pass. [Pin tests](../tests/test_action_pin_update.py)
cover both cases, truncated patches and changes to the PR during validation.

### Public Repository Event Policy

Run `47903544933` failed before startup. After a move or fork, check the `pull_request_target` policy
for [Dependency Updates](../.github/workflows/dependency_updates.yml). Limit job permissions. Verify
that ordinary PRs skip the privileged job. Check the next Dependabot PR separately.

### Dependency PR Ownership

In `8d8a228`, checking authors and branches separately could close unrelated PRs. Only close
open, non-draft PRs from this repository into `main` after 30 inactive days. Validate every page
before commenting or closing.

Match GitHub Actions to `deps/upstream` and Dependabot to `dependabot/github_actions/`.
The [repository tests](../tests/test_repository_contracts.py) cover mixed identities, forks and malformed pages.

In `b9b972d`, the updater pushed before checking PR ownership. Require one open, non-draft Actions PR
from the same repository and branch to `main` at the expected revision. Recheck the PR number and new
revision before editing.

Create a PR only when both branch and PR are absent. If a push succeeds but creation fails, inspect
the branch history and any closed PR before retrying. The updater leaves an unclaimed branch untouched.

### Scheduled Automation Convergence

Filter Actions by `schedule` on `main`. Match the title and job below. A manual recovery cannot
prove the schedule fired. Measure age from the last completed run's `created_at`, including queue time.

| Run title | Job to inspect | Maximum age |
| --- | --- | --- |
| Dependency Updates | `check` | 18 hours |
| Dependency watchdog | `dependency_watchdog` | 18 hours |
| Nightly cleanup | `cleanup` | 48 hours |
| Build and Deploy | `rebuild_check` | 8 days |

The watchdog can restart stale builds and dependency checks. Weekly builds can restart cleanup.
The production audit checks both cleanup jobs without restarting them. Read
[automation_health.py](../scripts/ci/automation_health.py) results separately for each target.

| Exit | Meaning | Response |
| --- | --- | --- |
| `0` | The scheduled job passed within its deadline. | Continue. |
| `1` | Evidence is invalid, incomplete or otherwise unhealthy. | Fail the monitor and investigate. |
| `3` | The schedule is stale and eligible for recovery. | Allow one dispatch per stale interval. |
| `4` | A recent run failed with verified job results. | The audit reports cleanup and watchdog failures. For build and dependency failures, check the original alert. |

#### Avoid duplicate work and alerts

- **PR validation.** Run `50995834418` turned one failure into repeated alerts. Stop waiting on a
  failed required check, closed PR or changed head. At `57759e0` tests missed swapped exit codes.
  Test the deadline and one second past it.
- **Run lists.** A missing count in `b9b972d` could trigger another build. In `d9ed5b1` filtering an
  incomplete record could approve an older run. `dependencies.sh workflow-run` requires complete
  lists, unique positive IDs and valid events, SHAs and paths before filtering. See
  `test_dependency_merge_waits_fail_fast_only_on_required_check`.
- **Schedules.** In `1173cdf` and `0fece6b`, title filters hid duplicate IDs, invalid times and bad
  states. Validate the response before filtering. An overdue active run blocks retries and alert
  suppression even after a newer success. Other schedules keep their own deadlines.
- **Jobs.** `63cc687` missed contradictory jobs. In `92595d4` only promotion checked ownership.
  [verified_jobs](../scripts/ci/automation_health.py) requires the right integer `run_id` even for
  skipped jobs. Cleanup and watchdog cannot both run. Older runs may lack `registry_window`.
- **Build alerts.** In `b6cd0c8` the watchdog assumed every failed build had sent an alert.
  For a recent scheduled failure, require one successful `workflow_run` named
  `Build failure <run_id>.<run_attempt>` on `main`. Only `notify_failure` may run.
  Missing, pending or conflicting evidence fails the watchdog without replaying the build.
- **Retries.** Require complete history if the first 100 runs omit the target. At `b9b972d` manual
  drills consumed retries. Exempt only proven maintenance that skipped the dependency check.
  [Automation tests](../tests/test_automation_health.py) cover mixed runs.

### Image Promotion

1. **Publish one timestamp.** Run `40985898001` left an unverified image. After `f47a69d` extra tags
   still passed. Push only a 12-digit Shanghai timestamp. Use metadata for labels. Check invalid
   tags with `test_image_timestamp` and verify the write by reading it back.
2. **Verify the index.** Run `51266410273` failed on a second pull by index. Match the build digest,
   then check packages by Linux child digest (`test_package_count_workflow_gates`). Run the amd64
   smoke test before promoting `latest`. Recheck the index and amd64 digest before deployment.
3. **Reject stale retries.** `82734d2` exposed missing jobs. Match run number, ID, commit and event
   on `main`. Newer pushes and manual runs win. For a newer schedule, require proof it skipped the build.

Update `test_build_order_requires_complete_evidence` alongside the promotion guard.

#### Reproduce a platform digest

The Shanghai build minute sets the tag and package cache key. The commit time sets the OCI
creation label and `SOURCE_DATE_EPOCH`. BuildKit caps newer file times with `rewrite-timestamp`.
Keep APK transaction logs in CI.

To reproduce a platform digest, use `git -c tar.umask=0022 archive --format=tar "$revision"`
as the build context. Git's default archive permissions allow group writes, changing both
`COPY` layers even when file contents match.

Reuse the release's BuildKit version, platform, labels, timestamp tag and Alpine packages.
Across UTC days, compare package versions and locked account dates. Rebuilding `92595d4` a day
later changed those dates on both architectures with identical packages. `a177f47` limits file
timestamps and omits transaction logs. It does not change dates stored inside account files.

### Documentation-only commits stay outside production builds

Exclude docs, CI scripts and tests from [build triggers](../.github/workflows/build_and_deploy.yml).
Keep runtime inputs and `fly.toml` included. Repository tests remove an ignored path to detect drift.

### Alert Delivery

#### Email

[notify_rare](../scripts/container/restic.sh) sends the operation name before the bounded log.
Record only the mailer's exit status. In `7164a6c`, checking arguments missed an empty test email
because the log had no entries yet.

- [Container tests](../tests/runtime_smoke.py) check the envelope, headers and body over STARTTLS
  for both `notify-test` and a failed maintenance task.
- [SmtpSinkBindingTest](../tests/test_notification_delivery.py) checks rejection, retry and reset.
  Require a synthetic login after TLS and each address exactly once in the envelope and in one
  `To` header, in any order. The sink accepted unauthenticated mail in `be5aca2`. Converting
  addresses to sets hid duplicates in `079d50b`.

#### Telegram

[Delivery tests](../tests/test_notification_delivery.py) cover three independent failure modes.

| Symptom | Rule | Evidence |
| --- | --- | --- |
| Masking breaks valid JSON | Parse before redacting. Require HTTP 200 and exactly one top-level `"ok": true`. Never log the response. | Run `40983432496` |
| Log limits change the result | Check the full body up to 64 KiB. Reserve 16 bytes for the HTTP trailer, optional newline and overflow detection. | `b9b972d` |
| Successful retry reported as a failure | Use `curl --fail` to discard earlier HTTP error bodies. Report the final HTTP status for exit 22 and keep transport errors distinct. | `a74061e`, `947ffe1` |
