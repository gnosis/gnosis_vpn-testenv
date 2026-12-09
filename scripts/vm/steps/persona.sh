#!/bin/bash
# vm-run.sh step (runs as root through the guest agent): one persona against the client installed in the VM.
# The fleet run (python3 -m personas fleet) prepends PERSONA* exports, which win over /etc/gvpn-e2e/e2e.env;
# PERSONA_OVERLAY (base64 tar.gz) lays the fleet host's personas code over the checkout, so unpushed code runs.
set -euo pipefail

# shellcheck source=/dev/null # written by provisioning, not in the repo
if [ -r /etc/gvpn-e2e/e2e.env ]; then . /etc/gvpn-e2e/e2e.env; fi
: "${GATE_NETWORK:?}" "${PERSONA:?}"
GATE_RUN_ID="${PERSONA_RUN_ID:-${GATE_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}}"
GATE_TESTENV_REF="${PERSONA_TESTENV_REF:-${GATE_TESTENV_REF:-main}}"
GATE_OUT_DIR="${GATE_OUT_DIR:-/var/lib/gvpn-e2e/results}"
GATE_WORK_DIR="${GATE_WORK_DIR:-/var/lib/gvpn-e2e/work}"
GATE_CLIENT_USER="${GATE_CLIENT_USER:-gvpn}"
PING_TARGETS="${PING_TARGETS:-1.1.1.1,10.128.0.1}"
[[ "$GATE_TESTENV_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "bad GATE_TESTENV_REF" >&2 && exit 2; }
[[ "$PERSONA" =~ ^[A-Za-z0-9_-]+$ ]] || { echo "bad PERSONA" >&2 && exit 2; }

# root may drive the worker but not start it (RootCannotOwnWorker): the persona runs as the worker's owner
client_home=$(getent passwd "$GATE_CLIENT_USER" | cut -d: -f6)
[ -n "$client_home" ] || { echo "no user $GATE_CLIENT_USER" >&2 && exit 2; }
as_client() { runuser -u "$GATE_CLIENT_USER" -- env HOME="$client_home" PATH="$PATH" "$@"; }

src="$GATE_WORK_DIR/testenv"
out="$GATE_OUT_DIR/$GATE_RUN_ID-$PERSONA"
mkdir -p "$GATE_WORK_DIR" "$out"
chown "$GATE_CLIENT_USER" "$GATE_WORK_DIR"
chown "$GATE_CLIENT_USER" "$out" 2>/dev/null || chmod 0777 "$out" # a 9p share may refuse chown
if [ ! -d "$src/.git" ]; then
    as_client git clone --quiet https://github.com/gnosis/gnosis_vpn-testenv.git "$src" || exit 2
fi
# -f and clean: an earlier overlay leaves the tree dirty
as_client git -C "$src" fetch --quiet origin "$GATE_TESTENV_REF" &&
    as_client git -C "$src" checkout --quiet --force --detach FETCH_HEAD &&
    as_client git -C "$src" clean --quiet -fd || exit 2
if [ -n "${PERSONA_OVERLAY:-}" ]; then
    printf '%s' "$PERSONA_OVERLAY" | base64 -d | as_client tar xzf - -C "$src" || exit 2
fi

cd "$src"
args=(--out "$out" --network "$GATE_NETWORK" --exit-policy "${PERSONA_EXIT_POLICY:-auto}")
if [ -n "${PERSONA_SEED:-}" ]; then args+=(--seed "$PERSONA_SEED"); fi
if [ -n "${PERSONA_DURATION:-}" ]; then args+=(--duration "$PERSONA_DURATION"); fi
started=$(date +%s)
rc=0
# the agent returns output only at the end; persona.log on the results share can be followed live
as_client env GVPN_NETWORK="$GATE_NETWORK" PING_TARGETS="$PING_TARGETS" TORRENT_WORK_DIR="$GATE_WORK_DIR/torrent" \
    nix develop --accept-flake-config -c bash -c \
    '[ -d e2e/node_modules ] || (cd e2e && npm ci --omit=dev) && exec python3 -m personas run "$@"' _ \
    "$PERSONA" "${args[@]}" 2>&1 | tee "$out/persona.log" || rc=$?

journalctl -u gnosisvpn --since "@$started" --no-pager >"$out/gnosisvpn-journal.log" 2>&1 || true
cp /var/log/gnosisvpn/gnosisvpn.log "$out/" 2>/dev/null || true
cp "$client_home"/.local/state/gnosisvpn/worker.log* "$out/" 2>/dev/null || true

rm -rf /tmp/out && mkdir -p /tmp/out
for f in verdict.json report.md results.csv events.jsonl; do
    if [ -f "$out/$f" ]; then cp "$out/$f" /tmp/out/; fi
done
# the worker log of this run only: what explains a drop or a stall the events just count
since=$(date -u -d "@$started" +%Y-%m-%dT%H:%M:%S)
for f in "$client_home"/.local/state/gnosisvpn/worker.log*; do zcat -f "$f"; done 2>/dev/null |
    awk -v t="$since" '$1 >= t' | gzip >/tmp/out/worker.log.gz || true
awk -v t="$since" '$1 >= t' /var/log/gnosisvpn/gnosisvpn.log 2>/dev/null | gzip >/tmp/out/gnosisvpn.log.gz || true
gzip -c "$out/persona.log" >/tmp/out/persona.log.gz 2>/dev/null || true
[ -f /tmp/out/verdict.json ] || exit 2
exit "$rc"
