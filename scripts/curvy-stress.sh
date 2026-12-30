#!/usr/bin/env bash
# Runs curvy-stress as an identity of products-ci, or with CURVY_STRESS_NODE as a node of the gvpn-e2e pool (gitops).
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -n "${CURVY_STRESS_NODE:-}" ]; then
    NODE="piz-palu-prod-node-${CURVY_STRESS_NODE}"
    DIR="${GITOPS_DIR:-${ROOT}/../gitops}/argocd/apps/gvpn-e2e-tests"
    IDENTITIES="${DIR}/values-prod.yaml"
    PASSWORD_KEY='["identityPools"]["piz-palu-prod"]["identityPassword"]'
else
    NODE="${CURVY_STRESS_IDENTITY_NAME:-emil}"
    DIR="${PRODUCTS_CI_DIR:-${ROOT}/../products-ci}/identities"
    IDENTITIES="${DIR}/piz-palu-prod.yaml"
    PASSWORD_KEY='["piz-palu"]["prod"]["identityPassword"]'
fi
export CURVY_STRESS_STATE_DIR="${CURVY_STRESS_STATE_DIR:-${ROOT}/curvy-state}"
export CURVY_STRESS_RELAYER_URL="${CURVY_STRESS_RELAYER_URL:-https://api.curvy.box}"

field() { awk -v node="${NODE}:" -v key="$1:" 'NF == 1 { on = $1 == node } on && $1 == key { gsub(/"/, "", $2); print $2 }' "${IDENTITIES}"; }

CURVY_STRESS_SAFE="$(field safeAddress)"
CURVY_STRESS_MODULE="$(field moduleAddress)"
[ -n "${CURVY_STRESS_SAFE}" ] || {
    echo "Error: ${NODE} is not in ${IDENTITIES}" >&2
    exit 2
}
CURVY_STRESS_IDENTITY_PASSWORD="${IDENTITY_PASSWORD:-$(sops -d --extract "${PASSWORD_KEY}" "${DIR}/secrets.sops.yaml")}"

umask 077
mkdir -p "${CURVY_STRESS_STATE_DIR}"
CURVY_STRESS_STATE_DIR="$(cd "${CURVY_STRESS_STATE_DIR}" && pwd)" # the harness runs in another directory
CURVY_STRESS_IDENTITY="$(mktemp)"
trap 'rm -f "${CURVY_STRESS_IDENTITY}"' EXIT
field identityFile | base64 -d >"${CURVY_STRESS_IDENTITY}"

if [ -s "${CURVY_STRESS_STATE_DIR}/salt" ]; then
    # State of a remote run: the password is derived as in scripts/gvpn-e2e/curvy-pre.sh.
    CURVY_STRESS_STATE_PASSWORD="$(printf '%s:%s' "${CURVY_STRESS_IDENTITY_PASSWORD}" "$(cat "${CURVY_STRESS_STATE_DIR}/salt")" | sha256sum | cut -d' ' -f1)"
else
    # Made once and kept with the state: the two together own whatever is still in the pools.
    password="${CURVY_STRESS_STATE_DIR}/password"
    if [ ! -e "${password}" ]; then
        # `ln` never replaces a file, so of two first runs at once both use the password of the first.
        fresh="$(mktemp "${password}.XXXXXX")"
        head -c 32 /dev/urandom | base64 >"${fresh}"
        ln "${fresh}" "${password}" 2>/dev/null || true
        rm -f "${fresh}"
    fi
    CURVY_STRESS_STATE_PASSWORD="$(cat "${password}")"
    [ -n "${CURVY_STRESS_STATE_PASSWORD}" ] || {
        echo "Error: ${password} is empty" >&2
        exit 2
    }
fi
export CURVY_STRESS_SAFE CURVY_STRESS_MODULE CURVY_STRESS_IDENTITY CURVY_STRESS_IDENTITY_PASSWORD CURVY_STRESS_STATE_PASSWORD

cd "${ROOT}"
echo "curvy-stress as ${NODE}, Safe ${CURVY_STRESS_SAFE}, relayer ${CURVY_STRESS_RELAYER_URL}" >&2
nix develop .#curvy-stress -c cargo run --release --locked --manifest-path curvy-stress/Cargo.toml -- "$@"
