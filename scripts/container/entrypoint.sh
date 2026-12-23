#!/bin/bash
# Container runtime entrypoint.
# shellcheck disable=SC1091
set -euo pipefail

. /entrypoint/filesystem.sh
. /entrypoint/config.sh
. /entrypoint/restore.sh
. /entrypoint/smtp.sh

audit_addresses
prepare_filesystem
if [ -L /data/restore-pending ]; then
    echo 'Refusing a linked restore marker' >&2
    exit 1
fi
if [ -d /data/restore-pending ] || [ -d /data/restore-staging ]; then
    su-exec vaultwarden:vaultwarden bash -eu -c '
        . /entrypoint/config.sh
        . /entrypoint/restore.sh
        if [ -d /data/restore-pending ]; then apply_staged_restore; fi
        cleanup_staging'
fi
if [ -f /data/restore-pending ]; then apply_pending_restore; fi
harden_config_json
configure_smtp

if [ "$#" -eq 0 ]; then
    exec su-exec vaultwarden:vaultwarden tini -g -- /services.sh
fi
exec su-exec vaultwarden:vaultwarden "$@"
