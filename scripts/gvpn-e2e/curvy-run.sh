#!/bin/bash
# `run` of curvy-stress on gvpn-e2e. The interrupt makes it withdraw while the VM still lives.
set -uo pipefail
# shellcheck source=/dev/null
. /root/curvy/env
mapfile -t args < <(base64 -d <<<"$CURVY_ARGS_B64")
exec timeout --preserve-status -s INT "$CURVY_LOAD_LIMIT_S" /opt/curvy-stress/curvy-stress run "${args[@]}" --out /root/curvy/runs
