# Personas from CI: plan

Goal: when a Gnosis VPN client change merges, take the build it produced and run
the `basic` persona against it on the gitops gvpn-e2e workflow (Proxmox
DynamicVMs), with the verdict on the GitHub run. Status: plan only, 2026-12-08.

## What exists

1. `gnosis/gnosis_vpn-client` `merge.yaml` sends `repository_dispatch`
   `snapshot_build` to `gnosis/gnosis_vpn` (gnosis GitHub App token).
2. `gnosis/gnosis_vpn` `snapshot-build.yaml` builds the `.deb` and publishes the
   `snapshot` channel in `download.gnosisvpn.io/manifests/linux-amd64.json`.
3. gitops `scripts/gvpn-e2e-run --client-version snapshot` installs that build
   (`charts/workflows/gvpn-e2e/files/pre_run.sh` resolves the channel).
4. `python3 -m personas gvpn-e2e SPEC` runs one `gvpn-e2e-run` per group and
   writes `fleet-report.md`, `fleet.csv`, `fleet-verdict.json` (this branch).

Hook point: a job in `gnosis_vpn` `snapshot-build.yaml` after `update_snapshot`,
given the exact `.deb` URL and sha256 (`--client-url`, `--client-sha256`) rather
than the channel, so a later snapshot cannot slip in.

## Gaps

| # | Gap                 | Today                                                                                                                                                                                                                                                                     | Needed                                                                                                                                                                                                                                                                                                                                         |
| - | ------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 | Network to gke-prod | Public endpoint limited by `master_authorized_networks`; GitHub-hosted and depot runners cannot reach it (laptops use Headscale and `get-credentials --internal-ip`).                                                                                                     | An in-cluster runner. ARC runners run in `github-runners` for hoprnet repos only (`argocd/apps/github-runners/.../runner-hoprnet-small.yaml`): add a runner scale set for the gnosis org or `gnosis/gnosis_vpn`. Alternatives: Tailscale action with an ephemeral Headscale key (ACL `tag:ci`); GitHub IP ranges in the allowlist (too broad). |
| 2 | Who may start a run | `runners` in `argocd/apps/gvpn-e2e-tests/values-prod.yaml` are people (`User`). Workload Identity Federation covers `hoprnet/<repo>` only and maps to `github-workflows`, which holds `container.developer` on the project (decision-log D22).                            | The ARC runner pod's KSA as a subject in `runners`: in the cluster kubectl needs no gcloud and no WIF.                                                                                                                                                                                                                                         |
| 3 | Results             | `--results` reads `gs://hoprnet-gvpn-e2e-logs-prod`.                                                                                                                                                                                                                      | Read access for the same identity (`terraform/07_apps`, reader members variable).                                                                                                                                                                                                                                                              |
| 4 | Identity pool       | One shared pool (5 identities), no queue; a claim that waits 10 min fails.                                                                                                                                                                                                | `concurrency: gvpn-e2e-pool` on the job; more identities in the pool (node-14 and on).                                                                                                                                                                                                                                                         |
| 5 | Client script       | `gvpn-e2e-run` lives in private `hoprnet/gitops`.                                                                                                                                                                                                                         | Fetch it with an App token, vendor it, or let personas create the Workflow with kubectl (about 30 lines; the admission policy checks the spec keys only).                                                                                                                                                                                      |
| 6 | Testenv on `main`   | Personas is a stack: #55, #57, #60.                                                                                                                                                                                                                                       | Merge the stack, or pin `testenv_ref` to a tag.                                                                                                                                                                                                                                                                                                |
| 7 | Review              | gitops rule: no widening of the runner Role or the admission policy without an adversarial review. Whoever merges to `gnosis_vpn` gets root in fleet VMs, and so does whoever sets `testenv_ref`: `persona-run.sh` clones that ref and runs it with the identity on disk. | Review of 1 to 3 by the gitops gvpn-e2e owner. The CI job hardcodes `testenv_ref` to a pushed tag, never from spec or workflow input.                                                                                                                                                                                                          |
| 8 | `pre_run.sh`        | Races cloud-init's boot `apt-get update` (`Could not get lock /var/lib/apt/lists/lock`, run `gvpn-e2e-zfq87`).                                                                                                                                                            | `cloud-init status --wait` and `-o DPkg::Lock::Timeout=300` in the chart (reported on gitops #595).                                                                                                                                                                                                                                            |

## Testenv changes

- `personas gvpn-e2e`: `--client-version`, `--client-url`, `--client-sha256`
  (override the spec).
- `personas/fleets/ci-basic.toml`: one `basic` (or `basic-quick`).
- `fleet-report.md` into `$GITHUB_STEP_SUMMARY`; exit non-zero unless PASS
  (already: 0 PASS, 1 FAIL, 3 INCONCLUSIVE).

## The job (sketch, `gnosis/gnosis_vpn` `snapshot-build.yaml`)

```yaml
e2e-basic:
  needs: [build_binary, update_snapshot]
  runs-on: self-hosted-gnosis-gvpn-e2e # new ARC scale set, in the cluster
  concurrency: gvpn-e2e-pool
  timeout-minutes: 90
  steps:
    - uses: actions/checkout@<sha>
      with: { repository: gnosis/gnosis_vpn-testenv, ref: main }
    - run: |
        python3 -m personas gvpn-e2e personas/fleets/ci-basic.toml \
          --client-url "$DEB_URL" --client-sha256 "$DEB_SHA256" --results results
        cat results/fleet-report.md >> "$GITHUB_STEP_SUMMARY"
    - uses: actions/upload-artifact@<sha>
      with: { name: gvpn-e2e, path: results }
```

## Cost and effort

- Per run: VM and install about 4 min, nix shell about 3 min (no cache in the
  Proxmox template; baking it in saves that), `basic` tour 10 to 15 min: 20 to
  25 min.
- testenv: half a day. `gnosis_vpn` job: half a day. gitops (runner scale set,
  KSA subject, bucket IAM, pool size): 1 to 2 days plus review; the critical
  path.

## Cheaper variant

`gnosis_vpn` dispatches to a hoprnet repo that has the in-cluster runners (e.g.
`hoprnet/gitops`); the workflow there runs the persona and posts a commit status
back with the gnosis App token. No new runner set, but two cross-org tokens and
the result lives in another repo.

## First Proxmox runs (2026-12-08, `gvpn-e2e-one-each.toml`, 20 min)

- `basic-quick` PASS twice (9/9 sites; 100 MB at 4.2 and 8.7 Mbps).
- `browser` PASS (16/17; browse load p50 29 s; exit `gvpn-por-1-sfiy`).
- `downloader` lost to the `pre_run` apt-lock race in the first run.
