#!/bin/bash
# `post_run` of curvy-stress on gvpn-e2e, also after a failed or cut run: withdraw the rest, then print, while
# funds are left, the sealed state and then the reports, as base64 tar.gz between markers for scripts/curvy-stress-remote.sh.
set -uo pipefail
W=/root/curvy
[ -s "$W/env" ] || {
    echo "curvy-stress was never set up"
    exit 1
}
# shellcheck source=/dev/null
. "$W/env"
# A run phase that timed out is still running here, and holds the state.
pkill -INT -x curvy-stress
for _ in $(seq 300); do
    pgrep -x curvy-stress >/dev/null || break
    sleep 1
done
pkill -KILL -x curvy-stress

emit() {
    echo "==CURVY-$1-BEGIN=="
    tar czf - -C "$W" "$2" | base64 -w 120
    echo "==CURVY-$1-END=="
}
left=none rc=0
if [ -e "$W/state/payer-000.redb" ]; then
    left=$(timeout 600 /opt/curvy-stress/curvy-stress drain) || rc=1
    left=${left:-unknown}
fi
echo "$left"
# The guest agent cuts long output at the end, so what owns the funds goes first.
case "$rc $left" in
"0 none" | "0 left in the pools: 0 wxHOPR"*) ;;
*) emit STATE state ;;
esac
[ ! -d "$W/runs" ] || emit RUNS runs
exit "$rc"
