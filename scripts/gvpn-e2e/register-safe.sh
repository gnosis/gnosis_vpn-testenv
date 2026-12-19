#!/bin/bash
# One-off `run` script of the gitops gvpn-e2e workflow: registers the claimed node to its Safe in the NodeSafeRegistry.
# hopli safe-module move only adds a node to the module; hoprd registers on start, the VPN client never does and
# stays in preparing_safe. The node key never leaves the VM: it is decrypted here from the claim's identity.
set -euo pipefail
ID=/run/dynamic-vms/identity
RPC=${REGISTER_RPC:-https://rpc.gnosischain.com}
REGISTRY=0x11a69afb66d70b48244a90689f190abcdbf9218c # node_safe_registry of piz-palu-prod (Blokli chainInfo)
FOUNDRY=https://github.com/foundry-rs/foundry/releases/download/v1.11.0/foundry_v1.11.0_linux_amd64.tar.gz
FOUNDRY_SHA256=efd0d8fedb6d8d07c33a66ce3743fe146b63d5f7f673f3e5b77538a0e9088b99
log() { echo "== $(date -u +%T) $*"; }

pick() { grep -E "^[A-Z_]*$1[A-Z_]*=" "$ID/env_vars" | head -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
pass=$(pick PASSWORD)
safe=$(pick SAFE_ADDRESS)
[ -n "$pass" ] && [[ "$safe" =~ ^0x[0-9a-fA-F]{40}$ ]] || {
    echo "env_vars lacks a password or safe address" >&2
    exit 2
}

tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
if head -c1 "$ID/identity_file" | grep -q '{'; then cp "$ID/identity_file" "$tmp/id.json"; else base64 -d "$ID/identity_file" >"$tmp/id.json"; fi

# The HOPR keystore: scrypt-derived key, AES-128-CTR over JSON {"chain_key": hex, ...} (hopr-types read_eth_keystore).
# cast reads a raw key only from argv; the VM is throwaway and runs nothing else.
key=$(
    KS_PASS=$pass python3 - "$tmp/id.json" <<'PY'
import hashlib, json, os, subprocess, sys
c = json.load(open(sys.argv[1]))["crypto"]
k = c["kdfparams"]
key = hashlib.scrypt(os.environ["KS_PASS"].encode(), salt=bytes.fromhex(k["salt"]), n=k["n"], r=k["r"], p=k["p"],
                     dklen=k["dklen"], maxmem=2**31 - 1)
pt = subprocess.run(["openssl", "enc", "-d", "-aes-128-ctr", "-K", key[:16].hex(), "-iv", c["cipherparams"]["iv"]],
                    input=bytes.fromhex(c["ciphertext"]), capture_output=True, check=True).stdout
try:
    chain_key = json.loads(pt)["chain_key"].removeprefix("0x")
except ValueError:
    sys.exit("cannot decrypt the identity: wrong password?")
assert len(chain_key) == 64, "chain_key is not 32 bytes"
print("0x" + chain_key)
PY
)

log "foundry"
curl -fsSL --retry 5 --retry-all-errors -o "$tmp/foundry.tgz" "$FOUNDRY"
echo "$FOUNDRY_SHA256  $tmp/foundry.tgz" | sha256sum -c --status
tar -xzf "$tmp/foundry.tgz" -C "$tmp" cast
cast() { "$tmp/cast" "$@"; }

node=$(cast wallet address --private-key "$key")
log "node $node, safe $safe"
claimed=$(pick NODE_ADDRESS)
[ -z "$claimed" ] || [ "${claimed,,}" = "${node,,}" ] || {
    echo "decrypted key is $node, the claim says $claimed" >&2
    exit 1
}

registered=$(cast call -r "$RPC" "$REGISTRY" 'nodeToSafe(address)(address)' "$node")
if [ "${registered,,}" = "${safe,,}" ]; then
    log "already registered to $safe: nothing to do"
    exit 0
fi
[ "$registered" = 0x0000000000000000000000000000000000000000 ] || {
    echo "$node is registered to another Safe: $registered" >&2
    exit 1
}
log "xDAI $(cast balance -r "$RPC" -e "$node"), registering"
cast send -r "$RPC" --private-key "$key" "$REGISTRY" 'registerSafeByNode(address)' "$safe" >"$tmp/tx" || {
    cat "$tmp/tx" >&2
    exit 1
}
grep -E '^(status|transactionHash)' "$tmp/tx" || true
registered=$(cast call -r "$RPC" "$REGISTRY" 'nodeToSafe(address)(address)' "$node")
[ "${registered,,}" = "${safe,,}" ] || {
    echo "after the transaction nodeToSafe is $registered" >&2
    exit 1
}
log "registered $node to $safe"
