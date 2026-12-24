#!/bin/bash
# Resolve and validate pinned dependencies and published container images.
set -euo pipefail

cd "$(dirname "$0")/../.."
readonly DOCKERFILE=Dockerfile
readonly REGISTRY=https://registry-1.docker.io/v2/vaultwarden/server
readonly GH_API=https://api.github.com/repos
readonly VAULTWARDEN_REPO=dani-garcia/vaultwarden
readonly HTTP_TIMEOUT="${DEPS_HTTP_TIMEOUT:-30}"
readonly GH_TIMEOUT="${DEPS_GH_TIMEOUT:-30}"
readonly DOCKER_TIMEOUT="${DEPS_DOCKER_TIMEOUT:-300}"

fail() { echo "$*" >&2; exit 1; }
usage_error() { echo "$*" >&2; exit 2; }
emit() { printf '%s=%s\n' "$1" "$2" >> "${GITHUB_OUTPUT:-/dev/stdout}"; }

validate_timeout() {
    [[ "$1" =~ ^[1-9][0-9]{0,3}$ ]] || fail "$2 must be a positive integer number of seconds (up to 9999)"
}

fetch() {
    validate_timeout "$HTTP_TIMEOUT" DEPS_HTTP_TIMEOUT
    curl -fsSL --max-time "$HTTP_TIMEOUT" --retry 2 --retry-delay 2 "$@"
}

bounded() {
    local timeout_var="$1" duration="$2" grace="$3" runner
    shift 3
    validate_timeout "$duration" "DEPS_$timeout_var"
    runner="$(command -v timeout || command -v gtimeout)" || fail "$1 requires timeout or gtimeout to enforce DEPS_$timeout_var"
    "$runner" -k "$grace" "$duration" "$@"
}

gh_api() { bounded GH_TIMEOUT "$GH_TIMEOUT" 2 gh api "$@"; }
docker_bounded() { bounded DOCKER_TIMEOUT "$DOCKER_TIMEOUT" 5 docker "$@"; }

validate_pin_value() {
    case "$1" in
        VAULTWARDEN_VERSION) [[ "$2" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] ;;
        SUPERCRONIC_VERSION) [[ "$2" =~ ^v[0-9]+(\.[0-9]+){1,2}$ ]] ;;
        VAULTWARDEN_DIGEST) [[ "$2" =~ ^sha256:[0-9a-f]{64}$ ]] ;;
        SUPERCRONIC_SHA256_amd64|SUPERCRONIC_SHA256_arm64) [[ "$2" =~ ^[0-9a-f]{64}$ ]] ;;
        *) return 1 ;;
    esac
}

pin() {
    local value
    [[ "$1" =~ ^[A-Za-z0-9_]+$ ]] || usage_error "invalid pin name"
    value="$(awk -v prefix="ARG $1=" 'index($0, prefix) == 1 { print substr($0, length(prefix)+1); n++ }
        END { if (n != 1) exit 1 }' "$DOCKERFILE")" || usage_error "$1 is not declared exactly once in $DOCKERFILE"
    validate_pin_value "$1" "$value" || usage_error "invalid $1 pin"
    printf '%s\n' "$value"
}

tag_pages() {
    local json next page=1 tags="https://hub.docker.com/v2/repositories/vaultwarden/server/tags"
    next="$tags?page_size=100&page=1"
    while [ -n "$next" ]; do
        [ "$page" -le 20 ] || fail "Docker Hub tag pagination exceeded 20 pages"
        json="$(fetch "$next" | jq -cse '
            select(length == 1) | .[0]
            | select(has("next") and (.next == null or (.next | type == "string" and length > 0)))
            | {count, next, tags: (.results | arrays | select(length > 0) | map(.name))}
        ')" || fail "malformed Docker Hub tag response on page $page"
        printf '%s\n' "$json"
        next="$(jq -r '.next // empty' <<< "$json")" || fail "invalid Docker Hub next page"
        case "$next" in
            ''|"$tags?"*) ;;
            *) fail "unexpected Docker Hub next-page URL on page $page" ;;
        esac
        page=$((page + 1))
    done
}

base() {
    local current version token digest
    current="$(pin VAULTWARDEN_VERSION)"
    version="$(tag_pages | jq -ser --arg current "$current" '
        def semver: split(".") | map(tonumber);
        (map(.tags) | add) as $tags
        | select(($tags | unique | length) == ($tags | length))
        | select(all(.[]; .count == ($tags | length)))
        | $tags | map(select(test("^[0-9]+(\\.[0-9]+){2}-alpine\\z")) | rtrimstr("-alpine"))
        | max_by(semver) | select(semver >= ($current | semver))
    ')" || fail "incomplete Docker Hub tags or Vaultwarden downgrade"
    gh_api "repos/$VAULTWARDEN_REPO/releases/tags/$version" | jq -se --arg version "$version" '
        length == 1 and (.[0] | .tag_name == $version and .draft == false and .prerelease == false)
    ' >/dev/null || fail "Vaultwarden $version is not an official stable release"
    token="$(fetch 'https://auth.docker.io/token?service=registry.docker.io&scope=repository:vaultwarden/server:pull' \
        | jq -ser 'select(length == 1) | .[0].token | strings | select(test("^[A-Za-z0-9._~+/=-]+\\z"))' 2>/dev/null)" \
        || fail "malformed registry token"
    digest="$(fetch -I -H "Authorization: Bearer $token" \
        -H 'Accept: application/vnd.oci.image.index.v1+json, application/vnd.docker.distribution.manifest.list.v2+json' \
        "$REGISTRY/manifests/$version-alpine" \
        | tr -d '\r' | awk 'tolower($1) == "docker-content-digest:" {print $2}')"
    validate_pin_value VAULTWARDEN_DIGEST "$digest" || fail "invalid registry digest for $version-alpine"
    emit version "$version"
    emit digest "$digest"
}

tools() {
    local record current amd arm
    current="$(pin SUPERCRONIC_VERSION)"
    amd="$(pin SUPERCRONIC_SHA256_amd64)"
    arm="$(pin SUPERCRONIC_SHA256_arm64)"
    record="$(gh_api "$GH_API/aptible/supercronic/releases?per_page=100" --paginate --slurp \
        | jq -ser --arg current "$current" --arg old_amd "$amd" --arg old_arm "$arm" '
        def version: ltrimstr("v") | split(".") | map(tonumber) | .[2] //= 0;
        def checksum($arch):
            "supercronic-linux-\($arch)" as $name | .tag_name as $tag
            | [.assets[] | select(.name == $name)] | select(length == 1) | .[0]
            | select(.state == "uploaded" and (.size | type == "number" and . > 0 and floor == .))
            | select(.browser_download_url == "https://github.com/aptible/supercronic/releases/download/\($tag)/\($name)")
            | .digest | strings | select(test("^sha256:[0-9a-f]{64}\\z")) | ltrimstr("sha256:");
        select(length == 1) | .[0] | arrays
        | select(all(.[]; type == "array" and length > 0)) | add
        | select(all(.[]; (.draft | type) == "boolean" and (.prerelease | type) == "boolean"
                         and (.tag_name | type == "string" and test("^\\S+\\z"))))
        | map(select(.prerelease == false and .draft == false and (.tag_name | test("^v[0-9]+(\\.[0-9]+){1,2}\\z"))))
        | group_by(.tag_name | version) | last | select(length == 1) | .[0]
        | select(.assets | type == "array")
        | checksum("amd64") as $amd | checksum("arm64") as $arm | select($amd != $arm)
        | select((.tag_name | version) > ($current | version)
                 or (.tag_name == $current and $amd == $old_amd and $arm == $old_arm))
        | "supercronic_sha_amd64=\($amd)\nsupercronic_sha_arm64=\($arm)\nsupercronic_version=\(.tag_name)"')" \
        || fail "invalid Supercronic release, downgrade or unexpected asset change"
    printf '%s\n' "$record" >> "${GITHUB_OUTPUT:-/dev/stdout}"
}

APPLY_TMP=""
trap '[ -z "$APPLY_TMP" ] || rm -f "$APPLY_TMP"' EXIT

pins() {
    local mode="$1" pair name value have seen=" " expressions=()
    shift
    [ "$#" -gt 0 ] || usage_error "$mode: no pins supplied"
    for pair in "$@"; do
        [[ "$pair" == *=* ]] || usage_error "$mode: expected NAME=VALUE"
        name="${pair%%=*}"
        value="${pair#*=}"
        have="$(pin "$name")"
        [[ "$seen" != *" $name "* ]] || usage_error "$mode: duplicate $name"
        seen+="$name "
        [ -n "$value" ] || usage_error "$mode: $name has an empty value"
        validate_pin_value "$name" "$value" || usage_error "$mode: $name has an invalid value"
        if [ "$have" = "$value" ]; then
            echo "ok   $name"
        else
            echo "diff $name: $have -> $value"
            expressions+=(-e "s|^ARG $name=.*|ARG $name=$value|")
        fi
    done
    if [ "${#expressions[@]}" -eq 0 ]; then
        emit changed false
        return
    fi
    if [ "$mode" = apply ]; then
        APPLY_TMP="$(mktemp)"
        sed "${expressions[@]}" "$DOCKERFILE" > "$APPLY_TMP"
        chmod 644 "$APPLY_TMP"
        mv "$APPLY_TMP" "$DOCKERFILE"
        APPLY_TMP=""
        git --no-pager diff -- "$DOCKERFILE"
    fi
    emit changed true
}

apk() {
    [[ $# == 1 || ( $# == 2 && $2 == --count ) ]] || usage_error "usage: dependencies.sh apk <image> [--count]"
    local rows count
    # An empty or interrupted Docker stream cannot establish that the image is current.
    rows="$(docker_bounded run --rm --entrypoint sh "$1" -ec '
        apk update 2>/dev/null || { echo "apk update failed" >&2; exit 1; }
        echo APK_TABLE
        apk --no-network version -v -l "<"
        echo APK_EOF
    ' | awk '
        !table {
            if (/\/main\]$/) main=1
            if (/\/community\]$/) community=1
            if ($0 != "APK_TABLE") next
            if (!main || !community) { print "missing apk index" > "/dev/stderr"; exit 1 }
            table=NR
            next
        }
        complete { exit 1 }
        NR == table+1 && NF == 2 && $1 == "Installed:" && $2 == "Available:" { next }
        NR > table+1 && $0 == "APK_EOF" { complete=1; next }
        NF == 3 && $3 ~ /^[0-9]/ && (($1 ~ /.-[0-9]/ && $2 == "<") || $2 ~ /^[0-9]/) {
            print $1, $3
            next
        }
        { exit 1 }
        END { if (!complete) exit 1 }
    ')" || fail "apk probe failed or returned incomplete data"
    count="$(awk 'NF { n++ } END { print n+0 }' <<< "$rows")"
    if [[ $# == 2 ]]; then
        printf '%s\n' "$count"
        return
    fi
    printf 'count=%s\nrows<<APK_EOF\n%s\nAPK_EOF\n' "$count" "$rows" >> "${GITHUB_OUTPUT:-/dev/stdout}"
    printf 'upgradable packages: %s\n%s\n' "$count" "$rows"
}

# Inspect one registry response so the index and both child digests cannot race.
manifest() {
    local record
    record="$(docker_bounded buildx imagetools inspect "$1:$2" --format '{{json .Manifest}}' |
        jq -ser --arg image "$1" '
            def digest: strings | select(test("^sha256:[0-9a-f]{64}\\z"));
            def child($arch):
                [.manifests[] | select(.platform.os == "linux" and .platform.architecture == $arch)]
                | select(length == 1) | .[0].digest | digest;
            select(length == 1) | .[0]
            | (.digest | digest) as $index
            | child("amd64") as $amd | child("arm64") as $arm
            | select(([$index, $amd, $arm] | unique | length) == 3)
            | "index=\($index)\ndigest=\($amd)\nimage=\($image)@\($amd)\narm64_image=\($image)@\($arm)"')" || fail "invalid multi-platform image: $1:$2"
    printf '%s\n' "$record"
}

# Neither approving validation nor starting a fallback build is safe on a partial page.
workflow_run() {
    jq -ser --arg event "$1" --arg sha "$2" '
        def fullmatch($pattern): type == "string" and test("\\A" + $pattern + "\\z");
        def valid_run:
            (.id | type == "number" and . > 0 and . < 9007199254740992 and floor == .) and
            (.event | fullmatch("[a-z][a-z0-9_]*")) and (.head_sha | fullmatch("[0-9a-f]{40}")) and
            (.path | fullmatch("\\S(?:.*\\S)?"));
        if length != 1 then error("expected one run list") else .[0] end
        | .workflow_runs as $runs
        | if ($runs | type) != "array" or .total_count != ($runs | length)
            or any($runs[]; valid_run | not) or ($runs | unique_by(.id) | length) != .total_count
          then error("invalid or incomplete run list") else $runs end
        | if $event == "push" then
            if any(.[]; .event != "push" or .head_sha != $sha or .head_branch != "main")
            then error("invalid push runs")
            else map(select(.path == ".github/workflows/build_and_deploy.yml")) | max_by(.id).id // "missing" end
          elif $event == "pull_request" then
            map(select(.event == $event and .head_sha == $sha and .path == ".github/workflows/validate.yml"))
            | max_by(.id)
            | if . == null then "missing"
              elif .status == "completed" and .conclusion == "action_required" then .id
              elif (.status == "completed" and .conclusion == "success") or
                (has("conclusion") and .conclusion == null and (.status | IN("requested", "queued", "pending", "waiting", "in_progress")))
              then "started" else error("required validation failed") end
          else error("unexpected workflow event") end'
}

rebuild_needed() {
    local base_count="${1:-}" published_count="${2:-}"
    [[ $# == 2 && "$base_count" =~ ^[0-9]+$ && "$published_count" =~ ^[0-9]+$ ]] \
        || usage_error "usage: dependencies.sh rebuild-needed <base-count> <published-count>"
    [[ "$published_count" =~ [1-9] ]] \
        || { echo "no rebuild needed: the published image has no package upgrades"; return 1; }
    echo "rebuild needed: ${published_count} package upgrade(s) remain in the published image (pinned base reports ${base_count})"
}

case "${1:-}" in
    base)           base ;;
    tools)          tools ;;
    compare|apply)  pins "$@" ;;
    apk)            shift; apk "$@" ;;
    manifest)       shift; manifest "$@" ;;
    workflow-run)   shift; workflow_run "$@" ;;
    rebuild-needed) shift; rebuild_needed "$@" ;;
    *)              usage_error "usage: dependencies.sh <base|tools|compare|apply|apk|manifest|workflow-run|rebuild-needed> [args...]" ;;
esac
