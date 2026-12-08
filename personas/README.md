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

Output (`--out`, default `persona-runs/<persona>-<ts>`): `events.jsonl` (one
line per connect, action, disconnect and detector finding), `verdict.json` (PASS
/ FAIL / INCONCLUSIVE with reasons and counts), `raw/` (harness records and
logs, nerd-stats per session). Exit code: 0 PASS, 1 FAIL, 2 usage, 3
INCONCLUSIVE.

The client is driven through `gnosis_vpn-ctl -o json` (`GVPN_CTL` overrides the
command); the detector reads `wg0_gnosisvpn`'s rx counter (`WG_IFACE`). The
machine's whole traffic goes through the tunnel while a persona runs.

`just test-scripts` runs the offline tests (`personas/tests`, a fake ctl).
