#!/bin/bash
# shellcheck disable=SC1090
set -uo pipefail
ADDRESS_CONFIG=/entrypoint/config.sh
[ -r "$ADDRESS_CONFIG" ] || ADDRESS_CONFIG="$(dirname "$0")/entrypoint/config.sh"
. "$ADDRESS_CONFIG"

COMMAND="${1:-}"
if [ "$(id -u)" = 0 ] && command -v su-exec >/dev/null 2>&1; then
    exec su-exec vaultwarden:vaultwarden "$0" "$@"
fi

umask 077
APP_NAME="${FLY_APP_NAME:-Vaultwarden}" DATA=/data
LOG_DIR="${RESTIC_LOG_DIR:-/data/restic-logs}"
LOG="$LOG_DIR/$(date +%Y%m%d_%H%M%S).log"
STATUS_FILE=/data/backup-status.txt
MAX_STATUS_BYTES=4096
MAX_LOG_BYTES="${RESTIC_LOG_MAX_BYTES:-262144}"
MAX_LOG_DIR_BYTES="${RESTIC_LOG_DIR_MAX_BYTES:-10485760}"
QUICK_TIMEOUT="${RESTIC_QUICK_TIMEOUT:-60}"
LONG_TIMEOUT="${RESTIC_LONG_TIMEOUT:-1800}"
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"
is_regular_file() { [ ! -L "$1" ] && [ -f "$1" ]; }

load_status() {
    local body line key seen=/ success='' LC_ALL=C
    STATUS_STATE="" STATUS_MARKER_ERROR="" LAST_SUCCESS=0 UPDATED_AT=0
    is_regular_file "$STATUS_FILE" || { STATUS_MARKER_ERROR="missing or not a regular file"; return; }
    # Preserve trailing newlines and make embedded NULs visible to the field checks.
    body="$(head -c "$((MAX_STATUS_BYTES + 1))" "$STATUS_FILE" | tr '\000' '?' && printf .)" \
        || { STATUS_MARKER_ERROR=unreadable; return; }
    [ "${#body}" -le "$((MAX_STATUS_BYTES + 1))" ] || { STATUS_MARKER_ERROR=oversized; return; }
    while IFS= read -r line; do
        [[ "$line" =~ ^(state|updated_at|last_success)= ]] || continue
        key="${BASH_REMATCH[1]}"
        [[ "$seen" != *"/$key/"* ]] || { STATUS_MARKER_ERROR="duplicate field"; return; }
        seen+="$key/"
        case "$key" in
            state) STATUS_STATE="${line#*=}" ;;
            updated_at) UPDATED_AT="${line#*=}" ;;
            last_success) success="${line#*=}" ;;
        esac
    done <<< "${body%.}"
    if [[ "$success" =~ ^[0-9]{1,18}$ ]]; then
        LAST_SUCCESS=$((10#$success))
    else
        STATUS_MARKER_ERROR="missing or invalid last_success"
    fi
}
CURRENT_STEP=""

SENSITIVE_VALUES=()
while IFS= read -r -d '' record; do
    name="${record%%=*}"
    value="${record#*=}"
    case "$name" in
        *_PASSWORD|*_TOKEN|*_SECRET|*_PRIVATE_KEY|*_API_KEY|AWS_ACCESS_KEY_ID|AWS_SECRET_ACCESS_KEY|RESTIC_REPOSITORY|SMTP_HOST|SMTP_USERNAME|SMTP_FROM|SMTP_TO|ORG_CREATION_USERS|TELEGRAM_CHAT_ID|HEALTHCHECK_URL|CADDY_DOMAINS|DOMAIN|FLY_APP_NAME)
            [ -n "$value" ] && SENSITIVE_VALUES+=("$value")
            ;;
    esac
done < <(env -0)

redact() {
    local body="$1" value
    for value in "${SENSITIVE_VALUES[@]}"; do body="${body//"$value"/<redacted>}"; done
    printf '%s' "$body" | sed -E '/^[[:space:]]*[0-9a-fA-F]{8}[[:space:]]/ s/([[:space:]])[0-9a-fA-F]{12,}([[:space:]]|$)/\1[redacted-fly-machine-host]\2/g'
}

write_log_entry() {
    local body="$1" tmp
    tmp="$(mktemp "${LOG}.tmp.XXXXXX")" || return 1
    { [ ! -f "$LOG" ] || tail -c "$MAX_LOG_BYTES" "$LOG"; printf '%s\n' "$body"; } \
        | tail -c "$MAX_LOG_BYTES" > "$tmp" && mv -f "$tmp" "$LOG" && printf '%s\n' "$body" && return 0
    rm -f "$tmp"
    echo "Error: cannot write bounded output to ${LOG}" >&2
    return 1
}

log() {
    local body redacted rc
    body="$({ "$@" 2>&1 | tail -c "$MAX_LOG_BYTES"; })"; rc=$?
    if [ "$rc" -ne 0 ]; then echo "Error: cannot capture bounded log output" >&2; exit 2; fi
    if ! redacted="$(redact "$body")"; then echo "Error: cannot redact log output" >&2; exit 2; fi
    if [ -n "$redacted" ] && ! write_log_entry "$redacted"; then exit 2; fi
}

log_safe() { ( log "$@" ) || :; }

write_status() {
    local state="$1" message="${2:-}" body tmp
    tmp="$(mktemp "${STATUS_FILE}.tmp.XXXXXX")" || return 1
    printf -v body 'state=%s\nupdated_at=%s\nlast_success=%s\nmessage=%s\n' "$state" "$(date -u +%s)" "$LAST_SUCCESS" "$message"
    if ! [ -d "$STATUS_FILE" ] && printf '%s' "$body" > "$tmp" && mv "$tmp" "$STATUS_FILE"; then
        return 0
    fi
    rm -f "$tmp" || echo "Warning: cannot remove ${tmp}" >&2
    echo "Error: cannot write ${STATUS_FILE}; backup state was not recorded" >&2
    return 1
}

heartbeat() {
    [ -z "${HEALTHCHECK_URL:-}" ] && return 0
    local suffix=""
    [ "${1:-ok}" = fail ] && suffix=/fail
    curl -fsS -m 10 --retry 3 "${HEALTHCHECK_URL}${suffix}" >/dev/null 2>&1 || log_safe echo "Heartbeat ping failed"
}

die() { log echo "$1"; exit 2; }
alert_failure() { send_telegram "$1" || :; heartbeat fail; exit 2; }

guard_failure() {
    # Do not replace a marker read while another job held the lock.
    if [ "$LOCK_HELD" = true ]; then write_status failed "$1"
    elif [ "$COMMAND" != check-freshness ]; then (lock_database && write_status failed "$1")
    fi || echo "Warning: backup marker busy or unwritable" >&2
    alert_failure "${2:-$1}"
}

require_bounded_int() {
    local name="$1" value="${2:-}" maximum="$3"
    if ! [[ "$value" =~ ^[1-9][0-9]{0,7}$ && "$value" -le "$maximum" ]]; then
        echo "Error: ${name} must be between 1 and ${maximum}, got '${value}'" >&2
        exit 2
    fi
}

stop_process_group() {
    local pid="$1" attempt=0
    kill -TERM -"$pid" 2>/dev/null || return 0
    while kill -0 -"$pid" 2>/dev/null; do
        if [ "$attempt" -ge 10 ]; then kill -KILL -"$pid" 2>/dev/null || :; sleep 0.1; break; fi
        sleep 0.1; attempt=$((attempt + 1))
    done
}

timed() { local seconds="$1" pid rc; shift
    (
        exec 9>&-
        setsid timeout -k 30 "$seconds" "$@" & pid=$!
        wait "$pid"; rc=$?
        stop_process_group "$pid"
        exit "$rc"
    )
}

clear_stale_locks() { run "Clear stale repository locks" "$QUICK_TIMEOUT" restic unlock; }
repository_access() {
    local out rc
    out="$(timed "$QUICK_TIMEOUT" restic cat config 2>&1 >/dev/null | tail -c "$MAX_LOG_BYTES")" && return 0
    rc=$?
    CURRENT_STEP="Repository access"
    if [ "$rc" = 10 ] && [ "${1:-false}" = true ]; then
        run "Repo init" "$QUICK_TIMEOUT" restic init
        return
    fi
    if [ "$rc" != 11 ] && ! [[ "$rc" = 1 && "$out" = *"repository is already locked"* ]]; then
        FAIL_EXIT="$rc"
        log echo "Repository access FAIL (exit $rc)"
        [ -z "$out" ] || log echo "$out"
        exit 2
    fi
    clear_stale_locks
    run "Repository access" "$QUICK_TIMEOUT" restic cat config
}

send_mail() {
    [ -z "${SMTP_TO:-}" ] && return 0
    local out rc
    out="$(set -o pipefail; timeout 45 mail -a "Content-Type: text/plain; charset=UTF-8" -s "[$APP_NAME] $1" "$SMTP_TO" < "$LOG" 2>&1 | tail -c "$MAX_LOG_BYTES")"
    rc=$?
    if [ "$rc" -eq 0 ]; then log_safe echo "Alert email sent"; return 0; fi
    log_safe echo "Alert email failed (exit ${rc})"; [ -z "$out" ] || log_safe redact "$out"
    return 1
}

send_telegram() {
    [ -z "$TELEGRAM_BOT_TOKEN" ] && return 0
    local out rc status body
    out="$(curl -sS -m 10 --retry 2 -w '\nHTTP_STATUS=%{http_code}' --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" \
        --data-urlencode "text=[$APP_NAME] $1" --data-urlencode disable_web_page_preview=true \
        "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" 2>&1 | tail -c "$MAX_LOG_BYTES")"
    rc=$?
    status="${out##*$'\n'HTTP_STATUS=}"
    body="${out%$'\n'HTTP_STATUS=*}"
    if [ "$rc" -eq 0 ] && [ "$status" = 200 ] &&
        [ "$(printf '%s' "$body" | json_value "(SELECT group_concat(type) FROM json_each(body) WHERE key='ok')")" = true ]; then
        log_safe echo "Telegram notification sent"
        return 0
    fi
    if [ "$rc" -ne 0 ]; then log_safe echo "Telegram notification failed (curl exit ${rc})"
    elif [[ "$status" =~ ^[0-9]+$ ]] && [ "$status" != 000 ]; then log_safe echo "Telegram notification failed (HTTP ${status})"
    else log_safe echo "Telegram notification failed (no HTTP response)"; fi
    [ -z "$body" ] || log_safe echo "Telegram response <redacted>"
    return 1
}

notify_rare() { local a=0 b=0; send_mail "$1" || a=$?; send_telegram "$1" || b=$?; [ "$a" -eq 0 ] && [ "$b" -eq 0 ]; }

notify_test() {
    local failed=""
    [ -n "${SMTP_TO:-}" ] || failed="SMTP_TO is not configured"
    if [ -z "$TELEGRAM_BOT_TOKEN" ]; then
        failed="${failed:+${failed}; }TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must both be configured"
    fi
    [ -z "$failed" ] || { log echo "Notification test cannot run: ${failed}"; return 2; }
    if notify_rare "Notification test"; then log echo "Notification test passed"; return 0; fi
    log echo "Notification test failed"
    return 1
}

finish_maintenance() {
    local rc=$? label="$1"
    [ -z "$RESTORE_TMP_DIR" ] || rm -rf "$RESTORE_TMP_DIR" || rc=2
    trim_logs || rc=2
    if [ "$rc" != 0 ]; then
        notify_rare "$label failed"
        heartbeat fail
        exit "$rc"
    fi
    heartbeat ok
}

# Only the caller supplies SQL. Backend data is imported as a single bounded record.
json_value() {
    head -c 65537 | sqlite3 -batch -bail :memory: 'CREATE TABLE input(body TEXT)' \
        '.mode ascii' '.import /dev/stdin input' '.mode list' \
        "SELECT $1 FROM input WHERE length(cast(body AS blob)) <= 65536 AND json_valid(body) AND (SELECT count(*) FROM input)=1"
}

restic_value() {
    timed "$QUICK_TIMEOUT" restic "$1" --json -- "$2" 2>/dev/null | json_value "$3"
}

require_restore_space() {
    local needed free
    needed="$(restic_value stats "$1" "CASE WHEN json_type(body,'$.total_size')='integer' THEN body ->> 'total_size' END")" \
        && [[ "$needed" =~ ^[1-9][0-9]{0,15}$ ]] || die "Unable to size snapshot"
    local paths=(/tmp)
    [ "$COMMAND" != restore ] || paths+=(/data)
    free="$(df -Pk "${paths[@]}" | awk 'NR==2 || (NR>2 && $4<min) {min=$4} END {print min}')" || free=
    [[ "$free" =~ ^[0-9]{1,15}$ ]] || die "Unable to read free space for restore"
    (( free * 1024 >= needed + needed / 5 + 67108864 )) || die "Not enough free space for restore"
}

resolve_snapshot() {
    local requested="$1" id
    requested="$(printf %s "$requested" | tr A-F a-f)"
    [[ "$requested" = latest || "$requested" =~ ^[0-9a-f]{8,64}$ ]] || die "Invalid snapshot reference"
    repository_access false
    id="$(restic_value snapshots "$requested" "CASE WHEN json_array_length(body)=1 THEN body -> 0 ->> 'id' END")" \
        && [[ "$id" =~ ^[0-9a-f]{64}$ ]] && [[ "$requested" = latest || "$id" = "$requested"* ]] \
        || die "Unable to resolve snapshot $requested"
    SNAPSHOT="$id"
}

run_command() {
    local show_success="$1" label="$2" timeout_seconds="$3" output rc
    shift 3
    CURRENT_STEP="$label"
    log printf '%s ' "$label"
    output="$(timed "$timeout_seconds" "$@" 2>&1 | tail -c "$MAX_LOG_BYTES")"
    rc=$?
    if [ "$rc" != 0 ]; then
        FAIL_EXIT="$rc"
        log echo "FAIL (exit $rc)"
        [ -z "$output" ] || log echo "$output"
        exit 2
    fi
    log echo OK
    [ "$show_success" != true ] || [ -z "$output" ] || log echo "$output"
}

run() { run_command false "$@"; }

sqlite_integrity_check() {
    # shellcheck disable=SC2016
    run "$1" "$QUICK_TIMEOUT" bash -c '. /entrypoint/restore.sh; check_database "$1"' sqlite "$2"
}

log_dir_size() {
    find "$LOG_DIR" -maxdepth 1 -type f ! -name backup.lock -exec wc -c {} + |
        LC_ALL=C awk '$2 != "total" {total += $1} END {print total + 0}'
}

trim_logs() {
    local file size tmp total oldest failed=0
    find "$LOG_DIR" -maxdepth 1 -type f \( -name '*.log' -o -name '*.log.tmp.*' \) -mmin +10080 ! -path "$LOG" -delete \
        || { echo "Warning: could not remove expired logs from ${LOG_DIR}" >&2; failed=1; }
    for file in "$LOG_DIR"/*.log; do [ -f "$file" ] || continue
        if ! size="$(wc -c < "$file")"; then echo "Warning: cannot enforce the per-file log cap for ${file}" >&2; failed=1; continue; fi
        if [ "$size" -gt "$MAX_LOG_BYTES" ]; then
            tmp="${file}.tmp.$$"
            if tail -c "$MAX_LOG_BYTES" "$file" > "$tmp" && mv "$tmp" "$file"; then :
            else echo "Warning: cannot enforce the per-file log cap for ${file}" >&2; rm -f "$tmp"; failed=1; fi
        fi
    done
    if ! total="$(log_dir_size)"; then echo "Warning: cannot read ${LOG_DIR}; the log directory cap was not checked" >&2; return 1; fi
    while [ "$total" -gt "$MAX_LOG_DIR_BYTES" ]; do
        oldest="$(find "$LOG_DIR" -maxdepth 1 -type f \( -name '*.log' -o -name '*.log.tmp.*' \) ! -path "$LOG" -exec ls -1tr {} + 2>/dev/null | head -n 1)"
        if [ -z "$oldest" ] || ! rm -f "$oldest" || ! total="$(log_dir_size)"; then
            echo "Warning: cannot trim ${LOG_DIR} to its byte cap" >&2; failed=1; break
        fi
    done
    if [ "$failed" -ne 0 ]; then echo "Warning: log maintenance could not enforce every retention or file-size limit in ${LOG_DIR}" >&2; return 1; fi
}

LOCK_HELD=false
lock_database() {
    local rc=0 lock="$LOG_DIR/backup.lock"
    if [ -L "$lock" ] || { [ -e "$lock" ] && [ ! -f "$lock" ]; } || ! exec 9>>"$lock"; then
        echo "Cannot create $lock" >&2
        load_status
        CURRENT_STEP="Cannot create backup lock"
        exit 2
    fi
    flock -n 9 || rc=$?
    if [ "$rc" = 1 ] && [ "${1:-}" = wait ]; then
        timeout -k 1 "$QUICK_TIMEOUT" flock 9 && rc=0 || rc=$?
    fi
    case "${1:-}:$rc" in
        *:0) LOCK_HELD=true ;;
        probe:1) ;;
        *:1|wait:143|wait:124|wait:137) echo "Repository operation already running" >&2; exit 3 ;;
        *) load_status; CURRENT_STEP="Cannot acquire backup lock"; exit 2 ;;
    esac
    load_status
}

finish_backup() {
    local rc=$? reason
    if (( rc != 0 && rc != 3 )); then
        reason="${CURRENT_STEP:-backup} (exit ${FAIL_EXIT:-$rc})"
        write_status failed "Task failed: $reason"
        send_telegram "Task Failed: $reason"
        heartbeat fail
        trim_logs
    fi
}

# The live database and operational state must never be installed from a snapshot.
RESERVED=(/data/db.sqlite3{,-journal,-shm,-wal} /data/backup.bak-{journal,shm,wal} /data/{backup-status.txt,restore-pending,restic-logs})
backup() {
    trap finish_backup EXIT
    lock_database wait
    CURRENT_STEP="Cannot record backup start state"
    write_status running "Backup started" || die "$CURRENT_STEP"
    CURRENT_STEP="Backup inputs"
    [ ! -e "$DATA/restore-pending" ] && [ ! -L "$DATA/restore-pending" ] && [ ! -L "$DATA/backup.bak" ] || die "Refusing to overwrite a pending or linked backup"
    is_regular_file "$DATA/db.sqlite3" && [ -s "$DATA/db.sqlite3" ] || die "Missing SQLite database"
    is_regular_file "$DATA/rsa_key.pem" && [ -s "$DATA/rsa_key.pem" ] || die "Missing RSA key"
    run "SQLite backup" "$QUICK_TIMEOUT" sqlite3 -readonly "$DATA/db.sqlite3" ".backup $DATA/backup.bak"
    sqlite_integrity_check "SQLite check" "$DATA/backup.bak"
    repository_access true
    local excludes=("${RESERVED[@]/#/--exclude=}" --exclude="$DATA/icon_cache" --exclude="$LOG_DIR")
    run "Data backup" "$LONG_TIMEOUT" restic backup --verbose "${excludes[@]}" "$DATA"
    run "Health check" "$LONG_TIMEOUT" restic check
    run "Snapshot prune" "$LONG_TIMEOUT" restic forget --keep-hourly 24 --keep-daily 7 --keep-weekly 4 --keep-monthly 3 --keep-yearly 3 --prune
    if ! trim_logs; then
        CURRENT_STEP="Log directory limits cannot be enforced after backup"; echo "Error: cannot enforce log limits after backup" >&2
        exit 2
    fi
    CURRENT_STEP="Cannot record backup completion state"
    LAST_SUCCESS="$(date -u +%s)" write_status ok "Backup complete" || die "$CURRENT_STEP"
    heartbeat ok
}

RESTORE_TMP_DIR=""
restore() {
    local target path
    if [ "$COMMAND" = restore ]; then
        [ -n "$1" ] && [ "${RESTORE_CONFIRM:-}" = yes ] || die "In-place restore needs a snapshot and RESTORE_CONFIRM=yes"
        lock_database
        [ ! -e "$DATA/restore-pending" ] && [ ! -L "$DATA/restore-pending" ] || die "Restore already pending"
        trap 'finish_maintenance "Restore"' EXIT
    else
        trap 'finish_maintenance "Restore drill"' EXIT
        lock_database wait
    fi
    resolve_snapshot "${1:-latest}"
    require_restore_space "$SNAPSHOT"
    RESTORE_TMP_DIR="$(mktemp -d /tmp/restic-restore.XXXXXX)" || die "Unable to create restore scratch directory"
    target="$RESTORE_TMP_DIR"
    run "Restore snapshot" "$LONG_TIMEOUT" restic restore --target "$target" -- "$SNAPSHOT"
    [ -d "$target/data" ] && [ ! -L "$target/data" ] && is_regular_file "$target/data/rsa_key.pem" \
        && [ -s "$target/data/rsa_key.pem" ] || die "Snapshot is missing expected files"
    for path in "${RESERVED[@]}"; do
        [ ! -e "$target$path" ] && [ ! -L "$target$path" ] || die "Snapshot contains reserved runtime files"
    done
    sqlite_integrity_check "Restore SQLite check" "$target/data/backup.bak"
    if [ "$COMMAND" = restore-test ]; then
        restore_test "$target"
        return
    fi
    run "Install restored data" "$LONG_TIMEOUT" cp -a "$target/data/." "$DATA/"
    touch "$DATA/restore-pending" || die "Cannot mark the restored database for startup"
    log echo "Restart the machine to apply the pending restore"
}

restore_test() {
    local target="$1" boot_log
    mv -T "$target/data/backup.bak" "$target/data/db.sqlite3" || die "Cannot stage the drill database"
    run "Restore sentinel" "$QUICK_TIMEOUT" sqlite3 "$target/data/db.sqlite3" \
        "CREATE TABLE drill_sentinel(v TEXT); INSERT INTO drill_sentinel VALUES('restore-drill');"
    printf '{"signups_allowed": false}\n' > "$target/restore-drill-config.json" || { log echo "Unable to write the restore drill config"; exit 2; }
    log echo "Restore cold boot"
    boot_log="$target/boot.log"
    if (
        cd "$target" || exit 1
        setsid env -i PATH="$PATH" HOME="$target" DATA_FOLDER="$target/data" SIGNUPS_ALLOWED=false \
            WEB_VAULT_ENABLED=false ROCKET_ADDRESS=127.0.0.1 ROCKET_PORT=18081 CONFIG_FILE="$target/restore-drill-config.json" /vaultwarden & boot_pid=$!
        trap 'stop_process_group "$boot_pid"; wait "$boot_pid" 2>/dev/null || :' EXIT
        boot_alive() { [ -r "/proc/$boot_pid/stat" ] && [ "$(awk '{print $3}' "/proc/$boot_pid/stat")" != Z ]; }
        boot_ok=0
        for _ in $(seq 1 60); do
            boot_alive || break
            if wget -T 2 -qO- http://127.0.0.1:18081/alive >/dev/null 2>&1 && sleep 1 && boot_alive; then boot_ok=1; break; fi
            sleep 0.5
        done
        [ "$boot_ok" = 1 ]
    ) 2>&1 | tail -c "$MAX_LOG_BYTES" >"$boot_log"; then
        log echo OK
    else
        log echo FAIL
        log redact "$(< "$boot_log")"
        exit 2
    fi
    [ "$(sqlite3 -readonly "$target/data/db.sqlite3" 'SELECT v FROM drill_sentinel')" = restore-drill ] \
        || die "The cold boot did not keep the restored database"
    log echo "The cold boot kept the restored database"
}

verify() {
    trap 'finish_maintenance "Repository verification"' EXIT
    lock_database wait
    repository_access false
    run "Repository data verification" "$LONG_TIMEOUT" restic check --read-data-subset="${VERIFY_SUBSET:-10%}" --retry-lock="${VERIFY_RETRY_LOCK:-10m}"
}

check_freshness() {
    lock_database probe
    local limit="${BACKUP_MAX_AGE:-7200}" now age uptime
    now="$(date -u +%s)"
    [ -z "$STATUS_MARKER_ERROR" ] || alert_failure "Backup marker: $STATUS_MARKER_ERROR"
    case "$STATUS_STATE" in
        ok) [ "$LAST_SUCCESS" -gt 0 ] || alert_failure "Backup marker is missing a valid success" ;;
        running)
            if [ "$LOCK_HELD" = true ]; then guard_failure "Backup did not finish"; fi
            if ! [[ "$UPDATED_AT" =~ ^[1-9][0-9]{0,17}$ ]] || (( now < UPDATED_AT || now - UPDATED_AT > limit || LAST_SUCCESS > now )); then
                alert_failure "Backup start time is invalid or overdue"
            fi
            log echo "Backup is still running"
            ;;
        failed) (( LAST_SUCCESS && now - LAST_SUCCESS <= limit )) || alert_failure "Backup state is failed" ;;
        unknown) [ "$LAST_SUCCESS" = 0 ] || alert_failure "Backup marker state is inconsistent" ;;
        *) alert_failure "Backup marker state is unusable" ;;
    esac
    if [ "$LAST_SUCCESS" = 0 ]; then
        uptime="$(cut -d. -f1 /proc/uptime 2>/dev/null)" || uptime=""
        [[ "$uptime" =~ ^[0-9]{1,16}$ ]] || { log echo "Cannot determine the instance age"; guard_failure "Cannot determine the instance age"; }
        [ "$uptime" -ge "$limit" ] || { log echo "No backup recorded yet and this instance is ${uptime}s old"; return 0; }
    fi
    age=$((now - LAST_SUCCESS))
    [ "$age" -ge 0 ] || { log echo "Last successful backup is stamped in the future (${age}s); the clock or ${STATUS_FILE} cannot be trusted"; guard_failure "last_success is in the future (${age}s)" "Backup marker is in the future"; }
    log echo "Last successful backup was ${age}s ago (limit ${limit}s)"
    [ "$age" -le "$limit" ] || guard_failure "No successful backup for ${age}s" "Backup stale"
}

check_disk() {
    local limit="${BACKUP_MAX_USAGE_PERCENT:-85}" used
    used="$(df -P "$DATA" | awk 'NR == 2 {sub(/%$/, "", $5); print $5}')" && [[ "$used" =~ ^[0-9]{1,3}$ ]] \
        || guard_failure "Cannot read the usage of $DATA"
    log echo "$DATA is ${used}% full (limit ${limit}%)"
    [ "$used" -lt "$limit" ] || guard_failure "Data volume is ${used}% full"
}

require_bounded_int RESTIC_LOG_MAX_BYTES "$MAX_LOG_BYTES" 8388608
require_bounded_int RESTIC_LOG_DIR_MAX_BYTES "$MAX_LOG_DIR_BYTES" 67108864
require_bounded_int RESTIC_QUICK_TIMEOUT "$QUICK_TIMEOUT" 3600
require_bounded_int RESTIC_LONG_TIMEOUT "$LONG_TIMEOUT" 86400
require_bounded_int BACKUP_MAX_AGE "${BACKUP_MAX_AGE:-7200}" 31536000
require_bounded_int BACKUP_MAX_USAGE_PERCENT "${BACKUP_MAX_USAGE_PERCENT:-85}" 100
audit_addresses || exit $?
[ "$MAX_LOG_BYTES" -le "$MAX_LOG_DIR_BYTES" ] || { echo "Error: RESTIC_LOG_MAX_BYTES must not exceed RESTIC_LOG_DIR_MAX_BYTES, got '${MAX_LOG_BYTES}' greater than '${MAX_LOG_DIR_BYTES}'" >&2; exit 2; }
if [ -n "$TELEGRAM_BOT_TOKEN" ] || [ -n "$TELEGRAM_CHAT_ID" ]; then
    [ -n "$TELEGRAM_BOT_TOKEN" ] && [ -n "$TELEGRAM_CHAT_ID" ] \
        || { echo "Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set together" >&2; exit 2; }
    [[ "$TELEGRAM_BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "Error: TELEGRAM_BOT_TOKEN has an invalid format" >&2; exit 2; }
    [[ "$TELEGRAM_CHAT_ID" =~ ^(@[A-Za-z0-9_]+|-?[0-9]+)$ ]] || { echo "Error: TELEGRAM_CHAT_ID has an invalid format" >&2; exit 2; }
fi

valid_log_directory "$LOG_DIR" || { echo "Error: RESTIC_LOG_DIR must be a dedicated directory" >&2; exit 2; }
mkdir -p "$LOG_DIR" 2>/dev/null || :
trim_logs || { echo "Error: cannot enforce log limits; refusing to create a new log" >&2; guard_failure "Log directory limits cannot be enforced"; }
if [ "$COMMAND" != backup ]; then
    trap 'trim_logs || exit 2' EXIT
    ( : >> "$LOG" ) || { echo "Error: cannot create ${LOG}" >&2; exit 2; }
fi

case "$COMMAND" in
    backup|restore|restore-test|snapshots|verify)
        if [ -z "${RESTIC_PASSWORD:-}" ]; then
            echo "Error: RESTIC_PASSWORD not set" >&2
            [ "$COMMAND" != backup ] || guard_failure "RESTIC_PASSWORD not set"
            heartbeat fail
            exit 1
        fi ;;
esac

case "$COMMAND" in
    backup) backup ;;
    check-freshness) check_freshness ;;
    check-disk) check_disk ;;
    notify-test) notify_test ;;
    restore|restore-test) restore "${2:-}" ;;
    snapshots) repository_access false; run_command true "Snapshot list" "$QUICK_TIMEOUT" restic snapshots ;;
    verify) verify ;;
    *) echo "Usage: $0 {backup|check-freshness|check-disk|notify-test|restore <id>|restore-test [id]|snapshots|verify}"; exit 1 ;;
esac
