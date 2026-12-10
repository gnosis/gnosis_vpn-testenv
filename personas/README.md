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

On the gitops gvpn-e2e workflow (Proxmox DynamicVMs; runner access and VPN
needed, see gitops `docs/dynamic-vms/gvpn-e2e-guide.md`), a fleet spec runs as
one `gvpn-e2e-run` per group, in parallel. With `stagger = "1m"` in the spec it
runs one `gvpn-e2e-run` per client instead, started that far apart, so payments
do not hit the Curvy relayer in one burst (VM boot time still varies the real
spacing):

```sh
python3 -m personas gvpn-e2e personas/fleets/gvpn-e2e-one-each.toml   # --dry-run prints the calls
python3 -m personas collect fleet-runs/gvpn-e2e-<ts> personas/fleets/gvpn-e2e-one-each.toml   # redo the report
```

Each VM runs `scripts/gvpn-e2e/persona-run.sh`: it puts the claimed identity in
the client's layout, starts the client as `gvpn`, clones `testenv_ref` (pushed)
and runs the persona; it prints the results at the end of its stdout, which the
workflow stores. The results dir gets `fleet-report.md`, `fleet.csv`,
`fleet-verdict.json` and per VM `<workflow>/vm-<i>/` with the persona's files.
Every VM of a group runs the same persona; the seed differs by host name. The
results also carry the client's `worker.log.gz` and `gnosisvpn.log.gz`.

`just test-scripts` runs the offline tests (`personas/tests`, a fake ctl).
