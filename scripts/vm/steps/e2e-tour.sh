#!/bin/bash
# vm-run.sh step: the e2e tour against the client installed in the VM (run.sh --client-mode host).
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

case "$GATE_PROFILE" in
quick) profile=(--quick) ;;
full) profile=() ;;
*) echo "GATE_PROFILE must be quick or full" >&2 && exit 2 ;;
esac
[[ "$GATE_TESTENV_REF" =~ ^[A-Za-z0-9._/-]+$ ]] || { echo "bad GATE_TESTENV_REF" >&2 && exit 2; }

export HOME="${HOME:-/root}"
src="$GATE_WORK_DIR/testenv"
if [ ! -d "$src/.git" ]; then
    git clone --quiet https://github.com/gnosis/gnosis_vpn-testenv.git "$src" || exit 2
fi
git -C "$src" fetch --quiet origin "$GATE_TESTENV_REF" && git -C "$src" checkout --quiet --detach FETCH_HEAD || exit 2

out="$GATE_OUT_DIR/$GATE_RUN_ID"
mkdir -p "$out"
cd "$src"
version=$(dpkg-query -W -f '${Version}' gnosisvpn 2>/dev/null || echo unknown)
rc=0
GATE_NETWORK="$GATE_NETWORK" GATE_CLIENT_VERSION="$version" GATE_HOPRD_VERSION="${GATE_HOPRD_VERSION:-}" \
    nix develop --accept-flake-config -c e2e/run.sh --client-mode host "${profile[@]}" --out-dir "$out" || rc=$?

run_dir=$(find "$out" -mindepth 1 -maxdepth 1 -type d -printf '%T@ %p\n' | sort -n | tail -1 | cut -d' ' -f2-)
mkdir -p /tmp/out
for f in verdict.json report.md summary.csv meta.json; do
    if [ -f "$run_dir/$f" ]; then cp "$run_dir/$f" /tmp/out/; fi
done
[ -f /tmp/out/verdict.json ] || exit 2
exit "$rc"
