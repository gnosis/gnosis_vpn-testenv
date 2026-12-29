#!/usr/bin/env bash
# Creates the GnosisVPNTestRun of a file, streams the console of each of its machines to a file while it runs, and writes the rest of its logs when it ends (scripts/gvpn-e2e/logs.sh).
#
#   scripts/gvpn-e2e/testrun.sh <file> [folder]      folder defaults to logs/<run>
#
# The streams (kubectl logs -f, each line with its timestamp) keep what the kubelet would rotate away. One that is cut while its pod runs resumes from its last timestamp (kubectl repeats a few lines before it, the repeats are dropped).
# A machine that is kept up (keepRunning) never ends its stream: after the run ends the streams get GVPN_E2E_DRAIN seconds, then stop. A pod whose stream wrote nothing gets a snapshot.
#
# Exit 0 if the run succeeded, 1 if it failed, 2 on bad usage. Ctrl-C stops the wait, still writes the logs so far and leaves the run going.
# Environment: GVPN_E2E_POLL (seconds between checks, 15), GVPN_E2E_TIMEOUT (seconds to wait, 10800), GVPN_E2E_DRAIN (seconds, 20), GVPN_E2E_RETRY (seconds before a stream restarts, 5),
# GVPN_E2E_NAMESPACE, GVPN_E2E_CONTEXT (common.sh)
set -euo pipefail

here="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=scripts/gvpn-e2e/common.sh
. "$here/common.sh"

# ─── Global variables ────────────────────────────────────────────────────────
file=""    # file of the GnosisVPNTestRun to create
out=""     # folder the logs are written to
run=""     # name of the created run
phase=""   # last phase read from the run
poll=""    # seconds between checks
timeout="" # seconds to wait for the run to end
drain=""   # seconds the streams get to end by themselves after the run ended
retry=""   # seconds before a stream that ended restarts

# ─── Parameters and environment (namespace and context are read by common.sh) ─
file="${1:-}"
[ -f "$file" ] || usage_error "usage: $0 <file of a GnosisVPNTestRun> [folder]"
out="${2:-}"
poll="${GVPN_E2E_POLL:-15}"
timeout="${GVPN_E2E_TIMEOUT:-10800}"
drain="${GVPN_E2E_DRAIN:-20}"
retry="${GVPN_E2E_RETRY:-5}"

# ─── Private functions ───────────────────────────────────────────────────────

# Creates the run of the file; the folder of the logs is named after it unless one was given
create_run() {
    local created
    created=$(kc create -f "$file" -o name)
    run="${created#*/}"
    out="${out:-logs/$run}"
    mkdir -p "$out"
    echo "Created $run" >&2
}

# follow_pod <pod> <file>: appends the console of the pod to the file until the pod has ended. Runs in the background; TERM stops it and its kubectl
follow_pod() {
    local pod="$1" file="$2" since=() child="" stopping="" phase last
    trap 'stopping=1; [ -z "$child" ] || kill "$child" 2>/dev/null' TERM
    while :; do
        # exec, so that $! is kubectl itself and not a subshell that kc would leave it behind
        (exec kubectl ${context:+--context "$context"} -n "$namespace" logs -f --timestamps ${since[@]+"${since[@]}"} "$pod" -c guest-console-log >>"$file" 2>/dev/null) &
        child=$!
        wait "$child" || true
        [ -z "$stopping" ] || return 0
        phase=$(kc get pod "$pod" -o jsonpath='{.status.phase}' 2>/dev/null) || phase=""
        case "$phase" in Succeeded | Failed | "") return 0 ;; esac
        last=$(tail -n1 "$file" | cut -d' ' -f1)
        since=()
        if [ -n "$last" ]; then
            since=(--since-time "$last")
            echo "$file" >"$out/.following/${pod}.resumed"
        fi
        sleep "$retry"
    done
}

# Starts a stream for each client whose pod exists and has none yet; $out/.following/<client> holds the pid of its stream
follow_new_pods() {
    local client pod
    mkdir -p "$out/.following"
    for client in $(kc get gnosisvpntestruns "$run" -o json | jq -r '.status.executions[]?.name'); do
        if [ -e "$out/.following/$client" ]; then continue; fi
        pod=$(kc get pods -l "$(pod_selector "$client")" -o name | head -1)
        pod="${pod#pod/}"
        if [ -z "$pod" ]; then continue; fi
        follow_pod "$pod" "$out/${pod}.log" &
        echo $! >"$out/.following/$client"
    done
}

# drop_repeats <file>: keeps a line only if its timestamp is later than that of every line before it. The timestamps are padded to 9 digits, the kubelet trims trailing zeros
drop_repeats() {
    awk '{
        split($1, t, "."); frac = t[2]; sub(/Z$/, "", frac); sub(/Z$/, "", t[1])
        key = t[1] "." substr(frac "000000000", 1, 9)
        if (key > max) { print; max = key }
    }' "$1" >"$1.dedup" && mv "$1.dedup" "$1"
}

# stop_followers [now]: gives the streams $drain seconds (none with "now") to end by themselves, then stops them. Safe to call twice
stop_followers() {
    local pidfile pid deadline=$((SECONDS + ${1:+0}${1:-$drain}))
    [ -d "$out/.following" ] || return 0
    for pidfile in "$out"/.following/*; do
        case "$pidfile" in *.resumed | *"/*") continue ;; esac
        pid=$(cat "$pidfile")
        while kill -0 "$pid" 2>/dev/null && [ "$SECONDS" -lt "$deadline" ]; do sleep 1; done
        kill "$pid" 2>/dev/null || true
        wait "$pid" 2>/dev/null || true
    done
    for pidfile in "$out"/.following/*.resumed; do
        [ ! -e "$pidfile" ] || drop_repeats "$(cat "$pidfile")"
    done
    rm -rf "$out/.following"
}

# Waits until the run ends or the timeout passes, printing each change of phase
wait_for_end() {
    local deadline=$((SECONDS + timeout)) last=""
    while :; do
        phase=$(kc get gnosisvpntestruns "$run" -o jsonpath='{.status.phase}')
        [ "$phase" = "$last" ] || echo "$(date +%H:%M:%S) ${phase:-Pending}" >&2
        last="$phase"
        follow_new_pods
        case "$phase" in Succeeded | Failed) break ;; esac
        [ "$SECONDS" -lt "$deadline" ] || {
            echo "Gave up waiting after $timeout s: the run is still $phase" >&2
            break
        }
        sleep "$poll"
    done
}

collect_logs() { GVPN_E2E_KEEP_STREAMED=1 "$here/logs.sh" "$run" "$out" || echo "Some logs are missing, see above" >&2; }

print_summary() {
    kc get gnosisvpntestruns "$run" -o json | jq -r '.status.summary | "total \(.total) pass \(.pass // 0) fail \(.fail // 0) inconclusive \(.inconclusive // 0) missing \(.missing // 0)"' >&2
}

# ─── Main ────────────────────────────────────────────────────────────────────
main() {
    create_run
    trap 'echo >&2; stop_followers now; collect_logs; exit 130' INT
    trap 'stop_followers now' EXIT
    wait_for_end
    stop_followers
    collect_logs
    print_summary
    [ "$phase" = "Succeeded" ]
}

main
