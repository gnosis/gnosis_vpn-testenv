# gvpn-e2e-scenarios

## Run a scenario

A scenario runs nothing. A `GnosisVPNTestRun` is one execution, and it sets what changes between executions: the `ref` of this repository, the client `version` and the
number of clients (`replicas`). See [`examples/`](examples). Logs of the VMs are in Graylog; `kubectl get gvpntestrun` shows the state.

```sh
kubectl create -f charts/gvpn-e2e-scenarios/examples/testrun-basic-quick.yaml
kubectl get gvpntestrun -w
```

`testSpec.args` of a run are added after the args of the scenario (`... run-e2e <persona> --linger 120 [--duration ..]`), so a run can add `--seed`, or repeat `--duration` to change it.

## Fleets

A fleet of `personas/fleets/*.toml` is a `GnosisVPNTestRun` per group: `persona` is the `scenarioName`, `count` is `client.replicas`, `seed` goes in `args`.
Fleets with several groups are several runs. A run provisions all its clients from one pool at once, so `count` cannot exceed the Ready identities of the pool.
`stagger` and `geo_dispersion` of the old driver (`personas/gvpn_e2e.py`, Proxmox) have no equivalent yet.
