#!/usr/bin/env bash
# Runs curvy-stress as one node of the gvpn-e2e IdentityPool (gitops), on its shared Safe.
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
POOL="${GITOPS_DIR:-${ROOT}/../gitops}/argocd/apps/gvpn-e2e-tests"
NODE="piz-palu-prod-node-${CURVY_STRESS_NODE:-50}"
export CURVY_STRESS_STATE_DIR="${CURVY_STRESS_STATE_DIR:-${ROOT}/curvy-state}"
export CURVY_STRESS_RELAYER_URL="${CURVY_STRESS_RELAYER_URL:-https://api.curvy.box}"

field() { awk -v node="${NODE}:" -v key="$1:" '$1 ~ /^piz-palu-prod-node-/ { on = $1 == node } on && $1 == key { gsub(/"/, "", $2); print $2 }' "${POOL}/values-prod.yaml"; }

CURVY_STRESS_SAFE="$(field safeAddress)"
CURVY_STRESS_MODULE="$(field moduleAddress)"
[ -n "${CURVY_STRESS_SAFE}" ] || {
    echo "Error: ${NODE} is not in ${POOL}/values-prod.yaml" >&2
    exit 2
}
CURVY_STRESS_IDENTITY_PASSWORD="${IDENTITY_PASSWORD:-$(sops -d --extract '["identityPools"]["piz-palu-prod"]["identityPassword"]' "${POOL}/secrets.sops.yaml")}"

umask 077
mkdir -p "${CURVY_STRESS_STATE_DIR}"
CURVY_STRESS_IDENTITY="$(mktemp)"
trap 'rm -f "${CURVY_STRESS_IDENTITY}"' EXIT
field identityFile | base64 -d >"${CURVY_STRESS_IDENTITY}"

if [ -s "${CURVY_STRESS_STATE_DIR}/salt" ]; then
    # State of a remote run: the password is derived as in scripts/gvpn-e2e/curvy-pre.sh.
    CURVY_STRESS_STATE_PASSWORD="$(printf '%s:%s' "${CURVY_STRESS_IDENTITY_PASSWORD}" "$(cat "${CURVY_STRESS_STATE_DIR}/salt")" | sha256sum | cut -d' ' -f1)"
else
    # Made once and kept with the state: the two together own whatever is still in the pools.
    password="${CURVY_STRESS_STATE_DIR}/password"
    [ -s "${password}" ] || head -c 32 /dev/urandom | base64 >"${password}"
    CURVY_STRESS_STATE_PASSWORD="$(cat "${password}")"
fi
export CURVY_STRESS_SAFE CURVY_STRESS_MODULE CURVY_STRESS_IDENTITY CURVY_STRESS_IDENTITY_PASSWORD CURVY_STRESS_STATE_PASSWORD

cd "${ROOT}"
echo "curvy-stress as ${NODE}, Safe ${CURVY_STRESS_SAFE}, relayer ${CURVY_STRESS_RELAYER_URL}" >&2
nix develop .#curvy-stress -c cargo run --release --locked --manifest-path curvy-stress/Cargo.toml -- "$@"
