# gvpn-e2e-scenarios

The resources of the e2e tests of the [hoprd-operator](https://github.com/hoprnet/hoprd-operator), one file each in [`templates/`](templates). Terms as in `docs/test-model.md`.

| resource | what it is | files |
|---|---|---|
| `GnosisVPNTestCase` | a persona, and how it is run | `testcase-<persona>.yaml` |
| `GnosisVPNTestEnvironment` | the VM a test runs on: size, placement, telemetry | `environment-<name>.yaml` |
| `GnosisVPNSUT` | the client under test: version, config, identity pool (the network) | `sut-<name>.yaml` |
| `GnosisVPNTestScenario` | test cases, each in an environment and `count` times; a default SUT | `scenario-<name>.yaml` |
| `GnosisVPNTestRun` | one launch of a scenario. It can replace the SUT. Its executions, one per VM, are in `.status.executions` | [`examples/`](examples) |

What the files share is in [`values.yaml`](values.yaml). To add a test case, copy a `testcase-` file and change its name and `args`, then list it in a scenario.

## Run a scenario

A scenario runs nothing. Each run sets only what changes: usually the client version, and while developing a test, the `ref` of its test case (`spec.testCases: [{name, ref}]`), so no test case is copied.

```sh
kubectl create -f charts/gvpn-e2e-scenarios/examples/testrun-release-gate.yaml
kubectl get gvpntestrun -w                 # phase, verdict and passed executions
kubectl get gvpntestrun <run> -o jsonpath='{.status.executions}' | jq
```

The verdict of an execution comes from the exit code of its command: `0` PASS, `3` INCONCLUSIVE (the test could not run), any other FAIL. A run ends when every execution has ended, and it
succeeds only if all passed. Logs of the VMs are in Graylog. To forward the metrics of the clients, give the environment of the scenario a `telemetry` (`environment-vm-default-telemetry.yaml`).

## Parameters

Every field of each resource, with its default: [`environment-full.yaml`](examples/environment-full.yaml), [`sut-full.yaml`](examples/sut-full.yaml), [`testcase-full.yaml`](examples/testcase-full.yaml),
[`scenario-full.yaml`](examples/scenario-full.yaml) and [`testrun-full.yaml`](examples/testrun-full.yaml).

## Debug a run

A machine is powered off when its test ends (pass or fail): its pod stays `Completed`, so `kubectl logs <pod> -c guest-console-log` still shows the whole run,
and its `GnosisVPNClient` moves to the phase `Stopped`. Both go away when the run is deleted, after the `ttlSecondsAfterFinished` of the scenario.

To keep a machine up and send commands to the guest, set `keepRunning` in the run: `OnFailure` keeps the machines of a run that
failed, `Always` keeps them all, and `Never` (the default) powers them off. A kept machine holds its identity until the run is deleted.

```sh
just debug release-gate                      # a shell in the guest of the first run of the scenario (execution 0)
just debug release-gate 2                    # the guest of execution 2
just debug release-gate 0 "journalctl -u gnosisvpn -n 50"
```

A kept machine also has a real terminal on its serial console, with no SSH. Run `virtctl` from your own workspace, with the kubeconfig of the cluster (it talks to the Kubernetes API, not to the pod): log in as `ubuntu` with the password of the Secret `<client>-console` (the client is `<run>-0`),
and leave with `ctrl-]`.

```sh
kubectl -n gvpn-e2e get secret <run>-0-console -o jsonpath='{.data.password}' | base64 -d
virtctl console -n gvpn-e2e <run>-0
```
