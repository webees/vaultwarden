#!/usr/bin/env bash
# Deploy or audit an exact image, or run a fixed operation over Fly SSH.
set -euo pipefail

: "${FLY_APP:?FLY_APP must hold the Fly app name}"
: "${OPERATION:?OPERATION must name a production operation}"
if [[ -z ${FLY_LOG_REDACT:-} ]]; then
  FLY_LOG_REDACT='s/fdaa:[0-9a-fA-F:]+/[redacted-fly-private-ipv6]/g
s/([Uu]pdating[[:space:]]+)[0-9a-fA-F]{12,}([[:space:]]+\[[^]]+\])/\1[redacted-fly-machine-id]\2/g
s/(([Mm]achine[[:space:]]+[Ii][Dd][[:space:]]*:[[:space:]]*|[Mm]achine[[:space:]]+[Cc]onfig[[:space:]]+for[[:space:]]+|[Ll]ease[[:space:]]+for[[:space:]]+|[Mm]achine[[:space:]]+)(img_)?)[[:alnum:]_-]{12,}/\1[redacted-fly-machine-id]/g
/[Mm]achine/ s/("(id|[Mm]achine[Ii][Dd])"[[:space:]]*:[[:space:]]*")[^"]+/\1[redacted-fly-machine-id]/g
s/(([Ii]mage[[:space:]]+[Ii][Dd][[:space:]]*:[[:space:]]*|[Ii]mage[[:space:]]+)(img_)?)[[:alnum:]_-]{12,}/\1[redacted-fly-image-id]/g
s/(img|app|vol|org|mach)_[[:alnum:]_-]+/[redacted-fly-id]/g
/^[[:space:]]*[0-9a-fA-F]{8}[[:space:]]/ s/([[:space:]])[0-9a-fA-F]{12,}([[:space:]]|$)/\1[redacted-fly-machine-host]\2/g'
fi

max_attempts="${FLY_OPERATION_MAX_ATTEMPTS:-3}"
budget_seconds="${FLY_OPERATION_BUDGET_SECONDS:-2400}"
retry_delay_seconds="${FLY_OPERATION_RETRY_DELAY_SECONDS:-10}"

[[ "$max_attempts" =~ ^[1-9][0-9]{0,8}$ ]] || {
  echo "::error::FLY_OPERATION_MAX_ATTEMPTS must be a positive integer" >&2
  exit 2
}
[[ "$budget_seconds" =~ ^[1-9][0-9]{0,8}$ ]] || {
  echo "::error::FLY_OPERATION_BUDGET_SECONDS must be a positive integer" >&2
  exit 2
}
[[ "$retry_delay_seconds" =~ ^(0|[1-9][0-9]{0,8})$ ]] || {
  echo "::error::FLY_OPERATION_RETRY_DELAY_SECONDS must be a non-negative integer" >&2
  exit 2
}

timeout_cmd=$(command -v timeout || command -v gtimeout) || {
  echo "::error::Fly operations require timeout or gtimeout" >&2
  exit 2
}
if ! "$timeout_cmd" -k 2 5 sed -E -e "$FLY_LOG_REDACT" </dev/null >/dev/null 2>&1; then
  echo "::error::cannot validate FLY_LOG_REDACT with bounded sed" >&2
  exit 2
fi

# Keep JSON intact on stdout. Only diagnostics go through the log filter.
fly_json() {
  local remaining=$((deadline - SECONDS))
  (( remaining > 0 )) || return 124
  if (( remaining > 60 )); then remaining=60; fi
  { "$timeout_cmd" -k 2 "$remaining" flyctl "$1" --app "$FLY_APP" --json 2>&1 >&3 |
    sed -E -e "$FLY_LOG_REDACT" >&2; } 3>&1
}

production_ready() {
  fly_json releases | jq -se --arg image "$EXPECTED_IMAGE" '
    length == 1 and (.[0] |
      type == "array" and length > 0
      and all(.[]; .InProgress == false and (.Version | type == "number" and . >= 0 and floor == .))
      and (unique_by(.Version) | length) == length
      and (max_by(.Version) |
        (.Status | ascii_downcase) == "complete" and .ImageRef == $image))
  ' >/dev/null 2>&1 || return 1
  fly_json status | jq -se --arg repo "$repository" --arg digest "$digest" '
    def populated: type == "array" and length > 0;
    def healthy:
      populated and (map(select(.name == "health")) | length == 1)
      and all(.[]; (.name | type == "string" and test("[^[:space:][:cntrl:]]"))
                  and (.status | ascii_downcase) == "passing");
    length == 1 and (.[0] |
      (.Status | ascii_downcase) == "deployed"
      and (.Machines | populated)
      and all(.Machines[];
        (.state | ascii_downcase) == "started" and (.host_status | ascii_downcase) == "ok"
        and .image_ref.registry == "ghcr.io" and .image_ref.repository == $repo
        and .image_ref.digest == $digest
        and (.checks | healthy)))
  ' >/dev/null 2>&1
}

case "$OPERATION" in
  deploy|verify-production)
    [[ "${EXPECTED_IMAGE:-}" =~ ^ghcr[.]io/([a-zA-Z0-9_.-]+/[a-zA-Z0-9_.-]+)@(sha256:[0-9a-f]{64})$ ]] || {
      echo "::error::expected a GHCR repository and exact sha256 digest" >&2
      exit 2
    }
    repository=${BASH_REMATCH[1]}
    digest=${BASH_REMATCH[2]}
    # Audit once by default. Deploy polls within a single shared deadline.
    default_wait=0
    if [[ "$OPERATION" == deploy ]]; then default_wait=300; fi
    wait_seconds=${DEPLOY_VERIFY_TIMEOUT_SECONDS:-$default_wait}
    poll_seconds=${DEPLOY_VERIFY_POLL_SECONDS:-5}
    [[ "$wait_seconds" =~ ^(0|[1-9][0-9]{0,8})$ && "$poll_seconds" =~ ^[1-9][0-9]{0,8}$ ]] || {
      echo "::error::invalid deployment timeout or polling interval" >&2
      exit 2
    }
    if [[ "$OPERATION" == deploy ]]; then
      deploy_seconds=$((budget_seconds < 900 ? budget_seconds : 900))
      "$timeout_cmd" -k 5 "$deploy_seconds" flyctl deploy --app "$FLY_APP" --image "$EXPECTED_IMAGE" --yes 2>&1 |
        sed -E -e "$FLY_LOG_REDACT"
    fi
    deadline=$((SECONDS + (wait_seconds > 0 ? wait_seconds : 120)))
    while (( SECONDS < deadline )); do
      if production_ready && (( SECONDS < deadline )); then
        echo "Production verified: $EXPECTED_IMAGE"
        exit 0
      fi
      if (( wait_seconds == 0 || poll_seconds >= deadline - SECONDS )); then break; fi
      sleep "$poll_seconds"
    done
    echo "::error::Fly release or runtime health check failed" >&2
    exit 1
    ;;
  check-freshness|notify-test|snapshots|verify|restore-test|backup)
    command="/restic.sh ${OPERATION}"
    ;;
  *)
    echo "::error::unsupported production operation" >&2
    exit 2
    ;;
esac

# More output can mean the task already ran. Exit 75 only for an isolated setup error.
classify_transport() {
  LC_ALL=C awk '
    { print }
    NF {
      if (++lines > 1) next
      msg = tolower($0)
      sub(/^error: /, "", msg)
      tunnel = msg ~ /^tunnel unavailable([: ]|$)/
      api = msg ~ /^error contacting fly[.]io api[: ]/ &&
            msg ~ /[^[:alnum:]](timeout|deadline exceeded|connection (reset|refused)|http 50[234])([^[:alnum:]]|$)/
    }
    END { if (lines == 1 && (tunnel || api)) exit 75 }'
}

deadline=$((SECONDS + budget_seconds))
attempt=1
while (( attempt <= max_attempts )); do
  remaining=$((deadline - SECONDS))
  if (( remaining <= 0 )); then
    echo "::error::Fly operation timed out before attempt ${attempt}" >&2
    exit 124
  fi

  set +e
  "$timeout_cmd" -k 2 "$remaining" flyctl ssh console --app "$FLY_APP" --command "$command" \
    2>&1 | sed -E -e "$FLY_LOG_REDACT" | classify_transport
  results=("${PIPESTATUS[@]}")
  set -e

  if (( results[1] || (results[2] != 0 && results[2] != 75) )); then
    echo "::error::Fly log redaction or classification failed" >&2
    exit 1
  fi
  status=${results[0]}
  if (( status == 0 )); then
    exit 0
  fi
  if (( status == 124 )); then
    echo "::error::Fly operation exceeded its ${budget_seconds}s budget" >&2
    exit "$status"
  fi
  if (( status != 1 || results[2] != 75 )); then
    exit "$status"
  fi
  if (( attempt == max_attempts )); then
    echo "::error::Fly transport remained unavailable after ${max_attempts} attempts" >&2
    exit "$status"
  fi

  delay=$((retry_delay_seconds * attempt))
  if (( delay >= deadline - SECONDS )); then
    echo "::error::No budget remains for another Fly operation attempt" >&2
    exit "$status"
  fi
  echo "Fly transport failed transiently; retrying in ${delay}s (attempt $((attempt + 1))/${max_attempts})" >&2
  sleep "$delay"
  attempt=$((attempt + 1))
done
