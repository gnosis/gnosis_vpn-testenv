# gvpn-e2e

Helm chart with the resources the
[hoprd-operator](https://github.com/hoprnet/hoprd-operator) runs as e2e tests.
What a test case, scenario and execution are is defined in
[`docs/test-model.md`](../../docs/test-model.md); this file only says how to
define and run them.

## Define

One file per resource in [`templates/`](templates), named `<kind>-<name>.yaml`:

| kind                       | file                      | you change it to                                                      |
| -------------------------- | ------------------------- | --------------------------------------------------------------------- |
| `GnosisVPNTestEnvironment` | `environment-<name>.yaml` | change the VM: size, placement, telemetry                             |
| `GnosisVPNSUT`             | `sut-<name>.yaml`         | change the client under test: version, config                         |
| `GnosisVPNTestCase`        | `testcase-<persona>.yaml` | add a test: copy one, change `name` and `args`                        |
| `GnosisVPNTestScenario`    | `scenario-<name>.yaml`    | choose which test cases run, `count` times each, in which environment |

Shared defaults are in [`values.yaml`](values.yaml). Every field of every kind,
with its default, is in [`examples/full`](examples/full).

A scenario runs nothing by itself. To run one, create a `GnosisVPNTestRun`.

## Run

```sh
kubectl create -f charts/gvpn-e2e/examples/testrun-release-gate.yaml
kubectl -n gvpn-e2e get gvpntestrun -w                           # phase and verdict
kubectl -n gvpn-e2e get gvpntestrun <run> -o jsonpath='{.status.executions}' | jq
```

To try your own test case, copy [`examples/emil`](examples/emil) to
`examples/<you>`, rename the objects (they are shared in the namespace) and
`kubectl apply -f charts/gvpn-e2e/examples/<you>`, then create a run of your
scenario. The Role `gvpn-e2e-runner` lets you create, change and delete
scenarios and test cases, and only read environments and SUTs.

`just testrun [file] [folder]` does the three steps in one: it creates the run
of a file (default `examples/emil/run/testrun.yaml`), waits until it ends and
writes the logs, one file per pod, to `logs/<run>/`. The console of each machine
is streamed while the run goes, with a timestamp on every line, so the kubelet's
log rotation cannot cut a long test. `just run-logs <run>` writes the logs of a
run that already exists (its pods stay until the run is deleted), from one
snapshot that rotation may have cut.

A run sets only what changes from its scenario: usually the client version, or,
while you develop a test, the test case `ref` (`spec.testCases: [{name, ref}]`),
so nothing is copied.

An execution passes on exit code `0`, is INCONCLUSIVE on `3` and fails on
anything else. The run succeeds only if every execution passed. Logs are in
Graylog.

## Debug

Machines power off when their test ends, but the pod stays `Completed`:
`kubectl logs <pod> -c guest-console-log` shows the whole run.

To keep a machine up, set `keepRunning` in the run (`OnFailure`, `Always`;
default `Never`), then:

```sh
just debug release-gate                 # shell in execution 0 of the scenario's latest run
just debug release-gate 2 "journalctl -u gnosisvpn -n 50"
```

For a serial console instead, use `virtctl console -n gvpn-e2e <run>-0`. The
`ubuntu` password is in the Secret `<run>-0-console`. Leave with `ctrl-]`.

## Who can run them

The chart creates the Role `gvpn-e2e-runner`: create and delete
`GnosisVPNTestRun`s, and read the other resources. `access.subjects` in
`values.yaml` binds it to users or groups; empty binds nobody.

The Role is only for the resources of `hoprnet.org`. Reading pods and their logs
(`kubectl logs`, `just testrun`), `kubectl exec` (`just debug`) and reading
Secrets come from the Cloud IAM roles of `engineering@hoprnet.org`
(`terraform/01_project/iam.tf` in hoprnet/gitops), not from this chart.
`virtctl console` also needs `get` on `virtualmachineinstances/console` of
`subresources.kubevirt.io`, which nothing grants by default: use `just debug`.
