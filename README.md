# Vaultwarden on Fly.io

Run Vaultwarden on one Fly Machine with Caddy and hourly encrypted Restic backups.
Fly terminates HTTPS. A persistent volume holds `/data`. Losing the Machine or volume interrupts service.

[Setup](#setup) | [Backups](#check-a-backup) | [Recovery](#in-place-recovery) | [Troubleshooting](#troubleshooting) | [Contributing](CONTRIBUTING.md)

## Setup

Enable Actions in your fork. Sign in to the Fly CLI and run these examples from the repository root
in one Bash session. Increase the 1 GB [volume](fly.toml) if needed for live data, a SQLite copy and a staged restore.

```bash
read -r -p 'Fly app name: ' FLY_APP &&
  fly apps create "${FLY_APP:?Enter an app name}" &&
  fly volumes create app_data --region sin --size 1 --app "$FLY_APP" &&
  (umask 077 && cp -n .env.example .env)
```

Edit your private `.env`. Replace the [examples](.env.example) and remove unused settings, including sample mail credentials.

| Setting | What to supply |
| --- | --- |
| `CADDY_DOMAINS` | Space-separated DNS names including the host in `DOMAIN`. Defaults to `localhost`. |
| `DOMAIN` | Public HTTPS origin without a path, for example `https://vault.example.com`. |
| `RESTIC_REPOSITORY` | Prefer off-volume `s3://` storage. Local paths must be absolute. |
| `RESTIC_PASSWORD` | A unique passphrase. Keep a separate offline copy for recovery. |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | Credentials for the S3-compatible repository. Keep them out of the URL. |

Keep `SIGNUPS_ALLOWED=false` to disable signups. [Protect the admin page](SECURITY.md#request-boundary).

## Deploy

- **Fly** stores the runtime settings. Run `fly secrets import --app "$FLY_APP" < .env`.
- **GitHub Actions** needs two secrets. Set `FLY_APP` to the app name and `FLY_API_TOKEN` to an app-scoped deploy token.

1. Run [Build and Deploy](.github/workflows/build_and_deploy.yml) on `main`. It checks amd64 and arm64,
   smoke-tests amd64, promotes `latest` and verifies the Fly release, health and exact amd64 digest.
2. Set `HOST` to your DNS name. Run `fly certs add "$HOST" --app "$FLY_APP"` and follow Fly's DNS steps.
3. Check `/alive` with `fly checks list --app "$FLY_APP"`. Open the site and [check backups](#check-a-backup).

To open registration, run [Manual Signup](.github/workflows/manual_signup.yml) on `main` with
`enabled`. **Run it again with `disabled` to close registration.** There is no timer.

### Image rollback

Choose a successful release compatible with the database and `fly.toml`. Rollback leaves data and
migrations in place. Even failed builds can leave a timestamp tag. [Cleanup](.github/workflows/ghcr_cleanup.yml)
expires these `YYYYMMDDHHmm` tags (Shanghai time) after 30 days.

```bash
fly releases --image --app "$FLY_APP" &&
  read -r -p 'Previous image reference: ' PREVIOUS_IMAGE &&
  fly deploy --image "${PREVIOUS_IMAGE:?Select a release image}" --app "$FLY_APP" &&
  fly status --app "$FLY_APP"
```

## Backup and restore

[Supercronic](config/crontab) runs these jobs automatically. All times use the default container time zone.

| When (Asia/Shanghai) | Command | What it checks or changes |
| --- | --- | --- |
| Hourly at :17 | `/restic.sh backup` | Copies SQLite, creates a snapshot, checks the repository and prunes old snapshots. |
| Hourly at :35 | `/restic.sh check-disk` | Alerts when `/data` reaches the usage threshold. |
| Hourly at :45 | `/restic.sh check-freshness` | Checks the backup state and age. |
| First of each month at 03:30 | `/restic.sh verify` | Checks repository metadata and reads a sample of stored data. |
| First of each month at 04:30 | `/restic.sh restore-test` | Restores the latest snapshot and starts an isolated Vaultwarden process. |

### Check a backup

1. From your computer, run `fly ssh console --app "$FLY_APP"`. Run the remaining checks on the Machine.
2. Run `cat /data/backup-status.txt`. Look for `state=ok` and a recent `last_success` (Unix seconds).
3. Check **backup age** with `/restic.sh check-freshness`. Startup grace or a recent success can mask a missed run.
4. List **snapshots** with `/restic.sh snapshots`. A failed prune can leave a valid snapshot. Read the log before retrying.

- **Contents** include the checked SQLite copy (`backup.bak`), keys, attachments, sends and any `config.json`.
- **Exclusions** cover live SQLite files and sidecars, icon cache, logs, status and restore staging.
- **Retention** keeps 24 hourly, 7 daily, 4 weekly, 3 monthly and 3 yearly snapshots.
- **Success** requires the repository check, pruning and log cleanup to finish.

### Restore drill

`/restic.sh restore-test` checks the key and database and boots the latest snapshot in isolation.
Reserve the snapshot size plus 20% and 64 MiB in `/tmp` for drills or `/data` for recovery.

### In-place recovery

> [!WARNING]
> Startup replaces matching files and directories, including the database. Later writes can be lost.
> Preserve the current data first. Use one Machine and the same explicit snapshot ID for both steps.

Leave SSH. Select the same Machine and snapshot in Bash. Pause writes before confirming the restart.

```bash
fly status --app "${FLY_APP:?Set FLY_APP}" &&
  read -r -p 'Machine ID: ' MACHINE_ID &&
  read -r -p 'Snapshot ID from /restic.sh snapshots (8-64 hex digits): ' SNAPSHOT_ID &&
  [[ $SNAPSHOT_ID =~ ^[0-9a-fA-F]{8,64}$ ]] &&
  fly ssh console --app "$FLY_APP" --machine "${MACHINE_ID:?}" -C "/restic.sh restore-test $SNAPSHOT_ID" &&
  read -r -p 'Writes paused? Type RESTORE to replace the live vault: ' CONFIRM &&
  [[ $CONFIRM == RESTORE ]] &&
  fly ssh console --app "$FLY_APP" --machine "$MACHINE_ID" \
    -C "env RESTORE_CONFIRM=yes /restic.sh restore $SNAPSHOT_ID" &&
  fly machine restart "$MACHINE_ID" --app "$FLY_APP"
```

Verify health and vault contents before resuming writes. If startup fails, check `fly logs --app "$FLY_APP"`.
Keep `restore-pending` and `restore-staging` intact for rollback. Pending restores block backups.

## Troubleshooting

| Symptom | First check |
| --- | --- |
| `/alive` works but the vault returns 403 | Check `CADDY_DOMAINS`. For `/admin`, check [Access](SECURITY.md#request-boundary). |
| A changed secret has no effect | Check for [configuration overrides](SECURITY.md#configuration-and-secrets) in `/data/config.json`. |
| Exit code 3 from `/restic.sh` | Another task holds the lock. Wait for it to finish. Never force an unlock. |
| Backup status is failed or stale | Inspect the latest file in `RESTIC_LOG_DIR` and run `/restic.sh check-disk`. |

### Operations and alerts

[Dependency Updates](.github/workflows/dependency_updates.yml) checks freshness every two hours and
after successful builds on `main`. Run `verify-production` to check schedules and compare Fly with `latest`.

- Telegram reports failures. SMTP can email the log if `verify`, `restore-test` or `restore` fails.
- Set `HEALTHCHECK_URL` for backup and maintenance pings. Alert on missed pings and `/fail` independently of Fly's `/alive` probe.
- **`/restic.sh notify-test` sends real alerts.** Set both Telegram values, `SMTP_HOST` and `SMTP_TO`.
  Only the test requires both services to accept delivery. Scheduled jobs can run without either.

## Tuning

| Setting | Default | Meaning |
| --- | --- | --- |
| `BACKUP_MAX_AGE` | 7,200 s | Maximum age of the last successful backup. |
| `BACKUP_MAX_USAGE_PERCENT` | 85 | Alert at this percentage of volume usage. |
| `RESTIC_LOG_DIR` | `/data/restic-logs` | Use a dedicated absolute path. Logs expire after seven days. |
| `RESTIC_LOG_MAX_BYTES`, `RESTIC_LOG_DIR_MAX_BYTES` | 256 KiB, 10 MiB | Set in bytes. The directory must fit one log. |
| `RESTIC_QUICK_TIMEOUT` | 60 s | Short probes, SQLite checks and lock waits. |
| `RESTIC_LONG_TIMEOUT` | 1,800 s | Per backup, check, prune or restore command. |
| `VERIFY_SUBSET`, `VERIFY_RETRY_LOCK` | `10%`, `10m` | Sample size and lock retry window for `verify`. |
| `SUPERVISE_RESTART_DELAY` | 5 s | Delay before restarting Caddy or Supercronic. |

## Verification

[Local checks](CONTRIBUTING.md#required-checks) | [Runtime tests](tests/runtime_smoke.py) | [Known regressions](docs/recurring_issues.md)

## License

[MIT + NO CLAUDE License](LICENSE) (MITNC-1.0) excludes the parties defined in Section 2.
Packaged components retain their upstream licenses.
