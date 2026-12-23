# Release gate

Run this before a Gnosis VPN client release. The gate runs a fleet of real
clients on `piz-palu-prod` through the gitops gvpn-e2e workflow. It passes only
if every client passes.

```sh
just release-gate --dry-run                   # prints the 11 gvpn-e2e-run calls, starts nothing
just release-gate                             # the snapshot build
just release-gate --client-version 1.6.0      # a release, or stable
```

Exit code: 0 PASS, 1 FAIL, 2 cannot start (setup, see below), 3 INCONCLUSIVE. At
the end it prints `fleet-report.md`. All results go to
`fleet-runs/release-gate-<UTC time>/`.

## What it runs

Spec:
[`personas/fleets/gvpn-e2e-release-gate.toml`](../personas/fleets/gvpn-e2e-release-gate.toml).

| clients | persona      | where                                                                           | what it does                                                           |
| ------- | ------------ | ------------------------------------------------------------------------------- | ---------------------------------------------------------------------- |
| 1       | `downloader` | Proxmox, launched first                                                         | one 1.37 GB Ubuntu image over HTTPS, sha256 checked                    |
| 20      | `basic`      | 2 host locations (Proxmox Helsinki, GCE Frankfurt), one per location per launch | the release tour once: sites, crawl, speed test, ping, then 3 × 100 MB |

- **Client:** the `snapshot` channel. The workflow installs it from
  `download.gnosisvpn.io`. The report header shows the version each client
  actually ran (`installed:`), since the channel can move during a run.
- **Why the downloader:** 1.37 GB through the tunnel spends the client's PIX
  allocation, so it pays new deposits mid-transfer (one per ~0.5 GB), while the
  `basic` users load the network. Alone on gvpn-e2e it took 17 min at 10.9 Mbps
  with 3 deposits; at the 4 to 6 Mbps seen on other runs it takes 30 to 45 min.
  A pull still running at the run's end is judged on progress: still moving
  bytes is ok. No bytes for 120 s (stalled), an error, a checksum mismatch, a
  session drop or an rx stall fails it. A refill of the deposit pool from the
  Safe needs ~2.6 GB, more than the gate moves. The gate doesn't check the
  re-allocation itself yet.
- **Launches:** the downloader first, then every 30 s a launch of 2 `basic`
  clients, so the 20 come up in 10 launches over 5 min. A burst of 20 at once
  would hit the payment relayer and the placement together.
- **Exits:** each client takes the app's Auto exit (quick probe of the top 3
  exits first).
- **Duration:** 30 min for `basic`, 45 min for the downloader. It's a hard cap:
  a `basic` tour still running then is logged as `cut` and not judged.

## Verdict

Each client gets PASS, FAIL or INCONCLUSIVE. The gate is PASS only if all 21
clients are PASS.

| persona      | FAIL when                                                                                                                                                                                               |
| ------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `basic`      | the tour fails: one of wikipedia, bbc, github or amazon doesn't load, nor on one retry (`retried` in the tour's metrics), or the harness dies. Also any session drop or rx stall (wg rx flat for 60 s). |
| `downloader` | its pull fails: stalled (no bytes for 120 s), not HTTP 200, a curl error, a checksum mismatch. Also any session drop or rx stall (120 s).                                                               |

- **INCONCLUSIVE:** an infra event (the client never got going, for example the
  node wasn't registered or the preflight failed), or nothing ran. A client with
  no results at all counts as MISSING, which is never a pass.
- **On INCONCLUSIVE:** run it again. If it repeats, look at the `why` column and
  the VM logs before blaming the client.
- **On FAIL:** don't release. Open an issue with `fleet-report.md` attached and
  the guests that failed. Each VM's `report.md`, `events.jsonl` and client logs
  are in `fleet-runs/release-gate-<ts>/<workflow>/vm-<i>/`.

Persona details and failure modes for every action:
[`personas/README.md`](../personas/README.md) and
[`docs/personas-design.md`](personas-design.md).

## Before you run

- The shared Safe funded: a client whose deposit pool is empty refills it with
  35.35 wxHOPR, up to ~740 for all 21. If the Safe can't cover it, connects time
  out and the gate reads FAIL, not INCONCLUSIVE.
- VPN up, and you're listed in `runners` in gitops
  `argocd/apps/gvpn-e2e-tests/values-prod.yaml`.
- hoprnet/gitops checked out next to this repo (`../gitops`); the gate calls
  `../gitops/scripts/gvpn-e2e-run`.
- In the gitops dev shell (`cd ../gitops && nix develop`), with `gcloud` logged
  in and the gke-prod credentials fetched (`--internal-ip`), as in gitops
  `docs/dynamic-vms/gvpn-e2e-guide.md`.

Then, from this repo in that shell, inside `tmux` (it takes 45 to 70 min):
`just release-gate`. Before launching anything it checks the gitops script,
kubectl access and the gcloud account; if one fails it exits 2 and says which.

To abort, stop each of the gate's workflows with `Stop`, never `Terminate`, so
the VMs are cleaned up:
`kubectl -n gvpn-e2e-tests patch workflow <name> --type merge -p '{"spec":{"shutdown":"Stop"}}'`.
If the logs didn't come back, rebuild the report from the fetched ones with
`python3 -m personas collect <results dir> <spec>`.

## Time and cost

- **Launch to verdict:** 45 to 70 min, set by the last `basic` launch: 5 min of
  launches, VM boot 3 to 7 min, the 30 min tour cap, then up to 25 min of
  download until the exit can collect its PIX deposit, and the logs. The
  downloader alone took 25 min. An estimate, to be replaced by the first
  measured gate run.
- **Identities:** 21 of the 50 in the pool. Another fleet started during the
  gate can make claims fail, so don't run two at once.
- **Cost:** about half the `basic` clients run on paid GCE VMs for about 45 min.
  Every client pays its relay tickets from the shared Safe. To be measured on
  the first run.

## Changing the gate

The spec is what the gate is: change it in a reviewed PR, never on the command
line. The VMs clone `testenv_ref` (`main`), so changes to personas or actions
only reach the gate after they merge. To try a pushed branch before that:
`just release-gate --testenv-ref em/my-branch`.
