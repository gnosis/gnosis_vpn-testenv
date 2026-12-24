# End-to-end browser tests

Repeatable end-to-end measurement of every Gnosis VPN destination from a real
headless browser. For each destination it browses real sites, crawls a light
site link-by-link, runs a Cloudflare speedtest, and samples ICMP latency —
dumping everything to JSON + CSV so a run **before** a change can be diff'd
against a run **after**.

The VPN is full-tunnel, so no proxy config is needed: once a destination is
connected, all traffic from inside the tunnel's network namespace egresses
through it.

## Run

```sh
just up                              # bring the whole stack up
just e2e                             # the one exit the app's Auto would pick
just e2e --exits all                 # every destination the client reports
just e2e --quick                     # short profile, a couple of minutes
just e2e --destination node-<peer-id>
just down
```

`just e2e` builds the sidecar image first. Nothing has to be spawned by hand.

## Three ways to run it

| Mode                                            | What it targets                                               | Who owns the client                                                 |
| ----------------------------------------------- | ------------------------------------------------------------- | ------------------------------------------------------------------- |
| `just e2e` (default, `--client-mode container`) | the local testenv stack                                       | `just up` — the suite attaches to the `gnosis_vpn-client` container |
| `just e2e-on-network` (`--client-mode spawn`)   | a real network (jura-dev etc)                                 | **the suite** — it starts and stops `gnosis_vpn-root` itself        |
| `just e2e --client-mode host`                   | whatever a client already running on this host is attached to | you, out of band                                                    |

`spawn` mirrors how `system-tests` works: the justfile stages identity/config,
and the test owns the daemon lifecycle instead of requiring a pre-running one.
It needs `sudo` (`gnosis_vpn-root` creates the WireGuard interface and edits the
routing table), exactly as `just system-tests` does.

### Against a real network (jura-dev etc)

Point it at a client config, an identity, and a Blokli URL; it starts its own
`gnosis_vpn-root`, runs the tour, and stops it again.

```sh
sudo -v && \
E2E_ROOT_BINARY=../gnosis_vpn-client/target/release/gnosis_vpn-root \
E2E_WORKER_BINARY=../gnosis_vpn-client/target/release/gnosis_vpn-worker \
E2E_CONFIG=../jura-dev.toml \
E2E_IDENTITY_FILE="$HOME/.config/gnosisvpn-hopr.id" \
E2E_IDENTITY_PASS_FILE="$HOME/.config/gnosisvpn-hopr.pass" \
E2E_BLOKLI_URL=https://blokli.jura.dev.gnosisvpn.io \
  nix develop -c just e2e-on-network --quick
```

| Variable                 | Required | What it is                                                                                                   |
| ------------------------ | -------- | ------------------------------------------------------------------------------------------------------------ |
| `E2E_ROOT_BINARY`        | yes      | `gnosis_vpn-root` built for **this** host (`cargo build --release` in the client repo)                       |
| `E2E_WORKER_BINARY`      | yes      | `gnosis_vpn-worker`, same build                                                                              |
| `E2E_CONFIG`             | yes      | client config holding the `[destinations.*]` to test                                                         |
| `E2E_IDENTITY_FILE`      | yes      | HOPR identity (`*.id`)                                                                                       |
| `E2E_IDENTITY_PASS_FILE` | yes      | file containing that identity's password (a file, not the password itself, so it stays out of shell history) |
| `E2E_IDENTITY_SAFE_FILE` | no       | defaults to the `.safe` sitting next to the identity                                                         |
| `E2E_BLOKLI_URL`         | yes      | Blokli endpoint for the network                                                                              |

**Reuse your existing safe.** The `.safe` file must accompany the identity —
without it the client cannot find its safe association and onboards a brand new,
unfunded one instead, parking in `run_mode: preparing_safe` forever. The recipe
picks up `<identity>.safe` automatically and warns loudly if it is missing.

**Destinations** are whatever `gnosis_vpn-ctl status` reports: those
`E2E_CONFIG` defines plus, with a `version = 7` config, the exits the client
discovers on-chain (the run waits up to `DEST_READY_TIMEOUT` for the first
discovery). By default (`--exits best`) the run tests one of them: the exit the
app's Auto picks (the first of the daemon's order that is ready to connect, has
a quality score and a free slot when measured). Concurrent clients converging on
that exit is the load the run measures. `exit-ranking.json` in the run directory
lists what it chose from. `--exits all` tours every destination;
`--destination <id>` (repeatable) names them.

`sudo` is required — `gnosis_vpn-root` creates the WireGuard interface and edits
the routing table, exactly as `just system-tests` does. The suite keeps the sudo
timestamp alive so a long tour does not re-prompt at teardown.

The worker runs as you: the suite copies the identity, password and `.safe` into
your own per-network dirs (`~/.local/share/gnosisvpn/networks/<network>/`, macOS
`~/Library/Application Support/GnosisVPN/networks/<network>/`) and runs
`start-client` itself. An existing file there is reused if identical; a
different one stops the run rather than replacing what may be your real
identity.

`nix develop` matters: `spawn` and `host` modes drive obscura **on this
machine**, because a container cannot join a macOS host's network namespace. The
dev shell supplies obscura and node, and the harness's node deps are installed
on first run. Container mode needs neither.

> **Full tunnel.** While the suite runs, this machine's traffic egresses through
> the exit under test. The daemon it started is stopped on exit, including on
> Ctrl-C. If something wedges: `sudo pkill -f gnosis_vpn-root`.

## How it runs

```
host                                  docker
────                                  ──────
e2e/run.sh  ──ctl──►  docker exec gnosis_vpn-client gnosis_vpn-ctl
     │
     └─ docker run --rm --network container:gnosis_vpn-client  gnosis_vpn-e2e
              │
              ├─ obscura serve --port 9222 --stealth
              └─ node harness.mjs
```

The client container's network namespace is the only place the full-tunnel
`0.0.0.0/1` + `128.0.0.0/1` WireGuard routes exist, so the browser and `ping`
run in a sidecar that joins it via `--network container:`. `run.sh` stays on the
host and reaches `gnosis_vpn-ctl` through `docker exec`, so no socket is
bind-mounted.

`--client-mode host` instead drives a client running natively on this host
(`just up-client-on-host`, or a remote network like jura-dev) and starts obscura
on the host. That mode needs `node` and `obscura` on `PATH`.

## What it measures (per destination)

- **Site visits** — YouTube, CNN, Wikipedia, BBC, GitHub, Reddit, Amazon:
  per-page DOMContentLoaded / load time, HTTP status, failed sub-requests,
  outcome (`ok` / `http_error` / `timeout` / `error`).
- **YouTube playback** — one video drawn per run from a pool with known native
  ceilings (2160p ×2, 240p). The pick is stored in the JSON so runs stay
  comparable; rotating it stops one edge-cached asset from defining the numbers.
  `run.sh` draws the index once per run (`YT_VIDEO_INDEX`) so every destination
  is compared on the same video. See the caveat below.
- **Link crawl** — from a random Wikipedia article, follow `CRAWL_HOPS`
  (default 5) internal links, timing each hop and never revisiting an article.
  One-shot page loads measure asset weight; this measures how fast you can
  actually move around behind the tunnel.
- **Speedtest** — download / upload Mbps, latency (min/avg/max/median), jitter,
  against `speed.cloudflare.com` `__down`/`__up`. Two passes by default
  (`SPEEDTEST_RUNS`) for within-destination variance.
- **ICMP latency** — continuous `ping` to each `PING_TARGETS` entry for the
  whole destination window: min/avg/max/loss. Default `1.1.1.1` plus the tunnel
  gateway `10.129.0.1` (the wg peer address `gen-config` writes into
  `client.toml`).
- **100 MB downloads** (`download.sh`). After the browser pass, still on the
  same connection, the tour pulls a 100 MB file `DOWNLOAD_RUNS` times (default
  3), 15 s apart. All pulls share a `DOWNLOAD_WINDOW_SECS` budget (default 840).
  Each `curl` is capped at whatever is left of the window, so on a slow exit the
  row is recorded as `truncated` (some bytes) or `stalled` (none) instead of the
  pull overrunning the tour. Every attempt is written to `<ID>.download.csv`.
  See [Downloads](#downloads).
- **Egress trace** — Cloudflare `trace` (`ip`, `loc`, `colo`) recorded as
  **metadata only**. Every testenv exit NATs through the same host, so `loc`
  carries no signal here and never causes a destination to be skipped.

## Output

Written to `$E2E_OUT_DIR/<UTC-timestamp>/` (default
`/tmp/gnosis_vpn-testenv-e2e/<ts>/`):

- `<ID>.json` — full per-destination record (egress, navigations, crawl,
  speedtests, ping).
- `<ID>.nerdstats.json` — `nerd-stats` snapshot (hop path, route rtt, sessions).
- `<ID>.download.csv` — one row per 100 MB pull. Columns: outcome, bytes, Mbps,
  total/DNS/connect/TTFB seconds, negotiated HTTP version, remote IP.
- `summary.csv` — one row per destination, the headline numbers (incl.
  `dl_ok_runs`, `dl_median_mbps`, `dl_http_version`). Also printed to stdout at
  the end of a run, so it can be piped straight into another tool.
- `verdict.json` / `report.md` — the verdict (see [Verdict](#verdict)).
- `meta.json` — run label: timestamp, component commits, `CLUSTER_SIZE` /
  `SERVER_COUNT` / `HOPS`, machine, and the disconnected-baseline egress. **This
  is what makes two runs comparable.**

## Verdict

`aggregate.mjs` judges each destination, and `run.sh` exits with the result:

- **FAIL** if the destination has a `fatal_error` (not connectable, connect
  timeout, harness crash), or if any of `GATE_REQUIRED_SITES` (default
  `wikipedia,bbc,github,amazon`) did not load `ok`.
- **PASS** if every judged destination passes.
- **NOT JUDGED** if nothing was judged (`--no-browser`). The exit code is 0.

Everything else is informational: heavy pages, speedtest and downloads.

## Downloads

The default URL is CacheFly `100mb.test`, which serves 104857600 bytes and
speaks HTTP/3. `speed.cloudflare.com` does not: it answers `http/1.1` even when
h2 is offered. Use `https://proof.ovh.net/files/100Mb.dat` to compare every exit
against one fixed origin instead of each exit's nearest CDN node.

`DOWNLOAD_HTTP3` controls HTTP/3:

- `auto` (the default) uses HTTP/3 when curl advertises the `HTTP3` feature and
  falls back to HTTP/2 otherwise.
- `on` fails if curl has no HTTP/3.
- `off` disables it.

The curl in the `nix develop` shell has HTTP/3. macOS system curl does not
(`CURL_BIN=/opt/homebrew/opt/curl/bin/curl` works). The sidecar image's Debian
curl does not either, so container-mode runs record `HTTP/2`. The negotiated
version is written per row either way.

## Knobs

All env vars, all optional: `NAV_TIMEOUT_MS`, `DOWNLOAD_SECS`, `UPLOAD_SECS`,
`DWELL_MS`, `CRAWL_START`, `CRAWL_HOPS`, `SPEEDTEST_RUNS`, `YT_VIDEO_INDEX`,
`PING_TARGETS`, `SETTLE_SECS`, `CONNECT_TIMEOUT`, `CLIENT_CONTAINER`,
`E2E_IMAGE`, `E2E_OUT_DIR`, `DOWNLOAD_RUNS`, `DOWNLOAD_WINDOW_SECS`,
`DOWNLOAD_SLEEP_SECS`, `DOWNLOAD_URL`, `DOWNLOAD_HTTP3`, `CURL_BIN`,
`GATE_REQUIRED_SITES`. `run.sh --help` lists the flags. `DOWNLOAD_SECS` and
`UPLOAD_SECS` size the in-browser speedtest. The 100 MB pulls use the
`DOWNLOAD_*` knobs above.

Flags: `--download-runs N` (0 turns the pulls off), `--download-window SECS`,
`--download-url URL`, and `--no-browser` (pulls only).

`--quick` is shorthand for
`DOWNLOAD_SECS=20 UPLOAD_SECS=10 CRAWL_HOPS=2
SPEEDTEST_RUNS=1 DOWNLOAD_RUNS=1 DOWNLOAD_WINDOW_SECS=300`.

## Files

| File            | Role                                                                        |
| --------------- | --------------------------------------------------------------------------- |
| `run.sh`        | orchestrator: connect / settle / drive / disconnect / aggregate             |
| `harness.mjs`   | per-destination driver over obscura CDP (browsing, crawl, speedtest, ping)  |
| `aggregate.mjs` | builds `summary.csv`, prints the table, writes `verdict.json` + `report.md` |
| `download.sh`   | 100 MB pulls through the connected tunnel (`<ID>.download.csv`)             |
| `tests/`        | offline bats tests (`just test-scripts`)                                    |
| `Dockerfile`    | sidecar image: node + obscura (pinned per arch) + the harness               |
| `entrypoint.sh` | starts obscura's CDP server, then runs the harness                          |

## Notes & caveats (learned the hard way)

- **obscura ~30 s cap.** obscura aborts any single CDP `page.evaluate`
  (`Runtime.callFunctionOn`) at ~30 s. The speedtest is therefore chunked into
  short Node-orchestrated calls with adaptive sizing, and every in-page fetch
  has an `AbortController` < 30 s so a stall fails gracefully instead of killing
  the run. Don't reintroduce a single long-running `evaluate`. `page.goto`
  shared that 30 s deadline and so failed heavy pages on obscura's clock rather
  than the harness's. `run.sh` and `entrypoint.sh` now launch obscura with
  `OBSCURA_NAV_TIMEOUT_MS` set to `NAV_TIMEOUT_MS` (90 s default), so navigation
  gets the budget the harness intends. There is no CLI flag for it; the env var
  is the only knob. Runs before this change are not comparable on the heavy
  pages.
- **Heavy pages over a capped tunnel.** A 4–5 MB page (YouTube/CNN) may still
  not finish DOMContentLoaded over a ~2 Mbps tunnel → recorded as
  `timeout`/`error`. That's a real signal, not a harness bug. Reddit returns 403
  to the headless UA. Light pages (Wikipedia/BBC/GitHub/Amazon) render fine.
- **Throughput cap.** Download is paced by SURB balancing
  (`[connection.surb_balancing.main] max_surb_upstream`). The speedtest reads
  whatever the tunnel allows — that IS the measurement. Raising the cap needs a
  config edit + client restart.
- **YouTube playback does not actually start under obscura.** The harness asks
  for muted playback and then records `playing`, `width`/`height`, `quality` and
  `played_s`, but in practice obscura leaves the player paused at 0×0 with
  quality `unknown` — so `yt_res` is usually blank. What the watch page
  therefore measures is page + player load, not video decode. The recorded
  fields are there so the number appears by itself if a future obscura build can
  play; the pool entry's `max_res` is the upload's ceiling, never a forced
  target.
- **"connected" ≠ routing.** The control plane can report connected while
  traffic still egresses locally, or while the exit health is flapping. `run.sh`
  waits `SETTLE_SECS` after connect before measuring; raise it if early probes
  look wrong. A destination stuck `not_routable` has no plannable path yet;
  `unrecoverable` needs a config change or an exit upgrade.
