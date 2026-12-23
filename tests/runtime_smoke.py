#!/usr/bin/env python3
"""Boot an image and run the checks that only exist at container runtime.

The Caddyfile has to validate, the process stack has to come up unprivileged,
the backup paths have to work inside the image, and the proxy has to keep
credentials out of its access log. Shared by the validate and build workflows so
the merge path tests the exact digest it publishes.

Usage: tests/runtime_smoke.py <image>

Everything that runs inside the image is one command or a short `sh` snippet:
the image ships no Python on purpose, so that part cannot move here.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


class Suite:
    """Collect pass/fail lines and decide the exit status at the end."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.failures = 0

    def ok(self, message: str) -> None:
        print(f"ok   {message}", flush=True)

    def bad(self, message: str) -> None:
        self.failures += 1
        print(f"FAIL {message}", file=sys.stderr, flush=True)

    def same(self, message: str, expected: object, actual: object) -> None:
        if expected == actual:
            self.ok(message)
        else:
            self.bad(f"{message} (expected [{expected}], got [{actual}])")

    def report(self) -> None:
        if self.failures:
            print(f"{self.failures} {self.name} failed", file=sys.stderr, flush=True)
            raise SystemExit(1)
        print(f"{self.name} passed", flush=True)


TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parent
FLY_CLIENT_IP = ".".join(("203", "0", "113", "9"))
CF_CONNECTING_IP = ".".join(("203", "0", "113", "99"))
X_FORWARDED_FOR_IP = ".".join(("198", "51", "100", "11"))
X_REAL_IP = ".".join(("198", "51", "100", "12"))

suite = Suite("runtime smoke")
containers: list[str] = []
images: list[str] = []
temp_dirs: list[Path] = []


def run(*args: str, check: bool = True, stream: bool = False) -> subprocess.CompletedProcess[str]:
    """Run a command, capturing both streams so a failure can print them."""
    result = subprocess.run(args, capture_output=not stream, text=True, timeout=180)
    if check and result.returncode != 0:
        raise SystemExit(
            f"command failed ({result.returncode}): {' '.join(args)}\n"
            f"{result.stdout or ''}{result.stderr or ''}"
        )
    return result


def docker(*args: str, check: bool = True, stream: bool = False) -> subprocess.CompletedProcess[str]:
    return run("docker", *args, check=check, stream=stream)


def exec_in(
    container: str, *args: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env_args = [arg for key, value in (env or {}).items() for arg in ("--env", f"{key}={value}")]
    return docker("exec", *env_args, container, *args, check=check)


def shell_in(
    container: str, script: str, check: bool = True, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run a short POSIX snippet in the container. The image has no Python."""
    return exec_in(container, "sh", "-ec", script, check=check, env=env)


def expect_shell(image: str, script: str, success: str, failure: str) -> None:
    """Run one isolated image case, retrying only when an attempt never ends."""
    started = "__runtime_smoke_started__"
    ended = "__runtime_smoke_ended__="
    passed = "__runtime_smoke_passed__"
    attempts = 3
    wrapped = "\n".join((
        f"printf '%s\\n' '{started}'",
        'sh -eu -c "$1"',
        "status=$?",
        f"printf '\\n%s%s\\n' '{ended}' \"$status\"",
        f"[ \"$status\" -ne 0 ] || printf '%s\\n' '{passed}'",
        "exit \"$status\"",
        "",
    ))
    for _ in range(attempts):
        result = docker("run", "--rm", "--entrypoint", "sh", image, "-c", wrapped, "test", script, check=False)
        output = combined(result)
        status_match = re.search(rf"^{re.escape(ended)}([0-9]+)$", output, re.MULTILINE)
        passed_match = re.search(rf"^{re.escape(passed)}$", output, re.MULTILINE)
        if (
            status_match and started in output.splitlines()
            and passed_match
            and result.returncode == 0
            and status_match.group(1) == "0"
        ):
            suite.ok(success)
            return
        if status_match:
            suite.bad(failure)
            print(output, file=sys.stderr)
            return
        if result.returncode == 0:
            suite.bad(f"{failure}: shell case exited without lifecycle markers")
            print(output, file=sys.stderr)
            return
    suite.bad(f"{failure}: shell case was interrupted after {attempts} attempts")
    print(combined(result), file=sys.stderr)


def combined(result: subprocess.CompletedProcess[str]) -> str:
    """Both streams as one text, the way `docker logs 2>&1` reads."""
    return f"{result.stdout or ''}{result.stderr or ''}"


def cleanup() -> None:
    for name in containers:
        docker("rm", "--force", "--volumes", name, check=False)
    for image in images:
        docker("rmi", "--force", image, check=False)
    for path in temp_dirs:
        shutil.rmtree(path, ignore_errors=True)


def scratch(image: str, name: str) -> str:
    """A throwaway container with a shell, so a case starts from a clean /data."""
    # `sleep` as the entrypoint, not `sh`: an image started with `sh sleep 600`
    # would read "sleep" as a script file and exit before the case runs.
    docker("run", "--detach", "--name", name, "--entrypoint", "sleep", image, "600")
    containers.append(name)
    return name


def wait_for_alive(container: str) -> bool:
    for _ in range(30):
        if exec_in(container, "wget", "-qO-", "http://127.0.0.1:8080/alive", check=False).returncode == 0:
            return True
        time.sleep(2)
    return False


def probe_code(container: str, *args: str) -> str:
    return exec_in(container, "curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", *args).stdout.strip()


def start_stack(image: str, name: str, extra_env: dict[str, str] | None = None) -> str:
    env_args = [arg for key, value in (extra_env or {}).items() for arg in ("--env", f"{key}={value}")]
    docker(
        "run",
        "--detach",
        "--name",
        name,
        "--env",
        "CADDY_DOMAINS=example.com",
        "--env",
        "DOMAIN=https://example.com",
        "--env",
        "I_REALLY_WANT_VOLATILE_STORAGE=true",
        *env_args,
        image,
    )
    containers.append(name)
    return name


def process_ids(container: str, name: str) -> list[int]:
    result = exec_in(container, "pidof", name, check=False)
    return [int(value) for value in result.stdout.split() if value.isdigit()]


def wait_for_replacement(container: str, name: str, old_pid: int) -> int | None:
    for _ in range(60):
        current = process_ids(container, name)
        replacement = next((pid for pid in current if pid != old_pid), None)
        if replacement is not None:
            return replacement
        time.sleep(0.1)
    return None


def check_process_supervision(container: str) -> None:
    """A crashed proxy or scheduler must come back without Overmind or tmux."""
    for service in ("caddy", "supercronic"):
        before = process_ids(container, service)
        if len(before) != 1:
            suite.bad(f"expected one {service} process before the restart probe, got {before}")
            suite.report()
        exec_in(container, "kill", "-9", str(before[0]))
        after = wait_for_replacement(container, service, before[0])
        if after is None:
            suite.bad(f"{service} was not restarted after a forced exit")
            print("\n".join(access_log(container).splitlines()[-30:]), file=sys.stderr)
            suite.report()
        suite.ok(f"{service} restarted with a new process id after a forced exit")

    if not wait_for_alive(container):
        suite.bad("the proxy did not recover after its forced restart")
        suite.report()
    log = access_log(container)
    for process, label in (("caddy", "caddy"), ("supercronic", "crontab")):
        if f"[{label}] exited with status 137, restarting in 0.1s" not in log:
            suite.bad(f"the process table did not log the {process} restart")
            print("\n".join(log.splitlines()[-30:]), file=sys.stderr)
            suite.report()
    suite.ok("the static process table records both restarts")


def check_restart_limit(image: str) -> None:
    script = r"""
supercronic -test /crontab
mkdir /tmp/stub
printf '%s\n' '#!/bin/sh' 'echo start >> /tmp/restarts' 'exit 7' >/tmp/stub/caddy
chmod +x /tmp/stub/caddy
rc=0
PATH="/tmp/stub:$PATH" SUPERVISE_RESTART_DELAY=0.1 I_REALLY_WANT_VOLATILE_STORAGE=true \
    timeout -k 1 15 /entrypoint.sh >/tmp/supervisor 2>&1 || rc=$?
[ "$rc" = 1 ]
[ "$(wc -l </tmp/restarts)" = 5 ]
grep -Fq '[caddy] 5 consecutive exits' /tmp/supervisor
[ -z "$(pidof vaultwarden supercronic caddy)" ]
"""
    expect_shell(image, script, "restarts stop after five short runs", "unbounded restart or surviving service")


def check_invalid_restart_delay(image: str) -> None:
    result = docker(
        "run",
        "--rm",
        "--env",
        "SUPERVISE_RESTART_DELAY=0.0",
        image,
        check=False,
    )
    if result.returncode != 2 or "must be a positive number" not in combined(result):
        suite.bad("an invalid process restart delay did not fail before starting services")
        print(f"rc={result.returncode}\n{combined(result)}", file=sys.stderr)
        suite.report()
    suite.ok("an invalid process restart delay fails closed before services start")


def check_invalid_addresses(image: str) -> None:
    cases = (
        (("CADDY_DOMAINS=bad_host",), "not a valid DNS name"),
        (("DOMAIN=http://example.com",), "must be an https URL"),
    )
    for environment, message in cases:
        args = ["run", "--rm"]
        for value in environment:
            args.extend(("--env", value))
        result = docker(*args, image, check=False)
        if result.returncode != 2 or message not in combined(result):
            suite.bad("an invalid entrypoint address did not fail closed")
            print(f"rc={result.returncode}\n{combined(result)}", file=sys.stderr)
            suite.report()

    backup_cases = (
        ("relative/path", "", "RESTIC_REPOSITORY"),
        ("s3://example.invalid//bucket", "", "RESTIC_REPOSITORY"),
        ("s3://s3.example.invalid/bucket", "http://health.example.invalid", "HEALTHCHECK_URL"),
    )
    for repository, healthcheck, message in backup_cases:
        result = docker(
            "run", "--rm", "--entrypoint", "/restic.sh",
            "--env", f"RESTIC_REPOSITORY={repository}",
            "--env", f"HEALTHCHECK_URL={healthcheck}",
            image, "check-disk", check=False,
        )
        if result.returncode != 2 or message not in combined(result):
            suite.bad("an invalid backup address did not fail closed")
            print(f"rc={result.returncode}\n{combined(result)}", file=sys.stderr)
            suite.report()
    suite.ok("unsafe entrypoint, repository and heartbeat addresses fail closed")


def check_services_requires_unprivileged_user(image: str) -> None:
    result = docker(
        "run",
        "--rm",
        "--entrypoint",
        "/services.sh",
        image,
        check=False,
    )
    if result.returncode != 2 or "must run as the unprivileged service user" not in combined(result):
        suite.bad("the process table starts when invoked directly as root")
        print(f"rc={result.returncode}\n{combined(result)}", file=sys.stderr)
        suite.report()
    suite.ok("the process table refuses to start directly as root")


def check_timeout_process_group_cleanup(image: str) -> None:
    """A helper that ignores TERM must not survive its command's process group."""
    script = r"""
set -eu
mkdir -p /data/restic-logs /tmp/stub
chown -R vaultwarden:vaultwarden /data
printf '%s\n' \
    '#!/bin/sh' \
    '(trap "" TERM; sleep 300) &' \
    'echo "$!" > /tmp/helper.pid' \
    'exit 0' > /tmp/stub/restic
chmod +x /tmp/stub/restic
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest /restic.sh snapshots >/tmp/run.log 2>&1
helper="$(cat /tmp/helper.pid)"
sleep 0.2
if [ -r "/proc/$helper/status" ]; then
    state="$(awk '/^State:/ {print $2}' "/proc/$helper/status")"
    if [ "$state" != "Z" ]; then
        kill -KILL "$helper" 2>/dev/null || :
        exit 1
    fi
fi
"""
    expect_shell(
        image,
        script,
        "a helper that ignores TERM does not survive its command",
        "a helper that ignores TERM survived the command cleanup",
    )


def check_backup_lock_error(image: str) -> None:
    """An unwritable lock is an operational error, not a concurrent run."""
    script = r"""
mkdir -p /data/restic-logs /tmp/stub
chown vaultwarden:vaultwarden /data /data/restic-logs
chmod 500 /data/restic-logs
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in' \
    '    *api.telegram.org*) printf "%s\n" "$*" > /tmp/telegram-args; printf "telegram\n" >> /tmp/curl-calls; printf "%s\nHTTP_STATUS=200\n" "{\"ok\":true}" ;;' \
    '    *health.invalid*) printf "heartbeat\n" >> /tmp/curl-calls ;;' \
    'esac' > /tmp/stub/curl
chmod +x /tmp/stub/curl
rc=0
output="$(
    PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest \
    TELEGRAM_BOT_TOKEN='123456:selftest' TELEGRAM_CHAT_ID='@selftest_channel' \
    HEALTHCHECK_URL=https://health.invalid/ping /restic.sh backup 2>&1
)" || rc=$?
printf '%s\n' "$output"
[ "$rc" -eq 2 ] || exit 1
printf '%s\n' "$output" | grep -Fq 'Cannot create /data/restic-logs/backup.lock' || exit 1
if printf '%s\n' "$output" | grep -Fq 'Another backup is already running'; then
    exit 1
fi
[ "$(grep -c '^telegram$' /tmp/curl-calls)" -eq 1 ] && grep -Fq 'Task Failed: Cannot create backup lock (exit 2)' /tmp/telegram-args || exit 1
[ "$(grep -c '^heartbeat$' /tmp/curl-calls)" -eq 1 ] || exit 1
sed -n 's/^message=//p' /data/backup-status.txt | grep -Fq 'Cannot create backup lock' || exit 1
"""
    expect_shell(
        image,
        script,
        "an unwritable backup lock fails as one operational alert",
        "an unwritable backup lock is masked or alerts more than once",
    )


def check_backup_transitions(image: str) -> None:
    script = rf"""
/entrypoint.sh true
export RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo BACKUP_MAX_AGE=120
mkdir /tmp/stub
export PATH="/tmp/stub:$PATH"
printf '%s\n' '#!/bin/sh' 'echo "$*" >>/tmp/calls' 'if [ "$1" = forget ]; then exit 5; fi' >/tmp/stub/restic
chmod +x /tmp/stub/restic
expect_exit() {{
    want=$1; shift; rc=0
    /restic.sh "$@" >/tmp/result 2>&1 || rc=$?
    [ "$rc" -eq "$want" ]
}}
status=/data/backup-status.txt
now=$(date +%s)
exec 9>/data/restic-logs/backup.lock
chown vaultwarden:vaultwarden /data/restic-logs/backup.lock
flock -n 9
for age in 0 600; do
    printf 'state=running\nupdated_at=%s\nlast_success=%s\n' "$((now-age))" "$now" >"$status"
    cp "$status" /tmp/status
    if [ "$age" = 0 ]; then expect_exit 0 check-freshness; else expect_exit 2 check-freshness; fi
    cmp "$status" /tmp/status
done
printf 'state=running\nupdated_at=%s\nlast_success=%s\n' "$now" "$((now-600))" >"$status"
expect_exit 2 check-freshness
for job in backup verify restore-test; do
    RESTIC_QUICK_TIMEOUT=1 expect_exit 3 "$job"
done
RESTORE_CONFIRM=yes expect_exit 3 restore latest
[ ! -f /tmp/calls ]
exec 9>&-
expect_exit 2 check-freshness
grep -qx state=failed "$status"
# Complete the suspended backup as the reader acquires the lock.
printf 'state=running\nupdated_at=%s\nlast_success=1\n' "$now" >"$status"
printf '%s\n' '#!/bin/sh' 'printf "state=ok\nlast_success=%s\n" "$(date +%s)" >/data/backup-status.txt' 'exec /usr/bin/flock "$@"' >/tmp/stub/flock
chmod +x /tmp/stub/flock
expect_exit 0 check-freshness
grep -qx state=ok "$status"
rm /tmp/stub/flock
sqlite3 /data/db.sqlite3 "{RESTORE_SQL}"
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
printf 'state=ok\nlast_success=%s\n' "$now" >"$status"
cat >/tmp/stub/curl <<'CURL'
#!/bin/sh
printf '%s\n' "$*" >>/tmp/alerts
printf '%s\n' '{{"ok":true}}' 'HTTP_STATUS=200'
CURL
chmod +x /tmp/stub/curl
TELEGRAM_BOT_TOKEN='123456:selftest' TELEGRAM_CHAT_ID='@selftest_channel' expect_exit 2 backup
grep -Fq 'Task Failed: Snapshot prune (exit 5)' /tmp/alerts
[ "$(grep -Fc 'Task Failed:' /tmp/alerts)" = 1 ]
grep -q '^forget .*--prune$' /tmp/calls
grep -qx state=failed "$status"
grep -qx "last_success=$now" "$status"
grep -Fqx 'message=Task failed: Snapshot prune (exit 5)' "$status"
printf '%s\n' '#!/bin/sh' 'exit 0' >/tmp/stub/restic
printf '%s\n' '#!/bin/sh' 'if [ "$2" = /data/backup-status.txt ] && grep -qx state=ok "$1"; then exit 1; fi' 'exec /bin/mv "$@"' >/tmp/stub/mv
chmod +x /tmp/stub/mv
printf 'state=ok\nlast_success=42\n' >"$status"
expect_exit 2 backup
grep -qx state=failed "$status"
grep -qx last_success=42 "$status"
grep -Fq 'Cannot record backup completion state' /tmp/result
printf '%s\n' '#!/bin/sh' 'if [ "$1" = check ]; then printf "state=ok\nlast_success=99\n" >/data/backup-status.txt; exit 2; fi' >/tmp/stub/restic
expect_exit 2 verify
grep -qx last_success=99 "$status"
for key in last_success=1 last_success= state= updated_at=; do
    printf 'state=ok\nupdated_at=%s\nlast_success=%s\n%s\n' "$now" "$now" "$key" >"$status"
    expect_exit 2 check-freshness
done
"""
    expect_shell(image, script, "backup state and locks are consistent", "invalid backup state transition")


def check_freshness_uptime_read_failure(image: str) -> None:
    """A missing instance age must fail closed, not look like a new volume."""
    script = r"""
chown -R vaultwarden:vaultwarden /data
mkdir /tmp/stub
export PATH="/tmp/stub:$PATH"
for cmd in 'exit 9' 'echo bad' 'echo 999999999999999999999'; do
    printf 'state=unknown\nupdated_at=0\nlast_success=0\n' >/data/backup-status.txt
    printf '#!/bin/sh\n%s\n' "$cmd" >/tmp/stub/cut
    chmod +x /tmp/stub/cut
    rc=0
    /restic.sh check-freshness >/tmp/result 2>&1 || rc=$?
    [ "$rc" -eq 2 ]
    grep -Fq 'Cannot determine the instance age' /tmp/result
    grep -qx state=failed /data/backup-status.txt
done
rm /tmp/stub/cut
printf 'state=failed\nupdated_at=1\nlast_success=%s\nmessage=Restore drill failed\n' "$(date -u +%s)" >/data/backup-status.txt
/restic.sh check-freshness >/tmp/result 2>&1
grep -Fq 'Last successful backup was' /tmp/result
"""
    expect_shell(
        image,
        script,
        "fresh backup evidence survives a later isolated drill failure",
        "a failed drill or unreadable instance age invalidated freshness incorrectly",
    )


def check_telegram_error_redaction(image: str) -> None:
    """Both Telegram credentials must stay out of the persistent run log."""
    script = r"""
set -eu
mkdir -p /data/restic-logs /tmp/stub
chown -R vaultwarden:vaultwarden /data
printf 'state=ok\nupdated_at=1\nlast_success=1\nmessage=stale\n' \
    >/data/backup-status.txt
chown vaultwarden:vaultwarden /data/backup-status.txt
cat >/tmp/stub/curl <<'EOF'
#!/bin/sh
printf '%s\n' '{"ok":false,"description":"rejected 123456:selftest @selftest_channel"}'
printf '%s\n' 401
EOF
chmod +x /tmp/stub/curl
rc=0
PATH="/tmp/stub:$PATH" TELEGRAM_BOT_TOKEN='123456:selftest' \
    TELEGRAM_CHAT_ID='@selftest_channel' BACKUP_MAX_AGE=60 \
    /restic.sh check-freshness >/tmp/telegram-redaction.log 2>&1 || rc=$?
[ "$rc" -eq 2 ]
if grep -Fq '123456:selftest' /tmp/telegram-redaction.log; then
    cat /tmp/telegram-redaction.log >&2
    exit 1
fi
if grep -Fq '@selftest_channel' /tmp/telegram-redaction.log; then
    cat /tmp/telegram-redaction.log >&2
    exit 1
fi
if ! grep -Fq '<redacted>' /tmp/telegram-redaction.log; then
    cat /tmp/telegram-redaction.log >&2
    exit 1
fi
"""
    expect_shell(
        image,
        script,
        "Telegram error responses redact the token and chat id",
        "a Telegram error response leaked a credential into the run log",
    )


RESTORE_FIXTURE = r"""
chown -R vaultwarden:vaultwarden /data
mkdir /tmp/stub
cat >/tmp/stub/restic <<'EOF'
#!/bin/sh
printf '%s\n' "$*" >>/tmp/restic-args
case "$1" in
    stats) printf '%s\n' "$STATS" ;;
    snapshots) printf '%s\n' "$SNAPSHOTS" ;;
    restore)
        if [ -n "${STAGE:-}" ]; then
            mkdir -p "$3/data"
            cp /data/backup.bak "$3/data/backup.bak"
            cp /tmp/valid.pem "$3/data/rsa_key.pem"
            mkdir "$3/data/attachments"
            printf new >"$3/data/attachments/item"
            printf extra >"$3/data/added"
            printf '{}' >"$3/data/config.json"
            if [ "$STAGE" = corrupt ]; then printf broken >"$3/data/rsa_key.pem"; fi
            if [ "$STAGE" = invalid ]; then printf broken >"$3/data/config.json"; fi
            if [ "$STAGE" = unsafe ]; then touch "$3/data/db.sqlite3-wal"; fi
        fi ;;
esac
EOF
chmod +x /tmp/stub/restic
export PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo
id=$(printf '01234567%056d' 0)
export SNAPSHOTS="[{\"short_id\":\"01234567\",\"id\":\"$id\"}]" STATS='{"total_size":1024}'
sqlite3 /data/backup.bak 'CREATE TABLE users(id); CREATE TABLE __diesel_schema_migrations(id);'
chown vaultwarden:vaultwarden /data/backup.bak
su-exec vaultwarden openssl genrsa -out /tmp/valid.pem 2048 2>/dev/null
expect_failure() {
    rm -f /tmp/restic-args
    rc=0
    "$@" >/tmp/restore.log 2>&1 || rc=$?
    [ "$rc" = 2 ]
}
"""


def check_restore_commit(image: str) -> None:
    script = RESTORE_FIXTURE + r"""
printf live >/data/db.sqlite3
printf prev >/data/rsa_key.pem
mkdir /data/attachments
printf old >/data/attachments/item
printf wal >/data/db.sqlite3-wal
original() {
    grep -qx live /data/db.sqlite3
    grep -qx prev /data/rsa_key.pem
    grep -qx old /data/attachments/item
    grep -qx wal /data/db.sqlite3-wal
    [ ! -e /data/added ]
}
cat >/tmp/stub/mv <<'EOF'
#!/bin/sh
case "$*" in
    *' /data/restore-pending') [ -z "$FAIL_PUBLISH" ] || exit 1 ;;
    *' /data/db.sqlite3')
        if [ -f /data/added ]; then touch /tmp/interrupted; exit 1; fi ;;
esac
exec /bin/mv "$@"
EOF
chmod +x /tmp/stub/mv
STAGE=yes FAIL_PUBLISH=yes RESTORE_CONFIRM=yes expect_failure /restic.sh restore 01234567
original
[ ! -e /data/restore-pending ] && [ ! -e /data/restore-staging ] || exit 1
STAGE=yes RESTORE_CONFIRM=yes /restic.sh restore 01234567 >/tmp/restore.log 2>&1
grep -Fxq "restore --target /data/restore-staging -- $id" /tmp/restic-args
original
[ -d /data/restore-pending ]
RESTORE_CONFIRM=yes expect_failure /restic.sh restore latest
grep -Fq 'Restore already pending' /tmp/restore.log
mkdir /data/db.sqlite3-shm
if /entrypoint.sh true; then exit 1; fi
original
rmdir /data/db.sqlite3-shm
if /entrypoint.sh touch /tmp/started; then exit 1; fi
[ -f /tmp/interrupted ]
[ ! -e /tmp/started ]
original
rm /tmp/stub/mv
# Model a power loss between saving the old key and completing the swap.
mv /data/rsa_key.pem /data/restore-pending/saved/
touch /data/restore-pending/moving/rsa_key.pem
mv /data/restore-pending/data/rsa_key.pem /data/rsa_key.pem
printf broken >/data/config.json
/entrypoint.sh true
grep -qx '{}' /data/config.json
[ "$(stat -c %a /data/config.json)" = 600 ]
cmp /data/rsa_key.pem /tmp/valid.pem
grep -qx new /data/attachments/item
grep -qx extra /data/added
[ ! -e /data/restore-pending ]
[ ! -e /data/restore-staging ]
[ ! -e /data/db.sqlite3-wal ]
[ "$(sqlite3 -readonly /data/db.sqlite3 'SELECT count(*) FROM users')" = 0 ]
mkdir -p /data/restore-staging/.managed /data/restore-staging/saved
touch /data/restore-staging/saved/old
/entrypoint.sh true
[ ! -e /data/restore-staging ]
mkdir /data/restore-staging
/entrypoint.sh true
[ ! -e /data/restore-staging ]
mkdir /data/restore-staging
touch /data/restore-staging/foreign
/entrypoint.sh true
[ -f /data/restore-staging/foreign ]
"""
    expect_shell(image, script, "staged restore, rollback and restart", "restore transaction failed")


def check_snapshot_argument_boundaries(image: str) -> None:
    script = RESTORE_FIXTURE + r"""
# A pre-existing backup cannot make a snapshot with no database succeed.
RESTORE_CONFIRM=yes expect_failure /restic.sh restore 01234567
STAGE=unsafe RESTORE_CONFIRM=yes expect_failure /restic.sh restore 01234567
STAGE=corrupt RESTORE_CONFIRM=yes expect_failure /restic.sh restore 01234567
grep -Fq 'RSA key' /tmp/restore.log
STAGE=invalid RESTORE_CONFIRM=yes expect_failure /restic.sh restore 01234567
grep -Fq 'snapshot paths' /tmp/restore.log
[ ! -e /data/db.sqlite3-wal ]
[ ! -e /data/restore-pending ]
[ ! -e /data/rsa_key.pem ]
for ref in latest 01234567; do
    expect_failure /restic.sh restore-test "$ref"
    grep -Fxq "snapshots --json -- $ref" /tmp/restic-args
    grep -Fxq "stats --json -- $id" /tmp/restic-args
    grep -Eq "^restore --target /tmp/restic-restore\..* -- $id$" /tmp/restic-args
done
for bad in '[]' 'invalid' "$SNAPSHOTS" "[{\"id\":\"$id\"},{\"id\":\"$id\"}]"; do
    SNAPSHOTS="$bad" expect_failure /restic.sh restore-test deadbeef
    grep -Fq 'Unable to resolve snapshot' /tmp/restore.log
    [ "$(grep -Ec '^(stats|restore) ' /tmp/restic-args)" = 0 ]
done
for bad in '{"total_size":-1}' '{"total_size":1.5}' '{"total_size":9999999999999999}'; do
    STATS="$bad" expect_failure /restic.sh restore-test
    grep -Fxq "stats --json -- $id" /tmp/restic-args
    [ "$(grep -c '^restore ' /tmp/restic-args)" = 0 ]
done
expect_failure /restic.sh restore-test --help
[ ! -e /tmp/restic-args ]

# A broken isolation guard must be observable even though the stub writes nothing.
sed 's|restore --target "$RESTORE_TMP_DIR"|restore --target /data|' /restic.sh >/tmp/restic-live-target.sh
grep -Fq 'restic restore --target /data --' /tmp/restic-live-target.sh
chmod +x /tmp/restic-live-target.sh
expect_failure /tmp/restic-live-target.sh restore-test 01234567
grep -Fxq "restore --target /data -- $id" /tmp/restic-args
"""
    expect_shell(image, script, "snapshot selection and space checks", "invalid snapshot or drill target")


def check_backup_sources(image: str) -> None:
    script = r"""
mkdir /tmp/stub
printf '%s\n' '#!/bin/sh' 'touch /tmp/backend-called' >/tmp/stub/restic
chmod +x /tmp/stub/restic
chown vaultwarden:vaultwarden /data
export PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo
mkdir /data/attachments
ln -s /data/attachments /data/linked
printf keep >/data/attachments/not-a-log.log
for dir in / /data /tmp /data/attachments /data/attachments/private /data/linked '/data/*' /data/logs/.. /data/restore-pending /data/restore-staging/logs; do
    rc=0
    RESTIC_LOG_DIR="$dir" RESTIC_LOG_MAX_BYTES=1 /restic.sh check-disk >/tmp/result 2>&1 || rc=$?
    [ "$rc" = 2 ]
    grep -q 'RESTIC_LOG_DIR' /tmp/result
done
[ "$(cat /data/attachments/not-a-log.log)" = keep ]
[ ! -e /data/attachments/private ]
reject_backup() {
    rc=0
    /restic.sh backup >/tmp/backup.log 2>&1 || rc=$?
    [ "$rc" = 2 ]
    grep -qx state=failed /data/backup-status.txt
    [ ! -e /tmp/backend-called ]
}
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
reject_backup
[ ! -e /data/db.sqlite3 ]
: >/data/db.sqlite3
reject_backup
sqlite3 /data/db.sqlite3 'create table users(id);'
reject_backup
sqlite3 /data/db.sqlite3 'create table __diesel_schema_migrations(id);'
: >/data/rsa_key.pem
reject_backup
printf 'fixture' >/data/rsa_key.pem
reject_backup
grep -Fq 'RSA key' /tmp/backup.log
rm /data/rsa_key.pem
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
touch /data/restore-pending
printf pending >/data/backup.bak
reject_backup
[ "$(cat /data/backup.bak)" = pending ]
"""
    expect_shell(image, script, "invalid backup sources stop before upload", "unsafe backup input accepted")


def check_sqlite_integrity_contract(image: str) -> None:
    """A non-ok integrity result must fail even when sqlite3 exits zero."""
    script = r"""
set -eu
find /data -mindepth 1 -maxdepth 1 -exec rm -rf {} +
rm -rf /tmp/stub /tmp/restic-calls
mkdir -p /data/restic-logs /tmp/stub
chown -R vaultwarden:vaultwarden /data
sqlite3 /data/db.sqlite3 \
    "CREATE TABLE users(id); CREATE TABLE __diesel_schema_migrations(id); PRAGMA ignore_check_constraints=ON; CREATE TABLE t(v INTEGER CHECK(v > 0)); INSERT INTO t VALUES(-1);"
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
printf '%s\n' \
    '#!/bin/sh' \
    'printf "%s\\n" "$*" >>/tmp/restic-calls' \
    'exit 0' >/tmp/stub/restic
chmod 755 /tmp/stub/restic
rc=0
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo \
    /restic.sh backup >/tmp/sqlite-integrity.log 2>&1 || rc=$?
[ "$rc" -eq 2 ]
grep -Fq 'SQLite check' /tmp/sqlite-integrity.log
grep -Fq 'CHECK constraint failed in t' /tmp/sqlite-integrity.log
[ ! -e /tmp/restic-calls ]
grep -Fq 'state=failed' /data/backup-status.txt
"""
    expect_shell(
        image,
        script,
        "a non-ok SQLite integrity result stops the backup",
        "a non-ok SQLite integrity result passed as a healthy backup",
    )


def check_restic_output_and_limit_failures(image: str) -> None:
    """A failed tail must not pass, and unsafe limits must fail before work."""
    script = r"""
set -eu
rm -rf /data/restic-logs /tmp/stub /tmp/tail-count /tmp/backend-called \
    /tmp/unsafe-log-dir
mkdir -p /data/restic-logs /tmp/stub
chown -R vaultwarden:vaultwarden /data
printf 'state=unknown\nupdated_at=0\nlast_success=0\nmessage=seed\n' \
    >/data/backup-status.txt
chown vaultwarden:vaultwarden /data/backup-status.txt

cat >/tmp/stub/tail <<'EOF'
#!/bin/sh
count_file=/tmp/tail-count
count="$(cat "$count_file" 2>/dev/null || echo 0)"
count=$((count + 1))
printf '%s\n' "$count" >"$count_file"
[ "$count" -ne 1 ] || exit 1
exec /bin/busybox tail "$@"
EOF
printf '%s\n' \
    '#!/bin/sh' \
    'printf called >>/tmp/backend-called' \
    'exit 0' >/tmp/stub/restic
chmod +x /tmp/stub/tail /tmp/stub/restic
rc=0
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo \
    /restic.sh snapshots >/tmp/restic-tail-failure.log 2>&1 || rc=$?
[ "$rc" -eq 2 ]
[ "$(grep -c -F '✓' /tmp/restic-tail-failure.log)" = 0 ]

rm -rf /data/restic-logs
mkdir -p /data/restic-logs
chown vaultwarden:vaultwarden /data/restic-logs
printf '%s\n' \
    '#!/bin/sh' \
    'head -c 2097152 /dev/zero | tr "\\000" x' \
    'exit 0' >/tmp/stub/restic
chmod +x /tmp/stub/restic
rc=0
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo \
    RESTIC_LOG_MAX_BYTES=4096 RESTIC_LOG_DIR_MAX_BYTES=4096 \
    /restic.sh snapshots >/tmp/restic-huge-output.log 2>&1 || rc=$?
[ "$rc" -eq 0 ]
log_file="$(find /data/restic-logs -maxdepth 1 -type f -name '*.log' | head -n 1)"
[ -n "$log_file" ]
[ "$(wc -c < "$log_file")" -le 4096 ]
[ -z "$(find /data/restic-logs -maxdepth 1 -type f -name '*.tmp.*' -print -quit)" ]
rm -f /tmp/restic-huge-output.log

# Every bound is checked before the log directory is created, the status marker
# changes, or a backend command starts.
status_before="$(cksum /data/backup-status.txt)"
for spec in \
    'RESTIC_LOG_MAX_BYTES=9223372036854775807' \
    'RESTIC_LOG_DIR_MAX_BYTES=9223372036854775807' \
    'RESTIC_QUICK_TIMEOUT=9223372036854775807' \
    'RESTIC_LONG_TIMEOUT=9223372036854775807' \
    'BACKUP_MAX_AGE=9223372036854775807' \
    'RESTIC_LOG_MAX_BYTES=0' \
    'RESTIC_LOG_MAX_BYTES=0100'; do
    rm -f /tmp/backend-called /tmp/tail-count
    rc=0
    env "$spec" PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest \
        RESTIC_REPOSITORY=/tmp/repo RESTIC_LOG_DIR=/tmp/unsafe-log-dir \
        /restic.sh snapshots >/tmp/restic-limit.log 2>&1 || rc=$?
    [ "$rc" -eq 2 ]
    [ ! -e /tmp/backend-called ]
    [ ! -e /tmp/unsafe-log-dir ]
    [ "$(cksum /data/backup-status.txt)" = "$status_before" ]
done

rm -rf /tmp/unsafe-log-dir
rc=0
RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo \
    RESTIC_LOG_MAX_BYTES=1048576 RESTIC_LOG_DIR_MAX_BYTES=524288 \
    RESTIC_LOG_DIR=/tmp/unsafe-log-dir /restic.sh snapshots \
    >/tmp/restic-limit.log 2>&1 || rc=$?
[ "$rc" -eq 2 ]
grep -Fq 'must not exceed RESTIC_LOG_DIR_MAX_BYTES' /tmp/restic-limit.log
[ ! -e /tmp/unsafe-log-dir ]
[ "$(cksum /data/backup-status.txt)" = "$status_before" ]
"""
    expect_shell(
        image,
        script,
        "bounded output failures and unsafe restic limits fail before work",
        "a tail failure passed or an unsafe restic limit reached the backend",
    )


def check_log_rotation_failure(image: str) -> None:
    """An unmaintainable log directory must stop before backend work."""
    script = r"""
set -eu
rm -rf /data/restic-logs
mkdir -p /data/restic-logs /tmp/stub
chown vaultwarden:vaultwarden /data /data/restic-logs
dd if=/dev/zero of=/data/restic-logs/unreadable.log bs=1024 count=64 2>/dev/null
chown root:root /data/restic-logs/unreadable.log
chmod 000 /data/restic-logs/unreadable.log
printf '%s\n' '#!/bin/sh' 'touch /tmp/backend-called' 'exit 0' > /tmp/stub/restic
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in *"PRAGMA integrity_check"*) printf "ok\n" ;; esac' \
    'exit 0' > /tmp/stub/sqlite3
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in *fail*) printf "fail\n" >> /tmp/heartbeat-calls ;; esac' \
    > /tmp/stub/curl
chmod +x /tmp/stub/restic /tmp/stub/sqlite3 /tmp/stub/curl
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest \
    RESTIC_LOG_MAX_BYTES=1024 RESTIC_LOG_DIR_MAX_BYTES=1048576 \
    HEALTHCHECK_URL=https://health.invalid/ping \
    /restic.sh backup >/tmp/unreadable-backup.log 2>&1 || rc=$?
[ "${rc:-0}" -eq 2 ]
[ ! -e /tmp/backend-called ]
grep -Fq 'cannot enforce the per-file log cap' /tmp/unreadable-backup.log
grep -Fq 'refusing to create a new log' /tmp/unreadable-backup.log
grep -Fq 'state=failed' /data/backup-status.txt
grep -Fq 'message=Log directory limits cannot be enforced' /data/backup-status.txt
[ "$(grep -c '^fail$' /tmp/heartbeat-calls)" -eq 1 ]
"""
    expect_shell(
        image,
        script,
        "an unmaintainable log directory stops before backend work",
        "an unmaintainable log directory reached the backend or left a false success",
    )


def check_post_backup_trim_failure(image: str) -> None:
    """A log cap that becomes unmaintainable during backup must not pass."""
    script = r"""
set -eu
rm -rf /data/* /tmp/stub /tmp/post-trim.log /tmp/heartbeat-calls
mkdir -p /data/restic-logs /tmp/stub; chown vaultwarden:vaultwarden /data /data/restic-logs
sqlite3 /data/db.sqlite3 'create table users(id); create table __diesel_schema_migrations(id);'
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
printf 'state=unknown\nupdated_at=0\nlast_success=0\nmessage=seed\n' >/data/backup-status.txt; chown vaultwarden:vaultwarden /data/backup-status.txt
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in' \
    '    *forget*--prune*) printf x >/data/restic-logs/unreadable.log; chmod 000 /data/restic-logs/unreadable.log ;;' \
    'esac' \
    'exit 0' >/tmp/stub/restic
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in *"PRAGMA integrity_check"*) printf "ok\n" ;; *".backup "*) cp /data/db.sqlite3 /data/backup.bak ;; esac' \
    'exit 0' >/tmp/stub/sqlite3
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in' \
    '    *api.telegram.org*) printf "%s\nHTTP_STATUS=200\n" "{\"ok\":true}" ;;' \
    '    *health.invalid/*/fail*) printf failed >>/tmp/heartbeat-calls ;;' \
    'esac' >/tmp/stub/curl
chmod +x /tmp/stub/restic /tmp/stub/sqlite3 /tmp/stub/curl
rc=0
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_LOG_MAX_BYTES=1024 RESTIC_LOG_DIR_MAX_BYTES=1048576 \
    TELEGRAM_BOT_TOKEN='123456:selftest' TELEGRAM_CHAT_ID='@selftest_channel' HEALTHCHECK_URL=https://health.invalid/ping \
    /restic.sh backup >/tmp/post-trim.log 2>&1 || rc=$?
[ "$rc" -eq 2 ]
grep -Fq 'cannot enforce the per-file log cap' /tmp/post-trim.log
grep -Fq 'cannot enforce log limits after backup' /tmp/post-trim.log
grep -Fq 'state=failed' /data/backup-status.txt
grep -Fq 'message=Task failed: Log directory limits cannot be enforced after backup' /data/backup-status.txt
[ "$(grep -c -F 'state=ok' /data/backup-status.txt)" = 0 ]
grep -Fq 'last_success=0' /data/backup-status.txt
[ "$(cat /tmp/heartbeat-calls)" = failed ]

# Removing the authoritative post-backup guard must turn the same run into a
# false success. This prevents the runtime check from passing for an unrelated
# reason such as a preflight failure.
sed 's/^    if ! trim_logs; then$/    if false; then/' /restic.sh >/tmp/restic-mutated.sh
chmod +x /tmp/restic-mutated.sh
rm -rf /data/*; mkdir -p /data/restic-logs; chown vaultwarden:vaultwarden /data /data/restic-logs
sqlite3 /data/db.sqlite3 'create table users(id); create table __diesel_schema_migrations(id);'
su-exec vaultwarden openssl genrsa -out /data/rsa_key.pem 2048 2>/dev/null
printf 'state=unknown\nupdated_at=0\nlast_success=0\nmessage=seed\n' >/data/backup-status.txt; chown vaultwarden:vaultwarden /data/backup-status.txt
rm -f /tmp/heartbeat-calls
rc=0
PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_LOG_MAX_BYTES=1024 RESTIC_LOG_DIR_MAX_BYTES=1048576 \
    HEALTHCHECK_URL=https://health.invalid/ping \
    /tmp/restic-mutated.sh backup >/tmp/post-trim-mutated.log 2>&1 || rc=$?
[ "$rc" -eq 0 ]
grep -Fq 'state=ok' /data/backup-status.txt
"""
    expect_shell(
        image,
        script,
        "a post-backup log maintenance failure fails closed and its mutation is detected",
        "a backup recorded success after post-backup log maintenance failed",
    )


def check_status_write_failure(image: str) -> None:
    """A backup must fail closed when its monitoring marker cannot be updated."""
    script = r"""
set -eu
rm -rf /data/* /tmp/logs /tmp/stub
mkdir -p /data /tmp/logs /tmp/stub
printf 'state=unknown\nupdated_at=0\nlast_success=0\nmessage=seed\n' > /data/backup-status.txt
chown root:root /data /data/backup-status.txt
chmod 500 /data
chmod 400 /data/backup-status.txt
chown vaultwarden:vaultwarden /tmp/logs
printf '%s\n' '#!/bin/sh' 'exit 0' > /tmp/stub/restic
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in *"PRAGMA integrity_check"*) printf "ok\n" ;; esac' \
    'exit 0' > /tmp/stub/sqlite3
printf '%s\n' \
    '#!/bin/sh' \
    'case "$*" in' \
    '    *api.telegram.org*) printf "telegram\n" >> /tmp/logs/calls ;;' \
    '    *health.invalid/*/fail*) printf "heartbeat\n" >> /tmp/logs/calls ;;' \
    'esac' > /tmp/stub/curl
chmod +x /tmp/stub/restic /tmp/stub/sqlite3 /tmp/stub/curl
rc=0
output="$(
    PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_LOG_DIR=/tmp/logs \
    TELEGRAM_BOT_TOKEN='123456:selftest' TELEGRAM_CHAT_ID='@selftest_channel' \
    HEALTHCHECK_URL=https://health.invalid/ping /restic.sh backup 2>&1
)" || rc=$?
chmod 700 /data
printf '%s\n' "$output" >/tmp/status-write.log
[ "$rc" -eq 2 ]
grep -Fq 'Cannot record backup start state' /tmp/status-write.log
[ "$(grep -c '^telegram$' /tmp/logs/calls)" -eq 1 ]
[ "$(grep -c '^heartbeat$' /tmp/logs/calls)" -eq 1 ]
grep -Fq 'state=unknown' /data/backup-status.txt

rm -rf /data/*
mkdir /data/backup-status.txt
chown vaultwarden:vaultwarden /data /data/backup-status.txt
chmod 700 /data /data/backup-status.txt
: > /tmp/logs/calls
rc=0
output="$(
    PATH="/tmp/stub:$PATH" RESTIC_PASSWORD=selftest RESTIC_LOG_DIR=/tmp/logs \
    TELEGRAM_BOT_TOKEN='123456:selftest' TELEGRAM_CHAT_ID='@selftest_channel' \
    HEALTHCHECK_URL=https://health.invalid/ping /restic.sh backup 2>&1
)" || rc=$?
printf '%s\n' "$output" >/tmp/status-write.log
[ "$rc" -eq 2 ]
grep -Fq 'Cannot record backup start state' /tmp/status-write.log
[ "$(grep -c '^telegram$' /tmp/logs/calls)" -eq 1 ]
[ "$(grep -c '^heartbeat$' /tmp/logs/calls)" -eq 1 ]
[ -d /data/backup-status.txt ]
[ "$(find /data/backup-status.txt -maxdepth 1 -type f | wc -l | tr -d ' ')" -eq 0 ]
"""
    expect_shell(
        image,
        script,
        "an unwritable backup marker fails and alerts once",
        "an unwritable backup marker is treated as a successful backup",
    )


def check_app_exit_stops_stack(image: str) -> None:
    """Vaultwarden is authoritative: Fly must restart the whole container."""
    container = start_stack(
        image,
        f"app-exit-{os.getpid()}",
        {"SUPERVISE_RESTART_DELAY": "0.1"},
    )
    if not wait_for_alive(container):
        suite.bad("the app-exit probe never became ready")
        suite.report()
    vaultwarden = process_ids(container, "vaultwarden")
    if len(vaultwarden) != 1:
        suite.bad(f"expected one Vaultwarden process, got {vaultwarden}")
        suite.report()
    exec_in(container, "kill", "-9", str(vaultwarden[0]))

    state = ""
    for _ in range(60):
        state = docker(
            "inspect",
            "--format",
            "{{.State.Running}} {{.State.ExitCode}}",
            container,
        ).stdout.strip()
        if state.startswith("false "):
            break
        time.sleep(0.1)
    if state != "false 137":
        suite.bad(f"Vaultwarden exiting did not stop the full stack with status 137: {state!r}")
        print("\n".join(access_log(container).splitlines()[-30:]), file=sys.stderr)
        suite.report()
    suite.ok("a Vaultwarden crash stops the full process table for Fly to restart")


def access_log(container: str) -> str:
    return combined(docker("logs", container, check=False))


def check_host_whitelist(container: str) -> None:
    allowed = probe_code(container, "-H", "Host: example.com", "http://127.0.0.1:8080/api/config")
    denied = probe_code(container, "-H", "Host: evil.example", "http://127.0.0.1:8080/api/config")
    # /alive is deliberately matched before the whitelist, or Fly would pull a
    # machine whose proxy is fine but whose domain secret is wrong.
    alive = probe_code(container, "-H", "Host: evil.example", "http://127.0.0.1:8080/alive")
    if (allowed, denied, alive) == ("200", "403", "200"):
        suite.ok("the host whitelist serves the configured domain, refuses others and keeps /alive reachable")
    else:
        suite.bad(f"host whitelist: allowed={allowed} denied={denied} alive={alive}")
        suite.report()


def check_client_ip(container: str) -> None:
    """Fly overwrites Fly-Client-IP at the edge; CF-Connecting-IP may not be trusted."""
    probe_code(container, "-H", "Host: example.com", "-H", f"Fly-Client-IP: {FLY_CLIENT_IP}", "http://127.0.0.1:8080/api/config")
    probe_code(container, "-H", "Host: example.com", "-H", f"CF-Connecting-IP: {CF_CONNECTING_IP}", "http://127.0.0.1:8080/api/config")


def check_admin_access_boundary(container: str) -> None:
    """Only Cloudflare Access traffic with the expected header reaches /admin."""
    direct = probe_code(container, "-H", "Host: example.com", "http://127.0.0.1:8080/admin")
    forged = probe_code(
        container,
        "-H",
        "Host: example.com",
        "-H",
        f"Fly-Client-IP: {FLY_CLIENT_IP}",
        "-H",
        "Cf-Access-Jwt-Assertion: forged",
        "http://127.0.0.1:8080/admin",
    )
    no_jwt = probe_code(
        container,
        "-H",
        "Host: example.com",
        "-H",
        "Fly-Client-IP: 173.245.48.10",
        "http://127.0.0.1:8080/admin",
    )
    via_cloudflare = probe_code(
        container,
        "-H",
        "Host: example.com",
        "-H",
        "Fly-Client-IP: 173.245.48.10",
        "-H",
        f"CF-Connecting-IP: {FLY_CLIENT_IP}",
        "-H",
        "Cf-Access-Jwt-Assertion: selftest",
        "http://127.0.0.1:8080/admin",
    )
    ordinary = probe_code(container, "-H", "Host: example.com", "http://127.0.0.1:8080/api/config")
    # The main stack configures an admin token like production, so the authorized
    # probe must render the admin entry with an exact 200. Accepting any non-403
    # status would also pass a proxy 502.
    if direct == forged == no_jwt == "403" and via_cloudflare == "200" and ordinary == "200":
        suite.ok("admin requires both a Cloudflare source and an Access assertion; ordinary paths stay open")
        return
    suite.bad(
        "admin boundary: "
        f"direct={direct} forged={forged} no_jwt={no_jwt} "
        f"via_cloudflare={via_cloudflare} ordinary={ordinary}"
    )
    suite.report()


def check_access_log(container: str) -> str:
    """Capture the log once, and prove the probes are in it before asserting on it."""
    log = access_log(container)
    if '"uri": "/api/config"' in log:
        suite.ok("the smoke probes reached the access log")
    else:
        suite.bad("no access log lines for the smoke probes")
        print("\n".join(log.splitlines()[-20:]), file=sys.stderr)
        suite.report()
    if f'"client_ip": "{FLY_CLIENT_IP}"' in log:
        suite.ok("Fly-Client-IP is trusted as the client address")
    else:
        suite.bad("Fly-Client-IP did not reach the access log")
        print("\n".join(line for line in log.splitlines() if '"client_ip"' in line), file=sys.stderr)
        suite.report()
    if f'"client_ip": "{CF_CONNECTING_IP}"' in log:
        suite.bad("a spoofed CF-Connecting-IP was trusted as the client address")
        suite.report()
    suite.ok("a spoofed CF-Connecting-IP is not trusted as the client address")
    return log


def check_redaction(container: str, log: str) -> None:
    """Every header the Caddyfile filters has to stay out of the access log."""
    filter_headers = re.findall(r"request>headers>(\S+) delete", (REPO_ROOT / "config" / "Caddyfile").read_text())
    if len(filter_headers) < 5:
        suite.bad(f"only {len(filter_headers)} header filter lines were found in the Caddyfile")
        suite.report()

    args = ["-H", "Host: example.com"]
    values: list[str] = []
    for header in filter_headers:
        key = header.lower()
        # Fly-Client-IP is the address Caddy parses into the log's client_ip
        # field, so its value belongs there and only its key can be asserted.
        if key == "fly-client-ip":
            continue
        if key == "x-forwarded-for":
            value = X_FORWARDED_FOR_IP
        elif key == "x-real-ip":
            value = X_REAL_IP
        else:
            value = f"smoke-{header}-{os.getpid()}"
        args += ["-H", f"{header}: {value}"]
        values.append(value)
    probe_code(container, *args, "http://127.0.0.1:8080/api/config")
    time.sleep(3)

    log = access_log(container)
    leaked = [value for value in values if value in log]
    if "fly-client-ip" in log.lower():
        leaked.append("Fly-Client-IP-header")
    if leaked:
        suite.bad(f"filtered headers reached the access log: {' '.join(leaked)}")
        suite.report()
    suite.ok(
        "every header the Caddyfile filters stays out of the access log "
        f"({len(values)} values, plus Fly-Client-IP as client_ip)"
    )


def check_query_redaction(container: str) -> None:
    """Query strings can carry one-time credentials and belong out of the log."""
    path_marker = f"smoke-query-{os.getpid()}"
    secret_marker = f"secret-query-{os.getpid()}"
    path = f"/query-probe-{path_marker}"
    query = f"token={secret_marker}&email={secret_marker}%40example.invalid"
    probe_code(container, "-H", "Host: example.com", f"http://127.0.0.1:8080{path}?{query}")
    time.sleep(3)

    log = access_log(container)
    def fail(message: str) -> None:
        suite.bad(message)
        print("\n".join(line for line in log.splitlines() if "query-probe" in line), file=sys.stderr)
        suite.report()

    if f'"uri": "{path}' not in log:
        fail("the query-redaction probe did not reach the access log")
    if secret_marker in log:
        fail("a query string value reached the access log")
    if f'"uri": "{path}?redacted"' not in log:
        fail("the access log does not retain a redacted query marker")
    suite.ok("query string values stay out of the access log")


def response_headers(container: str, *args: str) -> dict[str, str]:
    """Return the response headers, keyed case-insensitively."""
    raw = exec_in(container, "curl", "-sS", "-D", "-", "-o", "/dev/null", *args).stdout
    headers: dict[str, str] = {}
    for line in raw.splitlines():
        if ":" not in line:
            continue
        name, value = line.split(":", 1)
        headers[name.strip().lower()] = value.strip()
    return headers


def check_security_headers(container: str) -> None:
    """Every security header has to survive both a served and a denied request."""
    expected = {
        "strict-transport-security": "max-age=31536000;",
        "x-content-type-options": "nosniff",
        "x-frame-options": "DENY",
        "x-xss-protection": "1; mode=block",
        "referrer-policy": "strict-origin-when-cross-origin",
        "permissions-policy": "camera=(), microphone=(), geolocation=(), payment=()",
        "x-robots-tag": "noindex, nofollow",
    }
    expected_absent = {"server", "x-powered-by", "last-modified"}
    probes = (
        ("allowed request", "example.com", "/api/config"),
        ("host-denied request", "evil.example", "/api/config"),
    )
    for label, host, path in probes:
        actual = response_headers(
            container, "-H", f"Host: {host}", f"http://127.0.0.1:8080{path}"
        )
        wrong = [
            f"{name}={actual.get(name)!r} (want {value!r})"
            for name, value in expected.items()
            if actual.get(name) != value
        ]
        leaked = [name for name in sorted(expected_absent) if name in actual]
        if wrong or leaked:
            details = []
            if wrong:
                details.append("wrong or missing: " + ", ".join(wrong))
            if leaked:
                details.append("not removed: " + ", ".join(leaked))
            suite.bad(f"{label} security headers: {'; '.join(details)}")
            suite.report()
        suite.ok(
            f"{label} carries every configured security header "
            f"({len(expected)} set, {len(expected_absent)} removed)"
        )


def check_required_tools(image: str) -> None:
    """An apk edit that drops a tool only shows up at runtime, in production."""
    # setsid gives every captured command its own session, so the timeout can
    # signal the whole tree instead of the direct child BusyBox `timeout`
    # reaches.
    required = "bash caddy curl mail msmtp openssl restic setsid sqlite3 su-exec tini supercronic".split()
    missing = docker(
        "run",
        "--rm",
        "--entrypoint",
        "sh",
        image,
        "-c",
        'for tool in "$@"; do command -v "$tool" >/dev/null || echo "$tool"; done',
        "sh",
        *required,
    ).stdout.split()
    if missing:
        suite.bad(f"missing from the image: {' '.join(missing)}")
        suite.report()
    suite.ok(f"the image carries every tool the stack runs ({' '.join(required)})")

    removed = "tmux overmind".split()
    present = docker(
        "run",
        "--rm",
        "--entrypoint",
        "sh",
        image,
        "-c",
        'for tool in "$@"; do command -v "$tool" >/dev/null && echo "$tool"; done',
        "sh",
        *removed,
        check=False,
    ).stdout.split()
    if present:
        suite.bad(f"obsolete process-manager tools remain in the image: {' '.join(present)}")
        suite.report()
    leaked = docker("run", "--rm", "--entrypoint", "sh", image, "-c", 'test -e /scripts/ci && echo scripts/ci', check=False).stdout.strip()
    if leaked:
        suite.bad("CI-only scripts remain in the image")
        suite.report()
    suite.ok("the image omits obsolete process managers and CI-only scripts")


def check_apk_stub(work: Path, image: str) -> None:
    """A failed `apk update` must not read as "nothing to upgrade"."""
    stub_image = f"deps-apk-stub-{os.getpid()}"
    stub_container = f"deps-apk-stub-{os.getpid()}"
    images.append(stub_image)
    stub = work / "apk-stub.sh"
    stub.write_text('#!/bin/sh\ncase "$1" in\n  update) exit 1 ;;\n  version) exit 0 ;;\n  *) exec /sbin/apk.real "$@" ;;\nesac\n')
    docker("run", "--detach", "--name", stub_container, image, "sleep", "60")
    containers.append(stub_container)
    exec_in(stub_container, "mv", "/sbin/apk", "/sbin/apk.real")
    docker("cp", str(stub), f"{stub_container}:/sbin/apk")
    exec_in(stub_container, "chmod", "+x", "/sbin/apk")
    docker("commit", "--change", "ENTRYPOINT []", stub_container, stub_image)
    docker("rm", "--force", "--volumes", stub_container)
    containers.remove(stub_container)

    result = run(str(REPO_ROOT / "scripts" / "ci" / "dependencies.sh"), "apk", stub_image, check=False)
    if result.returncode == 0:
        suite.bad("dependencies.sh apk reported success although apk update failed")
        print(combined(result), file=sys.stderr)
        suite.report()
    suite.ok("dependencies.sh apk fails loudly when the index refresh fails")


def check_smtp_delivery(work: Path, image: str) -> None:
    """Send a failed Restic check through the image's mailer to the STARTTLS sink."""
    from contextlib import ExitStack
    from email.parser import HeaderParser

    host = "host.docker.internal"
    recipient = "ops@example.com"
    with ExitStack() as stack:
        smtp_dir = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=work, prefix="smtp-")))
        cert, key = smtp_dir / "cert.pem", smtp_dir / "key.pem"
        ready, message = smtp_dir / "port", smtp_dir / "message.txt"
        run(
            "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "2",
            "-keyout", str(key), "-out", str(cert),
            "-subj", f"/CN={host}",
            "-addext", f"subjectAltName=DNS:{host},DNS:localhost,IP:127.0.0.1",
        )
        sink = stack.enter_context(subprocess.Popen([
            sys.executable, str(TESTS_DIR / "smtp_sink.py"),
            "--bind", "0.0.0.0",
            "--cert", str(cert), "--key", str(key),
            "--out", str(message), "--ready", str(ready), "--timeout", "120",
        ]))
        stack.callback(sink.kill)  # Stop a blocked accept before Popen waits on exit.
        for _ in range(100):
            if sink.poll() is not None:
                raise SystemExit("SMTP sink exited before startup")
            if ready.exists() and (port := ready.read_text().strip()):
                break
            time.sleep(0.1)
        else:
            raise SystemExit("SMTP sink did not report a port within 10 seconds")

        container = docker(
            "run", "--detach", f"--add-host={host}:host-gateway",
            "--env", "CADDY_DOMAINS=example.com",
            "--env", "DOMAIN=https://example.com",
            "--env", "I_REALLY_WANT_VOLATILE_STORAGE=true",
            "--env", f"SMTP_HOST={host}",
            "--env", f"SMTP_PORT={port}",
            "--env", f"SMTP_TO={recipient}",
            "--env", "SMTP_USERNAME=user",
            "--env", "SMTP_PASSWORD=secret",
            image,
        ).stdout.strip()
        stack.callback(docker, "rm", "--force", "--volumes", container)
        if not wait_for_alive(container):
            raise SystemExit("SMTP test container failed its health check")
        exec_in(container, "test", "-s", "/etc/msmtprc")
        docker("cp", str(cert), f"{container}:/tmp/sink-ca.pem")
        shell_in(container, "cat /tmp/sink-ca.pem >> /etc/ssl/certs/ca-certificates.crt")

        result = exec_in(
            container, "/restic.sh", "verify", check=False,
            env={"RESTIC_PASSWORD": "selftest", "RESTIC_REPOSITORY": "/tmp/no-such-repository"},
        )
        suite.same("the alert path keeps the failing run's exit status", 2, result.returncode)
        suite.same("the run recorded the delivery", True, "Alert email sent" in combined(result))

        # The sink closes the message file before acknowledging delivery.
        try:
            status = sink.wait(timeout=10)
        except subprocess.TimeoutExpired:
            raise SystemExit("SMTP sink did not finish after the delivery attempt") from None
        if status or not message.is_file() or not message.stat().st_size:
            raise SystemExit("SMTP sink did not accept the alert over STARTTLS")
        suite.ok("a real alert reached the SMTP sink over STARTTLS")
        headers = HeaderParser().parsestr(message.read_text(encoding="utf-8"))
        subject = "[Vaultwarden] Repository verification failed"
        suite.same("the delivered message carries the alert subject", True, headers.get_all("Subject") == [subject])
        suite.same("the delivered message is addressed to the configured recipient", True, headers.get_all("To") == [recipient])
        mail_log = shell_in(container, r"""
log=/data/restic-logs/msmtp.log
[ ! -e "$log" ] || awk -v to="$SMTP_TO" 'index($0, to) {exit 1}' "$log"
""", check=False)
        suite.same("the mailer does not persist the recipient in a delivery log", 0, mail_log.returncode)


RESTORE_SQL = "CREATE TABLE users(id); CREATE TABLE __diesel_schema_migrations(id); CREATE TABLE t(v); INSERT INTO t VALUES(7);"


def check_restore_targets(image: str) -> None:
    for name, prepare in (
        ("missing", ""),
        ("scratch", "mkdir -p /data/db.sqlite3.new/nested && touch /data/db.sqlite3.new/nested/file"),
        ("stale", "printf old >/data/db.sqlite3"),
        ("links", "printf old >/data/db.sqlite3"),
    ):
        script = f"mode={name}\n{prepare}\n" + rf"""
sqlite3 /data/backup.bak "{RESTORE_SQL}"
for kind in wal shm journal; do
    printf '%s' "$kind" >"/tmp/$kind"
    case "$mode" in
        links) ln -s "/tmp/$kind" "/data/db.sqlite3-$kind" ;;
        stale) cp "/tmp/$kind" "/data/db.sqlite3-$kind" ;;
    esac
done
touch /data/restore-pending
/entrypoint.sh echo started >/tmp/start
grep -qx started /tmp/start
for kind in wal shm journal; do
    [ ! -e "/data/db.sqlite3-$kind" ]
    [ ! -L "/data/db.sqlite3-$kind" ]
    [ "$(cat "/tmp/$kind")" = "$kind" ]
done
[ "$(stat -c '%U:%a' /data/db.sqlite3)" = vaultwarden:600 ]
[ "$(sqlite3 -readonly /data/db.sqlite3 'SELECT v FROM t')" = 7 ]
[ ! -e /data/db.sqlite3.new ]
[ ! -e /data/restore-pending ]
"""
        expect_shell(image, script, f"restore handles {name} target", f"restore rejected {name} target")


def check_restore_rejections(image: str) -> None:
    """Every rejected database must preserve the live bytes and the pending marker."""
    for reason in ("missing", "corrupt", "schema", "mixed", "source_link", "target_link", "directory"):
        script = f"reason={reason}\n" + rf"""
sqlite3 /tmp/live 'CREATE TABLE t(v); INSERT INTO t VALUES(2);'
cp /tmp/live /data/db.sqlite3
sqlite3 /data/backup.bak "{RESTORE_SQL}"
case "$reason" in
    missing) rm /data/backup.bak ;;
    corrupt) printf corrupt >/data/backup.bak ;;
    schema) sqlite3 /data/backup.bak 'DROP TABLE users;' ;;
    mixed)
        mkdir /stub
        printf '%s\n' '#!/bin/sh' 'printf "ok\nCHECK failed\n"' >/stub/sqlite3
        chmod +x /stub/sqlite3 ;;
    source_link) mv /data/backup.bak /tmp/hot; ln -s /tmp/hot /data/backup.bak ;;
    target_link) mv /data/db.sqlite3 /tmp/target; ln -s /tmp/target /data/db.sqlite3 ;;
    directory) rm /data/db.sqlite3; mkdir /data/db.sqlite3; cp /tmp/live /data/db.sqlite3/evidence ;;
esac
touch /data/restore-pending
PATH="/stub:$PATH" /entrypoint.sh echo started >/tmp/start 2>/tmp/log
grep -qx started /tmp/start
[ -f /data/restore-pending ]
[ ! -e /data/db.sqlite3.new ]
case "$reason" in
    mixed|schema|corrupt) grep -q 'not a readable database' /tmp/log ;;
    source_link) [ -L /data/backup.bak ]; grep -q 'refusing symlinked' /tmp/log ;;
    target_link|directory)
        grep -q 'Unsafe database or sidecar path' /tmp/log
        [ -f /data/backup.bak ]
        [ ! -e /data/db.sqlite3/db.sqlite3.new ] ;;
esac
if [ "$reason" = directory ]; then
    cmp /tmp/live /data/db.sqlite3/evidence
else
    if [ "$reason" = target_link ]; then [ -L /data/db.sqlite3 ]; fi
    cmp /tmp/live /data/db.sqlite3
    [ "$(sqlite3 -readonly /data/db.sqlite3 'SELECT v FROM t')" = 2 ]
fi
"""
        expect_shell(image, script, f"restore refuses {reason}", f"restore mishandled {reason}")


def check_restore_io_failures(image: str) -> None:
    """Force each pre-swap operation to fail and prove the original bytes survive."""
    for command in ("cp", "chown", "mv"):
        script = f"command={command}\n" + rf"""
mkdir /stub
sqlite3 /data/db.sqlite3 "CREATE TABLE t(v); INSERT INTO t VALUES(2);"
cp /data/db.sqlite3 /tmp/live-before
sqlite3 /data/backup.bak "{RESTORE_SQL}"
printf live-wal >/data/db.sqlite3-wal
printf live-shm >/data/db.sqlite3-shm
touch /data/restore-pending
real=$(command -v "$command")
cat >/stub/"$command" <<'EOF'
#!/bin/sh
case "$*" in *db.sqlite3.new*) touch /tmp/forced-failure; exit 1 ;; esac
exec "$real" "$@"
EOF
chmod +x /stub/"$command"
real="$real" PATH="/stub:$PATH" /entrypoint.sh echo started >/tmp/start
[ -e /tmp/forced-failure ]
grep -qx started /tmp/start
cmp /data/db.sqlite3 /tmp/live-before
[ "$(cat /data/db.sqlite3-wal)" = live-wal ]
[ "$(cat /data/db.sqlite3-shm)" = live-shm ]
[ -f /data/restore-pending ]
[ ! -e /data/db.sqlite3.new ]
"""
        expect_shell(image, script, f"restore preserves data after failed {command}", f"failed {command} mishandled")


def check_restore_drill_bind_policy(image: str) -> None:
    """The temporary restored server must be loopback-only with signups disabled."""
    container = start_stack(
        image,
        f"restore-policy-{os.getpid()}",
        {"SUPERVISE_RESTART_DELAY": "0.1"},
    )
    if not wait_for_alive(container):
        suite.bad("the restore-policy probe never became ready")
        print(access_log(container), file=sys.stderr)
        suite.report()

    script = r"""
set -eu
rm -rf /tmp/restore-policy-repo /tmp/drill-runtime-env /tmp/drill.log /tmp/backup.log
mkdir /tmp/restore-policy-repo
chown vaultwarden:vaultwarden /tmp/restore-policy-repo
export RESTIC_LOG_DIR=/data/custom-logs
mkdir "$RESTIC_LOG_DIR"
chown vaultwarden:vaultwarden "$RESTIC_LOG_DIR"
touch "$RESTIC_LOG_DIR/fixture.log"
chown vaultwarden:vaultwarden /data/rsa_key.pem
RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/restore-policy-repo \
    /restic.sh backup >/tmp/backup.log 2>&1
grep -qx state=ok /data/backup-status.txt
cp /data/backup-status.txt /tmp/previous-status
cp /data/backup.bak /tmp/previous-copy
mv /vaultwarden /vaultwarden.real
cat > /vaultwarden <<'EOF'
#!/bin/sh
[ -z "${DATABASE_URL:-}${ADMIN_TOKEN:-}${SMTP_HOST:-}${RESTIC_REPOSITORY:-}${ATTACHMENTS_FOLDER:-}" ] || exit 1
printf 'ROCKET_ADDRESS=%s\nCONFIG_FILE=%s\n' \
    "${ROCKET_ADDRESS:-}" "${CONFIG_FILE:-}" > /tmp/drill-runtime-env
if [ -n "${CONFIG_FILE:-}" ] \
    && grep -Fqx '{"signups_allowed": false}' "$CONFIG_FILE"; then
    printf 'SIGNUPS_DISABLED=true\n' >> /tmp/drill-runtime-env
else
    printf 'SIGNUPS_DISABLED=false\n' >> /tmp/drill-runtime-env
fi
exec /vaultwarden.real "$@"
EOF
chmod +x /vaultwarden
RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/restore-policy-repo \
    DATABASE_URL=/tmp/must-not-open ADMIN_TOKEN=fixture SMTP_HOST=smtp.invalid ATTACHMENTS_FOLDER=/data \
    /restic.sh restore-test >/tmp/drill.log 2>&1
cmp /data/backup-status.txt /tmp/previous-status
cmp /data/backup.bak /tmp/previous-copy
[ ! -e /tmp/must-not-open ]
[ -z "$(find /tmp -maxdepth 1 -name 'restic-restore.*')" ]
grep -qx 'ROCKET_ADDRESS=127.0.0.1' /tmp/drill-runtime-env
grep -qx 'SIGNUPS_DISABLED=true' /tmp/drill-runtime-env
# In this disposable container only, install a real snapshot and verify the pending copy.
rm /data/backup.bak "$RESTIC_LOG_DIR/fixture.log"
RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/restore-policy-repo RESTORE_CONFIRM=yes \
    /restic.sh restore latest >/tmp/install.log 2>&1
[ ! -e "$RESTIC_LOG_DIR/fixture.log" ]
cmp /data/backup-status.txt /tmp/previous-status
[ ! -e /data/backup.bak ]
cmp /data/restore-pending/data/db.sqlite3 /tmp/previous-copy
cmp /data/restore-pending/data/rsa_key.pem /data/rsa_key.pem
[ -z "$(find /tmp -maxdepth 1 -name 'restic-restore.*')" ]
"""
    result = shell_in(container, script, check=False)
    if result.returncode == 0:
        suite.ok("the restore drill isolates the database, environment and network listener")
    else:
        suite.bad("restore drill isolation or cold start failed")
        print(combined(result), file=sys.stderr)
        print(shell_in(container, "cat /tmp/drill.log /tmp/backup.log", check=False).stdout, file=sys.stderr)


def check_config_overrides(image: str) -> None:
    script = r"""
cd /data
check() { /bin/bash -ec '. /entrypoint/config.sh; check_signup_override'; }
check
for doc in '{}' '{"other":{"signups_allowed":false}}'; do
    printf '%s' "$doc" >config.json
    check
done
for doc in '[]' 'invalid' '' '{"signups_allowed":false}' '{"signups_\u0061llowed":true}'; do
    printf '%s' "$doc" >config.json
    if check; then exit 1; fi
done
printf '%s' '{"admin_token":"private-test","smtp_host":"private-test","signups_allowed":false}' >config.json
/entrypoint.sh true >/tmp/output 2>&1
grep -Fq 'admin_token, signups_allowed, smtp_host' /tmp/output
if grep -q private-test /tmp/output; then exit 1; fi
[ "$(stat -c '%U:%a' config.json)" = vaultwarden:600 ]
ln -sf /dev/null config.json
if check; then exit 1; fi
"""
    expect_shell(image, script, "signup checks use top-level JSON keys", "unsafe configuration override handling")


def check_entrypoint_symlink_safety(image: str) -> None:
    """Root must not chown or chmod files reached through links under /data."""
    container = scratch(image, f"entrypoint-links-{os.getpid()}")
    shell_in(
        container,
        "rm -rf /data/*\n"
        "mkdir -p /target/logs\n"
        "printf config > /target/config.json\n"
        "printf status > /target/status\n"
        "chmod 0644 /target/config.json /target/status\n"
        "chmod 0755 /target/logs\n"
        "chown -R root:root /target\n"
        "ln -s /target/config.json /data/config.json\n"
        "ln -s /target/status /data/backup-status.txt\n"
        "ln -s /target/logs /data/restic-logs\n",
    )
    before = {
        path: exec_in(container, "stat", "-c", "%u:%g:%a", path).stdout.strip()
        for path in ("/target/config.json", "/target/status", "/target/logs")
    }
    started = shell_in(container, "/entrypoint.sh true", check=False)
    after = {
        path: exec_in(container, "stat", "-c", "%u:%g:%a", path).stdout.strip()
        for path in ("/target/config.json", "/target/status", "/target/logs")
    }

    for label, path in (
        ("config.json", "/target/config.json"),
        ("backup status", "/target/status"),
        ("log directory", "/target/logs"),
    ):
        suite.same(
            f"the entrypoint leaves a symlink target unchanged for {label}",
            before[path],
            after[path],
        )

    config_is_link = exec_in(container, "test", "-L", "/data/config.json", check=False).returncode == 0
    status_is_file = exec_in(container, "test", "-f", "/data/backup-status.txt", check=False).returncode == 0
    status_is_link = exec_in(container, "test", "-L", "/data/backup-status.txt", check=False).returncode == 0
    logs_is_dir = exec_in(container, "test", "-d", "/data/restic-logs", check=False).returncode == 0
    logs_is_link = exec_in(container, "test", "-L", "/data/restic-logs", check=False).returncode == 0
    status_meta = exec_in(container, "stat", "-c", "%U:%a", "/data/backup-status.txt", check=False).stdout.strip()
    logs_meta = exec_in(container, "stat", "-c", "%U:%a", "/data/restic-logs", check=False).stdout.strip()

    if started.returncode != 0:
        suite.bad("the entrypoint refused to start with untrusted links under /data")
    suite.same("a symlinked config.json is preserved but skipped", True, config_is_link)
    suite.same("a symlinked backup status is replaced by a regular file", True, status_is_file and not status_is_link)
    suite.same("the replacement backup status is private to vaultwarden", "vaultwarden:600", status_meta)
    suite.same("a symlinked log directory is replaced by a real directory", True, logs_is_dir and not logs_is_link)
    suite.same("the replacement log directory is private to vaultwarden", "vaultwarden:700", logs_meta)
    if suite.failures:
        print(combined(started), file=sys.stderr)


def check_legacy_mail_log_removed(image: str) -> None:
    """A legacy mailer log must be removed without following a link."""
    container = scratch(image, f"mail-log-{os.getpid()}")
    shell_in(container, """mkdir -p /data/restic-logs /target
printf sentinel > /target/mail.log
chmod 0644 /target/mail.log
chown root:root /target/mail.log
ln -s /target/mail.log /data/restic-logs/msmtp.log""")
    before = exec_in(container, "stat", "-c", "%u:%g:%a", "/target/mail.log").stdout.strip()
    started = shell_in(container, "/entrypoint.sh true", check=False)
    after = exec_in(container, "stat", "-c", "%u:%g:%a", "/target/mail.log").stdout.strip()
    log_left = exec_in(container, "test", "-e", "/data/restic-logs/msmtp.log", check=False).returncode == 0

    suite.same("the legacy SMTP delivery log is removed on boot", False, log_left)
    suite.same("removing the legacy SMTP log leaves its link target unchanged", before, after)
    if started.returncode != 0:
        suite.bad("the entrypoint refused to start while removing the legacy SMTP log")
        print(combined(started), file=sys.stderr)


def check_restore_unsafe_sidecar(image: str) -> None:
    for kind in ("wal", "journal", "shm"):
        script = f"sidecar=/data/db.sqlite3-{kind}\n" + rf"""
sqlite3 /data/db.sqlite3 "CREATE TABLE t(v); INSERT INTO t VALUES(2);"
cp /data/db.sqlite3 /tmp/live-before
sqlite3 /data/backup.bak "{RESTORE_SQL}"
mkdir "$sidecar"
printf evidence >"$sidecar/keep"
touch /data/restore-pending
/entrypoint.sh true
cmp /data/db.sqlite3 /tmp/live-before
[ "$(cat "$sidecar/keep")" = evidence ]
[ -f /data/restore-pending ]
[ ! -e /data/db.sqlite3.new ]
"""
        expect_shell(image, script, f"an unsafe {kind} blocks the swap", f"restore lost {kind} or database")


def check_log_mode(image: str) -> None:
    script = r"""
umask 000
/entrypoint.sh true
cd /data/restic-logs
head -c 300 /dev/zero >old.log
cp old.log new.log
chown vaultwarden:vaultwarden ./*.log
RESTIC_LOG_MAX_BYTES=350 RESTIC_LOG_DIR_MAX_BYTES=1000 BACKUP_MAX_USAGE_PERCENT=100 /restic.sh check-disk
[ "$(wc -c <old.log)" -eq 300 ] && [ "$(wc -c <new.log)" -eq 300 ] || exit 1
[ "$(stat -c %a [0-9]*.log)" = 600 ]
rm -f *.log
head -c 999 /dev/zero >old.log
RESTIC_LOG_MAX_BYTES=1000 RESTIC_LOG_DIR_MAX_BYTES=1000 BACKUP_MAX_USAGE_PERCENT=100 /restic.sh check-disk
[ ! -f old.log ]
set -- [0-9]*.log
[ "$#" = 1 ]
[ "$(wc -c <"$1")" -le 1000 ]
mkdir /tmp/bin
printf '%s\n' '#!/bin/sh' 'if [ "$1" = snapshots ]; then printf "%s\n" "$MESSAGE"; fi' >/tmp/bin/restic
chmod +x /tmp/bin/restic
export PATH="/tmp/bin:$PATH" RESTIC_PASSWORD=selftest RESTIC_REPOSITORY=/tmp/repo
MESSAGE=-n /restic.sh snapshots >/tmp/output
grep -Fxq -- '-n' /tmp/output
MESSAGE='abcd1234  abcdefabcdef  files' /restic.sh snapshots >/tmp/output
grep -Fq '[redacted-fly-machine-host]' /tmp/output
if grep -Fq 'abcdefabcdef' /tmp/output ./*.log; then exit 1; fi
rm ./*.log
printf '%s\n' '#!/bin/sh' 'echo 20260101_000000' >/tmp/bin/date
chmod +x /tmp/bin/date
for _ in 1 2; do BACKUP_MAX_USAGE_PERCENT=100 /restic.sh check-disk; done
set -- ./*.log
[ "$#" -eq 2 ]
for file do [ "$(wc -l <"$file")" -eq 1 ]; done
"""
    expect_shell(image, script, "logs remain private and are counted once", "incorrect log mode or early eviction")


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: tests/runtime_smoke.py <image>", file=sys.stderr)
        return 2
    image = sys.argv[1]
    work = Path(tempfile.mkdtemp(prefix="smoke-"))
    temp_dirs.append(work)

    docker("run", "--rm", "--entrypoint", "caddy", image, "validate", "--config", "/Caddyfile", "--adapter", "caddyfile")

    # No command override: the image's own CMD is what production runs, so the
    # smoke test exercises that path (tini as PID 1) rather than a copy of it.
    container = start_stack(
        image,
        f"smoke-{os.getpid()}",
        {"SUPERVISE_RESTART_DELAY": "0.1", "ADMIN_TOKEN": "A" * 64},
    )
    if not wait_for_alive(container):
        print("/alive never came up", file=sys.stderr)
        print(access_log(container), file=sys.stderr)
        return 1
    suite.ok("/alive responded through Caddy")

    # Caddy decides who may reach the app and who the client is; both are
    # security controls, and neither was asserted anywhere.
    check_host_whitelist(container)
    check_client_ip(container)
    check_admin_access_boundary(container)
    check_security_headers(container)
    log = check_access_log(container)
    check_redaction(container, log)
    check_query_redaction(container)
    check_process_supervision(container)

    check_apk_stub(work, image)
    check_invalid_restart_delay(image)
    check_restart_limit(image)
    check_invalid_addresses(image)
    check_services_requires_unprivileged_user(image)
    check_timeout_process_group_cleanup(image)
    check_backup_lock_error(image)
    check_backup_transitions(image)
    check_freshness_uptime_read_failure(image)
    check_telegram_error_redaction(image)
    check_snapshot_argument_boundaries(image)
    check_restore_commit(image)
    check_backup_sources(image)
    check_sqlite_integrity_contract(image)
    check_restic_output_and_limit_failures(image)
    check_log_rotation_failure(image)
    check_post_backup_trim_failure(image)
    check_status_write_failure(image)
    check_app_exit_stops_stack(image)
    check_required_tools(image)
    check_smtp_delivery(work, image)
    check_restore_rejections(image)
    check_restore_targets(image)
    check_restore_io_failures(image)
    check_restore_drill_bind_policy(image)
    check_config_overrides(image)
    check_entrypoint_symlink_safety(image)
    check_legacy_mail_log_removed(image)
    check_restore_unsafe_sidecar(image)
    check_log_mode(image)

    suite.report()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    finally:
        cleanup()
