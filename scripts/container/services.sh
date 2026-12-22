#!/bin/bash
# Container runtime service supervisor.
set -euo pipefail

if (( EUID == 0 )); then
    echo "services.sh must run as the unprivileged service user" >&2
    exit 2
fi

delay="${SUPERVISE_RESTART_DELAY:-5}"
if [[ ! $delay =~ ^(0|[1-9][0-9]*)(\.[0-9]+)?$ || ! $delay =~ [1-9] ]]; then
    echo "SUPERVISE_RESTART_DELAY must be a positive number, got '${delay}'" >&2
    exit 2
fi

# Only service group leaders have start times. Other children are restart timers.
declare -A service=() started=() crashes=()

read_uptime() {
    local seconds
    read -r seconds _ < /proc/uptime
    uptime_cs=$((10#${seconds/./}))
}

supervise() {
    read_uptime
    case "$1" in
        vaultwarden) setsid /vaultwarden & ;;
        caddy) setsid caddy run --config /Caddyfile & ;;
        crontab) setsid supercronic /crontab & ;;
    esac
    service[$!]=$1
    started[$!]=$uptime_cs
}

stop_groups() {
    local pid tick
    local -a targets=()
    for pid; do
        # Timers and children still entering setsid need a direct signal.
        kill -TERM -- "-$pid" 2>/dev/null || kill -TERM "$pid" 2>/dev/null || :
        targets+=("-$pid" "$pid")
    done
    # Share one grace period across all groups, then confirm they are gone.
    for ((tick=0; tick<20; tick++)); do
        kill -0 -- "${targets[@]}" 2>/dev/null || return 0
        if (( tick == 10 )); then
            kill -KILL -- "${targets[@]}" 2>/dev/null || :
        fi
        sleep 0.1
    done
    echo "Service cleanup timed out" >&2
    return 1
}

shutdown() {
    trap '' INT TERM
    # TERM can arrive between launching a child and recording its PID.
    if [[ -n ${!:-} ]]; then service[$!]=stopping; fi
    stop_groups "${!service[@]}"
}

trap shutdown EXIT
trap 'exit 0' INT TERM
supervise vaultwarden
supervise caddy
supervise crontab

while :; do
    status=0
    wait -n -p pid || status=$?
    name=${service[$pid]}
    if [[ $name == vaultwarden ]]; then exit "$status"; fi

    if [[ -z ${started[$pid]:-} ]]; then
        unset 'service[$pid]'
        (( status == 0 )) || exit "$status"
        supervise "$name"
        continue
    fi

    read_uptime
    if (( uptime_cs - started[$pid] >= 60 * 100 )); then
        crashes[$name]=0
    elif (( ++crashes[$name] >= 5 )); then
        echo "[$name] 5 consecutive exits under 60s, stopping container (last status $status)" >&2
        exit 1
    fi
    stop_groups "$pid"
    unset 'service[$pid]' 'started[$pid]'
    echo "[$name] exited with status $status, restarting in ${delay}s" >&2
    sleep "$delay" &
    service[$!]=$name
done
