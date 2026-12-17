#!/usr/bin/env bash
# Opens a shell in the guest of a GnosisVPNTestRun, through the QEMU guest agent (the VMs have no SSH).
#
#   scripts/gvpn-e2e/debug.sh <scenario> [replica] [command...]
#
# The run is the first (oldest) GnosisVPNTestRun of the scenario, and the client is its replica number `replica` (0 is the first, the default). Without a command it reads commands from the
# terminal, runs each one as root in the guest and prints its output; `exit` or ctrl-d ends it. With a command it runs it and exits.
#
# The guest is only reachable while its machine runs. A finished test powers it off, so debug a failure with a run that keeps it up:
#   spec.client.keepRunning: OnFailure     (or Always), in the GnosisVPNTestRun or in the scenario
# A machine that is kept running also has a real terminal, on its serial console (no SSH). Its user is ubuntu, and the password is in the Secret <client>-console:
#   kubectl -n <namespace> get secret <client>-console -o jsonpath='{.data.password}' | base64 -d
#   virtctl console -n <namespace> <client>          (ctrl-] to leave)
# A powered off machine has its logs in the pod:  kubectl -n <namespace> logs <pod> -c guest-console-log
set -euo pipefail

namespace="${GVPN_E2E_NAMESPACE:-gvpn-e2e}"
scenario="${1:-}"
replica="${2:-0}"
[ -n "$scenario" ] || { echo "usage: $0 <scenario> [replica] [command...]" >&2; exit 2; }
[[ "$replica" =~ ^[0-9]+$ ]] || { echo "The replica must be a number (0 is the first), not '$replica'" >&2; exit 2; }
shift $(($# < 2 ? $# : 2))

run=$(kubectl -n "$namespace" get gnosisvpntestruns -o json |
    jq -r --arg scenario "$scenario" '[.items[] | select(.spec.scenarioName == $scenario)] | sort_by(.metadata.creationTimestamp) | first | .metadata.name // empty')
[ -n "$run" ] || { echo "No GnosisVPNTestRun of the scenario '$scenario' in the namespace $namespace" >&2; exit 1; }
client="${run}-${replica}"

pod=$(kubectl -n "$namespace" get pods -l "kubevirt.io=virt-launcher,vm.kubevirt.io/name=${client}" \
    -o jsonpath='{range .items[*]}{.metadata.name}{" "}{.status.phase}{"\n"}{end}' | sort -k2 | head -1)
pod_name="${pod% *}"
pod_phase="${pod#* }"
if [ -z "$pod_name" ] || [ "$pod_phase" != "Running" ]; then
    echo "The machine of ${client} (run ${run}) is not running: its pod is ${pod_phase:-missing}." >&2
    [ -n "$pod_name" ] && echo "Its logs: kubectl -n $namespace logs $pod_name -c guest-console-log" >&2
    echo "Use spec.client.keepRunning: OnFailure (or Always) in the run to keep it up after the test." >&2
    exit 1
fi

domain="${namespace}_${client}"
agent() { kubectl -n "$namespace" exec "$pod_name" -c compute -- virsh qemu-agent-command --timeout 30 "$domain" "$1"; }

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

if [ "$#" -gt 0 ]; then
    guest_run "$*"
    exit
fi

echo "Guest of ${client} (run ${run}, pod ${pod_name}). Each line is run as root in the guest; exit or ctrl-d to leave."
while IFS= read -r -e -p "${client}# " line; do
    case "$line" in
        exit | quit) break ;;
        "") continue ;;
    esac
    guest_run "$line" || echo "(exit code $?)"
done
