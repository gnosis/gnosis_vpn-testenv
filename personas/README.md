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

A fleet (`personas/fleets/*.toml`, groups of persona x count) runs from a host
that reaches the guests' KVM host:
`just fleet personas/fleets/one-each.toml
--host user@kvm-host --guests vm-a,vm-b,vm-c`.
Output in `fleet-runs/<network>-<ts>/`: `fleet-report.md`, `fleet.csv`,
`fleet-verdict.json`, and per guest the vm-run dir with that persona's results.

`just test-scripts` runs the offline tests (`personas/tests`, a fake ctl).
