# Personas: design draft

Scope: #44 (persona runtime) and the "N clients, mixed personas" run from #40.
First personas: **basic** (today's tour), **browser**, **downloader**
(BitTorrent).

## What exists

| Stack            | Where                                                                   | Language                     | Fits personas?                                                                                 |
| ---------------- | ----------------------------------------------------------------------- | ---------------------------- | ---------------------------------------------------------------------------------------------- |
| e2e tour         | `e2e/run.sh`, `harness.mjs`, `download.sh`, `aggregate.mjs`             | bash + node                  | actions yes (browser on obscura, 100 MB curl), loop no: 706 lines of bash already              |
| regression suite | `tests/` (pytest, t01–t33), `suitelib/`, `probes/`, `docker/target`     | Python 3.11, stdlib + pytest | client control, sessions, deadman, UDP call/stream probes, verdicts, TOML: most of the runtime |
| VM runner        | `scripts/vm/vm-run.sh` + `steps/e2e-tour.sh`, gvpn-e2e `04-run-test.sh` | bash                         | yes: runs a step in N guests in parallel, collects results                                     |

## Decision: Python runtime, not pytest, not bash

- **Not bash.** A persona is a seeded weighted loop, a detector running beside
  it, parallel actions and structured events. `run.sh` shows where bash ends.
- **Python, not Node.** The regression suite, its probes (the UDP call and
  stream probes #46 needs) and the target services are Python already, and
  `tomllib` reads the specs. `suitelib.Client` itself does not fit: it drives a
  container through `docker exec` and parses the text status, while a persona
  drives the client in its own guest through the JSON status, as `run.sh` does.
  The one Node piece is the browser: keep `harness.mjs` and call it as an
  action. It is proven against obscura; Playwright over obscura is not.
- **Not pytest as the runner.** A persona is a workload, not an assertion. It
  runs 45 min or forever, and a failure is an event counted against a threshold,
  not an assert that stops the run. pytest stays for the regression suite and
  for offline unit tests of the runtime (RNG, weights, detector, verdict).
- **Not Locust.** Closest model (weighted tasks, wait time), but it runs many
  users in one process on one network; ours is one user per client with its own
  tunnel, and Locust cannot pin a user class to a worker.

## Three layers

```
fleet spec (TOML) ──► fleet run (host side) ──► N guests, 1 persona each ──► events.jsonl ──► fleet verdict + report
                          │                         python3 -m personas run …
                          └─ vm-run.sh per guest (libvirt today, GvpnFleet later)
```

1. **Persona runtime** (in the guest, one per client):
   `python3 -m personas run <persona> --duration 45m --seed S --exit-policy auto --out DIR`.
2. **Fleet run** (host side): reads the spec, maps clients to guests, starts
   every persona in parallel through `vm-run.sh`, collects, writes the fleet
   verdict and report. Replaces gvpn-e2e's `04-run-test.sh`.
3. **Infra** (unchanged): gitops `gvpn-e2e-host` makes one guest per pool
   identity. Guests do not know their persona: it is chosen per run, so the same
   10 guests serve any mix without reprovisioning.

## Persona definitions

`personas/personas.toml`, declarative:

```toml
[basic]                       # today's tour, ported to Python: the release gate and the mixes share one runtime
sequence = ["tour"]

[browser]                     # browses only: no speed tests
actions = { browse = 6, crawl = 3 }
think   = ["5s", "60s"]
session = ["20m", "60m"]      # connected time, then disconnect and reconnect (#44 "hold")
fail    = { action_error_rate = 0.2, session_drops = 0 }

[downloader]
actions = { torrent = 2, http_1g = 2, http_parallel = 1 }
think   = ["10s", "2m"]
session = ["30m", "90m"]
fail    = { stall_s = 60, session_drops = 0 }
```

Loop: seed → `random.Random`; per session: pick an exit by policy → connect (on
timeout fall back to the next ranked exit, as `run.sh` does) → weighted actions
with think time until the session or the duration ends → disconnect.

## Actions

Plain functions `action(ctx) -> outcome`, one event each.

| Action                     | How                                                                                                                                               |
| -------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------- |
| `tour`                     | the run.sh tour in Python: full harness pass (sites, crawl, speedtest, ping), then 3 x 100 MB; judged by the release-gate rule                    |
| `browse`, `crawl`          | `node e2e/harness.mjs` with `HARNESS_ACTION=visit\|crawl`: new single-action mode, obscura started once per persona                               |
| `http_1g`, `http_parallel` | curl, `-w '%{json}'`; parallel = k transfers at once                                                                                              |
| `torrent`                  | `aria2c` on the Ubuntu live-server ISO torrent (3.7 GiB): `--seed-time=0`, capped upload, SHA256 checked against `SHA256SUMS`, file deleted after |
| later (#46)                | `idle`, call and stream via `probes/relprobe.py` / `streamprobe.py` against `docker/target`, chaos                                                |

Torrent metrics: time to metadata and to first byte, average and peak rate,
peers, stalls. Fail: no progress for `stall_s`, checksum mismatch.

## Events, detector, verdict

- `events.jsonl`:
  `ts, client, persona, network, exit, client_version, seed, action, outcome (ok|fail|infra), metrics`.
- Detector (thread beside the loop, polls `ctl status` and wg rx every 2 s):
  Connected left without our disconnect; rx stalled > 60 s while an action
  sends; connect timeout. `PreparingSafe`, funding, exit missing → `infra`.
- Persona verdict: events against its `fail` thresholds. Fleet verdict: FAIL
  when a client fails, PASS when every client passes, else INCONCLUSIVE (infra,
  or a guest that left no verdict).
- Results per persona run: `report.md` (per action n / ok / duration and Mbps
  percentiles / page load; per exit; every event not ok), `results.csv` (one row
  per event), next to `events.jsonl` and `verdict.json`. A fleet run writes the
  same over all clients: `fleet-report.md`, `fleet.csv`, `fleet-verdict.json`.

## Fleet spec: "5 browsers, 2 downloaders, 3 basic"

```toml
network        = "piz-palu-prod"
duration       = "45m"          # omit: always-on (#44 systemd)
seed           = 1207           # client i gets hash(seed, i): any failure replays
exit_policy    = "auto"         # auto: the app's pick (pile-up is real) | spread: round-robin over ranked | <exit id>

[[group]]
persona = "browser"
count   = 5

[[group]]
persona = "downloader"
count   = 2

[[group]]
persona     = "basic"
count       = 3
exit_policy = "spread"
```

`python3 -m personas fleet spec.toml --host H --guests a,b,c` (specs in
`personas/fleets/`): refuses when the spec needs more clients than guests; maps
client i to guest i; runs `scripts/vm/steps/persona.sh` per guest through
`vm-run.sh` with `PERSONA`, `PERSONA_SEED`, `PERSONA_DURATION`,
`PERSONA_EXIT_POLICY`; collects the persona results and writes the fleet report.
The client version is whatever the guests run; the report records it. By default
the step ships this checkout's `personas/` and harness into the guest over its
`--testenv-ref` checkout, so a branch runs before it is pushed (`--no-ship`
turns that off). Host and guests are arguments; gvpn-e2e's `04-run-fleet.sh`
passes its IAP ssh and VM names.

## Torrent caveats

- An exit sees hundreds of TCP/uTP flows and DHT UDP to random peers: a
  different load on its NAT and conntrack than HTTP, which is the point. Exit
  operators may still get abuse reports, even for an Ubuntu ISO.
- The swarm, not only the VPN, sets the speed: record one no-VPN baseline per
  run from the host (as t14 does).
- Disk: 3.7 GiB per download, guest disk 20 GB, deleted after each.

## Phases

1. Runtime, `basic` (wrapped tour), `browser`, `downloader`; one client in one
   guest.
2. Fleet run on the GCP host (branch `em/personas-fleet`, not merged): the 5/2/3
   mix, and up to 50 clients for a scale test.
3. Fleet run on the gitops gvpn-e2e workflow (Proxmox, DynamicVMs, identity
   pools), started from CI: the path that merges.
4. Rest of #44: always-on (systemd), idler, chaos; then #45 Zulip.

## Decisions

1. Python runtime, plain (not pytest as the runner); pytest for its unit tests.
2. BitTorrent through the prod exits: yes.
3. `basic`: the tour is ported to Python.
4. Default exit policy: `auto`.
5. `browser` browses only, no speed tests.
6. `em/personas` (this runtime) is a PR on `feat/e2e-request` (#55) and merges.
   The GCP fleet run (`em/personas-fleet`, with #54's libvirt `vm-run.sh`) stays
   a separate branch: it is not unified with the Proxmox path, which is the
   long-term one.
