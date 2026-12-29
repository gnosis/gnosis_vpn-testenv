#!/usr/bin/env bash
# Writes what a GnosisVPNTestRun did into a folder, one file per pod, to read or to hand to an agent.
#
#   scripts/gvpn-e2e/logs.sh <run> [folder]          folder defaults to logs/<run>
#
# <pod>.log           the console of the guest (the test, the client and the systemd units): the log of the virt-launcher pod, container guest-console-log, each line with its timestamp
# <pod>.launcher.log  the virt-launcher itself (libvirt, the guest agent)
# run.yaml, clients.json, events.txt   the run with its verdicts, its GnosisVPNClients and the events about them
#
# The pod of a machine stays after the machine powers off, until the run is deleted (its TTL, one hour by default). The kubelet rotates the log of a container (10 MiB by default) and
# kubectl logs returns only the current file, so a long test can lose its first lines here: testrun.sh streams the logs while the run goes, which does not.
# Environment: GVPN_E2E_NAMESPACE, GVPN_E2E_CONTEXT (common.sh); GVPN_E2E_KEEP_STREAMED=1 leaves a console file that testrun.sh already wrote as it is
set -euo pipefail

# shellcheck source=scripts/gvpn-e2e/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

# ─── Global variables ────────────────────────────────────────────────────────
run=""    # name of the GnosisVPNTestRun
out=""    # folder the logs are written to
missing=0 # 1 once a client has no pod

# ─── Parameters and environment (the env vars are read by common.sh) ─────────
run="${1:-}"
[ -n "$run" ] || usage_error "usage: $0 <run> [folder]"
out="${2:-}"
out="${out:-logs/$run}"

# ─── Private functions ───────────────────────────────────────────────────────

# The run with its verdicts, its clients and the events about them
write_run() {
    kc get gnosisvpntestruns "$run" -o yaml >"$out/run.yaml"
    kc get gnosisvpnclients -o json | jq --arg prefix "${run}-" '{items: [.items[] | select(.metadata.name | startswith($prefix))]}' >"$out/clients.json"
    kc get events 2>/dev/null | { grep -E "^LAST SEEN|${run}-" || true; } >"$out/events.txt"
}

# The guest console and the launcher log of one client's pod
write_client() {
    local client="$1" pod
    pod=$(kc get pods -l "$(pod_selector "$client")" -o name | head -1)
    pod="${pod#pod/}"
    if [ -z "$pod" ]; then
        echo "No pod for ${client}: its machine was never created, or the run was deleted" >&2
        missing=1
        return 0
    fi
    if [ -z "${GVPN_E2E_KEEP_STREAMED:-}" ] || [ ! -s "$out/${pod}.log" ]; then
        kc logs --timestamps "$pod" -c guest-console-log >"$out/${pod}.log" || echo "Could not read the console log of $pod" >&2
    fi
    kc logs "$pod" -c compute >"$out/${pod}.launcher.log" || echo "Could not read the launcher log of $pod" >&2
}

# ─── Main ────────────────────────────────────────────────────────────────────
main() {
    local client
    mkdir -p "$out"
    write_run
    for client in $(kc get gnosisvpntestruns "$run" -o json | jq -r '.status.executions[]?.name'); do
        write_client "$client"
    done

    echo "Logs of $run in $out:" >&2
    ls -1 "$out" >&2
    exit "$missing"
}

main
