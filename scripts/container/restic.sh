#!/bin/bash
# shellcheck disable=SC1090
set -uo pipefail
modules=/entrypoint
[ -d "$modules" ] || modules="$(dirname "$0")/entrypoint"
for module in "$modules"/{config,restore}.sh; do . "$module" || exit 2; done

COMMAND="${1:-}"
if [ "$(id -u)" = 0 ] && command -v su-exec >/dev/null 2>&1; then
    exec su-exec vaultwarden:vaultwarden "$0" "$@"
fi

umask 077
APP_NAME="${FLY_APP_NAME:-Vaultwarden}" DATA=/data
LOCK_DIR=/data/restic-logs
LOG_DIR="${RESTIC_LOG_DIR:-$LOCK_DIR}"
LOG="$LOG_DIR/$(date +%Y%m%d_%H%M%S)_$$.log"
STATUS_FILE=/data/backup-status.txt
MAX_STATUS_BYTES=4096
MAX_LOG_BYTES="${RESTIC_LOG_MAX_BYTES:-262144}"
MAX_LOG_DIR_BYTES="${RESTIC_LOG_DIR_MAX_BYTES:-10485760}"
QUICK_TIMEOUT="${RESTIC_QUICK_TIMEOUT:-60}"
LONG_TIMEOUT="${RESTIC_LONG_TIMEOUT:-1800}"
TELEGRAM_BOT_TOKEN="${TELEGRAM_BOT_TOKEN:-}"
TELEGRAM_CHAT_ID="${TELEGRAM_CHAT_ID:-}"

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

write_log_entry() {
    local body="$1" tmp
    tmp="$(mktemp "${LOG}.tmp.XXXXXX")" || return 1
    { [ ! -s "$LOG" ] || tail -c "$MAX_LOG_BYTES" "$LOG" || exit 1; printf '%s\n' "$body"; } |
        tail -c "$MAX_LOG_BYTES" > "$tmp" && mv -f "$tmp" "$LOG" && printf '%s\n' "$body" && return 0
    rm -f "$tmp"
    echo "Error: cannot write bounded output to ${LOG}" >&2
    return 1
}

log() {
    local body="$1" value LC_ALL=C
    for value in "${SENSITIVE_VALUES[@]}"; do body="${body//"$value"/<redacted>}"; done
    if [[ "$body" =~ [[:xdigit:]]{8}[[:space:]] ]]; then
        body="$(sed -E '/^[[:space:]]*[0-9a-fA-F]{8}[[:space:]]/ s/([[:space:]])[0-9a-fA-F]{12,}([[:space:]]|$)/\1[redacted-fly-machine-host]\2/g' <<< "$body")" || exit 2
    fi
    if (( ${#body} > MAX_LOG_BYTES )); then
        body="$(printf '%s' "$body" | tail -c "$MAX_LOG_BYTES")" || exit 2
    fi
    [ -z "$body" ] || write_log_entry "$body" || exit 2
}

log_safe() { [ -z "$LOG" ] || ( log "$@" && enforce_log_budget ) || echo "Warning: cannot maintain notification log" >&2; }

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
    curl -fsS -m 10 --retry 3 "${HEALTHCHECK_URL}${1:-}" >/dev/null 2>&1 || log_safe "Heartbeat ping failed"
}

die() { log "$1"; exit 2; }
alert_failure() { send_telegram "$1" || :; heartbeat /fail; exit 2; }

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

timed() (
    exec 9>&-
    setsid timeout -k 30 "$@" & pid=$!
    wait "$pid"; rc=$?
    stop_process_group "$pid"
    exit "$rc"
)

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
        log "Repository access FAIL (exit $rc)"
        [ -z "$out" ] || log "$out"
        exit 2
    fi
    run "Clear stale repository locks" "$QUICK_TIMEOUT" restic unlock
    run "Repository access" "$QUICK_TIMEOUT" restic cat config
}

send_telegram() {
    [ -z "$TELEGRAM_BOT_TOKEN" ] && return 0
    local out rc=0 status body
    out="$(curl -qs --fail -m 10 --retry 2 --retry-max-time 20 --max-filesize 65536 -w '\nHTTP_STATUS=%{http_code}' \
        --data-urlencode "chat_id=${TELEGRAM_CHAT_ID}" --data-urlencode "text=[$APP_NAME] $1" \
        --data-urlencode disable_web_page_preview=true "https://api.telegram.org/bot${TELEGRAM_BOT_TOKEN}/sendMessage" 2>/dev/null |
        tail -c "$((65536 + 16 + 2))" | LC_ALL=C tr '\000\036\037' '\001')" || rc=$?
    status="${out##*$'\n'HTTP_STATUS=}"
    body="${out%$'\n'HTTP_STATUS=*}"
    if [[ $rc == 0 && $status == 200 ]] &&
        printf '%s' "$body" | json_value "(SELECT group_concat(type) FROM json_each(body) WHERE key='ok')" | grep -qx true; then
        log_safe "Telegram notification sent"
        return 0
    elif (( rc )) && ! [[ $rc == 22 && $status =~ ^[45][0-9]{2}$ ]]; then log_safe "Telegram notification failed (curl exit $rc)"
    elif [[ $status =~ ^[1-5][0-9]{2}$ ]]; then log_safe "Telegram notification failed (HTTP $status)"
    else log_safe "Telegram notification failed (no HTTP response)"; fi
    [ -z "$body" ] || log_safe "Telegram response <redacted>"
    return 1
}

notify_rare() {
    local error="" rc=0
    if [[ -z ${SMTP_TO:-} ]]; then error="SMTP_TO is not configured"
    elif [[ -z ${SMTP_HOST:-} ]]; then error="SMTP_HOST is not configured"
    elif [[ $SMTP_TO$APP_NAME == *[[:cntrl:]]* ]]; then error="Invalid mail header"
    fi
    if [[ $COMMAND == notify-test ]]; then
        [[ -n $TELEGRAM_BOT_TOKEN ]] || error="${error:+$error; }TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must both be configured"
        [[ -z $error ]] || die "Notification test cannot run: $error"
    elif [[ -n $error && -n ${SMTP_TO:-} ]]; then log_safe "$error"
    fi
    if [[ -z $error ]]; then
        {
            printf 'To: %s\nSubject: [%s] %s\nContent-Type: text/plain; charset=UTF-8\n\n%s\n' "$SMTP_TO" "$APP_NAME" "$1" "$1" &&
                cat "$LOG"
        } 2>/dev/null | timeout -k 5 45 msmtp -t >/dev/null 2>&1 || rc=$?
        if (( rc )); then log_safe "Alert email failed (exit $rc)"
        else log_safe "Alert email sent"; fi
    fi
    send_telegram "$1" || rc=1
    return "$rc"
}

finish_maintenance() {
    local rc=$? label="$1"
    [ -z "$RESTORE_TMP_DIR" ] || rm -rf "$RESTORE_TMP_DIR" || rc=2
    trim_logs || rc=2
    if [ "$rc" != 0 ]; then
        notify_rare "$label failed"
        heartbeat /fail
        exit "$rc"
    fi
    heartbeat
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
    local needed free path=/tmp
    needed="$(restic_value stats "$1" "CASE WHEN json_type(body,'$.total_size')='integer' THEN body ->> 'total_size' END")" \
        || needed=
    [[ "$needed" =~ ^[1-9][0-9]{0,15}$ ]] || die "Unable to size snapshot"
    [ "$COMMAND" != restore ] || path=/data
    free="$(df -Pk "$path" | awk 'NR==2 {print $4}')" || free=
    [[ "$free" =~ ^[0-9]{1,15}$ ]] || die "Unable to read free space for restore"
    (( free * 1024 >= needed + needed / 5 + 67108864 )) || die "Not enough free space for restore"
}

resolve_snapshot() {
    local requested="$1" id
    requested="$(printf %s "$requested" | tr A-F a-f)"
    [[ "$requested" = latest || "$requested" =~ ^[0-9a-f]{8,64}$ ]] || die "Invalid snapshot reference"
    repository_access false
    id="$(restic_value snapshots "$requested" "CASE WHEN json_array_length(body)=1 THEN body -> 0 ->> 'id' END")" \
        || id=
    [[ "$id" =~ ^[0-9a-f]{64}$ && ( "$requested" = latest || "$id" = "$requested"* ) ]] \
        || die "Unable to resolve snapshot $requested"
    SNAPSHOT="$id"
}

run_command() {
    local show_success="$1" output rc
    CURRENT_STEP="$2"
    log "$CURRENT_STEP"
    output="$(timed "${@:3}" 2>&1 | tail -c "$MAX_LOG_BYTES")"
    rc=$?
    if [ "$rc" != 0 ]; then
        FAIL_EXIT="$rc"
        log "FAIL (exit $rc)"
        [ -z "$output" ] || log "$output"
        exit 2
    fi
    log OK
    [ "$show_success" != true ] || [ -z "$output" ] || log "$output"
}

run() { run_command false "$@"; }

sqlite_integrity_check() {
    # shellcheck disable=SC2016
    run "$1" "$QUICK_TIMEOUT" bash -c '. /entrypoint/restore.sh; check_database "$1"' sqlite "$2"
}

trim_logs() {
    local file tmp
    find "$LOG_DIR" -maxdepth 1 -type f \( -name '*.log' -o -name '*.log.tmp.*' \) -mmin +10080 ! -path "$LOG" -exec rm {} + \
        || { echo "Warning: could not remove expired logs from $LOG_DIR" >&2; return 1; }
    find "$LOG_DIR" -maxdepth 1 -type f -name '*.log' -size "+${MAX_LOG_BYTES}c" -print0 |
    while IFS= read -r -d '' file; do
        [[ ! -L "$file" && -f "$file" ]] || return 1
        tmp="$(mktemp "$file.tmp.XXXXXX")" || return 1
        if ! tail -c "$MAX_LOG_BYTES" "$file" > "$tmp" || ! mv "$tmp" "$file"; then rm -f "$tmp"; return 1; fi
    done || { echo "Warning: cannot enforce the per-file log cap" >&2; return 1; }
    enforce_log_budget
}

enforce_log_budget() {
    local total oldest file size=(-c %s)
    [[ $OSTYPE != darwin* ]] || size=(-f %z)
    while :; do
        total="$(find "$LOG_DIR" -maxdepth 1 -type f -exec stat "${size[@]}" {} + |
            LC_ALL=C awk '{total += $1} END {printf "%.0f\n", total}')" || return 1
        [[ $total =~ ^[0-9]{1,18}$ ]] || return 1
        # Compare paths directly. Line-oriented output cannot represent every filename.
        oldest=
        for file in "$LOG_DIR"/{*,.*}; do
            [[ ! -L "$file" && -f "$file" ]] || continue
            [[ -r "$file" ]] || { echo "Warning: cannot enforce the per-file log cap" >&2; return 1; }
            [[ "$file" != "$LOG" && ( ${file##*/} == *.log || ${file##*/} == *.log.tmp.* ) ]] || continue
            if [[ ! $oldest || "$file" -ot "$oldest" ]]; then oldest=$file; fi
        done
        [ "$total" -le "$MAX_LOG_DIR_BYTES" ] && return 0
        if [[ ! $oldest ]] || ! rm "$oldest" || [[ -e "$oldest" ]]; then return 1; fi
    done
}

LOCK_HELD=false
lock_database() {
    # All commands share the same lock even when they write logs elsewhere.
    local rc=0 lock="$LOCK_DIR/backup.lock"
    if [[ -L "$LOCK_DIR" || -L "$lock" || ( -e "$lock" && ! -f "$lock" ) ]] || ! exec 9>>"$lock"; then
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
        heartbeat /fail
        trim_logs
    fi
}

backup() {
    trap finish_backup EXIT
    lock_database wait
    CURRENT_STEP="Cannot record backup start state"
    write_status running "Backup started" || die "$CURRENT_STEP"
    CURRENT_STEP="Backup inputs"
    [[ ! -e "$DATA/restore-pending" && ! -L "$DATA/restore-pending" && ! -L "$DATA/backup.bak" ]] || die "Refusing to overwrite a pending or linked backup"
    is_regular_file "$DATA/db.sqlite3" || die "Missing SQLite database"
    check_rsa_key "$DATA/rsa_key.pem" || die "Missing or invalid RSA key"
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
    heartbeat
}

RESTORE_TMP_DIR=""
restore() {
    if [ "$COMMAND" = restore ]; then
        [[ -n "$1" && "${RESTORE_CONFIRM:-}" = yes ]] || die "In-place restore needs a snapshot and RESTORE_CONFIRM=yes"
        lock_database
        [[ ! -e "$DATA/restore-pending" && ! -L "$DATA/restore-pending" ]] || die "Restore already pending"
        trap 'finish_maintenance "Restore"' EXIT
    else
        trap 'finish_maintenance "Restore drill"' EXIT
        lock_database wait
    fi
    resolve_snapshot "${1:-latest}"
    require_restore_space "$SNAPSHOT"
    if [ "$COMMAND" = restore ]; then
        mkdir /data/restore-staging || die "Cannot reserve restore staging directory"
        RESTORE_TMP_DIR=/data/restore-staging
        mkdir "$RESTORE_TMP_DIR/.managed" || die "Cannot mark restore staging directory"
    else
        RESTORE_TMP_DIR="$(mktemp -d /tmp/restic-restore.XXXXXX)" || die "Cannot stage restore drill"
    fi
    run "Restore snapshot" "$LONG_TIMEOUT" restic restore --target "$RESTORE_TMP_DIR" -- "$SNAPSHOT"
    check_snapshot_paths "$RESTORE_TMP_DIR" || die "Missing or reserved snapshot paths"
    check_rsa_key "$RESTORE_TMP_DIR/data/rsa_key.pem" || die "Missing or invalid snapshot RSA key"
    sqlite_integrity_check "Restore SQLite check" "$RESTORE_TMP_DIR/data/backup.bak"
    mv -T "$RESTORE_TMP_DIR/data/backup.bak" "$RESTORE_TMP_DIR/data/db.sqlite3" || die "Cannot stage database"
    if [ "$COMMAND" = restore-test ]; then
        restore_test "$RESTORE_TMP_DIR"
        return
    fi
    publish_restore "$RESTORE_TMP_DIR" || die "Cannot publish pending restore"
    RESTORE_TMP_DIR=""
    sync -f /data || die "Restore pending but synchronization failed. Check the volume before restarting"
    log "Restart the machine to apply the pending restore"
}

restore_test() {
    local target="$1" boot_log
    run "Restore sentinel" "$QUICK_TIMEOUT" sqlite3 "$target/data/db.sqlite3" \
        "CREATE TABLE drill_sentinel(v TEXT); INSERT INTO drill_sentinel VALUES('restore-drill');"
    printf '{"signups_allowed": false}\n' > "$target/restore-drill-config.json" || die "Unable to write the restore drill config"
    log "Restore cold boot"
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
        log OK
    else
        log FAIL
        log "$(< "$boot_log")"
        exit 2
    fi
    [ "$(sqlite3 -readonly "$target/data/db.sqlite3" 'SELECT v FROM drill_sentinel')" = restore-drill ] \
        || die "The cold boot did not keep the restored database"
    log "The cold boot kept the restored database"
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
            log "Backup is still running"
            ;;
        failed) (( LAST_SUCCESS && now - LAST_SUCCESS <= limit )) || alert_failure "Backup state is failed" ;;
        unknown) [ "$LAST_SUCCESS" = 0 ] || alert_failure "Backup marker state is inconsistent" ;;
        *) alert_failure "Backup marker state is unusable" ;;
    esac
    if [ "$LAST_SUCCESS" = 0 ]; then
        uptime="$(cut -d. -f1 /proc/uptime 2>/dev/null)" || uptime=""
        [[ "$uptime" =~ ^[0-9]{1,16}$ ]] || { log "Cannot determine the instance age"; guard_failure "Cannot determine the instance age"; }
        [ "$uptime" -ge "$limit" ] || { log "No backup recorded yet and this instance is ${uptime}s old"; return 0; }
    fi
    age=$((now - LAST_SUCCESS))
    [ "$age" -ge 0 ] || { log "Last successful backup is stamped in the future (${age}s); the clock or ${STATUS_FILE} cannot be trusted"; guard_failure "last_success is in the future (${age}s)" "Backup marker is in the future"; }
    log "Last successful backup was ${age}s ago (limit ${limit}s)"
    [ "$age" -le "$limit" ] || guard_failure "No successful backup for ${age}s" "Backup stale"
}

check_disk() {
    local limit="${BACKUP_MAX_USAGE_PERCENT:-85}" used
    used="$(df -P "$DATA" | awk 'NR == 2 {sub(/%$/, "", $5); print $5}')" || used=
    [[ "$used" =~ ^[0-9]{1,3}$ ]] || guard_failure "Cannot read the usage of $DATA"
    log "$DATA is ${used}% full (limit ${limit}%)"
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
    [[ -n "$TELEGRAM_BOT_TOKEN" && -n "$TELEGRAM_CHAT_ID" ]] \
        || { echo "Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set together" >&2; exit 2; }
    [[ "$TELEGRAM_BOT_TOKEN" =~ ^[0-9]+:[A-Za-z0-9_-]+$ ]] || { echo "Error: TELEGRAM_BOT_TOKEN has an invalid format" >&2; exit 2; }
    [[ "$TELEGRAM_CHAT_ID" =~ ^(@[A-Za-z0-9_]+|-?[0-9]+)$ ]] || { echo "Error: TELEGRAM_CHAT_ID has an invalid format" >&2; exit 2; }
fi

valid_log_directory "$LOG_DIR" || { echo "Error: RESTIC_LOG_DIR must be a dedicated directory" >&2; exit 2; }
mkdir -p "$LOG_DIR" 2>/dev/null || :
trim_logs || { echo "Error: cannot enforce log limits; refusing to create a new log" >&2; LOG="" guard_failure "Log directory limits cannot be enforced"; }
if [ "$COMMAND" != backup ]; then
    trap 'enforce_log_budget || exit 2' EXIT
    ( : >> "$LOG" ) || { echo "Error: cannot create ${LOG}" >&2; exit 2; }
fi

case "$COMMAND" in
    backup|restore|restore-test|snapshots|verify)
        if [ -z "${RESTIC_PASSWORD:-}" ]; then
            echo "Error: RESTIC_PASSWORD not set" >&2
            [ "$COMMAND" != backup ] || guard_failure "RESTIC_PASSWORD not set"
            heartbeat /fail
            exit 1
        fi ;;
esac

case "$COMMAND" in
    backup) backup ;;
    check-freshness) check_freshness ;;
    check-disk) check_disk ;;
    notify-test)
        notify_rare "Notification test" || { log "Notification test failed"; exit 1; }
        log "Notification test passed" ;;
    restore|restore-test) restore "${2:-}" ;;
    snapshots|verify)
        [ "$COMMAND" != verify ] || trap 'finish_maintenance "Repository verification"' EXIT
        lock_database wait
        repository_access false
        if [ "$COMMAND" = snapshots ]; then
            run_command true "Snapshot list" "$QUICK_TIMEOUT" restic snapshots
        else
            run "Repository data verification" "$LONG_TIMEOUT" restic check --read-data-subset="${VERIFY_SUBSET:-10%}" --retry-lock="${VERIFY_RETRY_LOCK:-10m}"
        fi ;;
    *) echo "Usage: $0 {backup|check-freshness|check-disk|notify-test|restore <id>|restore-test [id]|snapshots|verify}"; exit 1 ;;
esac
