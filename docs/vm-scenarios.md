# VM scenarios

Scenarios that run inside a dynamic-vms VM (a Gnosis VPN client on a Proxmox host) once the client is active, with the
results brought back out. The VMs are created by the `GvpnFleet` API of the `hoprnet/gitops` repo (Crossplane, decision
D44 and D45 there). This repo owns the scenarios and the runner; `gitops` owns the infrastructure. The steps of a
scenario can be the operational scripts of this repo (`scripts/vpn-smoke-test.sh`, `scripts/vpn-drain-tour.sh`), which
already test a connected client; the runner only has to get them into the VM as file content.

## The model

A client entry of a `GvpnFleet` carries a scenario (not built yet in the fleet operator; this is the agreed shape):

```yaml
clients:
  - name: alpha
    role: gnosis_vpn-client
    count: 1
    version: "1.3.0"
    scenario:
      ready: gnosis_vpn-ctl status | grep -qi connected   # a command that must succeed once the client is active
      timeoutSeconds: 120                                  # per step
      steps:                                               # ordered; a single script is a one-item list
        - name: reach-internet
          run: |                                           # the content of the script, not a path
            #!/bin/bash
            curl -fsS --max-time 20 https://example.org >/dev/null
        - name: collect-logs
          run: |
            #!/bin/bash
            mkdir -p /tmp/out && journalctl -u gnosisvpn --no-pager > /tmp/out/gnosisvpn.log
      collect: /tmp/out                                    # a directory brought back
```

- The script travels as **file content in the claim**, so a scenario needs no image or repo access inside the VM. A list
  of items (steps) covers the single-file case and lets a result be reported per step.
- The operator runs the steps through the QEMU guest agent after `ready` succeeds and stores, per step, the exit code,
  stdout, stderr and the seconds, plus the collected files. A step that fails or times out stops the scenario (the
  runner has `--keep-going`).
- There is no network path into the VM (the host is the channel), so this works while the client's full tunnel is up.
- **After the VM ends** the operator stores the result (decision in `hoprnet/gitops`, D45): the complete output of every
  step (stdout, stderr, exit code, seconds) and the collected files go to the results bucket under
  `gs://<bucket>/<claim>/<unit>/step-<n>-<name>/` and `files/`, and a summary (phase, uri, per-step exit codes) is set on the
  claim `status.results`. This runs before the VM is destroyed, and a failed collection never blocks the destroy. The
  operator is not built; `vm-run.sh` writes the same layout to a local directory.
- Limits: the guest agent output is size-limited, so large artifacts need another path (collect fails instead of
  truncating). Content in a claim is visible to anyone who can read the claim, so it carries no secrets.

## Running one by hand

`scripts/vm/vm-run.sh` is the reference for what the operator does, over ssh to the Proxmox host:

```
scripts/vm/vm-run.sh --host root@100.64.0.20 --vmid 100 \
  --ready-cmd 'gnosis_vpn-ctl status | grep -qi connected' --ready-timeout 300 \
  --script step1.sh --script step2.sh --timeout 120 --collect /tmp/out --out ./results
```

Exit codes: 0 all steps passed, 1 a step failed or timed out, 2 usage, 3 the VM never got ready, 4 collect failed,
5 transport error. `--out` must be empty or absent, so a run never mixes with an older one (the default is `./vm-run-<vmid>-<epoch>`).

### On a plain KVM host

Until `GvpnFleet` runs scenarios, the same runner drives a libvirt VM on a KVM host (for example a GCP VM with nested
virtualization) with `--transport libvirt`. `--vmid` is then the domain name. The host needs `python3`, and the ssh user
needs `sudo -n virsh`. The guest needs `qemu-guest-agent`.

```
scripts/vm/vm-run.sh --host gvpn-e2e-host-1 --transport libvirt --vmid gvpn-e2e-piz-palu-prod \
  --ready-cmd 'gnosis_vpn-ctl -o json status | jq -e ".type == \"status\""' --ready-timeout 900 \
  --script scripts/vm/steps/e2e-tour.sh --timeout 10800 --collect /tmp/out --out ./results
```

`scripts/vm/steps/e2e-tour.sh` runs the e2e tour (`e2e/run.sh --client-mode host`) against the client installed in the
VM. It reads `GATE_NETWORK`, `GATE_TESTENV_REF`, `GATE_PROFILE` and an optional `GATE_RUN_ID` from `/etc/gvpn-e2e/e2e.env`, which the
VM's provisioning writes. The full run directory stays in the VM under `GATE_OUT_DIR`; only `verdict.json`, `report.md`,
`summary.csv` and `meta.json` come back through `--collect /tmp/out`, which keeps it under the guest agent's size limit.
It exits 0 on PASS, 1 on FAIL and 2 when the tour ends without a verdict. The tour runs as the user that owns the
client's worker (`GATE_CLIENT_USER`, default `gvpn`): root may drive the worker but not start it.

## Tests

`scripts/vm/test-vm-run.sh` runs the runner against a fake `ssh` that plays the Proxmox host, so it needs no host. It covers
the argument quoting (a readiness command and a collect path with spaces), the result files, every exit code, `--keep-going`,
the timeout record, a transport error that is not a timeout, and the output directory rules. It does not cover the real
guest agent, the real kill inside a VM, or the Proxmox API with a token (that needs `VM.GuestAgent.Unrestricted`); those
are checked on a Proxmox host.
