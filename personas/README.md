# Personas

One persona drives one Gnosis VPN client on this machine (a guest of the fleet,
or a host running the client) and judges it from what it did. Design and the
fleet spec: [docs/personas-design.md](../docs/personas-design.md).

```sh
nix develop -c just persona basic                       # the release-gate tour once, the app's Auto exit
nix develop -c just persona browser --duration 45m      # browse and crawl, 5-60 s think time
nix develop -c just persona downloader --duration 2h --seed 1207
nix develop -c just persona browser --exit-policy <exit id>
```

Definitions live in `personas.toml`; actions in `actions.py`: `tour`, `browse`,
`crawl`, `http_1g`, `http_parallel`, `torrent` (the newest Ubuntu live-server
ISO, 3.7 GiB, checked against `SHA256SUMS`, deleted after).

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

The client is driven through `gnosis_vpn-ctl -o json` (`GVPN_CTL` overrides the
command); the detector reads `wg0_gnosisvpn`'s rx counter (`WG_IFACE`). The
machine's whole traffic goes through the tunnel while a persona runs.

## Run a fleet on gvpn-e2e (Proxmox)

A fleet spec (`personas/fleets/*.toml`) runs on the hoprnet/gitops gvpn-e2e
workflow: one fresh Proxmox VM per client, the client installed by the workflow,
an identity from its pool (36 on piz-palu-prod), the persona cloned from
`testenv_ref`. Gitops background: `docs/dynamic-vms/gvpn-e2e-guide.md`.

### Setup (once)

1. Your Google address is in `runners` in gitops
   `argocd/apps/gvpn-e2e-tests/values-prod.yaml`.
2. hoprnet/gitops is checked out next to this repo (`../gitops`): the fleet
   calls `../gitops/scripts/gvpn-e2e-run` (`--gvpn-e2e-run` to point elsewhere).
3. The VPN (Headscale) is up; on Linux, `tailscale up --accept-routes`.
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
testenv_ref = "em/personas-proxmox"   # a pushed branch or tag
stagger     = "1m"                     # one gvpn-e2e-run per client; omit for one per group

[[group]]
persona = "browser"
count   = 3
```

After the persona, the client stays up for `linger` (spec key, default `120s`)
before the VM is deleted, so the exits can settle its PIX deposits.

Per group (or spec): `exit_policy`, `duration`; per spec: `blokli_url` and
`client_version`: `stable` (default: the newest release from the download
manifest, resolved when the fleet starts), `snapshot`, `experimental` or a
release such as `1.4.1`.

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
site (the host's geo, else proxmox/gcp), exit, connects and the time to the first connect, actions, drops and Curvy
deposits; Enter shows the client's events. `e` writes `<run>/fleet-tui.md`, and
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
