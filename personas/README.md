# Personas

One persona drives one Gnosis VPN client on this machine (a guest of the fleet,
or a host running the client) and judges it from what it did. Design and the
fleet spec: [docs/personas-design.md](../docs/personas-design.md). The release
gate (`just release-gate`) is a fleet of them:
[docs/release-gate.md](../docs/release-gate.md).

```sh
nix develop -c just persona basic                       # the release-gate tour once, the app's Auto exit
nix develop -c just persona browser --duration 45m      # browse and crawl, 5-60 s think time
nix develop -c just persona downloader --duration 2h --seed 1207
nix develop -c just persona browser --exit-policy <exit id>
```

Definitions live in `personas.toml`; actions in `actions.py`: `tour`, `browse`,
`crawl`, `http_1g`, `http_parallel`, `ubuntu_image` (an Ubuntu image over HTTPS,
by default the newest 4 GB live-server ISO, hashed while it streams and checked
against `SHA256SUMS`; judged on progress, so running out of time while bytes
still move is ok), `torrent` (the live-server ISO over BitTorrent, checked the
same way, deleted after). The `downloader` pulls one 1.37 GB Ubuntu image
(Raspberry Pi server); the `torrent` persona only torrents.

More personas (#46), each on public endpoints (`HLS_URL`, `UPLOAD_URL`,
`WS_URL`, `HEARTBEAT_URL` override them):

| Persona    | Action                                                | Fails on                                                                   |
| ---------- | ----------------------------------------------------- | -------------------------------------------------------------------------- |
| `streamer` | `stream`                                              | an HLS segment landing after the player's buffer ran dry (underrun)        |
| `uploader` | `upload`                                              | a 200 MB POST that errors or makes no progress for `stall`                 |
| `chatty`   | `chatty`                                              | the WebSocket drops, 3 DNS lookups fail in a row, >10 % of requests fail   |
| `idler`    | `idle`                                                | 3 heartbeats in a row miss (silent tunnel death, SURBs run out)            |
| `human`    | all of the above                                      | a weighted mix with browse and 1 GB pulls; thinks 10-40 min at night (UTC) |
| `chaos`    | `switch_exit`, `reconnect`, `worker_restart`, `netem` | no heartbeat through the tunnel within `chaos_recover_s` (180 s)           |

`netem` puts loss and delay on the uplink with `sudo -n tc`;
`scripts/gvpn-e2e/persona-run.sh` allows that on gvpn-e2e VMs. Elsewhere, or
without the `sch_netem` module, it is `infra`. The `idler` runs for hours: give
it a gvpn-e2e `duration` past 45 min.

Output (`--out`, default `persona-runs/<persona>-<ts>`):

- `report.md`: verdict and reasons, then per action n / ok / not ok, duration
  p50/p95, Mbps p50/p5, page load p50/p95; per exit connects and Mbps; every
  event that was not ok.
- `results.csv`: one row per event
  (`ts, client, persona, network,
  client_version, exit, action, outcome, detail, secs, mbps, load_ms, note,
  error`).
- `events.jsonl`: the same events with every metric (the source of both).
- `verdict.json`: PASS / FAIL / INCONCLUSIVE with reasons and counts.
- `raw/`: harness records and logs, nerd-stats per session.

Exit code: 0 PASS, 1 FAIL, 2 usage, 3 INCONCLUSIVE. `--exit-policy`: `auto`
(default, the app's pick with fallback), `spread:<i>` (start at rank i) or an
exit id. `TORRENT_WORK_DIR` moves the 3.7 GiB download off the output dir.

Before each connect, `auto` and `spread` quick-probe the first `quickprobe_top`
(persona setting, default 3, 0 skips it) exits one at a time with
`gnosis_vpn-ctl quickprobe`, as the app does before Auto trusts an exit, and
wait up to 35 s for each result. `auto` then ranks again, because the checks
feed the quality score. An exit whose quick probe failed, or that has no free
slot, is skipped. Each check is a `quickprobe` event with `status_rtt` and
`slots`. It is reported but not judged.

The client is driven through `gnosis_vpn-ctl -o json` (`GVPN_CTL` overrides the
command); the detector reads `wg0_gnosisvpn`'s rx counter (`WG_IFACE`). The
machine's whole traffic goes through the tunnel while a persona runs.

## Run a fleet on gvpn-e2e (Proxmox)

A fleet spec (`personas/fleets/*.toml`) runs on the hoprnet/gitops gvpn-e2e
workflow: one fresh Proxmox VM per client, the client installed by the workflow,
an identity from its pool (50 on piz-palu-prod), the persona cloned from
`testenv_ref`. Gitops background: `docs/dynamic-vms/gvpn-e2e-guide.md`.

### Setup (once)

1. Your Google address is in `runners` in gitops
   `argocd/apps/gvpn-e2e-tests/values-prod.yaml`.
2. hoprnet/gitops is checked out next to this repo (`../gitops`): the fleet
   calls `../gitops/scripts/gvpn-e2e-run` (`--gvpn-e2e-run` to point elsewhere).
3. The VPN is up.
4. In the gitops dev shell (`kubectl`, `jq`, `gcloud` with
   `gke-gcloud-auth-plugin`):

```sh
cd ../gitops && nix develop
gcloud auth login
gcloud container clusters get-credentials gke-prod --region europe-west3 --project hopr-prod --internal-ip
kubectl auth can-i create workflows.argoproj.io -n gvpn-e2e-tests   # yes
gcloud storage ls gs://hoprnet-gvpn-e2e-logs-prod/ >/dev/null       # results are copied from here
```

### Run 3 clients, 20 min

`fleets/gvpn-e2e-one-each.toml` is one VM each of `basic-quick`, `browser` and
`downloader`. The VMs clone `testenv_ref`, so it must be pushed. From the
testenv root, in the gitops dev shell:

```sh
python3 -m personas gvpn-e2e personas/fleets/gvpn-e2e-one-each.toml --dry-run   # prints the 3 gvpn-e2e-run calls
python3 -m personas gvpn-e2e personas/fleets/gvpn-e2e-one-each.toml
```

`duration` is a hard cap: an action still running at the end (a torrent, a 1 GB
pull) is stopped and logged as `cut`, which is not judged. The VM phase timeout
is `duration` plus 30 min. It takes about 30 to 40 min (VM boot and client
install 4 to 7 min, the personas 20 min, then collection) and prints one line
per group, then the fleet verdict. Exit code: 0 PASS, 1 FAIL, 3 INCONCLUSIVE.

Your own spec, e.g. 3 browsers started 1 min apart (so payments do not hit the
Curvy relayer in one burst):

```toml
network     = "piz-palu-prod"
duration    = "20m"
seed        = 1
testenv_ref = "main"                  # a pushed branch or tag
stagger     = "1m"                     # one gvpn-e2e-run per client; omit for one per group

[[group]]
persona = "browser"
count   = 3
```

After its last action, a fleet client stays connected for `linger` (spec key,
default `120s`), then disconnects, so the exit collects its last PIX deposits
and their SURBs. `--linger` does the same for a local `personas run` (default
0).

`geo_dispersion = N` (top level, or per group) spreads each group's clients
evenly over N host locations (gitops `--geo-dispersion`, 0 to 50). With
`stagger`, each launch starts N clients, one per location, so `count` must be a
multiple of N. N can't exceed the group's `count`.
`fleets/gvpn-e2e-browsers-36-geo.toml` runs every pool identity over 2
locations.

`geo = { "eu/fi-hel" = 2, "us/us-east" = 1 }` (top level, or per group) places
the clients on named sites instead (gitops `--geo`, `<continent>` or
`<continent>/<region>`); the counts sum to the group's `count`, and it can't go
with `geo_dispersion` >= 1. The sites on piz-palu-prod: `eu/fi-hel` (Proxmox),
`eu/de-fra`, `us/us-east` and `asia/sg` (GCE). With `stagger`, each launch is
the smallest one that keeps the proportions: 20/10/10/10 launches 2/1/1/1, ten
times. The fleet report shows each client's host.
`fleets/gvpn-e2e-browsers-4-sites.toml` runs 1 browser on each site.

`lifetime` (spec, e.g. `"1h"`): how long the VMs live, from placement. Default:
the workflow's 2 h, longer when `duration` needs it. It must cover boot,
`duration` and `linger`.

Per group (or spec): `exit_policy`, `duration`; per spec: `blokli_url` and
`client_version`: `stable` (default: the newest release from the download
manifest, resolved when the fleet starts), `snapshot`, `experimental` or a
release such as `1.4.1`.

`client_bin` (spec, e.g. `"main"`): run the binaries of a gnosis_vpn-client
branch, tag or commit over the `client_version` package, which keeps its units
and config. The fleet takes the newest of the branch's last 10 commits whose
merge build succeeded, so a commit still building falls back to the one before.
The VMs hold no GitHub token for a CI artifact, so the fleet puts the binaries
on a prerelease `client-bin-<commit>` of this public repo, once per commit, with
the tarball's sha256 as the first word of its notes. `gh` must be logged in with
write access here. A dry run resolves the commit and publishes nothing.

### Results

`fleet-runs/gvpn-e2e-<ts>/` (`--results` to change):

- `fleet-report.md`, `fleet.csv`, `fleet-verdict.json`: per client verdict,
  actions, exits.
- `NN-group-<i>-<persona>.log`: the `gvpn-e2e-run` output of that group.
- `<workflow>/vm-<i>/`: the persona's files (above) plus the client's
  `worker.log.gz` and `gnosisvpn.log.gz`.

`python3 -m personas collect fleet-runs/gvpn-e2e-<ts> <spec>` redoes the report.

Each VM runs `scripts/gvpn-e2e/persona-run.sh`: it puts the claimed identity in
the client's layout, starts the client as `gvpn`, clones `testenv_ref` and runs
the persona; the results come back as a tar at the end of its stdout. Every VM
of a group runs the same persona; the seed differs by host name.

### Watch, stop, debug

`just fleet-tui` (in a second terminal, from the repo root) follows the newest
run under `fleet-runs/`. It shows the state
(`Running · launches 3/30 collected
· results 5/25`, then `Finished ...`) and a
row per client that turns from the workflow's state into its verdict once its
results are downloaded. The results are unpacked on the way. Each row has the
place (`Helsinki eu/fi-hel`; runs from before #71 only proxmox/gcp), exit,
connects and the time to the first connect, actions, drops and Curvy deposits;
Enter shows the client's events. `e` writes `<run>/fleet-tui.md`, and
`just fleet-tui <run> --export
out.md` does the same without the screen. Results
only leave a VM when its run ends, so a client stays `Running` until then.

```sh
kubectl -n gvpn-e2e-tests get workflows
kubectl -n gvpn-e2e-tests patch workflow <name> --type merge -p '{"spec":{"shutdown":"Stop"}}'   # never Terminate
kubectl -n gvpn-e2e-tests logs -l workflows.argoproj.io/workflow=<name> --all-containers --prefix
```

The pods of a run are deleted 10 min after it ends: read the logs before. A
group log with `could not copy gs://...` means the run failed before any VM had
logs; the `bootstrap` pod log says why.

`just test-scripts` runs the offline tests (`personas/tests`, a fake ctl).
