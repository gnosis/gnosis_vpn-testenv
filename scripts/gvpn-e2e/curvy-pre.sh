#!/bin/bash
# `pre_run` of the gitops gvpn-e2e workflow for curvy-stress: replaces the client install.
# Settings come as --client-env: CURVY_BUNDLE_URL and _SHA256, CURVY_ARGS_B64, CURVY_LOAD_LIMIT_S, CURVY_STRESS_*.
set -euo pipefail
: "${CURVY_BUNDLE_URL:?}" "${CURVY_BUNDLE_SHA256:?}"
ID=/run/dynamic-vms/identity
W=/root/curvy

bundle=$(mktemp)
curl -fsSL --retry 5 --retry-all-errors -o "$bundle" "$CURVY_BUNDLE_URL"
echo "$CURVY_BUNDLE_SHA256  $bundle" | sha256sum -c --status || {
    echo "bundle: sha256 mismatch" >&2
    exit 2
}
tar xzf "$bundle" -C /
rm "$bundle"

# As in persona-run.sh: the keystore may still be base64, and the names of the claim's variables vary.
pick() { grep -E "^[A-Z_]*$1[A-Z_]*=" "$ID/env_vars" | head -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
umask 077
mkdir -p "$W/state"
if head -c1 "$ID/identity_file" | grep -q '{'; then cp "$ID/identity_file" "$W/hopr.id"; else base64 -d "$ID/identity_file" >"$W/hopr.id"; fi
pass=$(pick PASSWORD) safe=$(pick SAFE_ADDRESS) module=$(pick MODULE_ADDRESS)
[ -n "$pass" ] && [ -n "$safe" ] && [ -n "$module" ] || {
    echo "env_vars lacks a password, safe or module address" >&2
    exit 2
}
# The state leaves the VM with the results, so its password must not: scripts/curvy-stress.sh derives it again from the salt.
head -c 32 /dev/urandom | sha256sum | cut -d' ' -f1 >"$W/state/salt"
state_pass=$(printf '%s:%s' "$pass" "$(cat "$W/state/salt")" | sha256sum | cut -d' ' -f1)
{
    printf 'export CURVY_ZK_KEYS_DIR=/opt/curvy-stress/zk\n'
    printf 'export CURVY_STRESS_IDENTITY=%q CURVY_STRESS_IDENTITY_PASSWORD=%q\n' "$W/hopr.id" "$pass"
    printf 'export CURVY_STRESS_SAFE=%q CURVY_STRESS_MODULE=%q\n' "$safe" "$module"
    printf 'export CURVY_STRESS_STATE_DIR=%q CURVY_STRESS_STATE_PASSWORD=%q\n' "$W/state" "$state_pass"
} >"$W/env"
nproc
free -m
