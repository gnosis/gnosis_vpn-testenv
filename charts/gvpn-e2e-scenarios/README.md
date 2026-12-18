# gvpn-e2e-scenarios

One `GnosisVPNTestScenario` per file, [`templates/scenario-<name>.yaml`](templates), named after the persona. A file is the whole scenario; what they share (the identity pool,
the repository, the `client` settings) is in [`values.yaml`](values.yaml). To add a scenario, copy a file and change its name and `testSpec.args`.

## Run a scenario

A scenario runs nothing. A `GnosisVPNTestRun` is one execution, and it sets what changes between executions: the `ref` of this repository, the client `version` and the
number of clients (`replicas`). See [`examples/`](examples). Logs of the VMs are in Graylog; `kubectl get gvpntestrun` shows the state.

```sh
kubectl create -f charts/gvpn-e2e-scenarios/examples/testrun-basic-quick.yaml
kubectl get gvpntestrun -w
```

`testSpec.args` of a run are added after the args of the scenario (`... run-e2e <persona> --linger 120 [--duration ..]`), so a run can add `--seed`, or repeat `--duration` to change it.

## Configure the client

`client` in `values.yaml` is set on the client of every scenario: `envVars` (the environment of the client service), `clientMemoryMax`, `vm` (`nodeSelector`, `affinity`, ...) and `ingressPorts`.
There is no field for the log level or the metrics: they are variables of the client.

```yaml
client:
  envVars:
    RUST_LOG: debug
    OTEL_EXPORTER_OTLP_ENDPOINT: http://opentelemetry-kube-stack-hoprnet-collector.opentelemetry.svc.cluster.local:4318   # the client then exports its metrics
  vm:
    nodeSelector:
      cloud.google.com/gke-nodepool: blue
```

When `OTEL_EXPORTER_OTLP_ENDPOINT` is set, the operator lets the pod of the machine reach the collector and sets `OTEL_RESOURCE_ATTRIBUTES` (network, identity pool, identity,
client, scenario and run), without replacing attributes set in `envVars`. Metrics need a client version that exports them (`1.5.1+commit.273cfc3` or later).

## Debug a run

A machine is powered off when its test ends (pass or fail): its pod stays `Completed`, so `kubectl logs <pod> -c guest-console-log` still shows the whole run,
and its `GnosisVPNClient` moves to the phase `Stopped`. Both go away when the run is deleted, after `ttlSecondsAfterFinished` of the scenario.

To keep a machine up and send commands to the guest, set `client.keepRunning` in the run (or in the `client` of the scenario): `OnFailure` keeps the machines of a run that
failed, `Always` keeps them all, and `Never` (the default) powers them off. A kept machine holds its identity until the run is deleted.

```sh
just debug basic-quick                       # a shell in the guest of the first run of the scenario (replica 0)
just debug basic-quick 2                     # the guest of replica 2
just debug basic-quick 0 "journalctl -u gnosisvpn -n 50"
```

A kept machine also has a real terminal on its serial console, with no SSH. Run `virtctl` from your own workspace, with the kubeconfig of the cluster (it talks to the Kubernetes API, not to the pod): log in as `ubuntu` with the password of the Secret `<client>-console` (the client is `<run>-0`),
and leave with `ctrl-]`.

```sh
kubectl -n gvpn-e2e get secret <run>-0-console -o jsonpath='{.data.password}' | base64 -d
virtctl console -n gvpn-e2e <run>-0
```
