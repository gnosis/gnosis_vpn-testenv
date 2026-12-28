# Curvy stress test

Drives the Curvy deposit pool of `hopr-strategy` (`CurvyDepositPool`) with N
synthetic payers and payees. There is no VPN client, hoprd session or exit. One
deposit is: allocate from the payer's float, wait until the note is committed
and final, withdraw it to the Safe with the payee's key.

> The production relayer (`https://api.curvy.box`) is shared. Agree a window and
> limits with Curvy before you stress it.

## Setup

| Variable                         | What                                                                               |
| -------------------------------- | ---------------------------------------------------------------------------------- |
| `CURVY_STRESS_IDENTITY`          | hoprd identity file. Its node must be in the Safe's module and hold some xDAI.     |
| `CURVY_STRESS_IDENTITY_PASSWORD` | Its password                                                                       |
| `CURVY_STRESS_SAFE`, `_MODULE`   | The Safe that pays and gets the money back, and its module                         |
| `CURVY_STRESS_RELAYER_URL`       | No default, on purpose                                                             |
| `CURVY_STRESS_STATE_DIR`         | The payers' Curvy identities and notes, for example `curvy-state/`                 |
| `CURVY_STRESS_STATE_PASSWORD`    | Seals the state and derives the payees' keys. Use a strong one and never change it |
| `CURVY_STRESS_BLOKLI_URL`        | Default: piz-palu-prod                                                             |

- **Do not use a node of the gvpn-e2e IdentityPool.** A fleet run could claim it
  at the same time.
- **Prefer a Safe that nothing else uses.** The net cost in the report is the
  Safe's balance before minus after.
- **Keep the state directory and its password.** They own whatever is still in
  the pools.

## Run

```bash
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
- Exit code: 0 PASS, 1 FAIL, 2 cannot run, 3 INCONCLUSIVE.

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
