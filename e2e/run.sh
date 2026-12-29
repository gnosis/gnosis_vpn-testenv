#!/usr/bin/env bash
# End-to-end browser tests against a live Gnosis VPN stack: for each destination, connect, let the data path settle, drive the browser harness through the tunnel, then disconnect. Aggregates every per-exit record into summary.csv at the end. Default mode drives the testenv's containerised client (`just up`) and runs the browser in a sidecar sharing that container's network namespace. `--client-mode host` instead talks to a client running natively on this host (jura-dev, or `just up-client-on-host`) and runs obscura on the host.
set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"

CLIENT_MODE="${CLIENT_MODE:-container}"
CLIENT_CONTAINER="${CLIENT_CONTAINER:-gnosis_vpn-client}"
E2E_IMAGE="${E2E_IMAGE:-gnosis_vpn-e2e}"
E2E_OUT_DIR="${E2E_OUT_DIR:-/tmp/gnosis_vpn-testenv-e2e}"
SIDECAR_NAME="${SIDECAR_NAME:-gnosis_vpn-e2e-run}"
# The wg peer address the client pings; testenv generates 10.129.0.1 from templates/client.toml.tpl, jura-dev uses 10.128.0.1.
PING_TARGETS="${PING_TARGETS:-1.1.1.1,10.129.0.1}"
SETTLE_SECS="${SETTLE_SECS:-15}"
DEST_READY_TIMEOUT="${DEST_READY_TIMEOUT:-180}"
WORKER_KEEPALIVE="${WORKER_KEEPALIVE:-2h}"
WORKER_START_TRIES="${WORKER_START_TRIES:-24}"
CONNECT_TIMEOUT="${CONNECT_TIMEOUT:-150}"
DISCONNECT_TIMEOUT="${DISCONNECT_TIMEOUT:-60}"
COOLDOWN_SECS="${COOLDOWN_SECS:-5}"
QUICK=0
BROWSER=1

# spawn mode only: the suite starts (and stops) gnosis_vpn-root itself, mirroring how
# gnosis_vpn-system_tests owns its daemon rather than attaching to a pre-running one.
GVPN_ROOT_BIN="${GVPN_ROOT_BIN:-}"
GVPN_WORKER_BIN="${GVPN_WORKER_BIN:-}"
GVPN_CONFIG="${GVPN_CONFIG:-}"
GVPN_IDENTITY_FILE="${GVPN_IDENTITY_FILE:-}"
GVPN_IDENTITY_PASS="${GVPN_IDENTITY_PASS:-}"
GVPN_IDENTITY_SAFE="${GVPN_IDENTITY_SAFE:-}"
GVPN_BLOKLI_URL="${GVPN_BLOKLI_URL:-}"
SPAWN_LOG="${SPAWN_LOG:-/tmp/gnosis_vpn-e2e-daemon.log}"
SPAWN_READY_TRIES="${SPAWN_READY_TRIES:-150}" # x2s; a real network takes longer to reach Running than a localcluster
SPAWNED_DAEMON=0
SUDO_KEEPALIVE_PID=""

# host mode only
GVPN_CTL="${GVPN_CTL:-gnosis_vpn-ctl}"
SOCKET_PATH="${SOCKET_PATH:-}"
OBSCURA="${OBSCURA:-obscura}"
CDP_PORT="${CDP_PORT:-9222}"

usage() {
    cat <<'EOF'
Usage: run.sh [options]

Options:
  -d, --destination ID...   Destinations to test (default: see --exits)
      --exits best|all      Without -d: "best" (default) tests the one exit the app's Auto would pick,
                            moving on to the next ranked one when it cannot connect (EXIT_FALLBACKS, default 2);
                            "all" tours every destination the client reports
      --client-mode MODE    container (default) | host | spawn
      --quick               Short profile: one speedtest pass, 20s down / 10s up, 2 crawl hops,
                            one 100 MB download in a 300s window
      --download-runs N     100 MB pulls per destination after the browser (default 3, 0 = off)
      --download-window S   per-destination budget for all pulls (default 840)
      --download-url URL    file to pull (default CacheFly 100 MB, HTTP/3-capable)
      --no-browser          skip the browser harness, only run the download pulls
      --out-dir DIR         Parent output directory (default $E2E_OUT_DIR)
  -h, --help                Show this help

Environment: CLIENT_CONTAINER, E2E_IMAGE, E2E_OUT_DIR, PING_TARGETS, SETTLE_SECS,
CONNECT_TIMEOUT, NAV_TIMEOUT_MS, DOWNLOAD_SECS, UPLOAD_SECS, DWELL_MS, CRAWL_START,
CRAWL_HOPS, YT_VIDEO_INDEX, DOWNLOAD_RUNS, DOWNLOAD_WINDOW_SECS, DOWNLOAD_SLEEP_SECS,
DOWNLOAD_URL, DOWNLOAD_HTTP3 (auto|on|off), CURL_BIN, GATE_REQUIRED_SITES, EXIT_FALLBACKS.
Host mode also reads GVPN_CTL, SOCKET_PATH, OBSCURA.
EOF
}

EXITS=()
EXIT_SELECT="${EXIT_SELECT:-best}"
while [ $# -gt 0 ]; do
    case "$1" in
    -d | --destination)
        shift
        while [ $# -gt 0 ] && [ "${1#-}" = "$1" ]; do
            EXITS+=("$1")
            shift
        done
        ;;
    --client-mode)
        CLIENT_MODE="$2"
        shift 2
        ;;
    --exits)
        EXIT_SELECT="$2"
        shift 2
        ;;
    --out-dir)
        E2E_OUT_DIR="$2"
        shift 2
        ;;
    --quick)
        QUICK=1
        shift
        ;;
    --download-runs)
        DOWNLOAD_RUNS="$2"
        shift 2
        ;;
    --download-window)
        DOWNLOAD_WINDOW_SECS="$2"
        shift 2
        ;;
    --download-url)
        DOWNLOAD_URL="$2"
        shift 2
        ;;
    --no-browser)
        BROWSER=0
        shift
        ;;
    -h | --help)
        usage
        exit 0
        ;;
    *)
        echo "unknown argument: $1" >&2
        usage >&2
        exit 2
        ;;
    esac
done

case "$EXIT_SELECT" in
best | all) ;;
*)
    echo "--exits must be 'best' or 'all'" >&2
    exit 2
    ;;
esac

case "$CLIENT_MODE" in
container | host | spawn) ;;
*)
    echo "--client-mode must be 'container', 'host' or 'spawn'" >&2
    exit 2
    ;;
esac

if [ "$QUICK" -eq 1 ]; then
    export DOWNLOAD_SECS="${DOWNLOAD_SECS:-20}"
    export UPLOAD_SECS="${UPLOAD_SECS:-10}"
    export CRAWL_HOPS="${CRAWL_HOPS:-2}"
    export SPEEDTEST_RUNS="${SPEEDTEST_RUNS:-1}"
    DOWNLOAD_RUNS="${DOWNLOAD_RUNS:-1}"
    DOWNLOAD_WINDOW_SECS="${DOWNLOAD_WINDOW_SECS:-300}"
fi
export DOWNLOAD_RUNS="${DOWNLOAD_RUNS:-3}"
export DOWNLOAD_WINDOW_SECS="${DOWNLOAD_WINDOW_SECS:-840}"
[ -n "${DOWNLOAD_URL:-}" ] && export DOWNLOAD_URL
if [ "$BROWSER" -eq 0 ] && [ "$DOWNLOAD_RUNS" -eq 0 ]; then
    echo "--no-browser with --download-runs 0 leaves nothing to run" >&2
    exit 2
fi

# ─── Client control ────────────────────────────────────────────────────────────

ctl() {
    case "$CLIENT_MODE" in
    container) docker exec "$CLIENT_CONTAINER" gnosis_vpn-ctl "$@" ;;
    host | spawn)
        if [ -n "$SOCKET_PATH" ]; then
            "$GVPN_CTL" -s "$SOCKET_PATH" "$@"
        else
            "$GVPN_CTL" "$@"
        fi
        ;;
    esac
}

ctl_json() { ctl -o json "$@" 2>/dev/null; }

# Root may drive anyone's worker but never own one: in the container its gnosisvpn user starts it.
start_client() { # start_client <keep-alive>
    if [ "$CLIENT_MODE" = "container" ]; then
        docker exec -u gnosisvpn "$CLIENT_CONTAINER" gnosis_vpn-ctl start-client "$1"
    else
        ctl start-client "$1"
    fi
}

# place_file <src> <dest> -> never replaces a different file: this is your own home, maybe your real identity.
place_file() {
    if [ -e "$2" ] && ! cmp -s "$1" "$2"; then
        echo "$2 already exists and differs from $1; move it away first" >&2
        exit 2
    fi
    cp "$1" "$2"
}

is_connected_to() { # is_connected_to <id>
    [ "$(ctl_json status | jq -r '.data.connection | select(.type == "connected") | .destination')" = "$1" ]
}

# connecting and reconnecting are .connection types too; a teardown can outlive the switch to disconnected
is_disconnected() {
    ctl_json status | jq -e '
        .data
        | .connection.type == "disconnected"
          and ((.disconnecting // []) | length == 0)
    ' >/dev/null
}

is_running() { ctl_json status | jq -e '.data.run_mode.type == "running"' >/dev/null 2>&1; }

has_destinations() { ctl_json status | jq -e '.data.destinations | length > 0' >/dev/null 2>&1; }

# Exits as the app's Auto picks them (gnosis_vpn-app src/utils/destinations.ts bestExit). Client 1.5.2 and later: the daemon's own
# order, best first, of the exits ready to connect that have a quality score (bars 80/60/40), with a free slot when measured.
# Older clients have percent_of_best instead: most bars (cut at 90/60/25), then id.
# Concurrent clients all landing on the same "best" exit is the load this test measures.
ranked_exits() {
    ctl_json status | jq -c '
        [.data.destinations[]
         | select((.route_health.state.type == "routable" or .route_health.state.type == "ready")
                  and (.route_health.quality != null or .route_health.percent_of_best != null))
         | (.route_health.quick_probe
            | if . == null then null elif .type == "checked" then . elif .type == "checking" then .last else null end
           ) as $check
         | select($check == null or $check.load.slots.available > 0)
         | .route_health.quality.score as $s
         | .route_health.percent_of_best as $p
         | {id: .destination.id, score: $s, percent_of_best: $p, slots: $check.load.slots,
            bars: (if $s != null then (if $s >= 80 then 4 elif $s >= 60 then 3 elif $s >= 40 then 2 else 1 end)
                   else (if $p >= 90 then 4 elif $p >= 60 then 3 elif $p >= 25 then 2 else 1 end) end)}]
        | if all(.[]; .score == null) then sort_by(-.bars, .id) else . end'
}
has_best_exit() { ranked_exits | jq -e 'length > 0' >/dev/null 2>&1; }

wait_for() { # wait_for <fn> <timeout_s> <label> [<arg>]
    local fn="$1" to="$2" label="$3" arg="${4:-}" i=0
    while [ "$i" -lt "$to" ]; do
        "$fn" ${arg:+"$arg"} && return 0
        sleep 3
        i=$((i + 3))
    done
    echo "!! timeout waiting for $label (${to}s)"
    return 1
}

ensure_disconnected() {
    is_disconnected && return 0
    ctl disconnect >/dev/null 2>&1
    wait_for is_disconnected "$DISCONNECT_TIMEOUT" "disconnect"
}

# ─── Preflight ─────────────────────────────────────────────────────────────────

for cmd in jq curl; do
    command -v "$cmd" >/dev/null 2>&1 || {
        echo "missing required command: $cmd" >&2
        exit 2
    }
done

if [ "$CLIENT_MODE" = "container" ]; then
    command -v docker >/dev/null 2>&1 || {
        echo "missing required command: docker" >&2
        exit 2
    }
    if [ "$(docker inspect "$CLIENT_CONTAINER" 2>/dev/null | jq -r '.[0].State.Running // "false"')" != "true" ]; then
        echo "container '$CLIENT_CONTAINER' is not running — run 'just up' first" >&2
        exit 2
    fi
    docker image inspect "$E2E_IMAGE" >/dev/null 2>&1 || {
        echo "image '$E2E_IMAGE' not found — run 'just build-e2e' first" >&2
        exit 2
    }
else
    command -v "$GVPN_CTL" >/dev/null 2>&1 || {
        echo "missing $GVPN_CTL (set GVPN_CTL)" >&2
        exit 2
    }
fi

# spawn_daemon -> starts gnosis_vpn-root under sudo, the worker as you, and waits for Running.
# gnosis_vpn-root needs root for the WireGuard interface and routing table, exactly as
# gnosis_vpn-system_tests does; sudo -v first so a long run does not hit a prompt later.
spawn_daemon() {
    local missing=""
    for v in GVPN_ROOT_BIN GVPN_WORKER_BIN GVPN_CONFIG GVPN_IDENTITY_FILE GVPN_IDENTITY_PASS GVPN_BLOKLI_URL; do
        [ -z "$(eval printf '%s' "\$$v")" ] && missing="$missing $v"
    done
    if [ -n "$missing" ]; then
        echo "--client-mode spawn needs:$missing" >&2
        exit 2
    fi
    if [ "$(id -u)" -eq 0 ]; then
        echo "run as your own user, not root: root may not own the worker" >&2
        exit 2
    fi

    sudo -v
    # A tour outlives sudo's 5-minute timestamp, so teardown would re-prompt for a password
    # long after the terminal moved on. Refresh it in the background until cleanup stops us.
    (while :; do
        sudo -n -v 2>/dev/null || exit
        sleep 60
    done) &
    SUDO_KEEPALIVE_PID=$!

    # The worker reads its identity and Safe cache only from your home, per network.
    local network data_dir cache_dir pass_file
    network=$(curl -fsS --max-time 10 "${GVPN_BLOKLI_URL%/}/graphql" \
        -H 'content-type: application/json' \
        -d '{"query":"{ chainInfo { ... on ChainInfo { network } } }"}' |
        jq -er '.data.chainInfo.network') || {
        echo "cannot query chainInfo.network from $GVPN_BLOKLI_URL" >&2
        exit 2
    }
    if [ "$(uname)" = "Darwin" ]; then
        data_dir="$HOME/Library/Application Support/GnosisVPN/networks/$network"
        cache_dir="$HOME/Library/Caches/GnosisVPN/networks/$network"
    else
        data_dir="$HOME/.local/share/gnosisvpn/networks/$network"
        cache_dir="$HOME/.cache/gnosisvpn/networks/$network"
    fi
    mkdir -p "$data_dir" "$cache_dir"
    chmod 0700 "$data_dir"
    place_file "$GVPN_IDENTITY_FILE" "$data_dir/hopr.id"
    pass_file=$(mktemp)
    printf %s "$GVPN_IDENTITY_PASS" >"$pass_file"
    place_file "$pass_file" "$data_dir/hopr.pass"
    rm -f "$pass_file"
    # without the .safe the client onboards a new, unfunded Safe and sits in preparing_safe forever
    [ -n "$GVPN_IDENTITY_SAFE" ] && place_file "$GVPN_IDENTITY_SAFE" "$cache_dir/hopr.safe"
    chmod 0600 "$data_dir/hopr.id" "$data_dir/hopr.pass"

    echo "-- spawning gnosis_vpn-root (log $SPAWN_LOG)"
    # The packaged service sets GNOSISVPN_FORCE_STATIC_ROUTING; pass it on so a gate runs what ships.
    sudo RUST_LOG="${DAEMON_LOG_LEVEL:-info,gnosis_vpn_root=debug,gnosis_vpn_lib=debug}" \
        ${GNOSISVPN_FORCE_STATIC_ROUTING:+"GNOSISVPN_FORCE_STATIC_ROUTING=$GNOSISVPN_FORCE_STATIC_ROUTING"} \
        "$GVPN_ROOT_BIN" \
        --config-path "$GVPN_CONFIG" \
        --hopr-blokli-url "$GVPN_BLOKLI_URL" \
        --worker-binary "$GVPN_WORKER_BIN" \
        --allow-insecure \
        --log-file "$SPAWN_LOG" &
    SPAWNED_DAEMON=1

    # Root's socket answers once it has queried blokli; only then does start-client spawn the worker.
    local i=0
    until start_client 4h >/dev/null 2>&1; do
        i=$((i + 1))
        if [ "$i" -ge "$SPAWN_READY_TRIES" ]; then
            echo "start-client kept failing for $((SPAWN_READY_TRIES * 2))s (see $SPAWN_LOG)" >&2
            exit 2
        fi
        sleep 2
    done

    # A spawned worker sits in Init for a while; a tour started there finds no destinations.
    i=0
    while [ "$i" -lt "$SPAWN_READY_TRIES" ]; do
        if is_running; then
            echo "-- daemon up (run_mode Running)"
            return 0
        fi
        sleep 2
        i=$((i + 1))
    done
    echo "worker did not reach run_mode Running within $((SPAWN_READY_TRIES * 2))s (see $SPAWN_LOG)" >&2
    exit 2
}

# Container mode gets its node deps baked in by the Dockerfile; host/spawn drive the harness
# straight off this checkout, so they need node_modules present locally.
if [ "$CLIENT_MODE" != "container" ] && [ ! -d "$HERE/node_modules" ]; then
    command -v npm >/dev/null 2>&1 || {
        echo "npm not found — needed to install the harness deps for ${CLIENT_MODE} mode (try: nix develop)" >&2
        exit 2
    }
    echo "-- installing harness node deps (npm ci)"
    (cd "$HERE" && npm ci --omit=dev) || {
        echo "npm ci failed in $HERE" >&2
        exit 2
    }
fi

[ "$CLIENT_MODE" = "spawn" ] && spawn_daemon

if ! ctl_json status | jq -e '.type == "status"' >/dev/null; then
    echo "cannot reach the client's control socket via ${CLIENT_MODE} mode" >&2
    exit 2
fi

# The worker returns to idle mode once its start-client keep-alive expires,
# which leaves the socket answering but run_mode not_running and every route_health null.
if ctl_json status | jq -e '.data.run_mode.type == "not_running"' >/dev/null; then
    echo "-- worker idle; starting client (keep-alive ${WORKER_KEEPALIVE})"
    start_client "$WORKER_KEEPALIVE" >/dev/null || {
        echo "failed to start the client worker" >&2
        exit 2
    }
    for _ in $(seq 1 "$WORKER_START_TRIES"); do
        is_running && break
        sleep 5
    done
fi

RANKED_EXITS="[]"
[ ${#EXITS[@]} -gt 0 ] && EXIT_SELECT=given
if [ ${#EXITS[@]} -eq 0 ]; then
    # A v7 config may list no exits; the node discovers them on-chain once running, in one snapshot.
    wait_for has_destinations "$DEST_READY_TIMEOUT" "exit discovery" || true
    if [ "$EXIT_SELECT" = best ]; then
        wait_for has_best_exit "$DEST_READY_TIMEOUT" "a routable, graded exit" || true
        RANKED_EXITS="$(ranked_exits || echo '[]')"
        best="$(printf '%s' "$RANKED_EXITS" | jq -r '.[0].id // empty')"
        [ -n "$best" ] && EXITS+=("$best")
    else
        # not mapfile: macOS ships bash 3.2
        while IFS= read -r dest_id; do
            [ -n "$dest_id" ] && EXITS+=("$dest_id")
        done < <(ctl_json status | jq -r '.data.destinations[].destination.id')
    fi
fi
if [ ${#EXITS[@]} -eq 0 ]; then
    echo "no destinations configured on the client" >&2
    exit 2
fi

# ─── Run setup ─────────────────────────────────────────────────────────────────

# Drawn once per run so every exit is compared on the same video.
YT_VIDEO_INDEX="${YT_VIDEO_INDEX:-$RANDOM}"

TS="$(date -u +%Y%m%dT%H%M%SZ)"
OUTDIR="$E2E_OUT_DIR/$TS"
mkdir -p "$OUTDIR"
echo "== e2e run $TS -> $OUTDIR =="
echo "== destinations: ${EXITS[*]} =="
# What "best" chose from; kept so a run's exit choice can be checked afterwards.
printf '%s\n' "$RANKED_EXITS" >"$OUTDIR/exit-ranking.json"
echo '[]' >"$OUTDIR/connect-fallbacks.json"

STARTED_OBSCURA=""
cleanup() {
    local rc=$?
    trap - EXIT INT TERM
    [ "$CLIENT_MODE" = "container" ] && docker rm -f "$SIDECAR_NAME" >/dev/null 2>&1
    [ -n "$STARTED_OBSCURA" ] && kill "$STARTED_OBSCURA" 2>/dev/null
    ctl disconnect >/dev/null 2>&1
    # We started the daemon, so we stop it — leaving a full-tunnel client running would
    # keep capturing this machine's traffic after the suite exits.
    if [ "$SPAWNED_DAEMON" -eq 1 ]; then
        echo "-- stopping spawned gnosis_vpn-root"
        [ -n "$SUDO_KEEPALIVE_PID" ] && kill "$SUDO_KEEPALIVE_PID" 2>/dev/null
        sudo pkill -f "$(basename "$GVPN_ROOT_BIN")" 2>/dev/null || true
        sudo pkill -f "$(basename "$GVPN_WORKER_BIN")" 2>/dev/null || true
    fi
    exit "$rc"
}
trap cleanup EXIT INT TERM

if [ "$CLIENT_MODE" != "container" ]; then
    if ! curl -sf --max-time 3 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1; then
        echo "== starting obscura serve =="
        # obscura's own page.goto deadline defaults to 30s, below the harness's
        # NAV_TIMEOUT_MS, so heavy pages died on obscura's clock, not ours.
        OBSCURA_NAV_TIMEOUT_MS="${OBSCURA_NAV_TIMEOUT_MS:-${NAV_TIMEOUT_MS:-90000}}" \
            "$OBSCURA" serve --port "$CDP_PORT" --stealth >"$OUTDIR/obscura-serve.log" 2>&1 &
        STARTED_OBSCURA=$!
        for _ in $(seq 1 20); do
            curl -sf --max-time 2 "http://127.0.0.1:${CDP_PORT}/json/version" >/dev/null 2>&1 && break
            sleep 0.5
        done
    fi
fi

# repo_commit <dir> -> short rev, or empty if it isn't a checkout
repo_commit() { git -C "$1" rev-parse --short HEAD 2>/dev/null; }

ensure_disconnected >/dev/null
BASELINE_TRACE="$(curl -s --max-time 8 https://cloudflare.com/cdn-cgi/trace 2>/dev/null | tr '\n' ';')"

jq -n \
    --arg run_ts "$TS" \
    --arg exits "$(
        IFS=,
        echo "${EXITS[*]}"
    )" \
    --arg client_mode "$CLIENT_MODE" \
    --arg exit_select "$EXIT_SELECT" \
    --arg testenv_commit "$(repo_commit "$HERE/..")" \
    --arg client_commit "${GATE_CLIENT_COMMIT:-$(repo_commit "${GVPN_CLIENT_DIR:-$HERE/../../gnosis_vpn-client}")}" \
    --arg server_commit "$(repo_commit "${GVPN_SERVER_DIR:-$HERE/../../gnosis_vpn-server}")" \
    --arg hoprd_commit "$([ -n "${GATE_HOPRD_VERSION:-}" ] || repo_commit "${HOPRD_DIR:-$HERE/../../hoprd}")" \
    --arg cluster_size "${CLUSTER_SIZE:-}" \
    --arg server_count "${SERVER_COUNT:-}" \
    --arg hops "${HOPS:-}" \
    --arg quick "$QUICK" \
    --arg browser "$BROWSER" \
    --arg network "${GATE_NETWORK:-}" \
    --arg identity "${GVPN_IDENTITY:-}" \
    --arg hoprd_version "${GATE_HOPRD_VERSION:-}" \
    --arg client_version "${GATE_CLIENT_VERSION:-}" \
    --arg download_runs "$DOWNLOAD_RUNS" \
    --arg download_window "$DOWNLOAD_WINDOW_SECS" \
    --arg download_url "${DOWNLOAD_URL:-}" \
    --arg ping_targets "$PING_TARGETS" \
    --arg machine "$(uname -sm)" \
    --arg disconnected_baseline_trace "$BASELINE_TRACE" \
    '{
       run_ts: $run_ts, exits: $exits, exit_select: $exit_select, client_mode: $client_mode, quick: ($quick == "1"),
       browser: ($browser == "1"),
       gate: { network: $network, identity: $identity, hoprd_version: $hoprd_version,
               client_version: $client_version },
       download: { runs: ($download_runs | tonumber), window_secs: ($download_window | tonumber), url: $download_url },
       commits: { testenv: $testenv_commit, gnosis_vpn_client: $client_commit,
                  gnosis_vpn_server: $server_commit, hoprd: $hoprd_commit },
       stack: { cluster_size: $cluster_size, server_count: $server_count, hops: $hops },
       ping_targets: $ping_targets, machine: $machine,
       disconnected_baseline_trace: $disconnected_baseline_trace,
       notes: "headless YouTube/CNN measure page+player load, not DRM video decode; speedtest is an in-page fetch against speed.cloudflare.com __down/__up"
     }' >"$OUTDIR/meta.json"
echo "== wrote meta.json (baseline egress: $BASELINE_TRACE) =="

# ─── Per-exit loop ─────────────────────────────────────────────────────────────

# drive_harness <exit> -> runs the browser harness, writing <OUTDIR>/<exit>.json
drive_harness() {
    local exit_id="$1"
    if [ "$CLIENT_MODE" = "container" ]; then
        docker rm -f "$SIDECAR_NAME" >/dev/null 2>&1
        docker run --rm --name "$SIDECAR_NAME" \
            --network "container:$CLIENT_CONTAINER" \
            --volume "$OUTDIR:/out" \
            --env EXIT="$exit_id" \
            --env OUTDIR=/out \
            --env PING_TARGETS="$PING_TARGETS" \
            --env YT_VIDEO_INDEX="$YT_VIDEO_INDEX" \
            ${NAV_TIMEOUT_MS:+--env NAV_TIMEOUT_MS="$NAV_TIMEOUT_MS"} \
            ${OBSCURA_NAV_TIMEOUT_MS:+--env OBSCURA_NAV_TIMEOUT_MS="$OBSCURA_NAV_TIMEOUT_MS"} \
            ${DOWNLOAD_SECS:+--env DOWNLOAD_SECS="$DOWNLOAD_SECS"} \
            ${UPLOAD_SECS:+--env UPLOAD_SECS="$UPLOAD_SECS"} \
            ${DWELL_MS:+--env DWELL_MS="$DWELL_MS"} \
            ${CRAWL_START:+--env CRAWL_START="$CRAWL_START"} \
            ${CRAWL_HOPS:+--env CRAWL_HOPS="$CRAWL_HOPS"} \
            ${SPEEDTEST_RUNS:+--env SPEEDTEST_RUNS="$SPEEDTEST_RUNS"} \
            "$E2E_IMAGE"
    else
        EXIT="$exit_id" OUTDIR="$OUTDIR" \
            PING_TARGETS="$PING_TARGETS" YT_VIDEO_INDEX="$YT_VIDEO_INDEX" \
            CDP="ws://127.0.0.1:${CDP_PORT}/devtools/browser" \
            node "$HERE/harness.mjs"
    fi
}

# run_harness <exit> -> drives the browser, keeping its output and guaranteeing a record.
# Without this a harness crash left no <exit>.json at all, so the run aggregated to an empty
# summary with nothing explaining why.
run_harness() {
    local exit_id="$1" rc=0
    drive_harness "$exit_id" 2>&1 | tee "$OUTDIR/$exit_id.harness.log"
    rc="${PIPESTATUS[0]}"
    if [ ! -f "$OUTDIR/$exit_id.json" ]; then
        echo "!! harness produced no record for $exit_id (exit $rc); see $exit_id.harness.log"
        fatal_record "$exit_id" "harness failed (exit $rc) — see $exit_id.harness.log"
    fi
}

# fatal_record <exit> <reason> -> the per-exit JSON aggregate.mjs expects when a run never started
fatal_record() {
    jq -n --arg exit "$1" --arg err "$2" '{exit: $exit, fatal_error: $err}' >"$OUTDIR/$1.json"
}

# A user whose Auto pick does not connect tries the next exit; best mode does the same, keeping the miss on record.
EXIT_FALLBACKS="${EXIT_FALLBACKS:-2}"
FALLBACKS_USED=0
exit_failed() { # exit_failed <exit> <reason>
    local next
    next="$(printf '%s' "$RANKED_EXITS" | jq -r '[.[].id] - $ARGS.positional | .[0] // empty' --args "${EXITS[@]}")"
    if [ "$EXIT_SELECT" != best ] || [ "$FALLBACKS_USED" -ge "$EXIT_FALLBACKS" ] || [ -z "$next" ]; then
        fatal_record "$1" "$2"
        return
    fi
    echo "!! $1: $2 — falling back to $next"
    jq --arg exit "$1" --arg err "$2" --arg next "$next" '. + [{exit: $exit, error: $err, fallback: $next}]' \
        "$OUTDIR/connect-fallbacks.json" >"$OUTDIR/connect-fallbacks.json.new"
    mv "$OUTDIR/connect-fallbacks.json.new" "$OUTDIR/connect-fallbacks.json"
    EXITS+=("$next")
    FALLBACKS_USED=$((FALLBACKS_USED + 1))
}

# run_download <exit> -> 100 MB pulls through the still-connected tunnel, <OUTDIR>/<exit>.download.csv
run_download() {
    local exit_id="$1"
    [ "$DOWNLOAD_RUNS" -gt 0 ] || return 0
    if [ "$CLIENT_MODE" = "container" ]; then
        docker run --rm --name "$SIDECAR_NAME" \
            --network "container:$CLIENT_CONTAINER" \
            --volume "$OUTDIR:/out" \
            --env DOWNLOAD_RUNS --env DOWNLOAD_WINDOW_SECS \
            ${DOWNLOAD_URL:+--env DOWNLOAD_URL} \
            ${DOWNLOAD_SLEEP_SECS:+--env DOWNLOAD_SLEEP_SECS} \
            ${DOWNLOAD_HTTP3:+--env DOWNLOAD_HTTP3} \
            --entrypoint /app/download.sh \
            "$E2E_IMAGE" "$exit_id" /out
    else
        "$HERE/download.sh" "$exit_id" "$OUTDIR"
    fi 2>&1 | tee "$OUTDIR/$exit_id.download.log"
}

# By index: a fallback appends to EXITS while the loop runs.
exit_idx=0
while [ "$exit_idx" -lt ${#EXITS[@]} ]; do
    EXIT_ID="${EXITS[$exit_idx]}"
    exit_idx=$((exit_idx + 1))
    echo ""
    echo "======================================================================"
    echo "== DESTINATION $EXIT_ID  $(date -u +%H:%M:%SZ)"
    echo "======================================================================"

    ensure_disconnected

    # Skip fast instead of burning CONNECT_TIMEOUT: route_health already knows when a
    # destination cannot be dialled (not_routable with no plannable path, unrecoverable:
    # not_allowed for a hop count the network refuses). not_routable and a missing route_health
    # are also warm-up states, so poll until routable rather than skipping while the client settles.
    rh_waited=0
    while :; do
        rh_state="$(ctl_json status | jq -r --arg id "$EXIT_ID" '
            first(.data.destinations[] | select(.destination.id == $id)) // null
            | if . == null then "unknown"
              elif .route_health == null then "no_route_health"
              elif .route_health.state.type == "unrecoverable" then "unrecoverable: " + .route_health.state.reason.type
              else .route_health.state.type end')"
        [ "$rh_state" = routable ] && break
        [ "$rh_waited" -ge "$DEST_READY_TIMEOUT" ] && break
        [ "$rh_waited" -eq 0 ] && echo "-- waiting up to ${DEST_READY_TIMEOUT}s for $EXIT_ID to become dialable (state: $rh_state)"
        sleep 5
        rh_waited=$((rh_waited + 5))
    done
    rh_reason="$(ctl_json status | jq -r --arg id "$EXIT_ID" '
        .data.destinations[] | select(.destination.id == $id)
        | .route_health.state.reason.error // .route_health.last_error // ""')"
    case "$rh_state" in
    routable) ;;
    *)
        echo "!! $EXIT_ID not connectable (state: $rh_state${rh_reason:+, reason: $rh_reason}) — skipping"
        exit_failed "$EXIT_ID" "not connectable (state: $rh_state${rh_reason:+, reason: $rh_reason})"
        continue
        ;;
    esac

    echo "-- connect $EXIT_ID"
    if ! ctl connect "$EXIT_ID"; then
        echo "!! connect rejected"
        exit_failed "$EXIT_ID" "connect rejected"
        ensure_disconnected
        continue
    fi
    if ! wait_for is_connected_to "$CONNECT_TIMEOUT" "connect $EXIT_ID" "$EXIT_ID"; then
        exit_failed "$EXIT_ID" "connect timeout"
        ensure_disconnected
        continue
    fi

    # The tunnel is up before it is usable: SURBs still have to reach the exit, so probing
    # immediately measures a starved path (or fails outright). Wait before any browsing/speedtest.
    echo "-- connected; settling ${SETTLE_SECS}s for SURBs to reach the exit"
    sleep "$SETTLE_SECS"

    # Recorded as metadata only. In testenv every exit NATs through this host, so loc carries no signal and is never used to skip a destination.
    TRACE="$(curl -s --max-time 20 https://cloudflare.com/cdn-cgi/trace 2>/dev/null | grep -E '^(ip|loc|colo)=' | tr '\n' ' ')"
    echo "-- host egress trace: ${TRACE:-none}"

    ctl_json nerd-stats >"$OUTDIR/$EXIT_ID.nerdstats.json" || true

    if [ "$BROWSER" -eq 1 ]; then
        run_harness "$EXIT_ID"
    else
        # aggregate.mjs keys rows off <exit>.json; a download-only run still needs one
        jq -n --arg exit "$EXIT_ID" '{exit: $exit, browser_skipped: true}' >"$OUTDIR/$EXIT_ID.json"
    fi
    run_download "$EXIT_ID"

    echo "-- disconnect $EXIT_ID"
    ctl disconnect >/dev/null 2>&1
    wait_for is_disconnected "$DISCONNECT_TIMEOUT" "disconnect $EXIT_ID"
    sleep "$COOLDOWN_SECS"
done

echo ""
echo "== aggregating =="
EXIT_ORDER="$(
    IFS=,
    echo "${EXITS[*]}"
)"
# aggregate.mjs exits non-zero when the release-gate verdict fails; that is this script's exit code.
AGGREGATE_RC=0
if [ "$CLIENT_MODE" = "container" ]; then
    # keeps node off the host's dependency list — the image already has it
    docker run --rm \
        --volume "$OUTDIR:/out" \
        --env OUTDIR=/out \
        --env EXIT_ORDER="$EXIT_ORDER" \
        ${GATE_REQUIRED_SITES:+--env GATE_REQUIRED_SITES} \
        --entrypoint node \
        "$E2E_IMAGE" /app/aggregate.mjs || AGGREGATE_RC=$?
else
    OUTDIR="$OUTDIR" EXIT_ORDER="$EXIT_ORDER" node "$HERE/aggregate.mjs" || AGGREGATE_RC=$?
fi

echo "== done -> $OUTDIR =="
# cleanup exits with the last status; a plain `exit` here makes shellcheck lose the trap-only functions (SC2329)
[ "$AGGREGATE_RC" -eq 0 ]
