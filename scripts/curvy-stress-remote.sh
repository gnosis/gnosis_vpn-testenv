#!/usr/bin/env bash
# Runs curvy-stress in VMs of the gitops gvpn-e2e workflow, each with an identity claimed from the pool.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
GVPN_E2E_RUN="${GVPN_E2E_RUN:-${GITOPS_DIR:-${ROOT}/../gitops}/scripts/gvpn-e2e-run}"
REPO="${CURVY_STRESS_RELEASE_REPO:-gnosis/gnosis_vpn-testenv}"
HOURS="${CURVY_STRESS_HOURS:-2}"
START_IN="${CURVY_STRESS_START_IN:-1200}" # seconds for all VMs to boot, shield and settle
MAX_PAYERS=10                             # each keeps ~190 MB of proving keys loaded, a VM has 4 GB

die() {
    echo "Error: $1" >&2
    exit 2
}
usage="usage: curvy-stress-remote.sh <vms> burst|ramp|soak --payers <per VM> [curvy-stress run options]"
[ $# -ge 3 ] || die "${usage}"
vms=$1
shift
[[ "${vms}" =~ ^[1-9][0-9]?$ ]] && [ "${vms}" -le 30 ] || die "1 to 30 VMs (one identity claim): ${vms}"
[[ "${HOURS}" =~ ^[1-9][0-9]?$ ]] && [ "${HOURS}" -le 24 ] || die "CURVY_STRESS_HOURS is 1 to 24: ${HOURS}"
[[ "${START_IN}" =~ ^[0-9]+$ ]] || die "CURVY_STRESS_START_IN is a number of seconds: ${START_IN}"
payers='' previous=''
for arg in "$@"; do
    case "${arg}" in
    --keep-float | --out | --out=*) die "${arg%%=*} does not work in a VM that is deleted afterwards" ;;
    --state-* | --identity* | --safe | --safe=* | --module | --module=*) die "${arg%%=*} is set in the VM, whose cleanup relies on it" ;;
    --payers=*) payers=${arg#*=} ;;
    esac
    [ "${previous}" != --payers ] || payers=${arg}
    previous=${arg}
done
[[ "${payers}" =~ ^[1-9][0-9]?$ ]] && [ "${payers}" -le "${MAX_PAYERS}" ] || die "--payers is per VM, 1 to ${MAX_PAYERS}: '${payers}'"
args_b64=$(printf '%s\n' "$@" | base64 -w 0)
[ "${#args_b64}" -le 200 ] || die "the options are too long for one --client-env value"

cd "${ROOT}"
bundle=$(nix build --no-link --print-out-paths .#packages.x86_64-linux.curvy-stress-bundle)
binary=$(nix build --no-link --print-out-paths .#packages.x86_64-linux.curvy-stress-bundle.binary)
sha=$(sha256sum "${bundle}" | cut -d' ' -f1)
tag="curvy-stress-${sha:0:12}"
url="https://github.com/${REPO}/releases/download/${tag}/curvy-stress-bundle.tar.gz"

# The VMs hold no GitHub token, so the bundle (this repo's harness and Curvy's public keys) goes to a public prerelease.
if [ -z "${CURVY_STRESS_DRY_RUN:-}" ] && ! gh release view "${tag}" -R "${REPO}" >/dev/null 2>&1; then
    upload=$(mktemp -d)
    trap 'rm -rf "${upload}"' EXIT
    cp "${bundle}" "${upload}/curvy-stress-bundle.tar.gz"
    gh release create "${tag}" "${upload}/curvy-stress-bundle.tar.gz" -R "${REPO}" --prerelease \
        --title "curvy-stress ${sha:0:12}" --notes "sha256 ${sha}, for scripts/curvy-stress-remote.sh"
fi

env="CURVY_BUNDLE_URL=${url},CURVY_BUNDLE_SHA256=${sha},CURVY_ARGS_B64=${args_b64}"
env+=",CURVY_STRESS_RELAYER_URL=${CURVY_STRESS_RELAYER_URL:-https://api.curvy.box}"
[ -z "${CURVY_STRESS_BLOKLI_URL:-}" ] || env+=",CURVY_STRESS_BLOKLI_URL=${CURVY_STRESS_BLOKLI_URL}"
# The VMs die after the lifetime: 25 min of it are for the boot and post_run, and the load stops 15 min before its phase ends.
phase=$((HOURS * 3600 - 1500))
env+=",CURVY_LOAD_LIMIT_S=$((phase - 900))"
[ "${vms}" = 1 ] || env+=",CURVY_STRESS_START_AT=$(date -u -d "@$(($(date +%s) + START_IN))" +%FT%TZ)"

results="curvy-runs/remote-$(date -u +%Y%m%dT%H%M%SZ)"
command=("${GVPN_E2E_RUN}" --clients "${vms}" --pre-run scripts/gvpn-e2e/curvy-pre.sh --run scripts/gvpn-e2e/curvy-run.sh
    --post-run scripts/gvpn-e2e/curvy-post.sh --client-env "${env}" --lifetime "${HOURS}h" --phase-timeout "${phase}"
    --timeout $((HOURS * 3600 + 3600)) --results "${results}")
if [ -n "${CURVY_STRESS_DRY_RUN:-}" ]; then
    printf '%q ' "${command[@]}"
    echo
    exit 0
fi

"${command[@]}" || echo "gvpn-e2e-run exit $?: reading what the VMs left" >&2

# After a clean drain only dust is left, less than the fee to withdraw it.
drained() { jq -e '.phases.post_run.exit == 0' "$1results/summary.json" >/dev/null; }

unpack() { sed -n "/^==CURVY-$2-BEGIN==/,/^==CURVY-$2-END==/{/^==/d;p}" "$1results/post_run.out" | base64 -d | tar xz -C "$1"; }

reports=() clean=0
for vm in "${results}"/*/vm-*/; do
    ! drained "${vm}" || clean=$((clean + 1))
    out="${vm}results/post_run.out"
    [ -f "${out}" ] || continue
    for part in STATE RUNS; do
        grep -q "^==CURVY-${part}-END==" "${out}" || continue
        unpack "${vm}" "${part}" || {
            echo "the ${part} archive in ${out} is damaged" >&2
            # Half a report would stop the merge; without one it counts the VM as missing.
            [ "${part}" != RUNS ] || rm -rf "${vm}runs"
            continue
        }
        [ "${part}" = RUNS ] || drained "${vm}" || echo "funds are left, get them with: CURVY_STRESS_NODE=50 CURVY_STRESS_STATE_DIR='${ROOT}/${vm}state' just curvy-stress drain" >&2
    done
    for report in "${vm}"runs/*/report.json; do
        [ ! -f "${report}" ] || reports+=("${report}")
    done
done
[ "${#reports[@]}" -gt 0 ] || {
    echo "INCONCLUSIVE no VM returned a report, see ${results}" >&2
    exit 3
}
"${binary}/bin/curvy-stress" merge --machines "${vms}" --out "${results}" "${reports[@]}"
[ "${clean}" -ge "${vms}" ] || {
    echo "the deposits passed, but only ${clean} of ${vms} VMs withdrew everything, see ${results}" >&2
    exit 4
}
