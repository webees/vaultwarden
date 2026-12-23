#!/bin/bash
# Container runtime pending-restore handling.

# Never publish live SQLite files or operational state from a snapshot.
SIDECARS=(/data/db.sqlite3-{journal,shm,wal})
RESERVED=(/data/db.sqlite3 "${SIDECARS[@]}" /data/backup.bak-{journal,shm,wal}
          /data/{backup-status.txt,restore-pending,restore-staging,restic-logs})

database_paths_safe() {
    local path
    [[ ! -L /data/db.sqlite3 && ( ! -e /data/db.sqlite3 || -f /data/db.sqlite3 ) ]] || return 1
    for path in "${SIDECARS[@]}"; do
        [[ ! -e "$path" || -L "$path" || -f "$path" ]] || return 1
    done
}

check_snapshot_paths() {
    local path
    [[ -d "$1/data" && ! -L "$1/data" ]] || return 1
    for path in "${RESERVED[@]}"; do
        [[ ! -e "$1$path" && ! -L "$1$path" ]] || return 1
    done
    config_overrides "$1/data" >/dev/null
}

is_regular_file() { [[ ! -L "$1" && -f "$1" && -s "$1" ]]; }

check_rsa_key() {
    local result
    is_regular_file "$1" || return 1
    result="$(timeout -k 5 15 openssl rsa -in "$1" -inform PEM -passin pass: -noout -check 9>&- 2>/dev/null)" || return 1
    [ "$result" = 'RSA key ok' ]
}

# A valid empty SQLite file still cannot restore a vault.
check_database() {
    local result limit="${RESTIC_QUICK_TIMEOUT:-60}"
    is_regular_file "$1" || return 1
    [[ "$limit" =~ ^[1-9][0-9]{0,3}$ && "$limit" -le 3600 ]] || return 1
    # The SQLite CLI's -readonly mode skips CHECK constraints in the pinned image.
    result="$(timeout -k 5 "$limit" sqlite3 -bail "file:$1?mode=rw" 9>&- "
        PRAGMA query_only=ON;
        PRAGMA integrity_check(1);
        SELECT 'missing Vaultwarden tables' WHERE
          (SELECT count(*) FROM sqlite_schema WHERE type='table' AND name IN ('users','__diesel_schema_migrations')) <> 2;
    ")" || return 1
    [ "$result" = ok ] || { printf '%s\n' "$result" >&2; return 1; }
}

# The same-volume rename publishes the complete snapshot in one step.
publish_restore() {
    local stage="$1"
    mkdir "$stage/saved" "$stage/moving" && sync -f "$stage" &&
        mv -T "$stage" /data/restore-pending
}

# An interrupted download or a committed swap can leave the same scratch directory.
cleanup_staging() {
    local stage=/data/restore-staging
    [[ -d "$stage" && ! -L "$stage" ]] || return 0
    if [[ -d "$stage/.managed" && ! -L "$stage/.managed" ]]; then
        rm -rf "$stage"/{data,moving,saved} && rmdir "$stage/.managed" || return 1
    fi
    rmdir --ignore-fail-on-non-empty "$stage"
}

# Every incoming name is recorded before the move, including newly added files.
# Undo is itself restartable, even after a crash during rollback.
undo_restore() {
    local path name
    for path in moving/*; do
        name="${path##*/}"
        if [[ ! -e "data/$name" && ! -L "data/$name" ]]; then
            mv -T "/data/$name" "data/$name" || return 1
        fi
        rm "$path" || return 1
    done
    for path in saved/*; do
        mv -T "$path" "/data/${path##*/}" || return 1
    done
}

install_restore() {
    local path name
    for path in "${SIDECARS[@]}" data/*; do
        name="${path##*/}"
        if [[ -e "/data/$name" || -L "/data/$name" ]]; then
            mv -T "/data/$name" "saved/$name" || return 1
        fi
        if [[ "$path" = data/* ]]; then
            : >"moving/$name" && mv -T "$path" "/data/$name" || return 1
        fi
    done
    sync -f . && mv -T /data/restore-pending /data/restore-staging
}

apply_staged_restore() (
    shopt -s dotglob nullglob
    cd /data/restore-pending || exit 1
    local path
    for path in data saved moving .managed; do [[ -d "$path" && ! -L "$path" ]] || exit 1; done
    undo_restore || exit 1
    database_paths_safe || exit 1
    check_database data/db.sqlite3 && check_rsa_key data/rsa_key.pem || exit 1
    config_overrides data >/dev/null || exit 1
    if ! install_restore; then
        echo 'Restore interrupted. Rolling back before startup.' >&2
        undo_restore || echo 'Rollback interrupted. Retry on next start.' >&2
        exit 1
    fi
    sync -f .
)

# Compatibility with the database-only marker written by previous images.
apply_pending_restore() {
    local new=/data/db.sqlite3.new backup=/data/backup.bak
    if [ -L "$backup" ]; then
        echo "refusing symlinked /data/backup.bak; leaving the database alone" >&2
        return 0
    fi
    if [ ! -f "$backup" ]; then
        echo "restore-pending is set but /data/backup.bak is missing; leaving the database alone" >&2
        return 0
    fi
    if ! check_database "$backup" 2>/dev/null; then
        echo "restore-pending is set but /data/backup.bak is not a readable database; leaving the database alone" >&2
        return 0
    fi
    if ! database_paths_safe; then
        echo "Unsafe database or sidecar path; leaving the database alone" >&2
        return 0
    fi
    if ! rm -rf -- "$new"; then
        echo "could not clear the reserved restore scratch path; leaving the database alone" >&2
        return 0
    fi
    if ! cp "$backup" "$new"; then
        echo "could not copy /data/backup.bak into place; leaving the database alone" >&2
        rm -f "$new"
        return 0
    fi
    if ! chown vaultwarden:vaultwarden "$new"; then
        echo "could not take ownership of the restored database; leaving the database alone" >&2
        rm -f "$new"
        return 0
    fi
    if ! mv -f "$new" /data/db.sqlite3; then
        echo "could not replace /data/db.sqlite3; leaving the database alone" >&2
        rm -f "$new"
        return 0
    fi
    rm -f "${SIDECARS[@]}"
    rm -f /data/restore-pending
    echo "Applied the pending restore: /data/backup.bak is now the live database" >&2
}
