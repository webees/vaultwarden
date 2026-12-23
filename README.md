# Vaultwarden on Fly.io

Fly mounts a persistent volume at `/data`. Caddy proxies requests to Vaultwarden. Supercronic
runs [scheduled jobs](config/crontab), including encrypted Restic backups.

At startup, the entrypoint validates addresses, prepares the volume, applies any pending snapshot
restore and configures mail. Caddy and Supercronic restart independently. The container stops if
either runs for less than a minute five times in a row or Vaultwarden exits. See [SECURITY.md](SECURITY.md).

## Setup

Authenticate the Fly CLI. Run the examples in Bash from the repository root.

```bash
read -r -p 'Fly app name: ' FLY_APP &&
  fly apps create "${FLY_APP:?Enter an app name}" &&
  fly volumes create app_data --region sin --size 1 --app "$FLY_APP" &&
  (umask 077 && cp -n .env.example .env)
```

Set the domain, Restic repository and credentials in `.env`. Configure [admin access](SECURITY.md#runtime-boundaries).

```bash
fly secrets import --app "$FLY_APP" < .env
```

Use ASCII DNS names or punycode. Omit userinfo, query strings and fragments from URLs.
Caddy returns `403` for hosts outside `CADDY_DOMAINS` except on `/alive`. Inspect the probe with
`fly checks list --app "$FLY_APP"`.

Vaultwarden allows registration by default. Importing `SIGNUPS_ALLOWED=false` disables it.
Keys in `/data/config.json` override matching environment settings. Startup logs identify overrides
for `admin_token`, `signups_allowed` and `smtp_*`. Remove conflicting keys and restart to apply Fly secrets.
[Manual Signup](.github/workflows/manual_signup.yml) on `main` checks for a `signups_allowed` override
before changing the secret.

## Deploy

Set the `FLY_APP` and `FLY_API_TOKEN` repository secrets. Run [Build and Deploy](.github/workflows/build_and_deploy.yml)
on `main` for the first deployment. Its path filters determine which pushes trigger builds.

The build logs list installed Alpine packages for amd64 and arm64 by image index digest. Pending
upgrades on either platform block promotion. After the amd64 smoke test on `main`, the workflow
promotes the timestamped index to `latest` and deploys its amd64 digest. It verifies the release,
Machine health and deployed digest. Weekly builds require pending upgrades on amd64.
[Nightly cleanup](.github/workflows/ghcr_cleanup.yml) expires timestamp tags after 30 days.

### Image rollback

Pick a known working image from the release list. Check its compatibility with the current database
and `fly.toml` first. Redeploying an image leaves volume data and schema migrations in place.

```bash
fly releases --image --app "$FLY_APP" &&
  read -r -p 'Previous image reference: ' PREVIOUS_IMAGE &&
  fly deploy --image "${PREVIOUS_IMAGE:?Select a release image}" --app "$FLY_APP" &&
  fly status --app "$FLY_APP"
```

## Tuning

[.env.example](.env.example) lists the defaults.

| Variable | Purpose |
| :--- | :--- |
| `BACKUP_MAX_AGE` | Maximum seconds since the last successful backup |
| `BACKUP_MAX_USAGE_PERCENT` | Volume usage percentage that triggers an alert |
| `RESTIC_LOG_DIR` | Dedicated absolute path such as `/data/restic-logs`. Avoid links, wildcards and application data. |
| `RESTIC_LOG_MAX_BYTES`, `RESTIC_LOG_DIR_MAX_BYTES` | Byte limits per log and per directory |
| `RESTIC_QUICK_TIMEOUT` | Seconds for short commands and SQLite checks |
| `RESTIC_LONG_TIMEOUT` | Seconds for backup, repository checks, pruning and restore |
| `VERIFY_SUBSET` | Portion of repository data to read during `verify` |
| `VERIFY_RETRY_LOCK` | How long `verify` waits for a repository lock |
| `SUPERVISE_RESTART_DELAY` | Seconds before restarting Caddy or Supercronic |

## Backup and Restore

Each hour, `backup` runs at minute 17, `check-disk` at 35 and `check-freshness` at 45.
On day one of each month, `verify` runs at 03:30 and `restore-test` at 04:30 (`Asia/Shanghai`).
`backup`, `verify`, `snapshots` and `restore-test` wait up to `RESTIC_QUICK_TIMEOUT` for the shared lock. Exit 3 means busy.

Before upload, `backup` checks `/data/db.sqlite3` and validates `/data/rsa_key.pem` with OpenSSL. It creates
`/data/backup.bak` with SQLite `.backup` and checks the copy's integrity and Vaultwarden schema.
Snapshots include the copy, keys and attachments. They exclude live SQLite files, `icon_cache`,
backup status and the configured log directory. Restic checks the repository after upload, then
prunes snapshots, keeping 24 hourly, 7 daily, 4 weekly, 3 monthly and 3 yearly snapshots.

Keep an offline copy of `RESTIC_PASSWORD`. To rotate it, run `restic key add` before changing the secret.
For stale backups, run `check-freshness` and inspect `/data/backup-status.txt` and the run logs.
Log cleanup removes logs older than seven days. A backup records success only after cleanup succeeds.

### Operations and alerts

[Dependency Updates](.github/workflows/dependency_updates.yml) checks upstream versions, Alpine
packages, Cloudflare ranges and backup freshness every two hours and after successful builds on `main`.
Its `operation` menu runs `check-freshness`, `notify-test`, `snapshots`, `verify`, `restore-test` or `backup`.
The `verify-production` audit runs every two hours or on demand. It checks scheduled workflows and
compares the deployment with GHCR `latest`, so a rollback to an older digest triggers a mismatch.
Manual maintenance neither proves the schedule ran nor uses its one dependency check retry.

```bash
fly ssh console --app "$FLY_APP" -C "/restic.sh check-disk"
fly ssh console --app "$FLY_APP" -C "/restic.sh snapshots"
```

Telegram alerts cover failed backups, disk and freshness checks, verification and drills. SMTP also
sends the run log for failed verifications and drills. Both channels are optional for scheduled jobs.
`notify-test` requires both channels to deliver successfully. Successful backups, verifications and
drills ping `HEALTHCHECK_URL` when configured. Failure alerts ping its `/fail` path.

### Restore drill

Both restore commands resolve one snapshot, check free space and validate the key and database.
`restore-test` defaults to `latest` and starts a local-only server on a copy in `/tmp`.
It writes logs but leaves live data and the backup success marker alone.

### In-place recovery

Run both SSH steps on the Machine that owns the volume with the same explicit snapshot ID.

```bash
fly status --app "$FLY_APP" &&
  read -r -p 'Machine ID: ' MACHINE_ID &&
  read -r -p 'Snapshot ID: ' SNAPSHOT_ID &&
  fly ssh console --app "$FLY_APP" --machine "${MACHINE_ID:?Select a Machine}" \
    -C "/restic.sh restore-test ${SNAPSHOT_ID:?Select a snapshot}"
```

After a successful drill, pause client writes until restart. Run this once in the same shell.
This stages the snapshot on the volume and renames it to `/data/restore-pending` after validation.

```bash
fly ssh console --app "$FLY_APP" --machine "${MACHINE_ID:?}" \
  -C "env RESTORE_CONFIRM=yes /restic.sh restore ${SNAPSHOT_ID:?}" &&
  fly machine restart "$MACHINE_ID" --app "$FLY_APP"
```

Live files change only at startup. Each restored top-level entry replaces its old counterpart.
An interrupted swap blocks startup. Check `fly logs --app "$FLY_APP"`, fix the cause and restart
to retry. Leave `restore-pending` and `restore-staging` intact for rollback and cleanup.

## Verification

See [CONTRIBUTING.md](CONTRIBUTING.md#required-checks) for local checks, including `tests/runtime_smoke.py`.
[Recurring decisions](docs/recurring_issues.md) link past regressions to their test coverage.

## License

The [MIT + NO CLAUDE License](LICENSE) (MITNC-1.0) excludes the parties defined in Section 2.
Vaultwarden and packaged components retain their upstream licenses.
