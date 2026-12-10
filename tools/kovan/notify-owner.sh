#!/usr/bin/env bash
set -euo pipefail
export LC_ALL=C

dry_run=false
if [[ ${1:-} == --dry-run ]]; then
    dry_run=true
    shift
fi

if (( $# < 3 || $# > 4 )); then
    echo "Usage: ${0##*/} [--dry-run] <event-id> <reason> <summary> [url]" >&2
    exit 2
fi

event_id=$1
reason=$2
summary=$3
url=${4:-}

if [[ ! $event_id =~ ^[a-z0-9][a-z0-9._-]{0,62}$ ]]; then
    echo "Invalid event ID" >&2
    exit 2
fi

case "$reason" in
    production-impact|dispatch-stopped|credential-leak) ;;
    *)
        echo "Invalid notification reason" >&2
        exit 2
        ;;
esac

if (( $# == 4 )) && [[ $url != https://github.com/yesvus/* || $url =~ [[:space:][:cntrl:]] ]]; then
    echo "Expected a URL under https://github.com/yesvus/" >&2
    exit 2
fi

if ! $dry_run && [[ -z ${ALERTMANAGER_URL:-} ]]; then
    echo "ALERTMANAGER_URL is required to send a notification" >&2
    exit 2
fi

# Alertmanager's HTML Telegram template escapes annotation values, so send them raw.
now=$(date -u +%s)
payload=$(jq -cn \
    --arg event "$event_id" --arg reason "$reason" \
    --arg summary "$summary" --arg url "$url" --argjson now "$now" '
    [{
        labels: {
            alertname: "OrchestratorNotice", source: "orchestrator", severity: "info",
            event: $event, reason: $reason
        },
        annotations: {
            summary: ($summary | gsub("[\r\n]+"; " ") | .[:300]),
            url: $url
        },
        startsAt: ($now | todateiso8601),
        endsAt: ($now + 600 | todateiso8601)
    }]')

if $dry_run; then
    printf '%s\n' "$payload"
else
    curl -sS --fail --max-time 10 --header 'Content-Type: application/json' \
        --data-binary "$payload" "${ALERTMANAGER_URL%/}/api/v2/alerts"
fi
