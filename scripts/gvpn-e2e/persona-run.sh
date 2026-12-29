#!/bin/bash
# `run` script of the gitops gvpn-e2e workflow (Proxmox DynamicVMs): one persona against the client pre_run installed.
# Settings come as --client-env (exported before every phase): PERSONA, PERSONA_DURATION, PERSONA_SEED, PERSONA_EXIT_POLICY, PERSONA_PIX_TIMEOUT_S,
# TESTENV_REF, GNOSISVPN_NETWORK, PERSONA_CLIENT_BIN_URL and _SHA256. Stdout ends with the results as base64 tar.gz between markers (`personas collect` reads them).
set -euo pipefail
: "${PERSONA:?}" "${GNOSISVPN_NETWORK:?}"
NET=$GNOSISVPN_NETWORK
REF=${TESTENV_REF:-main}
U=gvpn
ID=/run/dynamic-vms/identity
[[ "$PERSONA" =~ ^[A-Za-z0-9_-]+$ && "$NET" =~ ^[a-z0-9-]+$ && "$REF" =~ ^[A-Za-z0-9._/-]+$ ]] || {
    echo "bad PERSONA, network or TESTENV_REF" >&2
    exit 2
}
log() { echo "== $(date -u +%T) $*"; }

# The claim's env_vars: only the names are printed, the values hold the identity password.
log "identity env names: $(cut -d= -f1 "$ID/env_vars" | tr '\n' ' ')"
pick() { grep -E "^[A-Z_]*$1[A-Z_]*=" "$ID/env_vars" | head -1 | cut -d= -f2- | sed -e 's/^["'\'']//' -e 's/["'\'']$//'; }
pass=$(pick PASSWORD)
safe=$(pick SAFE_ADDRESS)
module=$(pick MODULE_ADDRESS)
[ -n "$pass" ] && [ -n "$safe" ] && [ -n "$module" ] || {
    echo "env_vars lacks a password, safe or module address" >&2
    exit 2
}

log "packages"
export DEBIAN_FRONTEND=noninteractive
apt-get install -y -qq -o DPkg::Lock::Timeout=300 nix-setup-systemd git jq curl ca-certificates >/dev/null
cat >>/etc/nix/nix.conf <<'NIX'
experimental-features = nix-command flakes
extra-substituters = https://gnosis-vpn-client.cachix.org https://gnosis-vpn-testenv.cachix.org https://hoprnet.cachix.org
extra-trusted-public-keys = gnosis-vpn-client.cachix.org-1:vCwWNmw598Lc5vXEDmvXL99lJc+mEidm1Imnxy9aqqc= gnosis-vpn-testenv.cachix.org-1:tDzXmlwb/6Ht75MFLrtVSb5S6xWQ78DRsfmqmogd8Dw= hoprnet.cachix.org-1:FzIaDwgsZOy42i2h0qyQ/k9kkggzoeTWmoo/2ehEr90=
NIX
systemctl restart nix-daemon

# As the GCP guests (gitops gvpn-e2e-host user-data): the client refuses root, so it runs as $U with the identity in $U's layout.
log "client as $U"
id "$U" >/dev/null 2>&1 || useradd -m -s /bin/bash "$U"
usermod -aG nix-users "$U"
H=/home/$U
d=$H/.local/share/gnosisvpn/networks/$NET
c=$H/.cache/gnosisvpn/networks/$NET
mkdir -p "$d" "$c"
# The keystore is JSON; a claim that hands it over still base64-encoded is decoded once more.
if head -c1 "$ID/identity_file" | grep -q '{'; then cp "$ID/identity_file" "$d/hopr.id"; else base64 -d "$ID/identity_file" >"$d/hopr.id"; fi
printf '%s' "$pass" >"$d/hopr.pass"
printf 'safe_address: "%s"\nmodule_address: "%s"\n' "$safe" "$module" >"$c/hopr.safe"
chown -R "$U:$U" "$H/.local" "$H/.cache"
chmod -R u=rwX,go= "$H/.local/share/gnosisvpn" "$H/.cache/gnosisvpn"
# spec client_bin: the binaries of another client build over the package's, which keeps its units and config
if [ -n "${PERSONA_CLIENT_BIN_URL:-}" ]; then
    [[ "$PERSONA_CLIENT_BIN_URL" =~ ^https://[A-Za-z0-9./_-]+$ && "${PERSONA_CLIENT_BIN_SHA256:-}" =~ ^[0-9a-f]{64}$ ]] || {
        echo "bad PERSONA_CLIENT_BIN_URL or PERSONA_CLIENT_BIN_SHA256" >&2
        exit 2
    }
    log "client binaries $PERSONA_CLIENT_BIN_URL"
    bin=$(mktemp -d)
    curl -fsSL --retry 5 --retry-all-errors -o "$bin/c.tgz" "$PERSONA_CLIENT_BIN_URL"
    echo "$PERSONA_CLIENT_BIN_SHA256  $bin/c.tgz" | sha256sum -c --status || {
        echo "client binaries: sha256 mismatch" >&2
        exit 2
    }
    tar xzf "$bin/c.tgz" -C "$bin"
    systemctl stop gnosisvpn.service
    install -m 0755 "$bin"/gnosis_vpn-{root,worker,ctl} /usr/bin/
    log "$(gnosis_vpn-ctl --version 2>&1 || true)"
fi
chmod 0755 /usr/bin/gnosis_vpn-worker
mkdir -p /etc/systemd/system/gnosisvpn.service.d
printf '[Service]\nProtectHome=no\nReadWritePaths=%s\nRestart=on-failure\nRestartSec=5\n' "$H" >/etc/systemd/system/gnosisvpn.service.d/override.conf
systemctl daemon-reload
systemctl restart gnosisvpn.service
# The chaos persona shapes the uplink with netem: $U may run tc as root, nothing else (a throwaway VM).
if tc=$(command -v tc); then
    printf '%s ALL=(root) NOPASSWD: %s\n' "$U" "$tc" >/etc/sudoers.d/persona-tc
    chmod 0440 /etc/sudoers.d/persona-tc
fi
as_u() { runuser -u "$U" -- env HOME="$H" PATH="/nix/var/nix/profiles/default/bin:$PATH" "$@"; }
for _ in $(seq 60); do
    as_u gnosis_vpn-ctl start-client 2h >/dev/null 2>&1 && break
    sleep 5
done
as_u gnosis_vpn-ctl -o json status | jq -c '.data.run_mode' || true

log "testenv $REF"
src=$H/testenv
as_u git clone -q --depth 1 --branch "$REF" https://github.com/gnosis/gnosis_vpn-testenv.git "$src"
out=$H/persona-out
seed=${PERSONA_SEED:-$RANDOM}
# Every VM gets the same env: the host name makes each seed its own (it is logged, so a run replays).
seed=$(((seed + $(hostname | cksum | cut -d' ' -f1)) % 2147483647))
args=(--out "$out" --network "$NET" --seed "$seed" --exit-policy "${PERSONA_EXIT_POLICY:-auto}")
[ -z "${PERSONA_DURATION:-}" ] || args+=(--duration "$PERSONA_DURATION")
# After its last action the persona downloads at most this long, until the exit can collect a PIX chunk.
# An env var, not a flag: an older testenv_ref would refuse an unknown flag on every VM.
pix_timeout=${PERSONA_PIX_TIMEOUT_S:-1500}
[[ "$pix_timeout" =~ ^[0-9]+$ ]] || pix_timeout=1500
log "persona $PERSONA seed $seed"
rc=0
(cd "$src" && as_u env TORRENT_WORK_DIR="$H/torrent" PERSONA_HOST="${GVPN_E2E_HOST:-}" PERSONA_PIX_TIMEOUT_S="$pix_timeout" nix develop --accept-flake-config -c bash -c \
    '(cd e2e && npm ci --omit=dev --silent) && exec python3 -m personas run "$@"' _ "$PERSONA" "${args[@]}") || rc=$?

log "report (exit $rc)"
cat "$out/report.md" 2>/dev/null || echo "no report"
# A fresh VM: the whole worker and root service logs are this run's, and explain a drop or stall the events only count
{ zcat -f "$H"/.local/state/gnosisvpn/worker.log* 2>/dev/null || true; } | gzip >"$out/worker.log.gz"
# the root log is rotated (SIGHUP) during a run: take the rotated parts too
{ zcat -f /var/log/gnosisvpn/gnosisvpn.log* 2>/dev/null || true; } | gzip >"$out/gnosisvpn.log.gz"
echo "==PERSONA-RESULTS-BEGIN=="
tar czf - -C "$out" --ignore-failed-read events.jsonl verdict.json results.csv report.md worker.log.gz gnosisvpn.log.gz 2>/dev/null |
    base64 -w 120
echo "==PERSONA-RESULTS-END=="
exit "$rc"
