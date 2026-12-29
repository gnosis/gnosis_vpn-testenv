# shellcheck shell=bash
# Shared by the scripts/gvpn-e2e scripts that call kubectl. Sourced, never executed.
# Environment: GVPN_E2E_NAMESPACE (gvpn-e2e), GVPN_E2E_CONTEXT (kubectl context, default the current one)

# ─── Global variables ────────────────────────────────────────────────────────
namespace="" # namespace of the runs
context=""   # kubectl context, empty for the current one
kc_hint=""   # kc as text, for the commands the scripts suggest to the reader

# ─── Environment ─────────────────────────────────────────────────────────────
namespace="${GVPN_E2E_NAMESPACE:-gvpn-e2e}"
context="${GVPN_E2E_CONTEXT:-}"
# shellcheck disable=SC2034  # used by the sourcing script
kc_hint="kubectl ${context:+--context $context }-n $namespace"

# ─── Functions ───────────────────────────────────────────────────────────────

# kubectl on the chosen context and namespace
kc() { kubectl ${context:+--context "$context"} -n "$namespace" "$@"; }

# die <message>...: one line per message on stderr, exit 1
die() {
    printf '%s\n' "$@" >&2
    exit 1
}

# usage_error <message>: bad arguments, exit 2
usage_error() {
    printf '%s\n' "$1" >&2
    exit 2
}

# The label selector of the virt-launcher pod of a client's machine
pod_selector() { echo "kubevirt.io=virt-launcher,vm.kubevirt.io/name=$1"; }
