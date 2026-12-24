# Vaultwarden on Fly.io

One Fly Machine runs Vaultwarden behind Caddy. Fly terminates HTTPS. Restic backs up `/data` hourly.
Encrypted off-volume backups support recovery, but a Machine or volume failure interrupts service.

[Setup](#setup) | [Check a backup](#check-a-backup) | [Restore](#restore-drill) | [Troubleshoot](#troubleshooting) | [Security](SECURITY.md) | [Contribute](CONTRIBUTING.md)

## Setup

Enable Actions in your fork. Sign in with the Fly CLI. Use one Bash session at the repository root.
Size the [volume](fly.toml) for live data, a SQLite copy and a staged restore. The example uses 1 GB.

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

1. Import runtime secrets into Fly with `fly secrets import --app "$FLY_APP" < .env`.
2. Set the Actions secrets `FLY_APP` (app name) and `FLY_API_TOKEN` (app-scoped deploy token) in your fork.
3. Run [Build and Deploy](.github/workflows/build_and_deploy.yml) on `main`. It checks amd64 and arm64,
   smoke-tests amd64, promotes `latest` and verifies the release, health and deployed amd64 digest.
4. Set `HOST` to your DNS name. Run `fly certs add "$HOST" --app "$FLY_APP"` and follow Fly's DNS instructions.
5. Run `fly checks list --app "$FLY_APP"` for `/alive`. Separately, open the site and [check backups](#check-a-backup).

[Manual Signup](.github/workflows/manual_signup.yml) on `main` opens registration with `enabled`.
**Run it again with `disabled` to close registration.** There is no timer.

### Image rollback

**Rollback preserves migrations.** Choose a verified release compatible with the database and `fly.toml`.
[Cleanup](.github/workflows/ghcr_cleanup.yml) expires `YYYYMMDDHHmm` tags (Shanghai time) after 30 days.

```bash
fly releases --image --app "$FLY_APP" &&
  read -r -p 'Previous image reference: ' PREVIOUS_IMAGE &&
  fly deploy --image "${PREVIOUS_IMAGE:?Select a release image}" --app "$FLY_APP" &&
  fly status --app "$FLY_APP"
```

## Backup and restore

| [Supercronic schedule](config/crontab) (Asia/Shanghai) | Command | What it checks or changes |
| --- | --- | --- |
| Hourly at :17 | `/restic.sh backup` | Copies SQLite, creates a snapshot, checks the repository and prunes old snapshots. |
| Hourly at :35 | `/restic.sh check-disk` | Alerts when `/data` reaches the usage threshold. |
| Hourly at :45 | `/restic.sh check-freshness` | Checks the backup state and age. |
| First of each month at 03:30 | `/restic.sh verify` | Checks repository metadata and reads a sample of stored data. |
| First of each month at 04:30 | `/restic.sh restore-test` | Restores the latest snapshot and starts an isolated Vaultwarden process. |

### Check a backup

Connect with `fly ssh console --app "$FLY_APP"`. Run these commands **on the Machine**.

| Question | Command | What to look for |
| --- | --- | --- |
| Did the last backup succeed? | `cat /data/backup-status.txt` | `state=ok` includes checks, prune and log cleanup. Read `last_success` as Unix seconds. |
| Is the backup recent? | `/restic.sh check-freshness` | A recent success can mask a later failure. New instances get a startup grace period. |
| Which snapshots exist? | `/restic.sh snapshots` | Note the ID and time. Prune can fail after a snapshot is saved. |

Restic saves `backup.bak` (checked SQLite copy), keys, attachments, sends and any `config.json`.
It skips live SQLite files and sidecars, icon cache, logs, status and restore staging.
Restic keeps 24 hourly, 7 daily, 4 weekly, 3 monthly and 3 yearly snapshots.

### Restore drill

Run `/restic.sh restore-test` on the Machine. It checks the key and database, then boots an isolated vault.
It defaults to the latest snapshot. Append a unique ID (8 to 64 hex digits) to test another snapshot.
Allow the snapshot size plus 20% and 64 MiB in `/tmp` for a drill or `/data` for in-place recovery.

### In-place recovery

> [!WARNING]
> The next restart applies staged files, including the database. You can lose writes made after the snapshot.
> Preserve the current data first. Use one Machine and the same explicit snapshot ID for both steps.

Exit SSH. Run this block **on your computer**. Pause writes after the drill, before typing `RESTORE`.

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

Check health and vault contents before resuming writes. Pending restores block backups.
If startup fails, preserve `restore-pending` and `restore-staging`. Check `fly logs --app "$FLY_APP"`.

## Troubleshooting

| Symptom | First check |
| --- | --- |
| `/alive` works but the vault returns 403 | Check `CADDY_DOMAINS`. For `/admin`, check [Access](SECURITY.md#request-boundary). |
| A changed secret has no effect | Check for [configuration overrides](SECURITY.md#configuration-and-secrets) in `/data/config.json`. |
| Exit code 3 from `/restic.sh` | Another task holds the lock. Wait for it to finish. Never force an unlock. |
| Backup status is failed or stale | Read `message` and find the log for that run in `RESTIC_LOG_DIR`. Then run `/restic.sh check-disk`. |
| A scheduled Action is missing | Check the [run title, job and deadline](docs/recurring_issues.md#scheduled-automation-convergence). |

### Operations and alerts

[Dependency Updates](.github/workflows/dependency_updates.yml) checks freshness every two hours and
after successful builds on `main`. Run `verify-production` to check schedules and compare Fly with `latest`.

- Telegram reports failures. SMTP can email the log if `verify`, `restore-test` or `restore` fails.
- Set `HEALTHCHECK_URL` for backup and maintenance pings. Alert on missed pings and `/fail` independently of Fly's `/alive` probe.
- **`/restic.sh notify-test` sends real alerts.** It requires both Telegram settings, `SMTP_HOST` and `SMTP_TO`.
  Success means both services accepted the messages. Scheduled jobs can run without either service.

## Tuning

| Setting | Default | Meaning |
| --- | --- | --- |
| `BACKUP_MAX_AGE` | 7,200 s | Maximum age of the last successful backup. |
| `BACKUP_MAX_USAGE_PERCENT` | 85 | Alert at this percentage of volume usage. |
| `RESTIC_LOG_DIR` | `/data/restic-logs` | Use a dedicated absolute path. Cleanup removes logs older than seven days. |
| `RESTIC_LOG_MAX_BYTES`, `RESTIC_LOG_DIR_MAX_BYTES` | 256 KiB, 10 MiB | Use bytes. The directory limit must cover one file. Leave extra disk space for temporary writes. |
| `RESTIC_QUICK_TIMEOUT` | 60 s | Short probes, SQLite checks and lock waits. |
| `RESTIC_LONG_TIMEOUT` | 1,800 s | Per backup, check, prune or restore command. |
| `VERIFY_SUBSET`, `VERIFY_RETRY_LOCK` | `10%`, `10m` | Sample size and lock retry window for `verify`. |
| `SUPERVISE_RESTART_DELAY` | 5 s | Delay before restarting Caddy or Supercronic. |

## Verification

[Local checks](CONTRIBUTING.md#required-checks) | [Runtime tests](tests/runtime_smoke.py) | [Known regressions](docs/recurring_issues.md)

## License

[MIT + NO CLAUDE License](LICENSE) (MITNC-1.0) excludes the parties defined in Section 2.
Packaged components retain their upstream licenses.
