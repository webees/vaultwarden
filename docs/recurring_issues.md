# Recurring Engineering Decisions

This file records defects that were fixed more than once, especially where a later simplification removed the fix. Treat every entry as a permanent invariant: a change that weakens one needs a failing regression test and an explicit replacement design first.

The fixed baseline audit covers all 253 commits reachable through `cbcb78f` on 2026-10-28. Every later round must extend that audit to every commit reachable at its start. The recurring pattern is not only missing code; it is removing an existing invariant while optimizing line count. Commit identifiers below are evidence, not exceptions to the rules.

## Target-Mode Prompt

Every new, resumed, review, optimization, scoring, release, and post-merge round starts with this gate. Build a ten-row evidence matrix containing the class, history classification, authoritative guard, positive/boundary/negative evidence, named mutation control, and observed result. Run the named mutation control and prove that removing the guard changes the outcome. If a row is failing, unverified, or shows a guard weakened by simplification, repair the invariant in the same round before other work. Do not optimize, score, merge, deploy, or claim completion while any row lacks evidence or has an unclassified residual. Record the matrix in the PR or final report without creating per-round files. The matrix is a review artifact, not a score: a passing row requires observed command or test output.

## Every-Round Goal Gate

Before any other audit, optimization, scoring, or completion work in a round, scan every recorded failure class below against the current implementation and run its regression gate. For each class, trace reachable history with `git log -S` and `git log -G`, then classify it as never fixed, regressed after simplification, or partially fixed and identify the one authoritative implementation.

- If history shows a regression or a weakened invariant, restore that invariant in the round's first patch before unrelated optimization. Do not combine that patch with line-count reduction.
- Check every execution path that reaches the invariant, not only the path named in a previous fix. A guard on preflight, one command, or one caller is partial until all equivalent paths enforce it.
- State explicitly whether the same invariant was previously fixed and later removed. If it was, record the final decision and a regression test that fails when that guard is removed.
- Every class on every round must have positive, boundary, negative, and mutation-control tests. Run the named mutation control and verify that it fails when the authoritative guard is removed.
- If any class is failing or unverified, repair the invariant in the same round before unrelated optimization, scoring, merge, deployment, or completion.
- Update the affected History, Final decision, and Regression gate when evidence changes.
- Record the history evidence, authoritative guard, and mutation-control result in the PR or final report without creating per-round files.
- No score or completion claim is valid while any recorded gate is missing, failing, or unverified. An accepted residual must remain explicitly open and must never count as passing.

## Bounded Diagnostics

History: `33ccfc2`, `b9187d4`, `f34550e`, `8154030`, `3874f9d`, and `9c06b0b` repeatedly tightened persistent logs, directory limits, timeouts, and captured command output. `5cd1219` then reduced `log()` back to unbounded command substitution while keeping only downstream file truncation. `6751d9e` restored fail-closed trimming only before a backup; `a604efe` found the post-backend path still downgraded the same failure to a warning and later recorded `state=ok`.

Final decision: bound output at capture time and again before persistence. Command output flows through `tail -c` before shell memory or a temporary file can grow without limit; the persistent log is replaced atomically within its byte cap and temporary files are removed on success and failure. Capture, redaction, or normal write failures abort the operation instead of producing a false success. Log maintenance is enforced on every path that can create or append data: before a new run log is created and again after backend work. Failure at either point aborts, records a failed operation, alerts, and never continues with only a warning or `state=ok`. Logs older than seven days are removed first, and per-file plus directory limits remain independent safeguards, so a transient failure stays diagnosable without letting logs fill the volume. Backup failure alerts include the underlying command exit code so timeouts and command errors are distinguishable after the run.

Authority: `scripts/container/restic.sh:trim_logs`, `write_log_entry`, `log`, and the post-backup fail-closed guard.

Mutation control: `tests/runtime_smoke.py:check_post_backup_trim_failure`.

Regression gate: oversized command output, failed `tail`, leftover log temporaries, unsafe limits, an uncappable existing log, an unmaintainable directory before work, an unmaintainable directory after backend work, and write failures must all fail closed in `tests/runtime_smoke.py`. The before-work case must prove that the backend is never called; the after-work case must prove that no new success time is recorded and that removing the post-backend guard creates a false-success mutation. `scripts/container/restic.sh` must never return to the unbounded `body="$("$@" 2>&1)"` capture removed in `5cd1219`.

## Outbound Network Bounds

History: `bb51cdb` bounded `curl` calls, `12d9215` added a `gh api` timeout wrapper with an unbounded fallback, `5256c7a` bounded workflow API calls independently, and `376f55f` preserved the partial script fallback during simplification. The recurring defect is a partially fixed boundary: the timeout exists on CI but silently disappears on hosts without the expected command.

Final decision: every outbound operation has a positive numeric time limit. `scripts/ci/dependencies.sh` rejects zero, negative, fractional, and non-numeric timeout configuration before starting a request. `gh api` runs through `timeout` or `gtimeout` with a mandatory SIGKILL grace period, so a process that ignores SIGTERM still cannot hang the job. Absence of a supported timeout command fails closed, and a raw unbounded fallback is forbidden.

Authority: `scripts/ci/dependencies.sh:gh_api`.

Mutation control: `tests/test_repository_contracts.py:test_missing_timeout_fails_closed_and_mutation_control_catches_fallback`.

Regression gate: success must prove the timeout wrapper is called; missing wrappers, unsafe timeout values, and a mutation that restores the raw fallback must fail in `tests/test_repository_contracts.py`. Every new outbound command must add a deterministic failure-path test instead of relying on CI runner behavior.

## One Address Policy

History: host matching was reworked in `760d87e`, `b947f5a`, `1763a2e`, and `9a034cf`; address validation was centralized in `0b62eb3` and hardened in `f425dd2`. No earlier commit rejected numeric IPv4 forms and later removed that exact guard, but the pre-`0b62eb3` design had no syntax validator and the new central validator still admitted dotted, decimal, and hexadecimal numeric forms. The recurrence is incomplete centralization and simplification, not a deleted numeric-IP patch.

Final decision: `scripts/container/entrypoint/config.sh` owns one host/port rule and one HTTPS URL rule for `DOMAIN` and `HEALTHCHECK_URL`. Restic repositories accept only absolute local paths or unambiguous S3 URIs. Hosts are DNS-only: IPv4 literals and numeric IPv4-compatible forms are rejected alongside bracketed IPv6, while names such as `version.127.example` remain valid. Userinfo, encoding, traversal, ambiguous separators, invalid ports, oversized values, and raw Unicode hosts fail closed. IDNA hosts must be supplied in canonical ASCII punycode form.

Authority: `scripts/container/entrypoint/config.sh:valid_dns_name` and the shared HTTPS URL validator.

Mutation control: `tests/test_address_audit.py:test_negative_control_detects_a_disabled_numeric_host_guard`.

Regression gate: every entry point, an accepted name containing a numeric label, rejected numeric forms, and empty S3 path segments are covered in `tests/test_address_audit.py`. Dedicated mutation controls remove the shared numeric guard and the empty-segment guard independently; per-entry IP checks are forbidden because they recreate the fragmentation that caused this recurrence.

## Restore Isolation

History: restore safety required repeated fixes in `35f6371`, `d33b662`, `9097c10`, `04ce17f`, `360f8c6`, `5be475a`, `acaad01`, and `eba14c9`. The recurring causes were symlinks, SQLite sidecars, partial swaps, and treating a successful command exit as a valid restore.

Final decision: snapshot arguments are resolved to the current full ID before restore; a missing prefix fails closed. Restore drills use a size-checked scratch directory and a Vaultwarden process bound only to loopback; they never modify production `/data`. In-place restore requires explicit confirmation, rejects non-regular paths and symlinks, validates database output exactly, and copies into a reserved staging path before the atomic replacement.

Authority: `scripts/container/restic.sh:restore_test` and its isolated restore target.

Mutation control: `tests/runtime_smoke.py:check_snapshot_argument_boundaries` retargets the drill to live data and observes the changed restic argument.

Regression gate: isolated restore, corrupt output, symlink, missing file, sidecar, copy failure, chown failure, and rollback cases must remain in the runtime suite.

## State And Process Supervision

History: stale locks, marker ambiguity, and service recovery were repeatedly repaired in `0ab38a6`, `5f289fc`, `ff5c7d9`, `c6a0a3c`, `8a4ab80`, and `d4cd093` through `9fda30f`.

Final decision: missing, unreadable, oversized, non-regular, stale, and in-flight backup states are distinct. Status writes are atomic or fail without truncating the previous marker. Only the process holding the backup lock may publish `running`. A failed isolated drill does not invalidate a fresh recorded backup success; freshness fails when the last success is missing or exceeds its limit. Repository probes are timeout-bounded; only an explicit Restic lock error may trigger one safe stale-lock removal and one retry, while all other failures remain fail-closed. Caddy and Supercronic restart after failure; Vaultwarden exit stops the container so Fly owns machine recovery.

Publication history: manual run `40985898001` was canceled after the timestamp image had been pushed. It exposed that `latest` was published by the build step before runtime verification, leaving the mutable tag on an unverified image. Final decision: push only the timestamp manifest first; after package, manifest, and runtime checks pass, promote that exact index to `latest` and verify both the index and amd64 digests. A canceled or failed build must leave `latest` unchanged.

Authority: `scripts/container/restic.sh:write_status`, `scripts/container/restic.sh:repository_access`, `scripts/container/services.sh:supervise`, and `.github/workflows/build_and_deploy.yml:Promote the verified image to latest`.

Mutation control: `tests/test_recurring_gate.py:test_state_write_mutation_allows_previous_marker_loss`, `tests/test_recurring_gate.py:test_repository_access_recovers_only_from_explicit_lock`, and `tests/test_repository_contracts.py:test_latest_is_promoted_only_after_runtime_verification`.

Regression gate: explicit Restic lock recovery, non-lock failure without unlock, unlock failure, persistent lock failure, lock creation failure, fresh success after a later drill failure, unknown state, stale running marker, status write failure without marker corruption, forced Caddy restart, forced scheduler restart, and Vaultwarden exit are executable cases. A mutation that restores the in-place status-write fallback must fail the repository contract. The build metadata may not tag `latest`; promotion must run only after runtime smoke and must reject a mismatched index or amd64 digest.

## Runtime Harness Lifecycle

History: Validate run `40674101240` reported a shell case failure with no container output while the same case passed repeatedly. Container-runtime startup failures can therefore be mistaken for product assertions when existence is judged only by the process exit code.

Final decision: each isolated shell case emits start and end lifecycle markers. A missing end marker with a nonzero Docker exit is retried at most three times as infrastructure failure. An end marker with a nonzero status fails immediately as a product assertion, and a clean exit without both terminal markers fails closed as a harness error. Infrastructure retries may never convert an executed failed assertion into a pass.

Authority: `tests/runtime_smoke.py:expect_shell`.

Mutation control: `tests/test_recurring_gate.py:test_runtime_lifecycle_mutation_accepts_missing_pass_marker`.

Regression gate: interrupted-attempt recovery, immediate assertion failure, exhausted retry failure, and clean-exit marker loss are covered deterministically in `tests/test_repository_contracts.py`, followed by repeated execution of the affected runtime case.

### Runtime Probe Configuration

History: Validate run `50995911735` failed after the pinned base image advanced to Vaultwarden `1.38.0`. The upstream disabled admin page changed from `200` to `404`, while the smoke stack ran without `ADMIN_TOKEN` and asserted the old status.

Final decision: runtime smoke probes must start the process with the same relevant configuration as production before asserting upstream behavior. The main smoke stack configures a fixed test-only admin token, and the authorized Cloudflare probe must return exactly `200`. Direct, forged-source, and missing-header probes must return `403`, and ordinary paths must remain `200`; broad non-403 checks are forbidden because they accept proxy failures.

Authority: `tests/runtime_smoke.py:check_admin_access_boundary` and the main runtime stack environment.

Mutation control: removing `ADMIN_TOKEN` from the main smoke stack makes `check_admin_access_boundary` fail with `via_cloudflare=404` on Vaultwarden `1.38.0`.

Regression gate: runtime smoke must keep the configured admin path exact, preserve all three denial probes, and leave ordinary paths reachable after each upstream dependency update.

## Cloudflare Ranges

History: ranges were hard-coded in `59ca5a6`, automated in `a911a74`, hardened in `748c7e8` and `93a1cb5`, and corrected for repository-relative execution in `f5738aa`.

Final decision: keep a checked-in fallback and update it through validated official lists. Response size, family, prefix width, overlap, duplicate count, CIDR validity, and atomic replacement are checked before commit. Manual-only updates are not an acceptable replacement for synchronization.

Authority: `scripts/ci/cloudflare_ranges.py:sync_ranges` and `_parse_range_list`.

Mutation control: `tests/test_recurring_gate.py:test_cloudflare_truncation_mutation_allows_unsafe_update`.

Regression gate: network failure, malformed or truncated lists, family mismatch, overlap, excessive size/count, retries, atomic replacement, and directory `fsync` failure are covered by Python tests.

## Privacy And Public History

History: credential and identifier leakage required repeated repairs in `0ab0f23`, `608c11d`, `80e930d`, `343cd3d`, `034f35f`, and `c690cac`. History rewriting removed previously reachable values instead of leaving them hidden only in current files.

Final decision: never add deployment domains, personal addresses, credentials, tokens, bucket identifiers, private network addresses, or machine identifiers to source, tests, workflow data, commit messages, or artifacts. Synthetic test values must use reserved documentation ranges or dynamic construction.

Authority: `tests/test_recurring_gate.py:scan_for_sensitive_data` plus tracked-file and reachable-history scans.

Mutation control: `tests/test_recurring_gate.py:test_privacy_mutation_detects_planted_identifier`.

Regression gate: current tracked files are scanned automatically. Reachable history is scanned separately; public provider metadata, Cloudflare's public CIDRs, reserved documentation addresses, and explicit placeholders are classified rather than counted as secrets.

## Script Boundary

History: runtime entrypoints, runtime helpers, dependency resolution, and range synchronization previously shared one `scripts/` directory, allowing repository-only tools to drift into the image boundary.

Final decision: only `scripts/container/` may be copied into the image and executed in production. Only `scripts/ci/` may execute on repository runners and may use `gh`, `jq`, Docker orchestration, or GitHub outputs. No executable file may remain directly under `scripts/`.

Authority: `tests/test_repository_contracts.py:script_boundary_errors`, backed by `Dockerfile` and `.dockerignore`.

Mutation control: `tests/test_repository_contracts.py:test_script_boundary_mutation_detects_ci_copy`.

Regression gate: Dockerfile sources, `.dockerignore`, directory contents, final-image absence of CI scripts, and a mutation that copies a CI script into the image must all be enforced by `tests/test_repository_contracts.py`.

## Simplification Rule

History: `667d36c`, `97a0e8e`, `376f55f`, `5cd1219`, and `6751d9e` show that line-count reduction repeatedly weakened output bounds, timeout fallbacks, and log or status failure handling until the authoritative guards and their tests were restored.

Final decision: line-count reduction is not evidence of quality. A simplification may remove duplication only after preserving authority boundaries, fail-closed behavior, bounded resource use, atomic state transitions, rollback paths, and the negative control that proves each guard is active. This rule takes precedence over further compaction.

Authority: `tests/test_recurring_gate.py:assert_recurrence_contract`.

Mutation control: `tests/test_recurring_gate.py:test_contract_mutation_removes_authoritative_field`.

Regression gate: every recurring class must retain History, Final decision, and Regression gate sections, and repository tests must fail if a class or required field is removed. Simplification must also preserve every existing class gate and mutation control.

### Published Package Probe

History: `f64c7ef` made a failed published-image package probe fail closed; `7854f9f` later removed the outcome assertion while retaining `continue-on-error`.

Final decision: a required published-image probe whose outcome is not `success` must fail the dependency job, notify, and must not dispatch a rebuild. A clean probe remains a no-op; a probe with pending upgrades dispatches exactly one rebuild. `workflow_run` remains exempt to prevent a build-to-check loop.

Authority: `.github/workflows/dependency_updates.yml:PUBLISHED_APK_OUTCOME` and `scripts/ci/dependencies.sh:rebuild-needed`.

Mutation control: `tests/test_repository_contracts.py:test_published_package_probe_script_fails_closed`.

Regression gate: deleting the outcome assertion while keeping `continue-on-error: true` must fail the repository contract.

### Dependabot Auto-Merge Trust

History: `7bc1c48` introduced write-capable Dependabot auto-merge with path checks; `f91bbc3` later bound the reviewed head SHA but still trusted every line inside an allowed workflow path.

Final decision: a Dependabot PR may auto-merge only when every changed line is a complete remote Action `uses: owner/action@40-sha # version` replacement for the same Action and indentation. Workflow logic, local Actions, file additions, deletions, short refs, missing version comments, and cross-hunk moves must fail closed.

Authority: `.github/workflows/dependency_updates.yml:dependabot_automerge` and `scripts/ci/validate_action_pin_update.py:validate`.

Regression gate: `tests/test_action_pin_update.py:ActionPinUpdateTest` must accept a valid same-Action pin update and reject non-pin edits, path expansion, identity changes, incomplete pairs, and cross-hunk moves before auto-merge is armed.

### Public Repository Event Policy

History: GitHub's default policy blocks `pull_request_target` in public repositories. Runs `47903544933`, `47904080050`, `47905545635`, and `51019125412` failed at startup without any jobs. The privileged job checks out only the trusted default branch and treats PR file metadata as data.

Final decision: keep `pull_request_target` confined to `dependency_updates.yml` and allow only that workflow's events (`pull_request_target`, `schedule`, `workflow_dispatch`, `workflow_run`) through a repository Actions event policy. Never check out or execute PR code in this path, and never widen the policy to all workflows.

Authority: repository Actions policy scoped to `.github/workflows/dependency_updates.yml` and `.github/workflows/dependency_updates.yml:dependabot_automerge`.

Mutation control: adding `pull_request_target` to any other workflow fails `ActionPinUpdateTest`; removing the repository policy reproduces the zero-job startup failure.

Regression gate: a normal pull request must produce a completed non-failure run with all jobs skipped, while a same-Action Dependabot pin update must still be validated from the trusted base revision before auto-merge is armed.

### Scheduled Automation Convergence

History: weekly rebuilds could deploy an unchanged image after build-cache reuse, and automated dependency branches had no age bound. The dependency watchdog was later coupled to the nightly cleanup cron: across 44 successful dependency schedules, all 43 observed intervals exceeded 2.5 hours (minimum 2.75h, median 5.88h, maximum 15.23h). A later simplification could also treat a watchdog-only workflow success as proof that cleanup ran. Failing dependency validation also kept the merge waiter polling for about 21 minutes, after which the watchdog and production audit re-reported the same root cause as cascading failures.

Final decision: schedule health requires an active workflow, an exact natural `schedule` event, the expected `display_title`, a recent completed run with a successful named job, and an age within its bound. In-progress scheduling stays visible but cannot count as success, so repeated queued runs cannot hide stale execution. Malformed API responses, disabled workflows, and unusable schedules fail closed. A completed run or expected-job failure returns the distinct root-cause status `TARGET_FAILED` (4): watchdog and weekly rebuild preflight log it without failing again, while the production audit reports only cleanup and watchdog failures it owns and does not duplicate build or dependency failures already notified by their workflows. A stale completed failure remains eligible for one bounded recovery. Dependency auto-merge waits stop immediately when the required `validate` check completes unsuccessfully, while pending or non-required checks cannot end the wait. The dependency and watchdog schedules allow 18 hours, the nightly cleanup allows 48 hours, and the weekly build allows 8 days. A scheduled rebuild may continue only when the published image reports pending package upgrades. Automated pull requests from Dependabot or GitHub Actions are closed after 30 days, but only on their dedicated branches and with an audit comment. Probe failures, malformed counts, unrelated authors, unrelated branches, and fresh pull requests fail closed without mutation. Cleanup remains nightly through an explicit schedule guard, and registry concurrency is job-scoped so cleanup cannot block the watchdog.

Authority: `.github/workflows/ghcr_cleanup.yml:run-name`, `.github/workflows/build_and_deploy.yml:rebuild_check`, `.github/workflows/dependency_updates.yml:Build and deploy after the merge`, `scripts/ci/automation_health.py`, and the cross-workflow health checks.

Mutation control: `tests/test_repository_contracts.py:test_scheduled_automation_skips_idle_rebuilds_and_closes_stale_bots` and `test_dependency_merge_waits_fail_fast_only_on_required_check`.

Regression gate: zero and nonzero package counts, probe failure, both bot identities, human authors, unrelated branches, fresh pull requests, removal of the branch filter, removal of either cron, removal of the cleanup guard, a watchdog-only successful run, manual runs, malformed API data, stale active runs, latest failures, pending or non-required dependency checks, required-check failure fail-fast, and root-cause-only monitor propagation must all produce the expected allow or deny result. Post-merge schedule evidence is required before claiming the cadence works in production.

### Documentation-only commits stay outside production builds

History: PR #201 changed a recurring-issues document and production code together, then a manual workflow dispatch created a second successful production build for the same commit.

Final decision: documentation-only and repository-CI-only commits must not build or deploy. The production trigger ignores README, license, GitHub automation, CI scripts, tests, and documentation paths, while keeping Dockerfile, fly.toml, config, and container scripts as production inputs.

Authority: `.github/workflows/build_and_deploy.yml:push.paths-ignore`.

Mutation control: `tests/test_repository_contracts.py:test_documentation_changes_do_not_trigger_production_builds` removes `docs/**` and requires the contract to fail.

Regression gate: every non-production allowlist entry, including `scripts/ci/**`, must remain ignored, and no production input may appear in the ignore list.

### Failure Notification JSON Validation

History: run `40983432496` received HTTP 200 from Telegram but failed because the response was redacted before JSON validation. The numeric chat identifier became `<redacted>` inside the JSON document.

Final decision: validate the raw response document first, then derive a separate redacted diagnostic string. A syntactically valid top-level `{"ok":true}` response is successful; malformed JSON, nested success, non-200 status, transport failure, or missing credentials fail the notification job. Redaction must never mutate the document used for validation.

Authority: `.github/workflows/dependency_updates.yml:Send the failure through Telegram`.

Mutation control: `tests/test_repository_contracts.py:test_production_and_notification_contracts_fail_closed` changes the chat-ID redaction target back to `body` and requires the notification step to fail.

Regression gate: a response containing the chat identifier must validate successfully while diagnostics expose neither the token nor the chat identifier.
