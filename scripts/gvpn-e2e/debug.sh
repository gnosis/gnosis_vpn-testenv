#!/usr/bin/env bash
# Opens a shell in the guest of a GnosisVPNTestRun, through the QEMU guest agent (the VMs have no SSH).
#
#   scripts/gvpn-e2e/debug.sh <scenario> [execution] [command...]
#
# The run is the first (oldest) GnosisVPNTestRun of the scenario, and the client is its execution number `execution` (0 is the first, the default). Without a command it reads commands from the
# terminal, runs each one as root in the guest and prints its output; `exit` or ctrl-d ends it. With a command it runs it and exits.
#
# The guest is only reachable while its machine runs. A finished test powers it off, so debug a failure with a run that keeps it up:
#   spec.keepRunning: OnFailure     (or Always), in the GnosisVPNTestRun
# A machine that is kept running also has a real terminal, on its serial console (no SSH). Its user is ubuntu, and the password is in the Secret <client>-console:
#   kubectl -n <namespace> get secret <client>-console -o jsonpath='{.data.password}' | base64 -d
#   virtctl console -n <namespace> <client>          (ctrl-] to leave)
# A powered off machine has its logs in the pod:  kubectl -n <namespace> logs <pod> -c guest-console-log
# Environment: GVPN_E2E_NAMESPACE, GVPN_E2E_CONTEXT (common.sh)
set -euo pipefail

# shellcheck source=scripts/gvpn-e2e/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

# ─── Global variables ────────────────────────────────────────────────────────
scenario=""  # scenario whose first run is debugged
execution="" # number of the client in the run
run=""       # name of the GnosisVPNTestRun
client=""    # <run>-<execution>
pod=""       # virt-launcher pod of the client's machine
domain=""    # libvirt domain of the machine

# ─── Parameters and environment (the env vars are read by common.sh) ─────────
scenario="${1:-}"
execution="${2:-0}"
[ -n "$scenario" ] || usage_error "usage: $0 <scenario> [execution] [command...]"
[[ "$execution" =~ ^[0-9]+$ ]] || usage_error "The execution must be a number (0 is the first), not '$execution'"
shift $(($# < 2 ? $# : 2)) # what is left is the command

# ─── Private functions ───────────────────────────────────────────────────────

# The first (oldest) run of the scenario, and the client of the execution in it
find_client() {
    run=$(kc get gnosisvpntestruns -o json |
        jq -r --arg scenario "$scenario" '[.items[] | select(.spec.scenarioName == $scenario)] | sort_by(.metadata.creationTimestamp) | first | .metadata.name // empty')
    [ -n "$run" ] || die "No GnosisVPNTestRun of the scenario '$scenario' in the namespace $namespace"
    client="${run}-${execution}"
    domain="${namespace}_${client}"
}

# The pod of the client's machine, which has to be running
find_running_pod() {
    local found pod_phase
    found=$(kc get pods -l "$(pod_selector "$client")" \
        -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' | sort -k2 | head -1)
    pod="${found% *}"
    pod_phase="${found#* }"
    if [ -z "$pod" ] || [ "$pod_phase" != "Running" ]; then
        echo "The machine of ${client} (run ${run}) is not running: its pod is ${pod_phase:-missing}." >&2
        [ -n "$pod" ] && echo "Its logs: $kc_hint logs $pod -c guest-console-log" >&2
        die "Use spec.keepRunning: OnFailure (or Always) in the run to keep it up after the test."
    fi
}

# Sends one command to the QEMU guest agent of the machine
agent() { kc exec "$pod" -c compute -- virsh qemu-agent-command --timeout 30 "$domain" "$1"; }

# Runs one command in the guest as root, waits for it and prints its output
guest_run() {
    local request pid answer
    request=$(jq -nc --arg command "$1" '{execute: "guest-exec", arguments: {path: "/bin/bash", arg: ["-c", $command], "capture-output": true}}')
    pid=$(agent "$request" | jq -r '.return.pid')
    while :; do
        answer=$(agent "$(jq -nc --argjson pid "$pid" '{execute: "guest-exec-status", arguments: {pid: $pid}}')")
        [ "$(jq -r '.return.exited' <<<"$answer")" = "true" ] && break
        sleep 1
    done
    jq -r '.return["out-data"] // ""' <<<"$answer" | base64 -d
    jq -r '.return["err-data"] // ""' <<<"$answer" | base64 -d >&2
    return "$(jq -r '.return.exitcode // 0' <<<"$answer")"
}

# Reads commands from the terminal and runs each in the guest
guest_shell() {
    local line
    echo "Guest of ${client} (run ${run}, pod ${pod}). Each line is run as root in the guest; exit or ctrl-d to leave."
    while IFS= read -r -e -p "${client}# " line; do
        case "$line" in
        exit | quit) break ;;
        "") continue ;;
        esac
        guest_run "$line" || echo "(exit code $?)"
    done
}

# ─── Main ────────────────────────────────────────────────────────────────────
main() {
    find_client
    find_running_pod
    if [ "$#" -gt 0 ]; then
        guest_run "$*"
    else
        guest_shell
    fi
}

main "$@"
