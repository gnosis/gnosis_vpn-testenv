# Test model: personas and fleets in testing terms

How the persona work maps to standard testing vocabulary: ISTQB / IEEE 29119 for
the structure, load-testing tools such as k6 or Gatling for the workload words.
Use these terms in issues, reports and reviews. The hoprd-operator has the same
terms as Kubernetes resources (hoprnet/hoprd-operator#431).

## The hierarchy

A test plan, a scenario and a test case are definitions: nothing runs from them
until a test run is launched.

| level          | here                                                                                                                       | example                                                                                     |
| -------------- | -------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------- |
| test plan      | which scenarios run, when, and what follows from the verdict                                                               | before a release, run the gate on snapshot; on FAIL, don't release (`docs/release-gate.md`) |
| test scenario  | a fleet spec: which test cases, in which test environment, how many executions of each, how they arrive, and a default SUT | `release-gate`: downloader 45m × 1, then basic 30m × 20 on 2 sites                          |
| test case      | a persona with its parameters and pass criteria                                                                            | browser 20m                                                                                 |
| test step      | one action with its check                                                                                                  | `browse wikipedia`, `ubuntu_image`                                                          |
| test run       | one launch of a scenario against one SUT                                                                                   | `just release-gate`, results in `fleet-runs/release-gate-<ts>/`                             |
| test execution | one client (VM) running one test case, inside a test run                                                                   | `gvpn-e2e-rm5bv/vm-0`                                                                       |

Two things are defined next to them, so that a scenario can change one without
the other:

| term                      | what it is                                                                                 | example                     |
| ------------------------- | ------------------------------------------------------------------------------------------ | --------------------------- |
| SUT (software under test) | the client: version, config, env vars, and the identity pool, which also gives the network | snapshot on `piz-palu-prod` |
| test environment          | the VM a test case runs on: size, placement, telemetry                                     | a VM on `eu/fi-hel`         |

The strategy above them: end to end on the real network with synthetic users,
judged by what a user sees; the localcluster regression suite
(`docs/regression-catalogue.md`) covers the mechanisms.

## Test case

A test case is defined once: what one user does, for how long, and when that
counts as a failure. Name it by persona and duration: "browser 20m", "downloader
45m".

| part             | where it lives                                                                                                                                                                                                      |
| ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| procedure        | the persona in `personas/personas.toml`: weighted actions, think time, sessions, or a fixed sequence                                                                                                                |
| parameters       | exit policy, seed, the repository and ref the steps come from (`testenv_ref`), and the timeout                                                                                                                      |
| duration         | the group's `duration`, or the spec's as a default for every group                                                                                                                                                  |
| pass criteria    | the persona's `fail` thresholds: `action_fail_rate`, `session_drops`, `rx_stalls`                                                                                                                                   |
| oracle           | each action's check (HTTP 200, sha256 against `SHA256SUMS`, the four required sites of the tour) and the detector (`session_drop`, `rx_stall`); an action still running when the time runs out is `cut`, not judged |
| setup / teardown | preflight, connect, settle / disconnect                                                                                                                                                                             |

The same test case can run in several scenarios: "downloader 45m" alone and
inside the gate. Same case, different load: a difference in the result is a
finding.

| test case          | what it checks                                                                                                                    |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------- |
| basic, basic-quick | the release tour works through the tunnel: sites, crawl, speed test, ping, 100 MB pulls                                           |
| browser            | page loads stay usable over a long browsing session                                                                               |
| downloader         | one big pull (1.37 GB, sha256 checked) pays PIX deposits mid-transfer; judged on progress, so still downloading at the end passes |
| torrent            | BitTorrent through the tunnel                                                                                                     |
| streamer           | a fixed-bitrate stream plays without underruns                                                                                    |
| uploader           | sustained upstream transfers                                                                                                      |
| chatty             | many small requests, DNS lookups and a WebSocket stay up                                                                          |
| idler              | an idle tunnel doesn't die silently (SURBs, liveness)                                                                             |
| human              | a mixed day of all of the above                                                                                                   |
| chaos              | the tunnel recovers after exit switches, reconnects, worker restarts and packet loss                                              |

## Test execution

One client running one test case, on its own VM, with its own identity and exit,
in one test environment and against the SUT of its run. It ends with a verdict,
as in TTCN-3:

| verdict      | meaning                                                                                            |
| ------------ | -------------------------------------------------------------------------------------------------- |
| PASS         | the pass criteria held                                                                             |
| FAIL         | a pass criterion broke: too many failed actions, a session drop, an rx stall                       |
| INCONCLUSIVE | blocked: an `infra` event (the environment failed, e.g. the node isn't registered), or nothing ran |
| MISSING      | not executed or aborted: the VM returned no results. Never a pass                                  |

Its log and report: `events.jsonl`, `results.csv`, `report.md` in
`<results>/<workflow>/vm-<i>/`.

## Test scenario

A fleet spec in `personas/fleets/`. It puts test cases together, and holds
parameters that belong to other terms:

| in the spec                                                           | belongs to                                                           |
| --------------------------------------------------------------------- | -------------------------------------------------------------------- |
| `persona`, `duration`, `exit_policy`, `seed`, `linger`, `testenv_ref` | the test case                                                        |
| `count`                                                               | the scenario: how many executions of that test case                  |
| `stagger`                                                             | the scenario: arrival (ramp-up)                                      |
| `geo`, `geo_dispersion`                                               | the scenario: which test environments the executions are spread over |
| `client_version`, `client_bin`, `network`                             | the scenario's default SUT                                           |
| "every execution must pass"                                           | the scenario's pass criteria                                         |

The scenarios by test type:

| type                      | scenarios                                                         |
| ------------------------- | ----------------------------------------------------------------- |
| smoke                     | `one-each`, `one-each-46`                                         |
| acceptance (quality gate) | `release-gate`                                                    |
| load                      | `browsers-5`, `browsers-30`, `browsers-36-geo`, `browsers-50-geo` |
| stress / spike            | `browsers-30-burst`, `browsers-50-burst`                          |
| capacity (stepped ramp)   | `downloaders-10-ramp`                                             |
| performance (boot time)   | `browsers-10-stagger45`                                           |
| soak / endurance          | none yet: the idler and human test cases need a scenario of hours |

## Test run

One launch of a scenario: `just fleet personas/fleets/<spec>.toml`; the gate:
`just release-gate`. All its executions share one SUT. A run can replace the
scenario's client with `--client-version`, and the ref of the test steps with
`--testenv-ref`; the test cases and environments stay the scenario's.

Run verdict: FAIL if any execution failed, PASS only if every execution passed,
INCONCLUSIVE otherwise. Report: `fleet-report.md`, `fleet-verdict.json`.

## Test plan

Which scenarios run, when, and what the verdict means for a decision. Today
there is one: the release gate (`docs/release-gate.md`): run `release-gate` on
the snapshot before a release; PASS lets the release go, FAIL stops it,
INCONCLUSIVE means run again. A nightly schedule (gitops CronWorkflow) would be
a second plan around the same scenario.

## In the operator

| term             | in this repo                                                       | hoprd-operator resource                                                              |
| ---------------- | ------------------------------------------------------------------ | ------------------------------------------------------------------------------------ |
| test case        | persona in `personas.toml` + the group's `duration`                | `GnosisVPNTestCase`: repository, `ref`, command, args, timeout                       |
| test environment | `geo`, `geo_dispersion`; size and telemetry come from the workflow | `GnosisVPNTestEnvironment`: `vm`, `telemetry`, `ingressPorts`                        |
| SUT              | `client_version`, `client_bin`, `network`                          | `GnosisVPNSUT`: `version`, `envVars`, `identityPoolName`                             |
| test scenario    | `personas/fleets/<spec>.toml`                                      | `GnosisVPNTestScenario`: `testCases[]` with `environment` and `count`, default `sut` |
| test run         | `just fleet`, `just release-gate`                                  | `GnosisVPNTestRun`: `scenarioName`, changes to `sut` and `ref`                       |
| test execution   | `<results>/<workflow>/vm-<i>/`                                     | `GnosisVPNTestRun`: `status.executions[]`                                            |

The verdicts and the run's rule are the same. The persona's exit code carries
them: 0 PASS, 3 INCONCLUSIVE, anything else FAIL.

## Workload terms

| here               | load-testing term                           |
| ------------------ | ------------------------------------------- |
| `count`            | virtual users                               |
| `stagger`          | ramp-up (arrival rate)                      |
| session            | iteration                                   |
| action             | transaction                                 |
| `think`            | think time                                  |
| weighted `actions` | transaction mix (statistical usage testing) |

## Infrastructure and harness

| here                                            | term                  |
| ----------------------------------------------- | --------------------- |
| gitops gvpn-e2e workflow, Proxmox and GCE hosts | test infrastructure   |
| exits, target sites                             | external dependencies |
| `personas/runtime.py`                           | test runner           |
| `personas/gvpn_e2e.py`                          | test orchestrator     |
| `e2e/harness.mjs`                               | test driver (browser) |

## Gaps

- No result per test case within a run: `fleet-report.md` lists executions and
  the run verdict, not "basic 30m: 19 of 20 passed".
- Pass criteria belong to the persona: a stricter test case needs its own
  persona, a scenario can't tighten them.
- Funding isn't a precondition: a Safe too low for a PIX pool refill fails
  connects, and the run reads as FAIL instead of INCONCLUSIVE.
- No traceability: the test cases name what they check (table above), not the
  requirement or risk they cover.
- The operator can't replace the fleets yet (hoprd-operator#431): its scenario
  has no `stagger`, so all clients are created together; a run keeps verdicts
  and exit codes, not `events.jsonl`, `results.csv` or `report.md`; and a SUT is
  a published package, so there is no `client_bin`.
