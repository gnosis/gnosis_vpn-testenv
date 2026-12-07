#!/bin/bash
# vm-run.sh step (runs as root through the guest agent): the e2e tour against the client installed in the VM.
# Settings come from /etc/gvpn-e2e/e2e.env, written by the VM's provisioning; the full run dir stays in
# GATE_OUT_DIR and the verdict files are copied to /tmp/out for --collect /tmp/out.
set -euo pipefail

# shellcheck source=/dev/null # written by provisioning, not in the repo
if [ -r /etc/gvpn-e2e/e2e.env ]; then . /etc/gvpn-e2e/e2e.env; fi
: "${GATE_NETWORK:?}"
GATE_RUN_ID="${GATE_RUN_ID:-$(date -u +%Y%m%dT%H%M%SZ)}"
GATE_TESTENV_REF="${GATE_TESTENV_REF:-main}"
GATE_PROFILE="${GATE_PROFILE:-quick}"
GATE_OUT_DIR="${GATE_OUT_DIR:-/var/lib/gvpn-e2e/results}"
GATE_WORK_DIR="${GATE_WORK_DIR:-/var/lib/gvpn-e2e/work}"
GATE_CLIENT_USER="${GATE_CLIENT_USER:-gvpn}"
# The exits' WireGuard server, as scripts/testenv/e2e-on-network.sh pings it (10.129.0.1 is the localcluster's).
PING_TARGETS="${PING_TARGETS:-1.1.1.1,10.128.0.1}"

case "$GATE_PROFILE" in
quick) profile=(--quick) ;;
full) profile=() ;;
*) echo "GATE_PROFILE must be quick or full" >&2 && exit 2 ;;
esac
[[ "$GATE_TESTENV_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "bad GATE_TESTENV_REF" >&2 && exit 2; }

# The tour runs as the worker's owner: root may drive the worker but not start it (RootCannotOwnWorker),
# and run.sh restarts an idle worker itself (WORKER_START_TRIES x 5 s: a real network needs minutes, not 2).
client_home=$(getent passwd "$GATE_CLIENT_USER" | cut -d: -f6)
[ -n "$client_home" ] || { echo "no user $GATE_CLIENT_USER" >&2 && exit 2; }
as_client() { runuser -u "$GATE_CLIENT_USER" -- env HOME="$client_home" PATH="$PATH" "$@"; }

src="$GATE_WORK_DIR/testenv"
out="$GATE_OUT_DIR/$GATE_RUN_ID"
mkdir -p "$GATE_WORK_DIR" "$out"
chown "$GATE_CLIENT_USER" "$GATE_WORK_DIR"
chown "$GATE_CLIENT_USER" "$out" 2>/dev/null || chmod 0777 "$out" # a 9p share may refuse chown
if [ ! -d "$src/.git" ]; then
    as_client git clone --quiet https://github.com/gnosis/gnosis_vpn-testenv.git "$src" || exit 2
fi
as_client git -C "$src" fetch --quiet origin "$GATE_TESTENV_REF" &&
    as_client git -C "$src" checkout --quiet --detach FETCH_HEAD || exit 2

cd "$src"
version=$(dpkg-query -W -f '${Version}' gnosisvpn 2>/dev/null || echo unknown)
started=$(date +%s)
rc=0
as_client env GATE_NETWORK="$GATE_NETWORK" GVPN_IDENTITY="${GVPN_IDENTITY:-}" GATE_CLIENT_VERSION="$version" \
    GATE_HOPRD_VERSION="${GATE_HOPRD_VERSION:-}" PING_TARGETS="$PING_TARGETS" \
    WORKER_START_TRIES="${WORKER_START_TRIES:-120}" \
    nix develop --accept-flake-config -c e2e/run.sh --client-mode host "${profile[@]}" --out-dir "$out" 2>&1 |
    tee "$out/tour.log" || rc=$? # the agent returns output only at the end; tour.log can be followed live

# The client's logs would otherwise stay in the guest; next to the run they reach the host share.
journalctl -u gnosisvpn --since "@$started" --no-pager >"$out/gnosisvpn-journal.log" 2>&1 || true
cp /var/log/gnosisvpn/gnosisvpn.log "$out/" 2>/dev/null || true
cp "$client_home"/.local/state/gnosisvpn/worker.log* "$out/" 2>/dev/null || true

run_dir=$(find "$out" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -n | tail -1 | cut -d' ' -f2-)
mkdir -p /tmp/out
for f in verdict.json report.md summary.csv meta.json; do
    if [ -f "$run_dir/$f" ]; then cp "$run_dir/$f" /tmp/out/; fi
done
[ -f /tmp/out/verdict.json ] || exit 2
exit "$rc"
