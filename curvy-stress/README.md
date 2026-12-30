# Curvy stress test

Drives the Curvy deposit pool of `hopr-strategy` (`CurvyDepositPool`) with N
synthetic payers and payees. There is no VPN client, hoprd session or exit. One
deposit is: allocate from the payer's float, wait until the note is committed
and final, withdraw it to the Safe with the payee's key.

> The production relayer (`https://api.curvy.box`) is shared. Agree a window and
> limits with Curvy before you stress it.

## Run in VMs of the gvpn-e2e workflow

```bash
just curvy-stress-remote 1 burst --payers 1      # 1 VM, 1 deposit
just curvy-stress-remote 10 burst --payers 5     # 10 VMs, 50 deposits at once
CURVY_STRESS_HOURS=3 just curvy-stress-remote 4 soak --payers 5 --rate 2 --duration 1h
CURVY_STRESS_DRY_RUN=1 just curvy-stress-remote 1 burst --payers 1   # builds, prints the call, starts nothing
```

Needs the setup of a persona fleet (`personas/README.md`) and `gh` with write
access here. Each VM claims an identity of the pool, so no fleet run can get the
same one. Nothing in gitops changes: the harness replaces the client install,
the test and the log collection of a normal `gvpn-e2e-run`.

- **All options are per VM**: payers, `--rate`, `--step`, `--max-shield`. A ramp
  stops at the first failure only in the VM that saw it.
- At most 10 payers per VM: each keeps about 190 MB of proving keys loaded, and
  a VM has 4 GB. At most 30 VMs, the limit of one claim. The release gate holds
  21 of the 50 identities from 01:00 UTC.
- Several VMs start the load at one moment, `CURVY_STRESS_START_IN` seconds
  after the launch (default 1200). A VM that is late refuses to start if too
  little time is left to settle, and the run is then INCONCLUSIVE.
- `CURVY_STRESS_HOURS` (default 2) is the life of the VMs. The load is cut 40
  min before that, so that the VM can still withdraw. The start delay counts.
- The first run of a version uploads the harness and Curvy's proving keys (about
  190 MB) to a public prerelease `curvy-stress-<sha>` of this repo.
- `curvy-runs/remote-<time>/report.md` is the merged report,
  `<workflow>/vm-<i>/` holds the report and the log (`results/run.err`) of each.
- A little dust stays in each pool, less than the fee to withdraw it. If the
  withdrawal itself failed, the launcher prints the `drain` command for the
  sealed state that came back with the results.
- **Do not stop the workflow while deposits run.** The VMs are deleted with
  their state, and what is in the pools is lost: about 0.03 wxHOPR per payer in
  a burst with the default amounts.

## Setup on your machine

`just curvy-stress` runs `scripts/curvy-stress.sh` as the identity `emil` of the
sibling `products-ci` checkout (`identities/piz-palu-prod.yaml`) and decrypts
its password with `sops`. `IDENTITY_PASSWORD` in the environment skips `sops`.

- `CURVY_STRESS_IDENTITY_NAME` picks another identity of that file.
- `CURVY_STRESS_NODE=<n>` takes node `n` of the gvpn-e2e pool in `gitops`
  instead. Not while a fleet run is on: nothing claims the node.
- The node needs xDAI for gas. The wxHOPR comes from the Safe.
- **The Safe is shared.** The net cost in the report is its balance before minus
  after, so it is wrong if another node used the Safe during the run.
- **Keep `curvy-state/`.** It holds the payers' identities and the password that
  seals them, and so it owns whatever is still in the pools. Never delete it
  before `drain` reports 0.
- `CURVY_STRESS_STATE_DIR` and `CURVY_STRESS_RELAYER_URL` override the defaults
  (`curvy-state/`, `https://api.curvy.box`).

## Run on your machine

```bash
just curvy-stress run burst --payers 1
just curvy-stress run burst --payers 50
just curvy-stress run ramp --payers 50 --step 5 --every 1m
just curvy-stress run soak --payers 20 --rate 6 --duration 1h
just curvy-stress drain
```

- A pool runs its deposits one at a time, so each payer has a pool and a state
  file of its own. `--payers` is the most deposits that can be open at once.
- A run shields only for payers whose float is too small, and refuses to start
  if that is above `--max-shield`.
- At the end it withdraws everything. `--keep-float` leaves the float for the
  next run.
- Ctrl-C stops new deposits, waits for the open ones, then withdraws. After a
  crash, run `drain`.
- Exit code: 0 PASS, 1 FAIL, 2 cannot run, 3 INCONCLUSIVE, 4 PASS but the
  withdrawal at the end failed: funds are left, run `drain`. The remote run uses
  the same codes.

## Report

`curvy-runs/<time>-<shape>/report.md` and `report.json`, which also has every
request to the relayer.

| Phase          | From, to                                                                                     |
| -------------- | -------------------------------------------------------------------------------------------- |
| `shield`       | The Safe's transaction, until the pool confirms it                                           |
| `queued`       | Due, until a payer is idle. Above zero means too few payers                                  |
| `quote`        | Start, until the last fee quote. Includes waiting for the funding note in the committed tree |
| `proof`        | Last quote, until the first submit                                                           |
| `relay`        | First submit, until the aggregation is on chain (pending note)                               |
| `commit_final` | Pending, until committed and final. Blokli serves only final notes, so this cannot be split  |
| `withdraw`     | Proof, relayer and transaction of the withdrawal                                             |

The verdict is FAIL if a deposit failed, the relayer refused a request, or
`relay` p95 is above `--relay-p95-limit` (30 s).

- Proofs run on this machine and compete for its CPU, so the submits of a burst
  spread out. The report shows the time from the first to the last submit: read
  it before you call a run "50 at once".
- A reorg has no error class of its own. It shows up as `commit_timeout` or
  `not_final`.
